"""Slice 19: the offline search baseline, the semantic index behind the gate, the ranking, the console.

No Qt. The baseline is proven first and with `[ai] enabled = false`: the
parser on every term kind, the filters on a synthetic catalog, the chips,
the reasons, the console. Then the index pass against a fake
OpenAI-compatible server on the loopback (a local profile, so the gate
passes with no authorization): captions from the grid thumbnail and
nothing larger, embeddings in batches, a capability missing, a cloud
profile refused with nothing sent, a failing endpoint stopping the batch,
the resumable pass, forget. Then the ranking with known vectors in both
arithmetics and the search's semantic layer with an injected query
embedding.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import re
import sqlite3
import threading
from collections.abc import Mapping
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image

from photoflow import cli, search
from photoflow.batch import BatchError, file_ids_for_filter, parse_filter
from photoflow.browser import BrowserFilter, build_browser, items_from_rows
from photoflow.catalog import SCHEMA_VERSION, Catalog, DateRow, ReviewRow
from photoflow.cli import load_config, main
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import RunStatus
from photoflow.icloud.adapter import AccountRef
from photoflow.providers import (
    AiConfig,
    NoCredentialStore,
    ProfileSpec,
    add_profile,
    build_ai_status,
    format_ai_status,
    grant_authorization,
)
from photoflow.search import (
    TERM_ALBUM,
    TERM_CONFIDENCE,
    TERM_DATE,
    TERM_KIND,
    TERM_MEDIA,
    TERM_PERSON,
    TERM_SOURCE,
    TERM_STATE,
    TERM_WORD,
    ParsedQuery,
    cosine_rank,
    pack_vector,
    parse_query,
    run_search,
    tokenize,
    unpack_vector,
)
from photoflow.semantic import (
    EMBED_BATCH,
    EmbedAnswer,
    catalog_words,
    embed_query,
    forget_index,
    index_batch,
    run_index,
)
from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for

NOW = datetime(2026, 10, 24, 12, 0, 0)
EXIF = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2015-07-04T14:03:00"}]'


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


# ----------------------------------------------------------------------
# A fake OpenAI-compatible server with vision and embeddings
# ----------------------------------------------------------------------


def fake_vector(text: str, dims: int = 8) -> list[float]:
    """A deterministic bag-of-words vector: texts sharing words are close, so the ranking is predictable."""
    vector = [0.0] * dims
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % dims] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


class FakeVisionServer(HTTPServer):
    """`/v1/models`, `/v1/chat/completions` (with an image), `/v1/embeddings` (a list of inputs)."""

    def __init__(self, *, embeddings: bool = True, captions: bool = True, caption_text: str = "a child swimming in a pool") -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.embeddings = embeddings
        self.captions = captions
        self.caption_text = caption_text
        self.requests: list[tuple[str, str, dict]] = []
        self.images: list[bytes] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    server: FakeVisionServer

    def log_message(self, *args) -> None:  # noqa: D401 - quiet
        return

    def _answer(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self.server.requests.append(("GET", self.path, {}))
        if self.path == "/v1/models":
            self._answer(200, {"object": "list", "data": [{"id": "fake-vision", "object": "model"}, {"id": "fake-embed", "object": "model"}]})
            return
        self._answer(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append(("POST", self.path, body))
        if self.path == "/v1/chat/completions":
            if not self.server.captions:
                self._answer(500, {"error": {"message": "the vision model fell over"}})
                return
            content = body["messages"][0]["content"]
            image = next((part for part in content if part.get("type") == "image_url"), None)
            if image is None:
                self._answer(400, {"error": {"message": "no image"}})
                return
            url = image["image_url"]["url"]
            assert url.startswith("data:image/jpeg;base64,")
            self.server.images.append(base64.b64decode(url.split(",", 1)[1]))
            self._answer(200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": f'"{self.server.caption_text}"'}}]})
            return
        if self.path == "/v1/embeddings":
            if not self.server.embeddings:
                self._answer(404, {"error": {"message": "This model does not support embeddings"}})
                return
            inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
            data = [{"object": "embedding", "index": i, "embedding": fake_vector(text)} for i, text in enumerate(inputs)]
            self._answer(200, {"object": "list", "data": list(reversed(data))})
            return
        self._answer(404, {"error": {"message": "not found"}})


@pytest.fixture
def server():
    srv = FakeVisionServer()
    yield srv
    srv.stop()


# ----------------------------------------------------------------------
# Synthetic catalogs
# ----------------------------------------------------------------------


def make_config(tmp_path: Path, *, ai: AiConfig | None = None) -> cli.Config:
    return cli.Config(
        accounts=(
            AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),
            AccountRef(name="family", apple_id="f@example.invalid", session_dir=tmp_path / "s2"),
        ),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        ai=ai or AiConfig(),
    )


def _write(path: Path, seed: str, *, picture: bool = False) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if picture:
        colour = (int(hashlib.sha256(seed.encode()).hexdigest()[:2], 16), 120, 90)
        Image.new("RGB", (640, 480), colour).save(path, format="JPEG")
    else:
        path.write_bytes(f"bytes of {seed}".encode())
    return hashlib.sha256(path.read_bytes()).hexdigest()


def staged(
    catalog: Catalog, config: cli.Config, name: str, *, chosen: str | None = None, account: str = "personal",
    confidence: str = "high", picture: bool = False,
) -> int:
    path = config.staging_root / account / name
    sha = _write(path, name, picture=picture)
    catalog.record(sha256=sha, path=str(path), account=account, asset_id=f"asset-{name}", byte_size=path.stat().st_size)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    if chosen is not None:
        catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence=confidence, chosen=chosen, source="exif", candidates_json=EXIF)])
    return copy.id


def held(catalog: Catalog, config: cli.Config, name: str) -> int:
    file_id = staged(catalog, config, name, chosen="2025-04-12T14:03:00", confidence="low")
    copy = catalog.copy_by_id(file_id)
    assert copy is not None
    catalog.hold_for_review(ReviewRow(file_id=file_id, sha256=copy.sha256, reason="low", confidence="low", candidates_json=EXIF))
    return file_id


def people_tables(catalog: Catalog) -> None:
    """The face slice's tables as its schema has them, by hand: the search reads them only when they exist."""
    catalog.conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS faces (
            id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER NOT NULL, sha256 TEXT NOT NULL, provider TEXT NOT NULL,
            model TEXT NOT NULL, version TEXT NOT NULL DEFAULT '', box_json TEXT NOT NULL, landmarks_json TEXT NOT NULL DEFAULT '[]',
            score REAL NOT NULL DEFAULT 0, embedding BLOB NOT NULL, crop_key TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            described_by TEXT NOT NULL DEFAULT '', detected_at TEXT NOT NULL, rejected_at TEXT
        );
        CREATE TABLE IF NOT EXISTS people (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, state TEXT NOT NULL DEFAULT 'suggested',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS person_faces (
            face_id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'suggested', set_at TEXT NOT NULL
        );
        """
    )


def add_person(catalog: Catalog, name: str | None, file_ids: list[int], *, state: str = "approved", link_state: str = "approved") -> int:
    cursor = catalog.conn.execute(
        "INSERT INTO people (name, state, created_at, updated_at) VALUES (?, ?, 'now', 'now')", (name, state)
    )
    person_id = int(cursor.lastrowid)
    for file_id in file_ids:
        copy = catalog.copy_by_id(file_id)
        assert copy is not None
        face = catalog.conn.execute(
            "INSERT INTO faces (file_id, sha256, provider, model, box_json, embedding, detected_at) VALUES (?, ?, 'f', 'm', '[]', X'00', 'now')",
            (file_id, copy.sha256),
        )
        catalog.conn.execute(
            "INSERT INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, ?, 'now')", (int(face.lastrowid), person_id, link_state)
        )
    catalog.conn.commit()
    return person_id


def kinds(terms) -> list[tuple[str, str]]:
    return [(term.kind, term.label) for term in terms]


# ----------------------------------------------------------------------
# The parser
# ----------------------------------------------------------------------


def test_tokenize_keeps_phrases_and_drops_outer_punctuation() -> None:
    assert tokenize('family pictures, at "Christmas 2019"!  (IMG_0001)') == ("family", "pictures", "at", '"Christmas 2019"', "IMG_0001")
    assert tokenize("") == () and tokenize("   ") == ()


@pytest.mark.parametrize(
    ("text", "expected", "pairs"),
    [
        ("2015", [(TERM_DATE, "Year 2015")], {("2015", None)}),
        ("December 2019", [(TERM_DATE, "December 2019")], {("2019", "12")}),
        ("dec", [(TERM_DATE, "December")], {(None, "12")}),
        ("2025-04", [(TERM_DATE, "April 2025")], {("2025", "04")}),
        ("last summer", [(TERM_DATE, "Last summer")], {("2026", "06"), ("2026", "07"), ("2026", "08")}),
        ("last winter", [(TERM_DATE, "Last winter")], {("2025", "12"), ("2026", "01"), ("2026", "02")}),
        ("summer 2015", [(TERM_DATE, "Summer 2015")], {("2015", "06"), ("2015", "07"), ("2015", "08")}),
        ("last year", [(TERM_DATE, "Year 2025")], {("2025", None)}),
        ("last month", [(TERM_DATE, "September 2026")], {("2026", "09")}),
        ("christmas", [(TERM_DATE, "Christmas (December)")], {(None, "12")}),
        ("new year", [(TERM_DATE, "New Year (January)")], {(None, "01")}),
        ("2015-2016", [(TERM_DATE, "Years 2015 and 2016")], {("2015", None), ("2016", None)}),
        ("screenshots", [(TERM_KIND, "Screenshot")], set()),
        ("scanned documents", [(TERM_KIND, "Document"), (TERM_KIND, "Document")], set()),
        ("videos", [(TERM_MEDIA, "Video")], set()),
        ("live photos", [(TERM_MEDIA, "Live Photo")], set()),
        ("duplicates", [(TERM_STATE, "Duplicate")], set()),
        ("needs review", [(TERM_STATE, "Needs Review")], set()),
        ("set aside", [(TERM_STATE, "Set aside")], set()),
        ("low confidence", [(TERM_CONFIDENCE, "Date low")], set()),
        ("conflicting", [(TERM_CONFIDENCE, "Date conflict")], set()),
        ("family", [(TERM_WORD, "Words 'family'")], set()),
        ("photos of the family", [(TERM_WORD, "Words 'family'")], set()),
        ('"IMG 00"', [(TERM_WORD, "Words 'img 00'")], set()),
    ],
)
def test_each_term_kind_is_read_with_its_chip(text: str, expected, pairs) -> None:
    parsed = parse_query(text, now=NOW)
    assert kinds(parsed.terms) == expected
    assert set(parsed.date_pairs()) == pairs


def test_names_are_read_whole_and_before_the_calendar_except_a_bare_calendar_word() -> None:
    from photoflow.catalog import AlbumRow

    albums = [
        AlbumRow(1, "2024", "book_year", "x"),
        AlbumRow(2, "2024-2025", "book_year", "x"),
        AlbumRow(3, "Beach day", "user", "x"),
        AlbumRow(4, "Winter", "user", "x"),
        AlbumRow(5, "Beach day", "book_year", "x"),
    ]
    parsed = parse_query("Beach Day 2024 photos from personal with Scott's friends", albums=albums, sources=["personal"], people=["Scott"], now=NOW)
    assert kinds(parsed.terms) == [
        (TERM_ALBUM, "Album Beach day"), (TERM_DATE, "Year 2024"), (TERM_SOURCE, "Source personal"), (TERM_PERSON, "Person Scott"),
        (TERM_WORD, "Words 'friends'"),
    ]
    assert parsed.of(TERM_ALBUM)[0].value == 3, "the owner's album before a book year of the same name"
    assert parsed.of(TERM_PERSON)[0].value == "Scott", "the possessive is the name"
    by_label = parse_query("book year 2024-2025", albums=albums, now=NOW)
    assert kinds(by_label.terms) == [(TERM_ALBUM, "Album Book year 2024-2025")]
    by_name = parse_query("2024-2025", albums=albums, now=NOW)
    assert kinds(by_name.terms) == [(TERM_ALBUM, "Album Book year 2024-2025")]
    bare = parse_query("December 2024 winter", albums=albums, now=NOW)
    assert kinds(bare.terms) == [(TERM_DATE, "December 2024"), (TERM_DATE, "Winter")], "a one-word album named for the calendar stays a date"


def test_combinations_dates_combine_and_a_chip_removes_its_words() -> None:
    parsed = parse_query("family pictures at Christmas 2019 and 2020", now=NOW)
    assert kinds(parsed.terms) == [(TERM_WORD, "Words 'family'"), (TERM_DATE, "Christmas (December)"), (TERM_DATE, "Year 2019"), (TERM_DATE, "Year 2020")]
    assert set(parsed.date_pairs()) == {("2019", "12"), ("2020", "12")}, "a month without a year takes every named year"
    assert parsed.date_matches("2019", "12") and parsed.date_matches("2020", "12")
    assert not parsed.date_matches("2019", "11") and not parsed.date_matches(None, None)
    assert parsed.chips() == (("q:0", "Words 'family'"), ("q:1", "Christmas (December)"), ("q:2", "Year 2019"), ("q:3", "Year 2020"))
    assert parsed.without(1) == "family pictures at 2019 and 2020"
    assert parsed.without(0) == "pictures at Christmas 2019 and 2020"
    assert parsed.without(9) == parsed.text
    assert parsed.words == ("family",) and parsed.words_text == "family" and parsed.structured

    mixed = parse_query("screenshots December 2019 or 2015", now=NOW)
    assert set(mixed.date_pairs()) == {("2019", "12"), ("2015", None)}, "an explicit month keeps a bare year as a whole year"
    assert mixed.date_matches("2015", "03") and mixed.date_matches("2019", "12") and not mixed.date_matches("2019", "01")
    assert parse_query("", now=NOW).active is False
    assert parse_query("photos of the", now=NOW).terms == ()

    chip_filter = BrowserFilter(query="family at Christmas")
    assert chip_filter.chips() == (("query", "Search 'family at Christmas'"),), "without a parse the query is one chip"
    read = parse_query("family at Christmas", now=NOW)
    assert chip_filter.chips(parsed=read) == (("q:0", "Words 'family'"), ("q:1", "Christmas (December)"))
    assert chip_filter.without("q:1", read) == BrowserFilter(query="family at")
    assert chip_filter.without("q:1") == BrowserFilter(query=""), "without the parse the whole query goes"
    assert chip_filter.without("query") == BrowserFilter()
    assert BrowserFilter(query="x").active and BrowserFilter(query="   ").active is False


# ----------------------------------------------------------------------
# The baseline filters, AI off
# ----------------------------------------------------------------------


def _catalog_with_files(tmp_path: Path, *, people: bool = False):
    config = make_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    a = staged(catalog, config, "IMG_0001.JPG", chosen="2015-07-04T14:03:00")
    b = staged(catalog, config, "IMG_0002.JPG", chosen="2019-12-25T10:00:00", account="family")
    c = staged(catalog, config, "IMG_0003.MOV", chosen="2019-12-24T10:00:00")
    d = staged(catalog, config, "Screenshot_2019.png", chosen="2019-12-01T10:00:00")
    e = held(catalog, config, "IMG_0005.JPG")
    f = staged(catalog, config, "IMG_0006.JPG")
    copy_d = catalog.copy_by_id(d)
    assert copy_d is not None
    catalog.record_classifications([(d, copy_d.sha256, "screenshot", "high", ["pixel_size"])])
    album = catalog.ensure_album("Beach day") if hasattr(catalog, "ensure_album") else None
    if album is None:
        from photoflow.albums import create_album

        create_album("Beach day", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        album = catalog.album_by_name("Beach day")
    catalog.add_album_member(album.id, a)
    ids = {"a": a, "b": b, "c": c, "d": d, "e": e, "f": f}
    if people:
        people_tables(catalog)
        add_person(catalog, "Scott", [a, b])
        add_person(catalog, "Someone", [c], state="suggested", link_state="suggested")
        add_person(catalog, None, [d])
        add_person(catalog, "Ada", [f], link_state="suggested")
    return config, catalog, ids


def _search(config, catalog, query: str, **fields):
    index = build_browser(config, catalog, BrowserFilter(query=query, **fields), now=NOW)
    return index, [item.file_id for item in index.items]


def test_the_baseline_filters_a_synthetic_catalog_with_ai_off_and_shows_the_parse(tmp_path: Path) -> None:
    config, catalog, ids = _catalog_with_files(tmp_path)
    with catalog:
        everything = build_browser(config, catalog)
        assert everything.parsed is None and everything.ranked is False and everything.note == ""

        index, found = _search(config, catalog, "2015")
        assert found == [ids["a"]] and index.matched == 1 and index.total == 6
        assert index.parsed is not None and index.filter.chips(index.albums, index.parsed) == (("q:0", "Year 2015"),)
        assert index.ranked is False and index.note == "" and index.items[0].reason is None, "no plain words, so no reason to give"

        _index, found = _search(config, catalog, "December 2019")
        assert found == [ids["b"], ids["c"], ids["d"]]
        _index, found = _search(config, catalog, "videos from december 2019")
        assert found == [ids["c"]]
        _index, found = _search(config, catalog, "screenshots")
        assert found == [ids["d"]]
        _index, found = _search(config, catalog, "christmas")
        assert found == [ids["b"], ids["c"], ids["d"]], "a holiday is its month, any year"
        _index, found = _search(config, catalog, "beach day")
        assert found == [ids["a"]]
        _index, found = _search(config, catalog, "needs review")
        assert found == [ids["e"]]
        _index, found = _search(config, catalog, "low confidence")
        assert found == [ids["e"]]
        _index, found = _search(config, catalog, "family")
        assert found == [ids["b"]], "a source name is a source term"
        _index, found = _search(config, catalog, "summer 2015 photos")
        assert found == [ids["a"]]
        _index, found = _search(config, catalog, "last summer")
        assert found == []

        # Plain words are hard filters over catalog words, with the reason saying where the word was found.
        index, found = _search(config, catalog, "img_000")
        assert found == [ids["e"], ids["b"], ids["c"], ids["a"], ids["f"]], "the Browser's order: newest first, undated last"
        assert all(item.reason == "name has 'img_000'" for item in index.items)
        assert index.note == "AI off, catalog words only"
        index, found = _search(config, catalog, "beach")
        assert found == [ids["a"]] and index.items[0].reason == "album has 'beach'"
        _index, found = _search(config, catalog, "nothing-like-this")
        assert found == []
        _index, found = _search(config, catalog, '"0001" 2015')
        assert found == [ids["a"]]

        # The other filter fields apply as well, and a filter without words is the plain filter.
        _index, found = _search(config, catalog, "december 2019", media="video")
        assert found == [ids["c"]]
        _index, found = _search(config, catalog, "2019", source="personal")
        assert found == [ids["c"], ids["d"]]

        # The console's `--filter query=` reads the same way, on the baseline.
        assert file_ids_for_filter(config, catalog, parse_filter("query=december 2019 videos")) == (ids["c"],)
        assert file_ids_for_filter(config, catalog, parse_filter("query=img_000,source=family")) == (ids["b"],)
        with pytest.raises(BatchError, match="narrows nothing"):
            parse_filter("query=   ")


def test_people_names_are_terms_and_filters_only_when_approved_and_the_tables_exist(tmp_path: Path) -> None:
    config, catalog, ids = _catalog_with_files(tmp_path, people=True)
    with catalog:
        assert catalog.has_people_tables()
        assert catalog.approved_people_names() == ["Ada", "Scott"], "a suggested person and a nameless one are not names"
        assert catalog.file_people_names() == {ids["a"]: ("Scott",), ids["b"]: ("Scott",)}, "a suggested link does not put Ada in her file yet"
        index, found = _search(config, catalog, "Scott in 2015")
        assert found == [ids["a"]]
        assert index.filter.chips(index.albums, index.parsed) == (("q:0", "Person Scott"), ("q:1", "Year 2015"))
        _index, found = _search(config, catalog, "scott's christmas")
        assert found == [ids["b"]]
        _index, found = _search(config, catalog, "Ada")
        assert found == [], "an approved person with no approved face is a term that matches no file"
        index, found = _search(config, catalog, "scott pictures")
        assert found == [ids["b"], ids["a"]], "the name is a person term; a plain word would have matched too"

    config2, catalog2, ids2 = _catalog_with_files(tmp_path / "two")
    with catalog2:
        assert catalog2.has_people_tables() and catalog2.approved_people_names() == [] and catalog2.file_people_names() == {}, "the tables are in every catalog since v18; with no approved person there are no names"
        index, found = _search(config2, catalog2, "Scott")
        assert found == [] and kinds(index.parsed.terms) == [(TERM_WORD, "Words 'scott'")], "without an approved person a name is a plain word"


def test_the_browser_filter_carries_the_query_as_a_field_and_the_parse_rides_the_index(tmp_path: Path) -> None:
    config, catalog, ids = _catalog_with_files(tmp_path)
    with catalog:
        index = build_browser(config, catalog, BrowserFilter(query="family pictures at Christmas"), now=NOW)
        assert index.filter == BrowserFilter(query="family pictures at Christmas")
        assert [item.file_id for item in index.items] == [ids["b"]], "'family' is a source here; Christmas is December"
        assert index.filter.chips(index.albums, index.parsed) == (("q:0", "Source family"), ("q:1", "Christmas (December)"))
        narrowed = index.filter.without("q:0", index.parsed)
        assert narrowed.query == "pictures at Christmas"
        again = build_browser(config, catalog, narrowed, now=NOW)
        assert [item.file_id for item in again.items] == [ids["b"], ids["c"], ids["d"]]


# ----------------------------------------------------------------------
# The index pass against the fake server
# ----------------------------------------------------------------------


def _indexable_catalog(tmp_path: Path, server: FakeVisionServer | None, *, ai: AiConfig | None = None, cloud: bool = False):
    config = make_config(tmp_path, ai=ai or AiConfig(enabled=True))
    catalog = Catalog(config.catalog_path)
    sink = RecordingSink()
    a = staged(catalog, config, "IMG_0001.JPG", chosen="2015-07-04T14:03:00", picture=True)
    b = staged(catalog, config, "IMG_0002.JPG", chosen="2019-12-25T10:00:00", picture=True)
    c = staged(catalog, config, "IMG_0003.MOV", chosen="2019-12-24T10:00:00")
    cache = ThumbnailCache(thumbnails_root_for(config))
    for copy in catalog.copies_for_account("personal"):
        cache.generate(copy.id, copy.sha256, copy.path)
    if server is not None:
        add_profile(
            ProfileSpec("spark", "openai_compatible", "fake-vision", server.base_url, ("text", "vision", "embeddings"), cloud_override=cloud),
            catalog=catalog, sink=sink,
        )
    return config, catalog, sink, cache, {"a": a, "b": b, "c": c}


def test_the_index_pass_captions_from_the_grid_thumbnail_embeds_in_batches_and_resumes(tmp_path: Path, server: FakeVisionServer) -> None:
    config, catalog, sink, cache, ids = _indexable_catalog(tmp_path, server)
    with catalog:
        stream = io.StringIO()
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=stream, credentials=NoCredentialStore())
        assert report.status is RunStatus.OK and report.exit_code == 0
        assert report.files == 3 and report.captioned == 2 and report.embedded == 3 and report.skipped == 1
        assert report.skipped_by_reason == {"video": 1} and report.failed == 0 and report.refused == 0
        assert report.caption_profile == "spark" and report.caption_model == "fake-vision" and report.embed_profile == "spark"
        line = stream.getvalue().strip()
        assert line.startswith("index personal: ok; 3 file(s) looked at in 1 batch(es), 2 captioned, 3 embedded, 0 present, 1 skipped (video 1)")
        assert "captions by spark (fake-vision)" in line and "embeddings by spark (fake-vision)" in line

        # What was sent: the grid thumbnails, byte for byte, and never the original.
        posts = [(path, body) for method, path, body in server.requests if method == "POST"]
        assert [path for path, _body in posts] == ["/v1/chat/completions", "/v1/chat/completions", "/v1/embeddings"]
        copy_a = catalog.copy_by_id(ids["a"])
        copy_b = catalog.copy_by_id(ids["b"])
        grid_a = cache.lookup(ids["a"], copy_a.sha256).path.read_bytes()
        grid_b = cache.lookup(ids["b"], copy_b.sha256).path.read_bytes()
        assert server.images == [grid_a, grid_b]
        assert all(len(image) < Path(copy.path).stat().st_size for image, copy in zip(server.images, (copy_a, copy_b), strict=True))
        assert posts[0][1]["max_tokens"] == 60 and posts[0][1]["model"] == "fake-vision"
        embed_body = posts[2][1]
        assert embed_body["model"] == "fake-vision" and len(embed_body["input"]) == 3
        assert embed_body["input"][0].startswith("a child swimming in a pool | IMG_0001.JPG; July 2015;")
        assert "video" in embed_body["input"][2] and "IMG_0003.MOV" in embed_body["input"][2]

        # What was stored: provider, model, version, keyed by the current bytes; the text beside the vector.
        caption = catalog.ai_caption(ids["a"])
        assert caption.caption == "a child swimming in a pool" and caption.provider == "spark" and caption.provider_type == "openai_compatible"
        assert caption.model == "fake-vision" and caption.version == "unknown" and caption.sha256 == copy_a.sha256
        assert catalog.ai_caption(ids["c"]) is None
        embedding = catalog.ai_embedding(ids["a"])
        assert embedding.dims == 8 and embedding.text == embed_body["input"][0] and embedding.model == "fake-vision"
        assert list(unpack_vector(embedding.vector)) == pytest.approx(fake_vector(embedding.text))
        assert len(catalog.current_embeddings("fake-vision")) == 3 and catalog.current_embeddings("other") == []
        counts = catalog.ai_index_counts()
        assert (counts.files, counts.captioned, counts.embedded) == (3, 2, 3)
        assert counts.caption_models == (("spark", "fake-vision"),) and counts.embedding_models == (("spark", "fake-vision"),)

        # The audit trail: the gate once per task, one line per item, the run row of kind index.
        gate = sink.of("ai.authorize")
        assert [(g["task"], g["payload_kind"], g["outcome"]) for g in gate] == [("caption", "thumbnail", "allowed"), ("embed", "metadata", "allowed")]
        items = sink.of("index.item")
        assert sorted((i["file_id"], i["outcome"], i.get("task")) for i in items) == sorted(
            [(ids["a"], "captioned", "caption"), (ids["b"], "captioned", "caption"), (ids["c"], "skipped", "caption"),
             (ids["a"], "embedded", "embed"), (ids["b"], "embedded", "embed"), (ids["c"], "embedded", "embed")]
        )
        assert all(i["thumbnail_bytes"] > 0 for i in items if i["outcome"] == "captioned")
        captioned_lines = [i for i in items if i["outcome"] == "captioned"]
        assert all("caption" not in i and i["caption_chars"] > 0 for i in captioned_lines), "the caption lives in the catalog only; the audit log keeps its length"
        assert not any("swimming" in str(i) for i in items), "no caption word reaches the audit log"
        assert sink.of("index.started")[0]["run_row"] == catalog.last_run("personal", "index").id
        assert catalog.last_run("personal", "index").counts["captioned"] == 2

        # A second pass finds everything present and asks the server nothing.
        before = len(server.requests)
        again = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert again.status is RunStatus.OK and again.present == 3 and again.captioned == 0 and again.embedded == 0
        assert len(server.requests) == before

        # A file whose bytes changed is indexed again; a new album name re-embeds the file it names.
        from photoflow.albums import create_album

        create_album("Pool party", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        catalog.add_album_member(catalog.album_by_name("Pool party").id, ids["b"])
        new_path = Path(copy_a.path)
        Image.new("RGB", (400, 300), (10, 200, 10)).save(new_path, format="JPEG")
        new_sha = hashlib.sha256(new_path.read_bytes()).hexdigest()
        catalog.record(sha256=new_sha, path=str(new_path), account="personal", asset_id="asset-IMG_0001.JPG", byte_size=new_path.stat().st_size)
        cache.generate(ids["a"], new_sha, new_path)
        third = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert third.captioned == 1 and third.embedded == 2 and third.present == 1
        assert catalog.ai_caption(ids["a"]).sha256 == new_sha
        assert "Pool party" in catalog.ai_embedding(ids["b"]).text

        # `--refresh` makes everything again.
        fresh = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore(), refresh=True)
        assert fresh.captioned == 2 and fresh.embedded == 3

        # Batches: a stride of one file is three batches and the same result.
        catalog.forget_ai_index()
        strided = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore(), batch=1)
        assert strided.batches == 3 and strided.captioned == 2 and strided.embedded == 3

        # Forget: both tables empty, one audit line, nothing else touched.
        out = io.StringIO()
        assert forget_index(catalog=catalog, sink=sink, stream=out) == (2, 3)
        assert catalog.ai_index_counts().captioned == 0 and catalog.ai_index_counts().embedded == 0
        assert sink.of("index.forgotten")[-1] == {"captions": 2, "embeddings": 3, "via": "cli"}
        assert "forgot 2 caption(s) and 3 embedding(s)" in out.getvalue()
        assert cache.lookup(ids["b"], copy_b.sha256).ready and len(catalog.ai_profiles()) == 1


def test_a_pass_with_ai_off_does_nothing_and_a_missing_capability_is_said_not_retried(tmp_path: Path, server: FakeVisionServer, monkeypatch) -> None:
    config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path, server, ai=AiConfig(enabled=False))
    with catalog:
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.OK and report.files == 0 and report.message == "AI is off ([ai] enabled = false); nothing indexed"
        assert server.requests == [] and sink.of("ai.authorize") == []
        assert catalog.last_run("personal", "index").status == "complete"

    # A vision-only profile: captions are made, embeddings are not, and the message says why.
    config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path / "vision", None)
    with catalog:
        add_profile(ProfileSpec("eyes", "openai_compatible", "fake-vision", server.base_url, ("vision",)), catalog=catalog, sink=sink)
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
        assert report.status is RunStatus.OK and report.captioned == 2 and report.embedded == 0
        assert report.message == "embeddings not made: no profile declares embeddings"
        assert [g["task"] for g in sink.of("ai.authorize")] == ["caption"]

    # A profile that declares embeddings but whose server has none: each text fails once, the batch stops, nothing loops.
    broken = FakeVisionServer(embeddings=False)
    try:
        config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path / "broken", broken)
        with catalog:
            report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
            assert report.status is RunStatus.INCOMPLETE and report.exit_code == 3
            assert report.captioned == 2 and report.embedded == 0 and report.failed == 3
            assert report.message.startswith("embed: spark answered HTTP 404")
            assert sum(1 for m, p, _b in broken.requests if p == "/v1/embeddings") == 1
            failed = [i for i in sink.of("index.item") if i["outcome"] == "failed"]
            assert len(failed) == 3 and all("HTTP 404" in i["message"] for i in failed)
    finally:
        broken.stop()

    # A vision model that fails: each caption fails once and is said; the catalog words are still embedded.
    falling = FakeVisionServer(captions=False)
    try:
        config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path / "falling", falling)
        with catalog:
            report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
            assert report.status is RunStatus.INCOMPLETE and report.captioned == 0 and report.failed == 2
            assert report.embedded == 3, "two failures do not stop the batch; the words are still embedded"
            assert report.message.startswith("caption: spark answered HTTP 500") and "fell over" in report.message
        # Enough failures in a row end the batch before anything else is asked.
        import photoflow.semantic as semantic_module

        monkeypatch.setattr(semantic_module, "MAX_CONSECUTIVE_FAILURES", 2)
        config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path / "falling2", falling)
        with catalog:
            before = len(falling.requests)
            report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO())
            assert report.status is RunStatus.INCOMPLETE and report.failed == 2 and report.embedded == 2
            assert [p for _m, p, _b in falling.requests[before:]] == ["/v1/chat/completions", "/v1/chat/completions", "/v1/embeddings"], (
                "two caption requests, then the two taken files' embeddings, then nothing more"
            )
            lines = [(i["file_id"], i["outcome"]) for i in sink.of("index.item")]
            assert lines.count((ids["a"], "failed")) == 1 and lines.count((ids["a"], "embedded")) == 1, "every taken file has its lines"
            assert not any(file_id == ids["c"] for file_id, _o in lines), "the third file was not taken; the next pass takes it"
    finally:
        falling.stop()


def test_a_cloud_profile_is_refused_by_the_gate_with_nothing_sent_and_passes_once_authorized(tmp_path: Path, server: FakeVisionServer) -> None:
    # Not named for a task: the per-task choice never crosses to an unauthorized cloud profile, so nothing is even asked.
    config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path / "unnamed", server, cloud=True)
    with catalog:
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.status is RunStatus.OK and report.files == 0 and report.refused == 0
        assert report.message == (
            "nothing indexed: caption: no local profile declares vision; spark would need an authorization first; "
            "embed: no local profile declares embeddings; spark would need an authorization first"
        )
        assert server.requests == [] and sink.of("ai.authorize") == []

    # Named for both tasks: the gate is asked, refuses, audits, and nothing is sent.
    preferred = AiConfig(enabled=True, preferred={"caption": "spark", "embed": "spark"})
    config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path, server, cloud=True, ai=preferred)
    with catalog:
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.status is RunStatus.INCOMPLETE and report.refused == 2 and report.captioned == 0 and report.embedded == 0
        assert server.requests == [], "nothing left the process"
        assert report.message.startswith("nothing indexed: caption: refused for spark: no authorization recorded for spark to receive thumbnail")
        assert "photoflow ai authorize spark --kind thumbnail" in report.message
        refused = sink.of("index.refused")
        assert [(r["task"], r["payload_kind"]) for r in refused] == [("caption", "thumbnail"), ("embed", "metadata")]
        assert [g["outcome"] for g in sink.of("ai.authorize")] == ["refused", "refused"]
        assert catalog.last_run("personal", "index").status == "incomplete"

        # One kind authorized is one task: thumbnails may go, the typed words may not.
        profile = catalog.ai_profile_by_name("spark")
        grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=sink)
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.captioned == 2 and report.embedded == 0 and report.refused == 1
        assert report.message.startswith("embeddings not made: refused for spark")
        assert [p for m, p, _b in server.requests if m == "POST"] == ["/v1/chat/completions", "/v1/chat/completions"]

        grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=sink)
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.status is RunStatus.OK and report.embedded == 3 and report.refused == 0

        # The query embedding goes through the same gate, kind metadata.
        answer = embed_query("swimming", config=config, catalog=catalog, sink=sink, credentials=NoCredentialStore())
        assert answer.vector is not None and answer.model == "fake-vision" and answer.profile == "spark" and answer.note == ""
        catalog.revoke_ai_authorization(profile.id, "metadata")
        refused_answer = embed_query("swimming", config=config, catalog=catalog, sink=sink, credentials=NoCredentialStore())
        assert refused_answer.vector is None and refused_answer.note.startswith("refused: no authorization recorded for spark to receive metadata")


def test_embed_query_says_why_when_it_cannot(tmp_path: Path, server: FakeVisionServer) -> None:
    config, catalog, sink, _cache, _ids = _indexable_catalog(tmp_path, None, ai=AiConfig(enabled=False))
    with catalog:
        assert embed_query("x", config=config, catalog=catalog, sink=sink).note == "AI is off ([ai] enabled = false); baseline words only"
        config_on = make_config(tmp_path, ai=AiConfig(enabled=True))
        answer = embed_query("x", config=config_on, catalog=catalog, sink=sink)
        assert answer.vector is None and answer.note.startswith("no embeddings profile (no profile declares embeddings)")
        add_profile(ProfileSpec("spark", "openai_compatible", "fake-vision", server.base_url, ("embeddings",)), catalog=catalog, sink=sink)
        server.embeddings = False
        answer = embed_query("x", config=config_on, catalog=catalog, sink=sink)
        assert answer.vector is None and "did not embed the words: HTTP 404" in answer.note
        server.embeddings = True
        answer = embed_query("swimming pool", config=config_on, catalog=catalog, sink=sink)
        assert list(answer.vector) == pytest.approx(fake_vector("swimming pool"))
        assert sink.of("ai.authorize")[-1]["payload_kind"] == "metadata" and sink.of("ai.authorize")[-1]["task"] == "embed"
    item_words = catalog_words(
        type("Item", (), {"name": "IMG_1.JPG", "year": "2015", "month": "07", "album_names": ("Beach day",), "kind": "photo", "media": "photo", "video": False, "account": "personal"})(),
        ("Scott",),
        "a child swimming",
    )
    assert item_words == "a child swimming | IMG_1.JPG; July 2015; Beach day; Scott; photo; source personal"


def test_stopping_the_index_mid_pass_sends_nothing_more_and_a_rerun_finishes_the_rest_once(tmp_path: Path, server: FakeVisionServer) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED

    config, catalog, sink, cache, ids = _indexable_catalog(tmp_path, server)
    with catalog:
        stopper = StopAfter(sink, "index.item", 1)
        with stopper.running():
            report = run_index(config, account_name="personal", sink=stopper, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.status is RunStatus.STOPPED and report.captioned == 1 and report.embedded == 0
        posts = [path for method, path, _body in server.requests if method == "POST"]
        assert posts == ["/v1/chat/completions"], "one caption was asked for, and no request went out after the stop"
        run = catalog.last_run("personal", "index")
        assert run.finished and run.status == RUN_STOPPED
        assert len(catalog.ai_captions()) == 1

        rerun = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert rerun.status is RunStatus.OK and rerun.captioned == 1 and rerun.embedded == 3 and rerun.skipped == 1
        assert len(catalog.ai_captions()) == 2 and len(catalog.ai_embeddings()) == 3, "one caption and one vector per file, none twice"
        assert catalog.last_run("personal", "index").status == "complete"
        before = len(server.requests)
        again = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert again.present == 3 and len(server.requests) == before


# ----------------------------------------------------------------------
# Ranking
# ----------------------------------------------------------------------


def test_cosine_rank_orders_by_similarity_in_both_arithmetics(monkeypatch) -> None:
    rows = [
        (1, pack_vector([1.0, 0.0, 0.0])),
        (2, pack_vector([0.0, 1.0, 0.0])),
        (3, pack_vector([0.7, 0.7, 0.0])),
        (4, pack_vector([0.0, 0.0, 0.0])),
        (5, pack_vector([1.0, 0.0])),  # another model's length: left out
    ]
    expected = [(1, 1.0), (3, pytest.approx(math.sqrt(0.5), abs=1e-6)), (2, 0.0), (4, 0.0)]
    with_numpy = cosine_rank([2.0, 0.0, 0.0], rows)
    assert [(f, pytest.approx(s, abs=1e-6)) for f, s in with_numpy] == expected
    monkeypatch.setattr(search, "_np", None)
    plain = cosine_rank([2.0, 0.0, 0.0], rows)
    assert [(f, pytest.approx(s, abs=1e-6)) for f, s in plain] == expected
    assert cosine_rank([], rows) == [] and cosine_rank([0.0, 0.0, 0.0], rows) == []
    assert unpack_vector(pack_vector([1.5, -2.0])) == (1.5, -2.0)


def test_the_search_ranks_by_the_query_embedding_with_the_caption_as_the_reason(tmp_path: Path) -> None:
    config, catalog, ids = _catalog_with_files(tmp_path)
    config = make_config(tmp_path, ai=AiConfig(enabled=True))
    with catalog:
        sink = RecordingSink()
        add_profile(ProfileSpec("spark", "openai_compatible", "fake-embed", "http://10.0.0.5:8000/v1", ("embeddings",)), catalog=catalog, sink=sink)
        for key, caption in (("a", "a child swimming in a pool"), ("b", "the family around the christmas tree"), ("c", None), ("d", "a phone screen")):
            copy = catalog.copy_by_id(ids[key])
            if caption:
                catalog.record_ai_caption(ids[key], sha256=copy.sha256, caption=caption, provider="spark", provider_type="openai_compatible", model="fake-vision", version="1")
        rows = []
        for key in ("a", "b", "c", "d"):
            copy = catalog.copy_by_id(ids[key])
            text = (catalog.ai_caption(ids[key]).caption if catalog.ai_caption(ids[key]) else "") + " " + copy.path
            vector = fake_vector(text)
            rows.append((ids[key], copy.sha256, text, pack_vector(vector), len(vector), "spark", "openai_compatible", "fake-embed", "1"))
        # One stale row: another model's vector for file e, never compared.
        copy_e = catalog.copy_by_id(ids["e"])
        rows.append((ids["e"], copy_e.sha256, "x", pack_vector([1.0, 0.0]), 2, "old", "openai_compatible", "old-model", "0"))
        catalog.record_ai_embeddings(rows)

        def embed(text, **kwargs):
            return EmbedAnswer(tuple(fake_vector(text)), "fake-embed", "spark", "")

        zone_items = items_from_rows(catalog.browser_rows(), __import__("zoneinfo").ZoneInfo(config.period.timezone))
        result = run_search(config, catalog, zone_items, BrowserFilter(query="child swimming"), sink=sink, embed_query=embed, now=NOW)
        assert result.ranked and [item.file_id for item in result.items][0] == ids["a"]
        assert result.reasons[ids["a"]].startswith("caption: a child swimming in a pool (") and result.reasons[ids["a"]].endswith(")")
        assert result.note == "ranked by fake-embed over 4 indexed file(s)"
        assert ids["e"] not in [item.file_id for item in result.items], "a stale vector of another model is not ranked"
        scores = [float(result.reasons[item.file_id].rsplit("(", 1)[1].rstrip(")")) for item in result.items if item.file_id in {ids["a"], ids["b"], ids["c"], ids["d"]}]
        assert scores == sorted(scores, reverse=True) and all(score >= search.MIN_SIMILARITY for score in scores)

        # Structured terms stay hard filters around the ranking.
        result = run_search(config, catalog, zone_items, BrowserFilter(query="child swimming in 2019"), sink=sink, embed_query=embed, now=NOW)
        assert all(item.year == "2019" for item in result.items) and result.ranked
        # A file with no vector that matches the words by name is appended with its reason.
        result = run_search(config, catalog, zone_items, BrowserFilter(query="img_0006"), sink=sink, embed_query=embed, now=NOW)
        ids_found = [item.file_id for item in result.items]
        assert ids["f"] in ids_found and result.reasons[ids["f"]] == "not indexed yet; name has 'img_0006'"
        # A file whose vector scored too low is still found when its name carries the words exactly.
        far = lambda text, **kwargs: EmbedAnswer((0.0,) * 7 + (1.0,), "fake-embed", "spark", "")  # noqa: E731
        result = run_search(config, catalog, zone_items, BrowserFilter(query="img_0002"), sink=sink, embed_query=far, now=NOW)
        assert [item.file_id for item in result.items] == [ids["b"]] or ids["b"] in [item.file_id for item in result.items]
        assert result.reasons[ids["b"]] in ("name has 'img_0002'",) or result.reasons[ids["b"]].startswith("caption:")
        # When the embedding is refused the baseline answers and the note says so.
        refusing = lambda text, **kwargs: EmbedAnswer(None, "fake-embed", "spark", "refused: no authorization; baseline words only")  # noqa: E731
        result = run_search(config, catalog, zone_items, BrowserFilter(query="swimming"), sink=sink, embed_query=refusing, now=NOW)
        assert not result.ranked and [item.file_id for item in result.items] == [ids["a"]], "the caption is a catalog word on the baseline too"
        assert result.reasons[ids["a"]] == "caption has 'swimming'" and result.note.startswith("refused")
        # Through `build_browser`, with the index flags set and the reasons on the items.
        index = build_browser(config, catalog, BrowserFilter(query="christmas tree family"), sink=sink, now=NOW)
        assert index.note == "AI off, catalog words only" or index.ranked is False, "no sink reaches a provider here; the default embedder is the real one and this profile is unreachable"


def test_the_background_chain_ends_when_the_only_files_left_cannot_be_captioned(tmp_path: Path, server: FakeVisionServer) -> None:
    """A new chain starts with an empty `seen` set: a file with no thumbnail to send must not be pending forever."""
    config = make_config(tmp_path, ai=AiConfig(enabled=True))
    catalog = Catalog(config.catalog_path)
    sink = RecordingSink()
    ids = [staged(catalog, config, f"IMG_{n}.JPG", chosen="2015-07-04T14:03:00") for n in range(3)]
    add_profile(ProfileSpec("spark", "openai_compatible", "fake-vision", server.base_url, ("vision", "embeddings")), catalog=catalog, sink=sink)
    with catalog:
        reports = []
        for _attempt in range(6):
            report = index_batch(config, catalog=catalog, sink=sink, limit=1, credentials=NoCredentialStore())
            reports.append(report)
            if not report.more:
                break
        assert [r.more for r in reports] == [True, True, False], "three files embedded one a batch, then the chain ends"
        assert sum(r.embedded for r in reports) == 3 and sum(r.captioned for r in reports) == 0
        assert reports[-1].remaining == 0
        again = index_batch(config, catalog=catalog, sink=sink, limit=1, credentials=NoCredentialStore())
        assert again.files == 0 and not again.more and again.message.startswith("the index is complete")
        taken = [i["file_id"] for i in sink.of("index.item") if i["outcome"] == "embedded"]
        assert sorted(taken) == sorted(ids), "each file once"
        assert [p for m, p, _b in server.requests if m == "POST"] == ["/v1/embeddings"] * 3, "no caption was asked for; there was nothing to send"
        # The console's pass over the same catalog counts them present and says nothing was skipped twice.
        report = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.present == 3 and report.skipped == 0 and report.files == 3
        # Once a thumbnail exists the next batch captions that file and nothing loops.
        copy = catalog.copy_by_id(ids[0])
        Image.new("RGB", (320, 240), (1, 2, 3)).save(copy.path, format="JPEG")
        sha = hashlib.sha256(Path(copy.path).read_bytes()).hexdigest()
        catalog.record(sha256=sha, path=copy.path, account="personal", asset_id="asset-IMG_0.JPG", byte_size=Path(copy.path).stat().st_size)
        ThumbnailCache(thumbnails_root_for(config)).generate(ids[0], sha, copy.path)
        report = index_batch(config, catalog=catalog, sink=sink, limit=1, credentials=NoCredentialStore())
        assert report.captioned == 1 and report.embedded == 1 and not report.more


def test_refresh_covers_every_batch_of_the_pass(tmp_path: Path, server: FakeVisionServer) -> None:
    config, catalog, sink, _cache, ids = _indexable_catalog(tmp_path, server)
    with catalog:
        first = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore())
        assert first.captioned == 2 and first.embedded == 3
        fresh = run_index(config, account_name="personal", sink=sink, catalog=catalog, stream=io.StringIO(), credentials=NoCredentialStore(), refresh=True, batch=1)
        assert fresh.batches == 3 and fresh.captioned == 2 and fresh.embedded == 3 and fresh.present == 0, "a stride of one still refreshes every file"


def test_a_shared_seen_set_lets_a_chain_pass_the_files_whose_embedding_failed(tmp_path: Path, server: FakeVisionServer) -> None:
    """Twenty-five files, a stride of 24 and an embeddings endpoint answering 404: every file is tried once, then the chain ends."""
    config = make_config(tmp_path, ai=AiConfig(enabled=True))
    catalog = Catalog(config.catalog_path)
    sink = RecordingSink()
    ids = [staged(catalog, config, f"IMG_{n:03d}.JPG", chosen="2015-07-04T14:03:00") for n in range(25)]
    add_profile(ProfileSpec("spark", "openai_compatible", "fake-embed", server.base_url, ("embeddings",)), catalog=catalog, sink=sink)
    server.embeddings = False
    with catalog:
        seen: set[int] = set()
        reports = []
        for _attempt in range(6):
            report = index_batch(config, catalog=catalog, sink=sink, limit=24, credentials=NoCredentialStore(), seen=seen)
            reports.append(report)
            if not report.more:
                break
        assert [(r.files, r.failed, r.more, r.stopped) for r in reports] == [(24, 24, True, False), (1, 1, False, False)]
        assert reports[0].remaining == 1 and reports[1].remaining == 0
        tried = [i["file_id"] for i in sink.of("index.item") if i["outcome"] == "failed"]
        assert sorted(tried) == sorted(ids), "each file once, the twenty-fifth included"
        assert [p for m, p, _b in server.requests if m == "POST"] == ["/v1/embeddings"] * 2, "one request a batch, none repeated"
        assert reports[1].message.startswith("embed: spark answered HTTP 404")


def test_with_ai_off_a_stored_caption_is_neither_matched_nor_a_reason(tmp_path: Path) -> None:
    config, catalog, ids = _catalog_with_files(tmp_path)
    with catalog:
        copy = catalog.copy_by_id(ids["a"])
        catalog.record_ai_caption(ids["a"], sha256=copy.sha256, caption="a child swimming in a pool", provider="spark", provider_type="openai_compatible", model="fake-vision", version="1")
        zone_items = items_from_rows(catalog.browser_rows(), __import__("zoneinfo").ZoneInfo(config.period.timezone))
        off = make_config(tmp_path, ai=AiConfig(enabled=False))
        result = run_search(off, catalog, zone_items, BrowserFilter(query="swimming"), sink=RecordingSink(), now=NOW)
        assert result.items == () and result.reasons == {} and result.note == "AI off, catalog words only"
        by_name = run_search(off, catalog, zone_items, BrowserFilter(query="img_0001"), sink=RecordingSink(), now=NOW)
        assert [item.file_id for item in by_name.items] == [ids["a"]] and by_name.reasons[ids["a"]] == "name has 'img_0001'"
        # The same catalog with AI on reads the caption again.
        on = make_config(tmp_path, ai=AiConfig(enabled=True))
        result = run_search(on, catalog, zone_items, BrowserFilter(query="swimming"), sink=RecordingSink(), now=NOW)
        assert [item.file_id for item in result.items] == [ids["a"]] and result.reasons[ids["a"]] == "caption has 'swimming'"


def test_a_person_named_for_a_month_is_still_a_person(tmp_path: Path) -> None:
    parsed = parse_query("June swimming in 2015", people=["June"], now=NOW)
    assert kinds(parsed.terms) == [(TERM_PERSON, "Person June"), (TERM_WORD, "Words 'swimming'"), (TERM_DATE, "Year 2015")]
    assert kinds(parse_query("June 2015", now=NOW).terms) == [(TERM_DATE, "June 2015")], "without such a person the month it is"


# ----------------------------------------------------------------------
# The dashboard, the status and the console
# ----------------------------------------------------------------------


def test_the_dashboard_card_and_the_status_line_count_the_index(tmp_path: Path) -> None:
    config, catalog, ids = _catalog_with_files(tmp_path)
    with catalog:
        off = build_dashboard(config, catalog)
        assert off.index.enabled is False and off.index.counts.files == 6 and off.index.lines()[0].startswith("AI is off")
        copy = catalog.copy_by_id(ids["a"])
        catalog.record_ai_caption(ids["a"], sha256=copy.sha256, caption="c", provider="spark", provider_type="openai_compatible", model="llava", version="1")
        catalog.record_ai_embeddings([(ids["a"], copy.sha256, "t", pack_vector([1.0]), 1, "nomic", "openai_compatible", "nomic-embed", "1")])
        on_config = make_config(tmp_path, ai=AiConfig(enabled=True))
        add_profile(ProfileSpec("spark", "openai_compatible", "llava", "http://10.0.0.5:8000/v1", ("vision",)), catalog=catalog, sink=RecordingSink())
        on = build_dashboard(on_config, catalog)
        card = on.index
        assert card.enabled and card.counts.captioned == 1 and card.counts.embedded == 1
        assert card.made_by == "captions by spark (llava); embeddings by nomic (nomic-embed)"
        assert card.caption_profile == "spark (llava, local)" and card.embed_profile.startswith("none (no profile declares embeddings")
        assert card.lines()[0] == "1 of 6 file(s) captioned, 1 embedded; captions by spark (llava); embeddings by nomic (nomic-embed)."
        status = build_ai_status(ai=on_config.ai, catalog=catalog, credentials=NoCredentialStore())
        assert status.index.captioned == 1
        assert any(line.startswith("index: 1 of 6 file(s) captioned (by spark (llava)), 1 embedded (by nomic (nomic-embed))") for line in format_ai_status(status))
        from photoflow.gui.providers_model import index_line

        assert index_line(status) == "Semantic index: 1 of 6 file(s) captioned, 1 embedded; caption: spark (llava, local); embed: no profile."


def write_config(tmp_path: Path, ai_table: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'''
[paths]
staging_root = "{(tmp_path / 'staging').as_posix()}"
catalog = "{(tmp_path / 'catalog.sqlite').as_posix()}"
audit_log_dir = "{(tmp_path / 'logs').as_posix()}"
[period]
timezone = "America/Chicago"
{ai_table}
[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{(tmp_path / 's').as_posix()}"
''',
        encoding="utf-8",
    )
    return path


def test_every_console_form_through_main(tmp_path: Path, server: FakeVisionServer) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        a = staged(catalog, config, "IMG_0001.JPG", chosen="2015-07-04T14:03:00", picture=True)
        b = staged(catalog, config, "IMG_0002.JPG", chosen="2019-12-25T10:00:00", picture=True)
        cache = ThumbnailCache(thumbnails_root_for(config))
        for copy in catalog.copies_for_account("personal"):
            cache.generate(copy.id, copy.sha256, copy.path)

    def run(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        code = main(["--config", str(config_path), *argv], stream=stream)
        return code, stream.getvalue()

    # AI off: the search works on the baseline and the index pass does nothing.
    code, text = run("search", "christmas 2019")
    assert code == 0, text
    lines = text.splitlines()
    assert lines[0] == "search: read as Christmas (December), Year 2019"
    assert lines[1] == "search: 1 file(s) match; the Browser's order, newest first"
    assert lines[2].startswith(f"   1. id {b} 2019-12 personal: ") and lines[2].endswith("IMG_0002.JPG")
    code, text = run("search", "img pictures", "--limit", "1")
    assert code == 0 and "search: AI off, catalog words only" in text and "2 file(s) match; the Browser's order, newest first, showing 1" in text
    assert "[name has 'img']" in text
    code, text = run("search", "   ")
    assert code == 1 and "search needs some words" in text
    code, text = run("index")
    assert code == 0 and "index personal: ok; 0 file(s)" in text and "AI is off" in text

    # AI on with a local profile: the pass runs, the search ranks, forget empties.
    config_path = write_config(tmp_path, "[ai]\nenabled = true\n")
    code, text = run("ai", "add", "spark", "--type", "openai_compatible", "--model", "fake-vision", "--base-url", server.base_url, "--capabilities", "vision,embeddings")
    assert code == 0, text
    code, text = run("index", "--account", "personal")
    assert code == 0, text
    assert "index personal: ok; 2 file(s) looked at in 1 batch(es), 2 captioned, 2 embedded" in text
    code, text = run("search", "child swimming")
    assert code == 0, text
    assert "search: ranked by fake-vision over 2 indexed file(s)" in text
    assert "best match first" in text and "[caption: a child swimming in a pool (" in text
    code, text = run("search", "child swimming 2015")
    assert code == 0 and f"id {a} 2015-07" in text and f"id {b}" not in text
    code, text = run("index", "forget")
    assert code == 0 and "forgot 2 caption(s) and 2 embedding(s)" in text
    code, text = run("search", "child swimming")
    assert code == 0 and "ranked by fake-vision over 0 indexed file(s)" in text and "0 file(s) match" in text
    code, text = run("index", "--refresh")
    assert code == 0 and "2 captioned, 2 embedded" in text
    audit = [json.loads(line) for line in (tmp_path / "logs" / "photoflow.jsonl").read_text().splitlines()]
    events = [r["event"] for r in audit]
    assert "index.forgotten" in events and "index.item" in events and "ai.authorize" in events
    assert all(r["outcome"] == "allowed" for r in audit if r["event"] == "ai.authorize")
    assert not any("sk-" in json.dumps(r) for r in audit)


def test_the_filter_keys_and_the_schema_know_the_new_fields(tmp_path: Path) -> None:
    assert "query" in BrowserFilter.FIELDS
    with Catalog(tmp_path / "c.sqlite") as catalog:
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"ai_captions", "ai_embeddings"} <= tables
        assert catalog.schema_version == SCHEMA_VERSION >= 15
    raw = sqlite3.connect(tmp_path / "c.sqlite")
    for table in ("person_faces", "people", "faces", "face_scans", "ai_captions", "ai_embeddings", "ai_suggestions", "ai_suggestion_members", "tags", "comparisons", "comparison_results", "exports", "export_files", "export_exclusions"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version WHERE version > 14")
    raw.execute("INSERT INTO schema_version (version) VALUES (14)")
    raw.commit()
    raw.close()
    with Catalog(tmp_path / "c.sqlite") as catalog:
        assert catalog.schema_version == SCHEMA_VERSION and catalog.ai_index_counts().captioned == 0
    assert (tmp_path / "c.sqlite.bak-v14").exists()
