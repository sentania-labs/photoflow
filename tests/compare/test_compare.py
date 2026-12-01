"""Slice 21: compare providers and models on one task.

No Qt. A caption comparison over two fake OpenAI-compatible providers on
the loopback (one reporting usage and token logprobs, one reporting
neither) and the Anthropic shape through an injected opener; the gate
refusing an unauthorised cloud profile with the other profiles still
running and nothing sent to it; a names comparison over event candidates
with only text sent; accept and decline through the existing paths; the
table view model; AI off; the v17 schema; every console form through
`main`.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image

from photoflow import cli
from photoflow.catalog import (
    ALBUM_KIND_EVENT,
    PLACEMENT_DONE,
    RESULT_ANSWERED,
    RESULT_REFUSED,
    RESULT_SKIPPED,
    SCHEMA_VERSION,
    SUGGESTION_ACCEPTED,
    SUGGESTION_DECLINED,
    SUGGESTION_KIND_EVENT,
    SUGGESTION_SUGGESTED,
    Catalog,
    DateRow,
)
from photoflow.cli import ConfigError, load_config, main, run_compare_command
from photoflow.compare import (
    MAX_TARGETS,
    NOT_REPORTED,
    CompareError,
    CompareSettings,
    accept_result,
    confidence_text,
    decline_result,
    forget_comparisons,
    format_comparison,
    format_runs,
    run_comparison,
    settings_for,
    summary_line,
    target_labels,
    usage_text,
)
from photoflow.exit_codes import RunStatus
from photoflow.gui.compare_model import CompareRequest, build_compare, cell_text, profile_choices, table_cells
from photoflow.gui.compare_model import summary_line as view_summary
from photoflow.icloud.adapter import AccountRef
from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile, grant_authorization
from photoflow.semantic import CAPTION_MAX_TOKENS, CAPTION_PROMPT
from photoflow.suggest import SuggestConfig, run_suggest
from photoflow.thumbnails import thumbnail_batch


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


# ----------------------------------------------------------------------
# Two fake OpenAI-compatible servers
# ----------------------------------------------------------------------


class FakeServer(HTTPServer):
    """`/v1/chat/completions` answering a caption or a names JSON.

    `rich` servers report `usage` and, when asked, token `logprobs`;
    plain ones report neither. `mode` is `ok`, `error` (HTTP 500) or
    `prose` (a names answer that is not JSON). `confidence` is the value
    the names answer carries, or None to omit it.
    """

    def __init__(self, *, rich: bool, caption: str = "A caption.", name: str = "Beach day", confidence=0.8) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.rich = rich
        self.caption = caption
        self.name = name
        self.confidence = confidence
        self.mode = "ok"
        self.logprobs: list[dict] = [{"token": "A", "logprob": -0.25}, {"token": " caption", "logprob": -1.5}, {"token": ".", "logprob": -0.05}]
        self.requests: list[tuple[str, dict, dict]] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    server: FakeServer

    def log_message(self, *args) -> None:  # noqa: D401 - quiet
        return

    def _send(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._send(200, {"object": "list", "data": [{"id": "fake", "object": "model"}]})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append((self.path, dict(self.headers.items()), body))
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"message": "not found"}})
            return
        if self.server.mode == "error":
            self._send(500, {"error": {"message": "the model fell over"}})
            return
        content = body["messages"][0]["content"]
        is_caption = isinstance(content, list)
        if is_caption:
            text = self.server.caption
        elif self.server.mode == "prose":
            text = "Lovely photos! I would call this one a beach day."
        else:
            event: dict = {"index": 0, "name": self.server.name}
            if self.server.confidence is not None:
                event["confidence"] = self.server.confidence
            text = "```json\n" + json.dumps({"events": [event]}) + "\n```"
        choice: dict = {"index": 0, "message": {"role": "assistant", "content": text}}
        answer: dict = {"id": "chatcmpl-1", "choices": [choice]}
        if self.server.rich:
            answer["usage"] = {"prompt_tokens": 321, "completion_tokens": 7, "total_tokens": 328}
            if body.get("logprobs"):
                choice["logprobs"] = {"content": self.server.logprobs}
        self._send(200, answer)


@pytest.fixture
def rich():
    srv = FakeServer(rich=True, caption="A family on a beach at sunset.", name="Beach day at the lake", confidence=0.8)
    yield srv
    srv.stop()


@pytest.fixture
def plain():
    srv = FakeServer(rich=False, caption="People by the water.", name="Lakeside afternoon", confidence=None)
    yield srv
    srv.stop()


# ----------------------------------------------------------------------
# Synthetic catalogs
# ----------------------------------------------------------------------


def make_config(tmp_path: Path, *, ai: AiConfig | None = None) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        ai=ai if ai is not None else AiConfig(enabled=True),
        suggest=SuggestConfig(min_event_files=2),
    )


def placed(catalog: Catalog, config: cli.Config, name: str, chosen: str, *, picture: bool = True) -> int:
    year, month = chosen[:4], chosen[5:7]
    path = config.library_root / year / month / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if picture:
        digest = hashlib.sha256(name.encode()).hexdigest()
        Image.new("RGB", (320, 240), (int(digest[:2], 16), int(digest[2:4], 16), int(digest[4:6], 16))).save(path, format="JPEG")
    else:
        path.write_bytes(f"bytes of {name}".encode())
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    catalog.record(sha256=sha, path=str(path), account="personal", asset_id=f"asset-{name}", byte_size=path.stat().st_size)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=sha, source_path=str(config.staging_root / "personal" / name), dest_path=path.as_posix(), reason="high", chosen=chosen,
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=path.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)
    catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json="[]")])
    return copy.id


def library(tmp_path: Path, *, ai: AiConfig | None = None, thumbnails: bool = True):
    """Three placed JPEGs in one afternoon (one event candidate) and a video, with grid thumbnails made by the real pass."""
    config = make_config(tmp_path, ai=ai)
    catalog = Catalog(config.catalog_path)
    sink = RecordingSink()
    ids = {
        "a": placed(catalog, config, "IMG_0001.JPG", "2019-07-04T14:00:00"),
        "b": placed(catalog, config, "IMG_0002.JPG", "2019-07-04T14:30:00"),
        "c": placed(catalog, config, "IMG_0003.JPG", "2019-07-04T16:10:00"),
        "video": placed(catalog, config, "IMG_0004.MOV", "2019-07-04T16:20:00", picture=False),
    }
    if thumbnails:
        thumbnail_batch(config, catalog=catalog, sink=sink, limit=50)
    return config, catalog, sink, ids


def profiles(catalog: Catalog, sink, rich: FakeServer | None, plain: FakeServer | None, *, cloud: bool = False):
    if rich is not None:
        add_profile(ProfileSpec("spark", "openai_compatible", "llava", rich.base_url, ("vision", "text"), cloud_override=cloud), catalog=catalog, sink=sink)
    if plain is not None:
        add_profile(ProfileSpec("ollama", "openai_compatible", "moondream", plain.base_url, ("vision", "text")), catalog=catalog, sink=sink)


def run(config, catalog, sink, task, names, targets, **kwargs):
    return run_comparison(task, names, targets, config=config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore(), **kwargs)


# ----------------------------------------------------------------------
# A caption comparison over two providers
# ----------------------------------------------------------------------


def test_a_caption_comparison_records_output_time_usage_and_confidence_per_model_and_audits_every_call(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain)
        stream = io.StringIO()
        report = run_comparison("caption", ["spark", "ollama"], [ids["a"], ids["b"]], config=config, catalog=catalog, sink=sink, stream=stream, credentials=NoCredentialStore())
        assert report.status is RunStatus.OK and report.exit_code == 0
        assert report.answered == 4 and report.refused == 0 and report.failed == 0 and report.skipped == 0
        assert stream.getvalue().startswith("compare: ok; run 1 (caption, 2 profile(s), 2 target(s)): 4 answered. Every result is a suggestion until you accept it.")
        run_row = report.run
        assert run_row is not None and run_row.task == "caption" and run_row.profiles == ("spark", "ollama") and run_row.targets == (ids["a"], ids["b"])
        assert run_row.status == "complete" and run_row.finished_at
        assert run_row.settings == settings_for("caption", CompareSettings())
        assert run_row.settings["max_tokens"] == CAPTION_MAX_TOKENS and run_row.settings["payload_kind"] == "thumbnail" and run_row.settings["logprobs_requested"] is True
        assert run_row.settings["prompt"] == CAPTION_PROMPT
        assert catalog.last_run("library", "compare").status == "complete"

        results = catalog.comparison_results(run_row.id)
        assert [(r.profile, r.target_id, r.outcome, r.state) for r in results] == [
            ("spark", ids["a"], RESULT_ANSWERED, SUGGESTION_SUGGESTED), ("ollama", ids["a"], RESULT_ANSWERED, SUGGESTION_SUGGESTED),
            ("spark", ids["b"], RESULT_ANSWERED, SUGGESTION_SUGGESTED), ("ollama", ids["b"], RESULT_ANSWERED, SUGGESTION_SUGGESTED),
        ]
        spark, ollama = results[0], results[1]
        assert spark.output == "A family on a beach at sunset." and ollama.output == "People by the water."
        assert spark.model == "llava" and spark.provider_type == "openai_compatible" and spark.locality == "local" and spark.version == "unknown"
        assert spark.prompt.startswith(CAPTION_PROMPT + " [image: the grid thumbnail JPEG, ") and "long edge 256 pixels]" in spark.prompt
        assert spark.ms >= 0 and ollama.ms >= 0
        # The rich one reports usage and logprobs; stored as the provider gave them, no probability made of them.
        assert spark.usage == {"prompt_tokens": 321, "completion_tokens": 7, "total_tokens": 328}
        assert spark.confidence == {"name": "logprob", "tokens": 3, "per_token": [-0.25, -1.5, -0.05], "token_texts": ["A", " caption", "."]}
        assert "value" not in spark.confidence, "no number PhotoFlow made (no sum, no rounding) is stored as the confidence"
        assert usage_text(spark) == "321 in, 7 out tokens; cost not reported" and confidence_text(spark) == "logprob per token -0.25, -1.5, -0.05 (3 token(s), as the provider returned them)"
        # The plain one reports neither, and the table says so rather than inventing anything.
        assert ollama.usage is None and ollama.confidence is None
        assert usage_text(ollama) == f"{NOT_REPORTED}; cost {NOT_REPORTED}" and confidence_text(ollama) == NOT_REPORTED

        # What was sent: the grid thumbnail as a data URL and the caption prompt, logprobs asked for, never a file name.
        assert len(rich.requests) == 2 and len(plain.requests) == 2
        path, headers, body = rich.requests[0]
        assert path == "/v1/chat/completions" and body["model"] == "llava" and body["max_tokens"] == CAPTION_MAX_TOKENS and body["logprobs"] is True
        parts = body["messages"][0]["content"]
        assert parts[0] == {"type": "text", "text": CAPTION_PROMPT} and parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert "IMG_0001" not in json.dumps(body) and "Authorization" not in headers

        # Every call is one audit line with profile, task, payload kind and bytes sent; the gate was asked once per profile.
        calls = sink.of("compare.call")
        assert len(calls) == 4
        assert calls[0]["profile"] == "spark" and calls[0]["task"] == "caption" and calls[0]["payload_kind"] == "thumbnail"
        assert calls[0]["bytes_sent"] == len(json.dumps(body).encode()) and calls[0]["bytes_sent"] > 1000 and calls[0]["outcome"] == "answered"
        assert calls[0]["usage_reported"] is True and calls[0]["confidence_reported"] is True and calls[2]["usage_reported"] is False
        assert [a["profile"] for a in sink.of("ai.authorize")] == ["spark", "ollama"] and all(a["outcome"] == "allowed" for a in sink.of("ai.authorize"))
        started, finished = sink.of("compare.started")[0], sink.of("compare.finished")[0]
        assert started["profiles"] == ["spark", "ollama"] and started["targets"] == 2 and started["payload_kind"] == "thumbnail"
        assert finished["answered"] == 4 and finished["status"] == "ok"

        # The table, as the console prints it.
        labels = target_labels(catalog, run_row)
        assert labels[ids["a"]].heading == f"file {ids['a']}: IMG_0001.JPG"
        lines = format_comparison(run_row, results, labels)
        assert lines[0].startswith("compare run 1: caption over 2 target(s) with spark, ollama;")
        assert lines[1].startswith(f"  settings: max_tokens {CAPTION_MAX_TOKENS}, timeout 120.0 s, logprobs asked for, payload thumbnail")
        assert lines[2] == f"  file {ids['a']}: IMG_0001.JPG"
        assert lines[3].startswith(f"    [{spark.id}] spark (llava), local: 'A family on a beach at sunset.'  |  ") and lines[3].endswith("|  321 in, 7 out tokens; cost not reported  |  confidence logprob per token -0.25, -1.5, -0.05 (3 token(s), as the provider returned them)  |  suggested")
        assert lines[4].endswith("|  not reported; cost not reported  |  confidence not reported  |  suggested")
        assert lines[-1].startswith("  accept a result: photoflow compare accept ID")
        assert format_runs(catalog.comparisons())[0].startswith("      1  caption   complete    2 profile(s) (spark, ollama), 2 target(s)")

        # No captions were stored: every result is a suggestion.
        assert catalog.ai_captions() == {}


def test_a_video_a_missing_thumbnail_an_unknown_id_and_a_profile_without_the_capability_are_skipped_with_the_reason(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain)
        add_profile(ProfileSpec("textonly", "openai_compatible", "llama", plain.base_url, ("text",)), catalog=catalog, sink=sink)
        # A file whose thumbnail is missing from the cache.
        d = placed(catalog, config, "IMG_0009.JPG", "2019-08-01T10:00:00")
        report = run(config, catalog, sink, "caption", ["spark", "textonly"], [ids["a"], ids["video"], d, 9999])
        assert report.answered == 1 and report.skipped == 7 and report.status is RunStatus.OK
        by = {(r.profile, r.target_id): r for r in report.results}
        assert by[("spark", ids["video"])].outcome == RESULT_SKIPPED and by[("spark", ids["video"])].error == "a video has no thumbnail to send"
        assert by[("spark", d)].error.startswith("no grid thumbnail yet; run photoflow thumbnails")
        assert by[("spark", 9999)].error == "no file with id 9999 in the catalog"
        assert by[("textonly", ids["a"])].error == "textonly does not declare the vision capability the caption task needs"
        assert [a["profile"] for a in sink.of("ai.authorize")] == ["spark"], "a profile without the capability is never put to the gate"
        assert len(rich.requests) == 1 and plain.requests == []
        assert sink.of("compare.skipped")[0]["profile"] == "textonly"


def test_a_failed_request_is_a_cell_with_the_scrubbed_reason_and_the_other_profile_still_answers(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain)
        plain.mode = "error"
        report = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["a"]])
        assert report.answered == 1 and report.failed == 1 and report.status is RunStatus.INCOMPLETE and report.exit_code == 3
        failed = next(r for r in report.results if r.profile == "ollama")
        assert failed.outcome == "failed" and failed.error == "HTTP 500 the model fell over" and failed.output == "" and failed.ms >= 0
        assert sink.of("compare.call")[1]["outcome"] == "failed" and sink.of("compare.call")[1]["error"] == "HTTP 500 the model fell over"
        with pytest.raises(CompareError, match="holds no answer"):
            accept_result(config, result_id=failed.id, catalog=catalog, sink=sink, stream=io.StringIO())


def test_the_anthropic_shape_sends_the_image_block_and_reads_usage_and_content(tmp_path: Path, rich) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, None)
        add_profile(ProfileSpec("claude", "anthropic", "claude-x", "", ("vision", "text")), catalog=catalog, sink=sink)
        grant_authorization(catalog.ai_profile_by_name("claude"), "thumbnail", via="test", catalog=catalog, sink=sink)
        seen: list[tuple[str, dict, dict]] = []

        def opener(request, timeout):
            body = json.loads(request.data)
            seen.append((request.full_url, dict(request.header_items()), body))
            if "anthropic.com" in request.full_url:
                answer = {"content": [{"type": "text", "text": "A sunny beach."}], "usage": {"input_tokens": 1200, "output_tokens": 5}}
                return 200, {}, json.dumps(answer).encode()
            answer = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "Water."}}]}
            return 200, {}, json.dumps(answer).encode()

        report = run(config, catalog, sink, "caption", ["spark", "claude"], [ids["a"]], opener=opener)
        assert report.answered == 2
        url, headers, body = seen[1]
        assert url == "https://api.anthropic.com/v1/messages" and "logprobs" not in body and headers.get("Anthropic-version")
        assert body["messages"][0]["content"][0]["type"] == "image" and body["messages"][0]["content"][1] == {"type": "text", "text": CAPTION_PROMPT}
        claude = next(r for r in report.results if r.profile == "claude")
        assert claude.output == "A sunny beach." and claude.usage == {"input_tokens": 1200, "output_tokens": 5} and claude.confidence is None
        assert usage_text(claude) == "1200 in, 5 out tokens; cost not reported" and claude.locality == "cloud"
        assert sink.of("compare.call")[1]["authorization_id"] is not None


# ----------------------------------------------------------------------
# The gate
# ----------------------------------------------------------------------


def test_an_unauthorised_cloud_profile_is_refused_with_nothing_sent_and_the_rest_still_run(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain, cloud=True)  # spark marked cloud, no authorization
        report = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["a"], ids["b"]])
        assert report.answered == 2 and report.refused == 2 and report.status is RunStatus.INCOMPLETE and report.exit_code == 3
        assert report.message == "2 answered, 2 refused by the gate"
        refused = [r for r in report.results if r.profile == "spark"]
        assert all(r.outcome == RESULT_REFUSED and r.output == "" and r.ms == 0 for r in refused)
        assert refused[0].error.startswith("no authorization recorded for spark to receive thumbnail; photoflow ai authorize spark --kind thumbnail")
        assert rich.requests == [], "nothing reached the refused profile"
        assert len(plain.requests) == 2
        gate = sink.of("ai.authorize")
        assert [(g["profile"], g["outcome"], g["payload_kind"]) for g in gate] == [("spark", "refused", "thumbnail"), ("ollama", "allowed", "thumbnail")]
        assert sink.of("compare.refused") == [{
            "run": report.run.id, "profile": "spark", "locality": "cloud", "task": "caption", "payload_kind": "thumbnail", "reason": refused[0].error,
        }]
        assert [c["profile"] for c in sink.of("compare.call")] == ["ollama", "ollama"]
        with pytest.raises(CompareError, match="holds no answer"):
            decline_result(config, result_id=refused[0].id, catalog=catalog, sink=sink, stream=io.StringIO())

        # The view model greys the cloud profile out with the reason; an authorization for the other kind does not cover it.
        choices = {c.name: c for c in profile_choices("caption", catalog=catalog, ai=config.ai, credentials=NoCredentialStore())}
        assert not choices["spark"].eligible and choices["spark"].reason.startswith("cloud, with no authorization to receive thumbnail")
        assert choices["spark"].text == "spark (llava, cloud): cloud, with no authorization to receive thumbnail; authorize it in Settings, Advanced first"
        assert choices["ollama"].eligible and choices["ollama"].text == "ollama (moondream, local): nothing leaves this machine"
        grant_authorization(catalog.ai_profile_by_name("spark"), "metadata", via="test", catalog=catalog, sink=sink)
        assert not profile_choices("caption", catalog=catalog, ai=config.ai)[0].eligible
        suggest_choice = profile_choices("suggest", catalog=catalog, ai=config.ai)[0]
        assert suggest_choice.eligible and suggest_choice.authorization.startswith("cloud; authorized by you on ") and suggest_choice.authorization.endswith("to receive metadata")

        # Authorized for thumbnails: the next run reaches it, under that authorization.
        grant_authorization(catalog.ai_profile_by_name("spark"), "thumbnail", via="test", catalog=catalog, sink=sink)
        again = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["a"]])
        assert again.answered == 2 and again.refused == 0 and len(rich.requests) == 1
        call = [c for c in sink.of("compare.call") if c["profile"] == "spark"][0]
        assert call["locality"] == "cloud" and call["authorization_id"] == catalog.active_ai_authorization(catalog.ai_profile_by_name("spark").id, "thumbnail").id


def test_with_ai_off_every_profile_is_refused_nothing_is_sent_and_the_view_says_so(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=False))
    with catalog:
        profiles(catalog, sink, rich, plain)
        report = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["a"]])
        assert report.answered == 0 and report.refused == 2 and report.status is RunStatus.INCOMPLETE
        assert all(r.error == "AI is disabled in the config ([ai] enabled = false)" for r in report.results)
        assert rich.requests == [] and plain.requests == [] and sink.of("compare.call") == []
        view = build_compare(config, catalog, credentials=NoCredentialStore())
        assert not view.enabled and view_summary(view).startswith("AI is off ([ai] enabled = false): nothing can be compared.")
        assert all(not c.eligible and c.reason == "AI is off ([ai] enabled = false)" for c in view.profiles["caption"])
        assert view.eligible("caption") == () and view.run is not None and len(view.results) == 2


# ----------------------------------------------------------------------
# Names over event candidates
# ----------------------------------------------------------------------


def test_a_names_comparison_sends_text_only_and_keeps_an_explicit_confidence_as_the_model_gave_it(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        copy = catalog.copy_by_id(ids["a"])
        catalog.record_ai_caption(ids["a"], sha256=copy.sha256, caption="kids on a beach", provider="v", provider_type="openai_compatible", model="llava", version="1")
        # The candidate is cut before any profile exists, so it is unnamed: the clustering alone made it.
        run_suggest(config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore())
        events = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT, state=SUGGESTION_SUGGESTED)
        assert len(events) == 1 and events[0].text == "" and len(events[0].members) == 4, "one unnamed candidate: the three photos and the video"
        event = events[0]
        profiles(catalog, sink, rich, plain)
        rich.confidence = "0.9"  # a string, as some models answer; kept as given

        report = run(config, catalog, sink, "suggest", ["spark", "ollama"], [event.id], settings=CompareSettings(logprobs=False, max_tokens=99))
        assert report.answered == 2 and report.run.settings["payload_kind"] == "metadata" and report.run.settings["max_tokens"] == 99
        spark, ollama = report.results
        assert spark.target_kind == "event" and spark.target_id == event.id
        assert json.loads(spark.output.strip("`json\n ")) == {"events": [{"index": 0, "name": "Beach day at the lake", "confidence": "0.9"}]}
        assert spark.confidence == {"name": "confidence", "value": "0.9", "source": "the answer's confidence field"}
        assert confidence_text(spark) == "confidence 0.9 (as the model reported it, not a probability)"
        assert ollama.confidence is None and confidence_text(ollama) == NOT_REPORTED
        # The prompt is the slice 20 names prompt with the event described: dates, count, location, people, captions; no file name or hash.
        prompt = spark.prompt
        assert prompt.startswith("You name events in a family photo library.") and '"photos": 4' in prompt and "kids on a beach" in prompt
        assert "IMG_000" not in prompt and copy.sha256 not in prompt and "2019-07-04" in prompt
        _path, _headers, body = rich.requests[0]
        assert body["messages"][0]["content"] == prompt and "logprobs" not in body and body["max_tokens"] == 99
        assert sink.of("compare.call")[0]["payload_kind"] == "metadata" and sink.of("compare.call")[0]["bytes_sent"] == len(json.dumps(body).encode())
        labels = target_labels(catalog, report.run)
        assert labels[event.id].heading.startswith(f"event {event.id}: 4 file(s), 2019-07-04T14:00") and "near" not in labels[event.id].heading

        # Accepting ollama's name: the candidate takes that name and provenance and becomes an event album through slice 20's path.
        stream = io.StringIO()
        decided = accept_result(config, result_id=ollama.id, catalog=catalog, sink=sink, stream=stream, via="page")
        assert decided.state == SUGGESTION_ACCEPTED and decided.decided_at
        named = catalog.ai_suggestion(event.id)
        assert named.state == SUGGESTION_ACCEPTED and named.text == "Lakeside afternoon" and named.provider == "ollama" and named.model == "moondream"
        assert named.evidence["comparison_run"] == report.run.id and named.evidence["comparison_result"] == ollama.id and named.confidence is None
        albums = catalog.albums(ALBUM_KIND_EVENT)
        assert len(albums) == 1 and albums[0].name == "Lakeside afternoon" and albums[0].count == 4 and named.applied_album_id == albums[0].id
        assert "suggested by ollama (moondream)" in albums[0].note
        accepted = sink.of("compare.accepted")[-1]
        assert accepted["id"] == ollama.id and accepted["applied"] == "event" and accepted["album_id"] == albums[0].id and accepted["via"] == "page"
        assert sink.of("suggest.accepted")[-1]["id"] == event.id
        assert stream.getvalue().endswith(f"compare accept: result {ollama.id} named event {event.id} 'Lakeside afternoon', by ollama (moondream)\n")
        # The other model's name cannot be accepted now: the candidate is decided.
        with pytest.raises(CompareError, match="already accepted"):
            accept_result(config, result_id=spark.id, catalog=catalog, sink=sink, stream=io.StringIO())
        assert "(now 'Lakeside afternoon', accepted)" in target_labels(catalog, report.run)[event.id].heading

        # A prose answer holds no name that can be read.
        plain.mode = "prose"
        second = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_EVENT, key="event:second", text="", members=[ids["b"], ids["c"]], evidence={"start": "2019-08-01T10:00", "end": "2019-08-01T11:00", "count": 2})
        prose = run(config, catalog, sink, "suggest", ["spark", "ollama"], [second.id])
        cell = next(r for r in prose.results if r.profile == "ollama")
        assert cell.answered and cell.output.startswith("Lovely photos!") and cell.confidence is None
        with pytest.raises(CompareError, match="holds no event name that can be read"):
            accept_result(config, result_id=cell.id, catalog=catalog, sink=sink, stream=io.StringIO())
        # An unknown event id is skipped.
        missing = run(config, catalog, sink, "suggest", ["spark", "ollama"], [4242])
        assert missing.skipped == 2 and missing.results[0].error.startswith("no event candidate with id 4242")


# ----------------------------------------------------------------------
# Accept, decline, forget
# ----------------------------------------------------------------------


def test_the_cell_keeps_the_raw_answer_and_the_providers_numbers_and_the_cleanup_happens_only_when_a_caption_is_accepted(tmp_path: Path) -> None:
    """Done means 1: the raw output and the provider's own confidence numbers, nothing PhotoFlow shortened, summed or rounded."""
    long_answer = '"Sure! Here is a caption:\n\n' + " ".join(f"detail{i}" for i in range(70)) + ' and the last detail."'
    assert len(long_answer) > 500
    srv = FakeServer(rich=True, caption=long_answer)
    srv.logprobs = [{"token": "Sure", "logprob": -0.123456789}, {"token": "!", "logprob": -2}]
    config, catalog, sink, ids = library(tmp_path)
    try:
        with catalog:
            profiles(catalog, sink, srv, None)
            add_profile(ProfileSpec("twin", "openai_compatible", "llava", srv.base_url, ("vision", "text")), catalog=catalog, sink=sink)
            report = run(config, catalog, sink, "caption", ["spark", "twin"], [ids["a"]])
            cell = catalog.comparison_results(report.run.id)[0]
            # The stored output is the response, every character of it.
            assert cell.output == long_answer and len(cell.output) == len(long_answer) and cell.output.endswith("the last detail.\"")
            # The confidence is the provider's numbers as returned: no sum, no rounding, each with its token.
            assert cell.confidence == {"name": "logprob", "tokens": 2, "per_token": [-0.123456789, -2], "token_texts": ["Sure", "!"]}
            assert confidence_text(cell) == "logprob per token -0.123456789, -2 (2 token(s), as the provider returned them)"
            run_row = catalog.comparison(report.run.id)
            lines = format_comparison(run_row, catalog.comparison_results(report.run.id), target_labels(catalog, run_row))
            assert repr(long_answer) in lines[3] and "logprob per token -0.123456789, -2" in lines[3]
            assert cell_text(table_cells(build_compare(config, catalog, credentials=NoCredentialStore()))[0][1][0]).startswith(long_answer + "\n")
            # Accepting applies slice 19's caption cleanup to what is stored for the file; the cell is unchanged.
            accept_result(config, result_id=cell.id, catalog=catalog, sink=sink, stream=io.StringIO())
            stored = catalog.ai_caption(ids["a"]).caption
            assert stored.startswith("Sure! Here is a caption: detail0 detail1") and "\n" not in stored and len(stored) <= 300 and stored.endswith("…")
            assert catalog.comparison_results(report.run.id)[0].output == long_answer
            # An answer that is nothing but quotes and space is kept raw in the cell and refused at accept time, not before.
            srv.caption = "  \"\"  "
            report2 = run(config, catalog, sink, "caption", ["spark", "twin"], [ids["b"]])
            empty = catalog.comparison_results(report2.run.id)[0]
            assert empty.output == "  \"\"  " and empty.outcome == RESULT_ANSWERED
            with pytest.raises(CompareError, match="empty caption"):
                accept_result(config, result_id=empty.id, catalog=catalog, sink=sink, stream=io.StringIO())
    finally:
        srv.stop()


def test_accepting_a_caption_stores_it_with_the_models_provenance_declining_records_and_forget_keeps_what_was_accepted(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain)
        report = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["a"], ids["b"]])
        assert [(r.profile, r.target_id) for r in report.results] == [("spark", ids["a"]), ("spark", ids["b"]), ("ollama", ids["a"]), ("ollama", ids["b"])], "each profile in turn"
        spark_a, ollama_a, spark_b, ollama_b = catalog.comparison_results(report.run.id)
        stream = io.StringIO()
        decided = accept_result(config, result_id=spark_a.id, catalog=catalog, sink=sink, stream=stream)
        assert decided.state == SUGGESTION_ACCEPTED and decided.decided_at and decided.output == spark_a.output
        caption = catalog.ai_caption(ids["a"])
        copy = catalog.copy_by_id(ids["a"])
        assert caption.caption == "A family on a beach at sunset." and caption.provider == "spark" and caption.provider_type == "openai_compatible"
        assert caption.model == "llava" and caption.version == "unknown" and caption.sha256 == copy.sha256
        assert catalog.current_captions() == {ids["a"]: "A family on a beach at sunset."}
        assert sink.of("compare.accepted")[-1] == {
            "id": spark_a.id, "run": report.run.id, "profile": "spark", "model": "llava", "version": "unknown", "locality": "local",
            "target_kind": "file", "target_id": ids["a"], "output_chars": len(spark_a.output), "via": "cli", "applied": "caption",
        }
        assert stream.getvalue() == f"compare accept: result {spark_a.id} is now the caption of file {ids['a']}, by spark (llava)\n"
        with pytest.raises(CompareError, match="already accepted"):
            accept_result(config, result_id=spark_a.id, catalog=catalog, sink=sink, stream=io.StringIO())
        with pytest.raises(CompareError, match="already accepted"):
            decline_result(config, result_id=spark_a.id, catalog=catalog, sink=sink, stream=io.StringIO())

        # The other model's caption for the same file can still be accepted, and replaces the stored one: the owner's choice.
        accept_result(config, result_id=ollama_a.id, catalog=catalog, sink=sink, stream=io.StringIO())
        assert catalog.ai_caption(ids["a"]).caption == "People by the water." and catalog.ai_caption(ids["a"]).provider == "ollama"
        assert catalog.ai_caption(ids["a"]).accepted is True

        # The index pass, configured with the other model, keeps the accepted caption; a refresh the owner asks for remakes it.
        from dataclasses import replace

        from photoflow.semantic import run_index

        preferring_spark = replace(config, ai=AiConfig(enabled=True, preferred={"caption": "spark", "embed": "spark"}))
        rich.requests.clear()
        run_index(preferring_spark, account_name="personal", catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore())
        assert catalog.ai_caption(ids["a"]).caption == "People by the water." and catalog.ai_caption(ids["a"]).provider == "ollama"
        assert len(rich.requests) == 2, "the pass captioned the two files without a caption, not the accepted one"
        captioned_by_pass = catalog.ai_caption(ids["b"])
        assert captioned_by_pass is not None and captioned_by_pass.provider == "spark" and captioned_by_pass.accepted is False
        run_index(preferring_spark, account_name="personal", catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore(), refresh=True)
        assert catalog.ai_caption(ids["a"]).provider == "spark" and catalog.ai_caption(ids["a"]).accepted is False

        declined = decline_result(config, result_id=spark_b.id, catalog=catalog, sink=sink, stream=stream)
        assert declined.state == SUGGESTION_DECLINED and declined.decided_at
        assert catalog.ai_caption(ids["b"]).accepted is False, "declining stores nothing; file b's caption is the index pass's own"
        assert sink.of("compare.declined")[-1]["id"] == spark_b.id and sink.of("compare.declined")[-1]["via"] == "cli"
        with pytest.raises(CompareError, match="was declined on"):
            accept_result(config, result_id=spark_b.id, catalog=catalog, sink=sink, stream=io.StringIO())
        with pytest.raises(CompareError, match="no comparison result with id 999"):
            accept_result(config, result_id=999, catalog=catalog, sink=sink, stream=io.StringIO())
        assert [r.state for r in catalog.comparison_results(report.run.id)] == ["accepted", "accepted", "declined", "suggested"]
        assert catalog.comparison_counts() == (1, 4)

        # Forget: runs and results go, audited; the accepted caption stays, the owner's now.
        runs, results = forget_comparisons(catalog=catalog, sink=sink, stream=stream, via="page")
        assert (runs, results) == (1, 4) and catalog.comparisons() == [] and catalog.comparison_results(report.run.id) == [] and catalog.comparison_counts() == (0, 0)
        assert sink.of("compare.forgotten") == [{"runs": 1, "results": 4, "via": "page"}]
        assert catalog.ai_caption(ids["a"]).provider == "spark", "the refreshed caption stays; forget touches no caption"
        assert stream.getvalue().endswith("compare: forgot 1 run(s) and 4 result(s); accepted captions and event albums stay\n")
        assert build_compare(config, catalog).run is None


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def test_bad_requests_change_nothing(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain)
        with pytest.raises(CompareError, match="'embed' cannot be compared"):
            run(config, catalog, sink, "embed", ["spark", "ollama"], [ids["a"]])
        with pytest.raises(CompareError, match="no saved profile named 'nope'"):
            run(config, catalog, sink, "caption", ["spark", "nope"], [ids["a"]])
        with pytest.raises(CompareError, match="at least two profiles"):
            run(config, catalog, sink, "caption", ["spark"], [ids["a"]])
        with pytest.raises(CompareError, match="at least two profiles"):
            run(config, catalog, sink, "caption", ["spark", "spark"], [ids["a"]])
        with pytest.raises(CompareError, match="at least one target"):
            run(config, catalog, sink, "caption", ["spark", "ollama"], [])
        with pytest.raises(CompareError, match=f"at most {MAX_TARGETS} targets"):
            run(config, catalog, sink, "caption", ["spark", "ollama"], list(range(1, MAX_TARGETS + 2)))
        assert catalog.comparisons() == [] and rich.requests == [] and sink.of("compare.started") == []
        assert catalog.last_run("library", "compare") is None


# ----------------------------------------------------------------------
# The view model
# ----------------------------------------------------------------------


def test_the_view_model_builds_the_table_per_target_with_one_cell_per_model(tmp_path: Path, rich, plain) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        profiles(catalog, sink, rich, plain)
        plain.mode = "error"
        report = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["a"], ids["b"]])
        accept_result(config, result_id=report.results[0].id, catalog=catalog, sink=sink, stream=io.StringIO())
        view = build_compare(config, catalog, credentials=NoCredentialStore())
        assert view.enabled and view.run.id == report.run.id and len(view.results) == 4 and view.runs == (view.run,)
        assert view.eligible("caption") == ("spark", "ollama") and view.eligible("suggest") == ("spark", "ollama") and view.events == ()
        rows = table_cells(view)
        assert [label.heading for label, _cells in rows] == [f"file {ids['a']}: IMG_0001.JPG", f"file {ids['b']}: IMG_0002.JPG"]
        (label_a, cells_a), (_label_b, cells_b) = rows
        assert [c.profile for c in cells_a] == ["spark", "ollama"]
        assert cell_text(cells_a[0]).splitlines() == [
            "A family on a beach at sunset.", f"{cells_a[0].ms} ms; 321 in, 7 out tokens; cost not reported", "confidence: logprob per token -0.25, -1.5, -0.05 (3 token(s), as the provider returned them)", "accepted",
        ]
        assert cell_text(cells_a[1]) == "failed: HTTP 500 the model fell over"
        assert cell_text(cells_b[0]).endswith("\nsuggested") and cell_text(None) == "(no result)"
        assert view_summary(view).startswith(f"Run {report.run.id}: caption over 2 target(s) with spark, ollama on ") and view_summary(view).endswith("; 2 answered, 2 failed. Every result is a suggestion until you accept it.")

        # A specific run can be read, and the open event candidates are offered for the suggest task.
        run_suggest(config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore())
        second = run(config, catalog, sink, "caption", ["spark", "ollama"], [ids["c"]])
        latest = build_compare(config, catalog)
        assert latest.run.id == second.run.id and [r.id for r in latest.runs] == [second.run.id, report.run.id]
        older = build_compare(config, catalog, run_id=report.run.id)
        assert older.run.id == report.run.id and len(older.results) == 4
        assert len(latest.events) == 1 and latest.events[0].text.endswith("4 file(s), 2019-07-04T14:00 to 2019-07-04T16:20")
        empty = build_compare(config, catalog, run_id=777)
        assert empty.run is None and table_cells(empty) == [] and view_summary(empty).startswith("No comparisons yet.")

    request = CompareRequest("run", task="caption", profiles=("spark", "ollama"), ids=(1, 2))
    assert request.label == "compare caption with spark, ollama over 2 target(s)"
    assert CompareRequest("accept", ids=(7,)).label == "compare accept 7" and CompareRequest("forget").label == "compare forget"
    assert CompareRequest("show", run_id=3).label == "compare show 3"


# ----------------------------------------------------------------------
# Schema
# ----------------------------------------------------------------------


def test_the_catalog_is_v17_and_a_v16_catalog_gains_the_two_tables_with_a_backup(tmp_path: Path) -> None:
    assert SCHEMA_VERSION >= 17
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as catalog:
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"comparisons", "comparison_results"} <= tables
        catalog.conn.execute("BEGIN IMMEDIATE")
        for table in ("person_faces", "people", "faces", "face_scans"):
            catalog.conn.execute(f"DROP TABLE {table}")
        catalog.conn.execute("DROP TABLE comparisons")
        catalog.conn.execute("DROP TABLE comparison_results")
        for table in ("exports", "export_files", "export_exclusions"):
            catalog.conn.execute(f"DROP TABLE {table}")
        catalog.conn.execute("ALTER TABLE ai_captions DROP COLUMN accepted")
        for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
            catalog.conn.execute(f"DROP TABLE {table}")
        catalog.conn.execute("DELETE FROM schema_version")
        catalog.conn.execute("INSERT INTO schema_version (version) VALUES (16)")
        catalog.conn.execute("COMMIT")
    assert sqlite3.connect(path).execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 16
    with Catalog(path) as catalog:
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"comparisons", "comparison_results"} <= tables and catalog._current_version() == SCHEMA_VERSION
        assert "accepted" in {row[1] for row in catalog.conn.execute("PRAGMA table_info(ai_captions)")}, "the v16 to v17 step adds the column"
        catalog.record_ai_caption(1, sha256="s", caption="c", provider="p", provider_type="t", model="m", version="v", accepted=True)
        assert catalog.ai_caption(1).accepted is True
        run_row = catalog.start_comparison(task="caption", settings={"max_tokens": 60}, profiles=["a", "b"], targets=[1])
        cell = catalog.record_comparison_result(
            run_row.id, profile="a", provider_type="openai", model="m", version="v", locality="cloud", target_kind="file", target_id=1,
            prompt="p", output="o", ms=5, usage=None, confidence={"name": "logprob", "value": -1.0}, outcome="answered",
        )
        assert cell.usage is None and cell.confidence == {"name": "logprob", "value": -1.0} and cell.state == "suggested" and cell.made_by == "a (m)"
        with pytest.raises(ValueError, match="not a comparison target kind"):
            catalog.record_comparison_result(run_row.id, profile="a", provider_type="", model="", version="", locality="", target_kind="album", target_id=1, prompt="", output="", ms=0, usage=None, confidence=None, outcome="answered")
        with pytest.raises(ValueError, match="not a result outcome"):
            catalog.record_comparison_result(run_row.id, profile="a", provider_type="", model="", version="", locality="", target_kind="file", target_id=1, prompt="", output="", ms=0, usage=None, confidence=None, outcome="maybe")
        with pytest.raises(ValueError, match="not a decision"):
            catalog.decide_comparison_result(cell.id, "suggested")
        assert catalog.decide_comparison_result(999, "accepted") is None
    assert (tmp_path / "catalog.sqlite.bak-v16").exists()


# ----------------------------------------------------------------------
# The console
# ----------------------------------------------------------------------


def write_config(tmp_path: Path, *, enabled: bool = True) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'''
[paths]
staging_root = "{(tmp_path / 'staging').as_posix()}"
library_root = "{(tmp_path / 'library').as_posix()}"
catalog = "{(tmp_path / 'catalog.sqlite').as_posix()}"
audit_log_dir = "{(tmp_path / 'logs').as_posix()}"
[period]
timezone = "America/Chicago"
[ai]
enabled = {'true' if enabled else 'false'}
[suggest]
min_event_files = 2
[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{(tmp_path / 's').as_posix()}"
''',
        encoding="utf-8",
    )
    return path


def test_every_console_form_through_main(tmp_path: Path, rich, plain) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "IMG_0001.JPG", "2019-07-04T14:00:00")
        b = placed(catalog, config, "IMG_0002.JPG", "2019-07-04T14:30:00")
        thumbnail_batch(config, catalog=catalog, sink=sink, limit=10)
        profiles(catalog, sink, rich, plain)
        add_profile(ProfileSpec("cloud", "openai", "gpt-4o-mini", "", ("vision", "text")), catalog=catalog, sink=sink)

    def run_cli(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        code = main(["--config", str(config_path), *argv], stream=stream)
        return code, stream.getvalue()

    code, text = run_cli("compare", "list")
    assert code == 0 and text.strip() == "no comparisons yet; photoflow compare --task caption --profiles a,b --ids 1,2 runs one"
    code, text = run_cli("compare", "show")
    assert code == 1 and "no comparisons yet" in text
    code, text = run_cli("compare", "--task", "caption", "--profiles", "spark", "--ids", f"{a}")
    assert code == 1 and "at least two saved profile names" in text
    code, text = run_cli("compare", "--task", "caption", "--profiles", "spark,ollama")
    assert code == 1 and "compare needs --ids" in text
    code, text = run_cli("compare", "--profiles", "spark,ollama", "--ids", f"{a}")
    assert code == 1 and "compare needs --task" in text
    code, text = run_cli("compare", "--task", "caption", "--profiles", "spark,ollama", "--ids", "a,b")
    assert code == 1 and "--ids must be integers" in text
    code, text = run_cli("compare", "--task", "caption", "--profiles", "spark,nope", "--ids", f"{a}")
    assert code == 1 and "no saved profile named 'nope'" in text

    # The run: the summary, then the table; the cloud profile refused by the gate, the others answering.
    code, text = run_cli("compare", "--task", "caption", "--profiles", "spark,ollama,cloud", "--ids", f"{a},{b}")
    assert code == 3, text
    lines = text.splitlines()
    assert lines[0].startswith("compare: incomplete; run 1 (caption, 3 profile(s), 2 target(s)): 4 answered, 2 refused by the gate.")
    assert lines[1].startswith("compare run 1: caption over 2 target(s) with spark, ollama, cloud;")
    assert lines[3] == f"  file {a}: IMG_0001.JPG"
    assert "spark (llava), local: 'A family on a beach at sunset.'  |  " in lines[4] and "321 in, 7 out tokens; cost not reported  |  confidence logprob per token -0.25, -1.5, -0.05 (3 token(s), as the provider returned them)  |  suggested" in lines[4]
    assert "ollama (moondream), local: 'People by the water.'" in lines[5] and "not reported; cost not reported  |  confidence not reported  |  suggested" in lines[5]
    assert "cloud (gpt-4o-mini), cloud: refused: no authorization recorded for cloud to receive thumbnail" in lines[6]
    spark_id = int(lines[4].split("]")[0].split("[")[1])
    ollama_id = int(lines[5].split("]")[0].split("[")[1])
    cloud_id = int(lines[6].split("]")[0].split("[")[1])

    code, text = run_cli("compare", "show")
    assert code == 0 and text.splitlines()[0].startswith("compare run 1: caption over 2 target(s) with spark, ollama, cloud;")
    code, text = run_cli("compare", "show", "1")
    assert code == 0 and "settings: max_tokens 60, timeout 120.0 s, logprobs asked for, payload thumbnail" in text
    code, text = run_cli("compare", "show", "9")
    assert code == 1 and "no comparison run 9" in text
    code, text = run_cli("compare", "list")
    assert code == 0 and text.startswith("      1  caption   incomplete  3 profile(s) (spark, ollama, cloud), 2 target(s)")

    code, text = run_cli("compare", "accept", str(spark_id), str(cloud_id))
    assert code == 3 and text.splitlines() == [
        f"compare accept: result {spark_id} is now the caption of file {a}, by spark (llava)",
        f"compare accept: result {cloud_id} holds no answer (refused: no authorization recorded for cloud to receive thumbnail; "
        "photoflow ai authorize cloud --kind thumbnail, or Settings > AI); there is nothing to accept or decline",
    ]
    code, text = run_cli("compare", "decline", str(ollama_id))
    assert code == 0 and text.strip() == f"compare decline: result {ollama_id} by ollama (moondream) declined"
    code, text = run_cli("compare", "show")
    assert "|  accepted" in text and "|  declined" in text
    with Catalog(config.catalog_path) as catalog:
        assert catalog.ai_caption(a).caption == "A family on a beach at sunset." and catalog.ai_caption(a).provider == "spark"
    code, text = run_cli("compare", "forget")
    assert code == 0 and text.strip() == "compare: forgot 1 run(s) and 6 result(s); accepted captions and event albums stay"
    code, text = run_cli("compare", "list")
    assert code == 0 and text.startswith("no comparisons yet")
    with Catalog(config.catalog_path) as catalog:
        assert catalog.ai_caption(a).caption == "A family on a beach at sunset."

    # Names over event candidates, with --no-logprobs and --max-tokens recorded.
    code, text = run_cli("suggest", "run")
    assert code == 0
    code, text = run_cli("suggest", "list", "--kind", "event")
    event_id = int(text.strip().splitlines()[0].split()[0])
    code, text = run_cli("compare", "--task", "suggest", "--profiles", "spark,ollama", "--ids", str(event_id), "--no-logprobs", "--max-tokens", "77")
    assert code == 0, text
    assert "settings: max_tokens 77, timeout 120.0 s, logprobs not asked for, payload metadata" in text
    assert f"  event {event_id}: 2 file(s), 2019-07-04T14:00 to 2019-07-04T14:30" in text
    assert "confidence confidence 0.8 (as the model reported it, not a probability)" in text and "confidence not reported" in text

    # The audit log carries every call with its bytes.
    log = (tmp_path / "logs" / cli.AUDIT_LOG_NAME).read_text(encoding="utf-8").splitlines()
    calls = [json.loads(line) for line in log if '"compare.call"' in line]
    assert len(calls) == 6 and all(c["bytes_sent"] > 0 and c["payload_kind"] in ("thumbnail", "metadata") for c in calls)
    assert sum(1 for line in log if '"compare.refused"' in line) == 1
    assert "sk-" not in "".join(log)

    # AI off: the run refuses everything and sends nothing.
    off_path = write_config(tmp_path, enabled=False)
    stream = io.StringIO()
    rich.requests.clear()
    code = main(["--config", str(off_path), "compare", "--task", "caption", "--profiles", "spark,ollama", "--ids", str(a)], stream=stream)
    assert code == 3 and "4 refused by the gate" not in stream.getvalue() and "2 refused by the gate" in stream.getvalue()
    assert "AI is disabled in the config ([ai] enabled = false)" in stream.getvalue() and rich.requests == []

    # The command function itself refuses the wrong index and unknown actions.
    with pytest.raises(ConfigError, match="compare has no action 'dance'"):
        with Catalog(config.catalog_path) as catalog:
            run_compare_command(config, action="dance", sink=sink, index=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
    with pytest.raises(ConfigError, match="compare cannot compare 'embed'"):
        with Catalog(config.catalog_path) as catalog:
            run_compare_command(config, action=None, task="embed", profiles="a,b", ids=[1], sink=sink, index=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
    with pytest.raises(ConfigError, match="needs at least one result id"):
        with Catalog(config.catalog_path) as catalog:
            run_compare_command(config, action="accept", ids=[], sink=sink, index=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
