"Shared by the background preparation's tests the documented contract: a scratch library of drawn pictures."

from __future__ import annotations

import hashlib
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image

from photoflow import cli
from photoflow.catalog import Catalog, CopyRecord
from photoflow.faces import Detection
from photoflow.icloud.adapter import AccountRef
from photoflow.local import LocalSourceRef
from photoflow.providers import AiConfig

EMBEDDING = 128


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]

    def names(self) -> list[str]:
        return [name for name, _fields in self.events]

    def close(self) -> None:
        pass


def make_config(tmp_path: Path, *, ai: bool = False, **overrides) -> cli.Config:
    fields = dict(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog" / "photoflow.sqlite",
        audit_log_dir=tmp_path / "logs",
        library_root=tmp_path / "library",
        local_sources=(LocalSourceRef(name="exports", path=tmp_path / "source"),),
        ai=AiConfig(enabled=ai),
    )
    fields.update(overrides)
    return cli.Config(**fields)


def picture(index: int = 0, *, size: tuple[int, int] = (320, 240)) -> bytes:
    """A small JPEG, different bytes for every `index`."""
    image = Image.new("RGB", (size[0] + index, size[1]), ((index * 37) % 255, (index * 91) % 255, 160))
    out = io.BytesIO()
    image.save(out, format="JPEG")
    return out.getvalue()


def stage(catalog: Catalog, path: Path, data: bytes, *, account: str = "personal", write: bool = True) -> CopyRecord:
    """Record `data` at `path` (and write it there unless `write` is False: a row whose file is not on disk)."""
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    catalog.record(sha256=hashlib.sha256(data).hexdigest(), path=str(path), account=account, asset_id=path.stem, byte_size=len(data))
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    return copy


def library(catalog: Catalog, config, count: int, *, start: int = 0, folder: str = "2026/10") -> list[CopyRecord]:
    """`count` drawn pictures filed in the library, in id order."""
    return [
        stage(catalog, Path(config.library_root) / folder / f"IMG_{index:04d}.JPG", picture(index))
        for index in range(start, start + count)
    ]


class FakeFaces:
    """One face in every picture, the same embedding each time. The interface of `OnnxFaceEngine`."""

    provider = "fake"
    model = "fake-one-face"

    def __init__(self, version: str = "1") -> None:
        self.version = version
        self.detected = 0

    def detect(self, image) -> list[Detection]:
        self.detected += 1
        return [Detection((40.0, 40.0, 80.0, 80.0), (), 0.95)]

    def embed(self, image, detection: Detection) -> tuple[float, ...]:
        return (1.0,) + (0.0,) * (EMBEDDING - 1)


class FakeProvider(HTTPServer):
    """A local OpenAI-compatible endpoint: a caption for any image, a vector for any text. Nothing leaves the machine.

    `captions` and `embedded` record what was asked for, in order, so a
    test can say how many requests each file cost.
    """

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ProviderHandler)
        self.captions = 0
        self.embedded: list[str] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _ProviderHandler(BaseHTTPRequestHandler):
    server: FakeProvider

    def log_message(self, *args) -> None:
        return

    def _answer(self, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._answer({"object": "list", "data": [{"id": "fake-vision", "object": "model"}]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path == "/v1/chat/completions":
            self.server.captions += 1
            self._answer({"choices": [{"index": 0, "message": {"role": "assistant", "content": "a drawn picture"}}]})
            return
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        self.server.embedded.extend(inputs)
        self._answer({"object": "list", "data": [{"object": "embedding", "index": i, "embedding": [1.0, 0.0, 0.0, 0.0]} for i, _ in enumerate(inputs)]})


# ----------------------------------------------------------------------
# The AI lane's side the documented contract: a provider that answers, and photos with dates to make events of
# ----------------------------------------------------------------------


class ScriptedProvider:
    """The provider's HTTP end, as the `opener` the lane is given: nothing is sent anywhere.

    Answers a caption (a chat request with an image), an embedding request,
    and the two text questions the suggestions ask (names for events, tags
    for photos). Counts how many requests were out at the same moment
    (`peak`), can be told to take its time (`delay`), to hold every request
    until a test lets go (`hold`), or to fail them (`status`).
    """

    def __init__(self, *, delay: float = 0.0, status: int = 200, error_text: str = "") -> None:
        import threading

        self.delay = delay
        self.status = status
        self.error_text = error_text
        self.hold: threading.Event | None = None
        #: Kinds (caption, embed, names, tags) answered with `status` while the others are answered well.
        self.fail_kinds: set[str] = set()
        #: Called as `(kind, how many of that kind have now arrived)` while a request is out, before it is answered.
        self.on_request = None
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        #: `(kind, texts)` in the order the requests arrived: kind is caption, embed, names or tags.
        self.requests: list[tuple[str, list[str]]] = []

    def kinds(self) -> list[str]:
        return [kind for kind, _texts in self.requests]

    def __call__(self, request, timeout):
        import json
        import time

        body = json.loads(request.data)
        url = request.full_url
        if url.endswith("/embeddings"):
            kind, texts = "embed", list(body["input"])
        else:
            content = body["messages"][0]["content"]
            if isinstance(content, list):
                kind, texts = "caption", []
            else:
                kind = "tags" if "You tag photos" in content else "names"
                texts = [content]
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.requests.append((kind, texts))
        try:
            if self.on_request is not None:
                self.on_request(kind, sum(1 for found, _texts in self.requests if found == kind))
            if self.hold is not None:
                self.hold.wait(30)
            if self.delay:
                time.sleep(self.delay)
            if self.status != 200 or kind in self.fail_kinds:
                return (self.status if self.status != 200 else 503), {}, json.dumps({"error": {"message": self.error_text}}).encode()
            if kind == "embed":
                data = [{"index": i, "embedding": [1.0, float(i + 1), 0.5]} for i in range(len(texts))]
                return 200, {}, json.dumps({"data": data}).encode()
            if kind == "caption":
                text = "two children on a beach"
            else:
                payload = json.loads(texts[0][texts[0].index("\n\n{") + 2 :])
                if kind == "tags":
                    text = json.dumps({"tags": [{"id": p["id"], "tags": ["beach", "family"]} for p in payload["photos"]]})
                else:
                    text = json.dumps({"events": [{"index": e["index"], "name": f"Day {e['index']}", "confidence": 0.8} for e in payload["events"]]})
            return 200, {}, json.dumps({"choices": [{"message": {"content": text}}]}).encode()
        finally:
            with self.lock:
                self.active -= 1


def ai_profile(catalog: Catalog, sink, *, cloud: bool = False):
    """One profile at a loopback address that answers captions, embeddings and text (`cloud` makes the gate want an authorization)."""
    from photoflow.providers import ProfileSpec, add_profile

    return add_profile(
        ProfileSpec("spark", "openai_compatible", "fake-model", "http://127.0.0.1:9/v1", ("text", "vision", "embeddings"), cloud_override=cloud),
        catalog=catalog, sink=sink,
    )


def dated(catalog: Catalog, config, count: int, *, day: str = "2026-10-03", start: int = 0, make_thumbnails: bool = False) -> list[CopyRecord]:
    """`count` pictures filed in the library with a done placement and a chosen date an hour apart (one burst of an event)."""
    from datetime import datetime, timedelta

    from photoflow.catalog import PLACEMENT_DONE, DateRow
    from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for

    out: list[CopyRecord] = []
    base = datetime.fromisoformat(f"{day}T10:00:00")
    for offset in range(count):
        index = start + offset
        month = day[:7].replace("-", "/")
        copy = stage(catalog, Path(config.library_root) / month / f"IMG_{index:04d}.JPG", picture(index))
        chosen = (base + timedelta(minutes=10 * offset)).isoformat()
        placement = catalog.start_placement(
            file_id=copy.id, sha256=copy.sha256, source_path=str(Path(config.staging_root) / f"IMG_{index:04d}.JPG"),
            dest_path=Path(copy.path).as_posix(), reason="high", chosen=chosen,
        )
        catalog.record_placed(placement, file_id=copy.id, dest_path=Path(copy.path).as_posix())
        catalog.set_placement_state(placement, PLACEMENT_DONE)
        catalog.record_dates([DateRow(file_id=copy.id, sha256=copy.sha256, confidence="high", chosen=chosen, source="exif", candidates_json="[]")])
        if make_thumbnails:
            ThumbnailCache(thumbnails_root_for(config)).generate(copy.id, copy.sha256, copy.path)
        out.append(copy)
    return out
