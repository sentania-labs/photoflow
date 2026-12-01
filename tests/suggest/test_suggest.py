"""Slice 20: event suggestions and approval-based tags and albums.

No Qt. The clustering is proven first on synthetic timelines, with and
without GPS; then the run with AI off (unnamed candidates, accepted under
a typed name); then the gate refusing a cloud profile without a `metadata`
authorization with nothing sent; then the names, tags and albums against a
fake OpenAI-compatible server on the loopback, a malformed answer handled;
then accept, decline, refresh and never-again; the bulk forms through the
slice 14 batch; the search over accepted tags and event names; the config
table; the GPS reader; and every console form through `main`.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from photoflow import cli
from photoflow.batch import (
    ACTION_SUGGEST_ACCEPT,
    ACTION_SUGGEST_DECLINE,
    OUTCOME_ALREADY,
    OUTCOME_APPLIED,
    OUTCOME_REFUSED,
    BatchError,
    BatchRequest,
    run_batch,
    validate_request,
)
from photoflow.browser import BrowserFilter, BrowserItem, build_browser, items_from_rows
from photoflow.catalog import (
    ALBUM_KIND_EVENT,
    ALBUM_KIND_USER,
    PLACEMENT_DONE,
    SCHEMA_VERSION,
    SUGGESTION_ACCEPTED,
    SUGGESTION_DECLINED,
    SUGGESTION_KIND_ALBUM,
    SUGGESTION_KIND_EVENT,
    SUGGESTION_KIND_TAG,
    SUGGESTION_SUGGESTED,
    Catalog,
    DateRow,
)
from photoflow.cli import ConfigError, load_config, main
from photoflow.dashboard import build_dashboard
from photoflow.exit_codes import RunStatus
from photoflow.icloud.adapter import AccountRef
from photoflow.inspector import build_inspector
from photoflow.metadata import camera_facts, read_metadata
from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile, grant_authorization
from photoflow.semantic import catalog_words
from photoflow.suggest import (
    EVENT_BATCH,
    SuggestConfig,
    SuggestError,
    accept_suggestion,
    cluster_events,
    decline_suggestion,
    event_key,
    forget_suggestions,
    format_suggestions,
    haversine_km,
    location_words,
    normalize_tag,
    parse_json_answer,
    refresh_suggestions,
    run_suggest,
)
from photoflow.thumbnails import CachedFacts, ThumbnailCache, thumbnails_root_for
from synthetic_media import jpeg_bytes, tiff_bytes

ZONE = ZoneInfo("America/Chicago")
CHICAGO = (41.88, -87.63)
MILWAUKEE = (43.04, -87.91)
DENVER = (39.74, -104.99)


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


# ----------------------------------------------------------------------
# A fake OpenAI-compatible text server
# ----------------------------------------------------------------------


class FakeTextServer(HTTPServer):
    """`/v1/models` and `/v1/chat/completions`: names for events, tags for photos, albums over the summary.

    `mode` is `json` (well-formed answers), `malformed` (prose, no JSON),
    `error` (HTTP 500). `fail_first` makes the first N requests malformed.
    """

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.mode = "json"
        self.fail_first = 0
        #: Add album entries of the wrong shape (a scalar `events`, a string `months`, a bare string) to the albums answer.
        self.bad_shapes = False
        #: Propose "holidays" too, an album the test's owner already has under another case.
        self.propose_existing = False
        self.requests: list[tuple[str, str, dict]] = []
        self.prompts: list[str] = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


def _answer_for(prompt: str, *, propose_existing: bool = False, bad_shapes: bool = False) -> dict:
    payload = json.loads(prompt[prompt.index("\n\n{") + 2 :])
    if "photos" in payload:
        return {"tags": [{"id": p["id"], "tags": ["Beach", "beach", "  Family  Fun!", "sunset", "water", "dog", "seventh-tag"]} for p in payload["photos"]]}
    if "months" in payload:
        events = payload["events"]
        albums = [{"name": "Beach trips", "events": [e["index"] for e in events], "months": [], "confidence": 0.7}]
        if payload["months"]:
            albums.append({"name": "Christmas 2019", "events": [], "months": [payload["months"][0]["month"]], "confidence": "0.9"})
        albums.append({"name": "Empty one", "events": [], "months": []})
        if propose_existing:
            albums.append({"name": "holidays", "events": [0]})
        if bad_shapes:
            albums.append({"name": "Bad shape", "events": 1, "months": []})
            albums.append({"name": "Bad months", "events": [0], "months": "2019-12"})
            albums.append("not an object")
            albums.append({"name": "Huge", "events": [1e400, float("nan")], "months": []})
        return {"albums": albums}
    return {"events": [{"index": e["index"], "name": f"Day at {e['location']} ({e['photos']} photos)" if e["location"] != "unknown" else f"Burst {e['index']}", "confidence": 0.5 + 0.01 * e["index"]} for e in payload["events"]]}


class _Handler(BaseHTTPRequestHandler):
    server: FakeTextServer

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
        self.server.requests.append(("GET", self.path, {}))
        self._send(200, {"object": "list", "data": [{"id": "fake-text", "object": "model"}]})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append(("POST", self.path, body))
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"message": "not found"}})
            return
        prompt = body["messages"][0]["content"]
        self.server.prompts.append(prompt)
        mode = self.server.mode
        if self.server.fail_first > 0:
            self.server.fail_first -= 1
            mode = "malformed"
        if mode == "error":
            self._send(500, {"error": {"message": "the text model fell over"}})
            return
        if mode == "malformed":
            content = "Sure! Here are some lovely names for your events. I hope you like them."
        else:
            content = "```json\n" + json.dumps(_answer_for(prompt, propose_existing=self.server.propose_existing, bad_shapes=self.server.bad_shapes)) + "\n```"
        self._send(200, {"choices": [{"index": 0, "message": {"role": "assistant", "content": content}}]})


@pytest.fixture
def server():
    srv = FakeTextServer()
    yield srv
    srv.stop()


# ----------------------------------------------------------------------
# Synthetic catalogs
# ----------------------------------------------------------------------


def make_config(tmp_path: Path, *, ai: AiConfig | None = None, suggest: SuggestConfig | None = None) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        ai=ai or AiConfig(),
        suggest=suggest or SuggestConfig(),
    )


def placed(
    catalog: Catalog, config: cli.Config, name: str, chosen: str, *, position: tuple[float, float] | None = None,
    picture: bool = True, data: bytes | None = None, facts: bool = True,
) -> int:
    """One file in the scratch library with a done placement and a decision at `chosen`; a GPS position in its facts sidecar when given."""
    year, month = chosen[:4], chosen[5:7]
    path = config.library_root / year / month / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if data is not None:
        path.write_bytes(data)
    elif picture:
        digest = hashlib.sha256(name.encode()).hexdigest()
        colour = (int(digest[:2], 16), int(digest[2:4], 16), int(digest[4:6], 16))
        Image.new("RGB", (320, 240), colour).save(path, format="JPEG")
    else:
        path.write_bytes(f"bytes of {name}".encode())
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    catalog.record(sha256=sha, path=str(path), account="personal", asset_id=f"asset-{name}", byte_size=path.stat().st_size)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=sha, source_path=str(config.staging_root / "personal" / name), dest_path=path.as_posix(),
        reason="high", chosen=chosen,
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=path.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)
    catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json="[]")])
    if facts:
        cache = ThumbnailCache(thumbnails_root_for(config))
        cache.write_facts(
            copy.id, sha,
            CachedFacts(container="jpeg", width=320, height=240, has_gps=position is not None,
                        latitude=position[0] if position else None, longitude=position[1] if position else None),
        )
    return copy.id


def item(file_id: int, chosen: str | None, *, placed_: bool = True, held: bool = False, aside: bool = False) -> BrowserItem:
    return BrowserItem(
        file_id=file_id, account="personal", path=f"/lib/{file_id}.jpg", name=f"{file_id}.jpg", sha256="x" * 64, chosen=chosen,
        year=chosen[:4] if chosen else None, month=chosen[5:7] if chosen else None, placed=placed_, needs_review=held,
        duplicate=False, video=False, set_aside=aside,
    )


def library(tmp_path: Path, *, ai: AiConfig | None = None, server: FakeTextServer | None = None, cloud: bool = False, suggest: SuggestConfig | None = None):
    """Two bursts (a beach afternoon with GPS, a Christmas morning without) and one lone photo, all placed."""
    config = make_config(tmp_path, ai=ai, suggest=suggest)
    catalog = Catalog(config.catalog_path)
    sink = RecordingSink()
    ids = {
        "beach1": placed(catalog, config, "IMG_0001.JPG", "2019-07-04T14:00:00", position=CHICAGO),
        "beach2": placed(catalog, config, "IMG_0002.JPG", "2019-07-04T14:30:00", position=CHICAGO),
        "beach3": placed(catalog, config, "IMG_0003.JPG", "2019-07-04T16:10:00", position=(41.90, -87.60)),
        "xmas1": placed(catalog, config, "IMG_0101.JPG", "2019-12-25T08:00:00"),
        "xmas2": placed(catalog, config, "IMG_0102.JPG", "2019-12-25T08:05:00"),
        "xmas3": placed(catalog, config, "IMG_0103.JPG", "2019-12-25T09:40:00"),
        "lone": placed(catalog, config, "IMG_0200.JPG", "2020-03-01T12:00:00"),
    }
    if server is not None:
        add_profile(
            ProfileSpec("spark", "openai_compatible", "fake-text", server.base_url, ("text",), cloud_override=cloud),
            catalog=catalog, sink=sink,
        )
    return config, catalog, sink, ids


def run(config, catalog, sink, **kwargs):
    return run_suggest(config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore(), **kwargs)


# ----------------------------------------------------------------------
# Clustering
# ----------------------------------------------------------------------


def test_the_timeline_is_cut_at_gaps_and_short_bursts_are_dropped() -> None:
    items = [
        item(1, "2024-05-01T10:00:00"), item(2, "2024-05-01T11:30:00"), item(3, "2024-05-01T13:00:00"),  # one burst, 1.5 h gaps
        item(4, "2024-05-01T18:00:00"),  # 5 h later: alone, dropped by min_files
        item(5, "2024-05-03T09:00:00"), item(6, "2024-05-03T09:01:00"), item(7, "2024-05-03T09:02:00"), item(8, "2024-05-03T12:59:00"),
        item(9, None),  # no date: never a member
        item(10, "2024-05-03T09:00:30", placed_=False),  # staging: not placed
        item(11, "2024-05-03T09:00:40", held=True),  # held
        item(12, "2024-05-03T09:00:50", aside=True),  # set aside
    ]
    out = cluster_events(items, ZONE)
    assert [c.file_ids for c in out] == [(1, 2, 3), (5, 6, 7, 8)]
    assert out[0].start == datetime(2024, 5, 1, 10, 0, tzinfo=ZONE) and out[0].end == datetime(2024, 5, 1, 13, 0, tzinfo=ZONE)
    assert out[1].count == 4 and out[1].location == "" and out[1].latitude is None
    assert out[0].key == event_key([3, 1, 2]) and out[0].key.startswith("event:") and out[0].key != out[1].key
    # A shorter gap splits the second burst; a lower minimum keeps the lone one.
    tight = cluster_events(items, ZONE, gap_hours=1.0, min_files=1)
    assert [c.file_ids for c in tight] == [(1,), (2,), (3,), (4,), (5, 6, 7), (8,)]
    assert cluster_events(items, ZONE, gap_hours=48, min_files=2) and [c.count for c in cluster_events(items, ZONE, gap_hours=48)] == [8]
    # Instants with an offset are read in the configured zone.
    zoned = cluster_events([item(1, "2024-05-01T15:00:00+00:00"), item(2, "2024-05-01T10:30:00"), item(3, "2024-05-01T11:00:00")], ZONE)
    assert [c.file_ids for c in zoned] == [(1, 2, 3)]


def test_a_distance_between_positioned_files_cuts_a_burst_and_missing_positions_do_not() -> None:
    items = [item(1, "2024-05-01T10:00:00"), item(2, "2024-05-01T10:10:00"), item(3, "2024-05-01T10:20:00"), item(4, "2024-05-01T10:30:00"), item(5, "2024-05-01T10:40:00"), item(6, "2024-05-01T10:50:00")]
    near = {1: CHICAGO, 2: CHICAGO, 3: (41.90, -87.60), 4: CHICAGO, 5: CHICAGO, 6: CHICAGO}
    assert [c.file_ids for c in cluster_events(items, ZONE, positions=near)] == [(1, 2, 3, 4, 5, 6)]
    far = {1: CHICAGO, 2: CHICAGO, 3: CHICAGO, 4: DENVER, 5: DENVER, 6: DENVER}
    out = cluster_events(items, ZONE, positions=far)
    assert [c.file_ids for c in out] == [(1, 2, 3), (4, 5, 6)]
    assert out[0].location == "41.88N 87.63W" and out[1].location == "39.74N 104.99W" and out[0].positioned == 3
    # Milwaukee is about 130 km from Chicago: split at the default 25 km, kept at 200 km.
    assert 120 < haversine_km(CHICAGO, MILWAUKEE) < 140
    partial = {1: CHICAGO, 4: MILWAUKEE}
    assert [c.file_ids for c in cluster_events(items, ZONE, positions=partial)] == [(1, 2, 3), (4, 5, 6)]
    assert [c.file_ids for c in cluster_events(items, ZONE, positions=partial, distance_km=200)] == [(1, 2, 3, 4, 5, 6)]
    # A file with no position never splits anything, and the centroid averages the known ones.
    some = {1: CHICAGO, 6: (41.90, -87.60)}
    only = cluster_events(items, ZONE, positions=some)
    assert len(only) == 1 and only[0].positioned == 2 and only[0].latitude == pytest.approx(41.89) and only[0].location == "41.89N 87.61W"
    assert location_words(None, None) == "" and location_words(-33.87, 151.21) == "33.87S 151.21E"


def test_gps_is_read_from_exif_as_signed_degrees_and_kept_in_the_facts_sidecar() -> None:
    tiff = tiff_bytes(datetime_original="2019:07:04 14:00:00", make="Apple", model="iPhone 13", gps=True)
    facts = camera_facts(tiff)
    assert facts.has_gps and facts.latitude == pytest.approx(41.875) and facts.longitude == pytest.approx(-41.875)
    assert camera_facts(tiff_bytes(make="Apple")).latitude is None
    meta = read_metadata(jpeg_bytes(tiff))
    assert meta.has_gps and meta.camera_model == "iPhone 13"
    sidecar = CachedFacts(container="jpeg", has_gps=True, latitude=41.875, longitude=-41.875)
    assert CachedFacts.from_json(sidecar.to_json()) == sidecar
    old = json.dumps({"version": 1, "container": "jpeg", "width": 10, "height": 10, "camera_make": None, "camera_model": None, "has_maker_note": False, "has_gps": True})
    before = CachedFacts.from_json(old)
    assert before.has_gps and before.latitude is None and not before.gps_read, "a sidecar from before slice 20 says it never read the position"


# ----------------------------------------------------------------------
# AI off: candidates, a typed name, the album, the inspector, the search
# ----------------------------------------------------------------------


def test_with_ai_off_the_candidates_exist_unnamed_and_are_accepted_under_a_typed_name(tmp_path: Path) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        stream = io.StringIO()
        report = run_suggest(config, catalog=catalog, sink=sink, stream=stream)
        assert report.status is RunStatus.OK and report.exit_code == 0
        assert report.candidates == 2 and report.events_new == 2 and report.events_named == 0 and report.requests == 0
        assert "AI is off" in report.message and stream.getvalue().startswith("suggest: ok; 2 event candidate(s) from time and place (2 new, 0 kept, 0 dropped), 0 named")
        assert sink.of("ai.authorize") == [] and sink.of("suggest.refused") == []
        assert catalog.last_run("library", "suggest").status == "complete"
        rows = catalog.ai_suggestions()
        assert [(r.kind, r.state, r.text, r.provider, r.model) for r in rows] == [("event", "suggested", "", "", "")] * 2
        beach = next(r for r in rows if set(r.members) == {ids["beach1"], ids["beach2"], ids["beach3"]})
        xmas = next(r for r in rows if set(r.members) == {ids["xmas1"], ids["xmas2"], ids["xmas3"]})
        assert beach.evidence["location"] == "41.89N 87.62W" and beach.evidence["start"] == "2019-07-04T14:00-05:00" and beach.evidence["count"] == 3
        assert xmas.evidence["location"] == "" and xmas.made_by == "time and place"
        assert "(unnamed; give a name to accept)" in format_suggestions([beach])[0]

        # No name: refused, nothing written.
        with pytest.raises(SuggestError, match="has no name yet"):
            accept_suggestion(config, suggestion_id=beach.id, catalog=catalog, sink=sink, stream=io.StringIO())
        assert catalog.albums(ALBUM_KIND_EVENT) == [] and catalog.ai_suggestion(beach.id).state == SUGGESTION_SUGGESTED

        # A typed name: an album of kind event with the members; nothing moves.
        before = {copy.path: Path(copy.path).read_bytes() for copy in catalog.copies_for_account("personal")}
        decided = accept_suggestion(config, suggestion_id=beach.id, catalog=catalog, sink=sink, stream=stream, name="  Beach   day ")
        assert decided.state == SUGGESTION_ACCEPTED and decided.text == "Beach day" and decided.decided_at
        events = catalog.albums(ALBUM_KIND_EVENT)
        assert len(events) == 1 and events[0].name == "Beach day" and events[0].count == 3 and events[0].event and decided.applied_album_id == events[0].id
        assert "suggested by time and place, named by you" in events[0].note
        assert set(catalog.album_member_ids(events[0].id)) == set(beach.members)
        assert {copy.path: Path(copy.path).read_bytes() for copy in catalog.copies_for_account("personal")} == before
        accepted = sink.of("suggest.accepted")
        assert accepted[-1]["id"] == beach.id and accepted[-1]["album"] == "Beach day" and accepted[-1]["named_by_owner"] is True and accepted[-1]["via"] == "cli"
        assert sink.of("album.created")[-1]["kind"] == "event"
        assert "is now album" in stream.getvalue()
        with pytest.raises(SuggestError, match="already accepted"):
            accept_suggestion(config, suggestion_id=beach.id, catalog=catalog, sink=sink, stream=io.StringIO(), name="Again")

        # Events sort after the owner's albums, and the inspector and the browser rows carry them.
        catalog.create_album("Zebra", ALBUM_KIND_USER)
        assert [(a.kind, a.name) for a in catalog.albums()] == [("user", "Zebra"), ("event", "Beach day")]
        facts = build_inspector(config, catalog, ids["beach1"])
        lines = dict(facts.lines())
        assert lines["Events"] == "Beach day" and lines["Albums"] == "none" and lines["PhotoFlow noticed"].startswith("none")
        index = build_browser(config, catalog)
        by_id = {it.file_id: it for it in index.items}
        assert by_id[ids["beach1"]].album_names == ("Beach day",) and by_id[ids["xmas1"]].album_names == ()
        # The event's name is an album name: the search's parser reads it whole, and a plain word finds it.
        found = build_browser(config, catalog, BrowserFilter(query="beach day"))
        assert {it.file_id for it in found.items} == set(beach.members) and found.parsed is not None
        assert [label for _k, label in found.parsed.chips()] == ["Album Beach day"]
        found = build_browser(config, catalog, BrowserFilter(query="beach"))
        assert {it.file_id for it in found.items} == set(beach.members)
        assert all(it.reason == "album has 'beach'" for it in found.items)

        # The dashboard card counts what waits and what was accepted.
        card = build_dashboard(config, catalog).suggestions
        assert card.open == 0 and not card.enabled
        assert card.lines() == ["No new occasions to name."]

        # A second run keeps the open candidate and the decided one alike.
        again = run(config, catalog, sink)
        assert again.candidates == 2 and again.events_new == 0 and again.events_kept == 2 and again.events_dropped == 0
        assert catalog.ai_suggestion(beach.id).state == SUGGESTION_ACCEPTED and catalog.ai_suggestion(xmas.id).state == SUGGESTION_SUGGESTED


def test_candidates_follow_the_timeline_and_a_decline_is_remembered_until_a_refresh_with_the_declined(tmp_path: Path) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        run(config, catalog, sink)
        rows = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)
        xmas = next(r for r in rows if ids["xmas1"] in r.members)
        beach = next(r for r in rows if ids["beach1"] in r.members)
        declined = decline_suggestion(config, suggestion_id=xmas.id, catalog=catalog, sink=sink, stream=io.StringIO())
        assert declined.state == SUGGESTION_DECLINED and sink.of("suggest.declined")[-1]["id"] == xmas.id
        with pytest.raises(SuggestError, match="was declined on"):
            accept_suggestion(config, suggestion_id=xmas.id, catalog=catalog, sink=sink, stream=io.StringIO(), name="No")
        with pytest.raises(SuggestError, match="was declined on"):
            decline_suggestion(config, suggestion_id=xmas.id, catalog=catalog, sink=sink, stream=io.StringIO())

        # The same burst on the next run is the declined row, not a new suggestion.
        report = run(config, catalog, sink)
        assert report.events_new == 0 and report.events_kept == 2
        assert [r.state for r in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT) if r.id == xmas.id] == [SUGGESTION_DECLINED]
        assert len(catalog.ai_suggestions()) == 2

        # A new photo inside the beach burst changes its member set: the old open candidate is dropped, a new one made.
        placed(catalog, config, "IMG_0004.JPG", "2019-07-04T15:00:00")
        report = run(config, catalog, sink)
        assert report.events_dropped == 1 and report.events_new == 1 and report.events_kept == 1
        assert catalog.ai_suggestion(beach.id) is None
        dropped = [f for f in sink.of("suggest.item") if f["outcome"] == "dropped"]
        assert dropped and dropped[-1]["id"] == beach.id
        open_rows = catalog.ai_suggestions(state=SUGGESTION_SUGGESTED)
        assert len(open_rows) == 1 and len(open_rows[0].members) == 4

        # A burst the owner decided on grows by a late photo: the decision stands, no new candidate (never again, no duplicate album).
        placed(catalog, config, "IMG_0104.JPG", "2019-12-25T09:00:00")
        report = run(config, catalog, sink)
        assert report.events_covered == 1 and report.events_new == 0 and len(catalog.ai_suggestions(state=SUGGESTION_SUGGESTED)) == 1
        covered = [f for f in sink.of("suggest.item") if f["outcome"] == "covered"]
        assert covered[-1]["decided_id"] == xmas.id and covered[-1]["decided_state"] == SUGGESTION_DECLINED and covered[-1]["members"] == 4
        assert "1 covered by your decisions" in sink.of("suggest.finished")[-1]["message"] or report.events_covered == 1
        beach_now = catalog.ai_suggestions(state=SUGGESTION_SUGGESTED)[0]
        accept_suggestion(config, suggestion_id=beach_now.id, catalog=catalog, sink=sink, stream=io.StringIO(), name="Beach")
        placed(catalog, config, "IMG_0005.JPG", "2019-07-04T15:30:00")
        report = run(config, catalog, sink)
        assert report.events_covered == 2 and report.events_new == 0 and catalog.ai_suggestions(state=SUGGESTION_SUGGESTED) == []
        assert [a.name for a in catalog.albums(ALBUM_KIND_EVENT)] == ["Beach"], "no second album for the grown burst"
        # Two decided bursts a day apart are not one another's cover: an unrelated burst is still suggested.
        for n, minute in enumerate((0, 10, 20)):
            placed(catalog, config, f"IMG_030{n}.JPG", f"2019-08-01T10:{minute:02d}:00")
        report = run(config, catalog, sink)
        assert report.events_new == 1 and report.events_covered == 2
        fresh = catalog.ai_suggestions(state=SUGGESTION_SUGGESTED)[0]
        assert len(fresh.members) == 3
        catalog.delete_ai_suggestion(fresh.id)
        for name in ("IMG_0300.JPG", "IMG_0301.JPG", "IMG_0302.JPG"):
            copy = catalog.copy_for_path(str(config.library_root / "2019" / "08" / name))
            catalog.conn.execute("DELETE FROM files WHERE id = ?", (copy.id,))
        catalog.conn.execute("DELETE FROM placements WHERE dest_path LIKE '%2019/08%'")
        # Back to the two original bursts: the grown ones are covered, the decline and the acceptance stand.
        report = run(config, catalog, sink)
        assert report.events_covered == 2 and catalog.ai_suggestions(state=SUGGESTION_SUGGESTED) == []
        for path in (config.library_root / "2019" / "12" / "IMG_0104.JPG", config.library_root / "2019" / "07" / "IMG_0005.JPG"):
            copy = catalog.copy_for_path(str(path))
            catalog.conn.execute("DELETE FROM files WHERE id = ?", (copy.id,))
            catalog.conn.execute("DELETE FROM placements WHERE file_id = ?", (copy.id,))
        report = run(config, catalog, sink)
        assert report.events_kept == 2 and report.events_covered == 0 and report.events_new == 0, "the original bursts are the decided rows themselves, by key"
        catalog.conn.execute("DELETE FROM ai_suggestions WHERE id = ?", (beach_now.id,))
        catalog.conn.execute("DELETE FROM ai_suggestion_members WHERE suggestion_id = ?", (beach_now.id,))
        for album in catalog.albums(ALBUM_KIND_EVENT):
            catalog.delete_album(album.id)
        run(config, catalog, sink)
        assert len(catalog.ai_suggestions(state=SUGGESTION_SUGGESTED)) == 1

        # Forget deletes the open rows only; the decline stays; the next run makes the candidate again.
        forgotten = forget_suggestions(catalog=catalog, sink=sink, stream=io.StringIO())
        assert forgotten == 1 and [r.state for r in catalog.ai_suggestions()] == [SUGGESTION_DECLINED]
        assert sink.of("suggest.forgotten")[-1] == {"deleted": 1, "via": "cli"}
        run(config, catalog, sink)
        assert len(catalog.ai_suggestions(state=SUGGESTION_SUGGESTED)) == 1

        # A refresh drops the open rows and runs again; with the declined included, the declined burst is offered once more.
        report = refresh_suggestions(config, catalog=catalog, sink=sink, stream=io.StringIO())
        assert report.events_new == 1 and sink.of("suggest.refreshed")[-1]["deleted"] == 1
        assert [r.state for r in catalog.ai_suggestions() if ids["xmas1"] in r.members] == [SUGGESTION_DECLINED]
        report = refresh_suggestions(config, catalog=catalog, sink=sink, stream=io.StringIO(), include_declined=True)
        assert report.events_new == 2
        assert sink.of("suggest.refreshed")[-1] == {"deleted": 2, "include_declined": True, "provider": "", "model": "", "via": "cli"}
        assert all(r.state == SUGGESTION_SUGGESTED for r in catalog.ai_suggestions())


# ----------------------------------------------------------------------
# The gate
# ----------------------------------------------------------------------


def test_a_cloud_profile_is_refused_without_a_metadata_authorization_and_nothing_is_sent(tmp_path: Path, server: FakeTextServer) -> None:
    preferred = AiConfig(enabled=True, preferred={"suggest": "spark"})
    config, catalog, sink, ids = library(tmp_path, ai=preferred, server=server, cloud=True)
    with catalog:
        report = run(config, catalog, sink)
        assert report.status is RunStatus.INCOMPLETE and report.exit_code == 3
        assert report.candidates == 2 and report.refused == 1 and report.requests == 0 and report.events_named == 0
        assert report.message.startswith("nothing asked: refused for spark: no authorization recorded for spark to receive metadata")
        assert "photoflow ai authorize spark --kind metadata" in report.message
        assert server.requests == [], "nothing left the process"
        refused = sink.of("suggest.refused")
        assert refused == [{"task": "suggest", "profile": "spark", "payload_kind": "metadata", "reason": refused[0]["reason"]}]
        gate = sink.of("ai.authorize")
        assert [(g["task"], g["payload_kind"], g["outcome"]) for g in gate] == [("suggest", "metadata", "refused")]
        assert catalog.last_run("library", "suggest").status == "incomplete"
        assert all(r.text == "" for r in catalog.ai_suggestions()), "the candidates still exist, unnamed"

        # The thumbnail kind does not cover metadata; the metadata kind does.
        profile = catalog.ai_profile_by_name("spark")
        grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=sink)
        assert run(config, catalog, sink).refused == 1 and server.requests == []
        grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=sink)
        report = run(config, catalog, sink)
        assert report.refused == 0 and report.events_named == 2 and report.status is RunStatus.OK
        assert sink.of("ai.authorize")[-1]["outcome"] == "allowed"

    # Not named for the task and cloud: the per-task choice never crosses to an unauthorized cloud profile.
    config, catalog, sink, ids = library(tmp_path / "unnamed", ai=AiConfig(enabled=True), server=server, cloud=True)
    with catalog:
        server.requests.clear()
        report = run(config, catalog, sink)
        assert report.refused == 0 and report.requests == 0 and report.status is RunStatus.OK
        assert report.message == "nothing asked: no local profile declares text; spark would need an authorization first"
        assert server.requests == [] and sink.of("ai.authorize") == []


# ----------------------------------------------------------------------
# Names, tags and albums from the fake server
# ----------------------------------------------------------------------


def _captioned(catalog: Catalog, ids: dict[str, int]) -> None:
    captions = {
        "beach1": "two children building a sandcastle on a beach", "beach2": "a family under a beach umbrella",
        "beach3": "a dog running into the lake", "xmas1": "children opening presents under a Christmas tree",
        "xmas2": "a family at breakfast in pyjamas", "lone": "a plate of pancakes",
    }
    for name, caption in captions.items():
        copy = catalog.copy_by_id(ids[name])
        catalog.record_ai_caption(ids[name], sha256=copy.sha256, caption=caption, provider="vision", provider_type="openai_compatible", model="llava", version="1")


def test_names_tags_and_albums_come_from_the_text_model_with_only_text_sent(tmp_path: Path, server: FakeTextServer) -> None:
    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True), server=server)
    with catalog:
        _captioned(catalog, ids)
        catalog.create_album("Holidays", ALBUM_KIND_USER)
        server.propose_existing = True
        stream = io.StringIO()
        report = run_suggest(config, catalog=catalog, sink=sink, stream=stream, credentials=NoCredentialStore())
        assert report.status is RunStatus.OK, report.message
        assert report.candidates == 2 and report.events_named == 2 and report.photos_tagged == 6 and report.tags_suggested == 30
        assert report.albums_suggested == 2 and report.requests == 3 and report.failed == 0 and report.refused == 0
        assert report.profile == "spark" and report.model == "fake-text"
        line = stream.getvalue().strip()
        assert line.startswith("suggest: ok; 2 event candidate(s) from time and place (2 new, 0 kept, 0 dropped), 2 named, 30 tag(s) over 6 photo(s), 2 album(s) suggested; 3 request(s), 0 failed, 0 refused by the gate; by spark (fake-text)")
        assert [(g["task"], g["payload_kind"], g["outcome"]) for g in sink.of("ai.authorize")] == [("suggest", "metadata", "allowed")]

        # What was sent: text about dates, counts, places, captions and people. Never a name, a path or a hash.
        posts = [(path, body) for method, path, body in server.requests if method == "POST"]
        assert [path for path, _b in posts] == ["/v1/chat/completions"] * 3 and all(body["model"] == "fake-text" for _p, body in posts)
        sent = "\n".join(server.prompts)
        for copy in catalog.copies_for_account("personal"):
            assert Path(copy.path).name not in sent and copy.sha256 not in sent and copy.path not in sent
        assert "41.89N 87.62W" not in server.prompts[0] and "two children building a sandcastle" in server.prompts[0] and "2019-07-04T14:00" in server.prompts[0]
        names_payload = json.loads(server.prompts[0][server.prompts[0].index("\n\n{") + 2 :])
        assert [e["photos"] for e in names_payload["events"]] == [3, 3] and names_payload["events"][1]["location"] == "unknown"
        tags_payload = json.loads(server.prompts[1][server.prompts[1].index("\n\n{") + 2 :])
        assert len(tags_payload["photos"]) == 6 and tags_payload["photos"][0]["date"] == "July 2019" and set(tags_payload["photos"][0]) == {"id", "date", "caption", "people"}
        albums_payload = json.loads(server.prompts[2][server.prompts[2].index("\n\n{") + 2 :])
        assert set(albums_payload) == {"events", "months"}, "the owner's album names stay on the machine"
        assert "Holidays" not in sent
        assert [m["month"] for m in albums_payload["months"]] == ["2019-07", "2019-12", "2020-03"]
        assert [e["name"] for e in albums_payload["events"]] == ["Burst 0", "Burst 1"]

        # The rows: names with provenance and confidence, tags normalised and capped at five, albums with the members the model gathered.
        events = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)
        by_text = {e.text: e for e in events}
        beach = by_text["Burst 0"]
        assert (beach.provider, beach.provider_type, beach.model, beach.version, beach.state) == ("spark", "openai_compatible", "fake-text", "unknown", "suggested")
        assert beach.confidence == 0.5 and beach.evidence["captions_sent"] == 3 and beach.evidence["location"] == "41.89N 87.62W"
        assert beach.made_by == "spark (fake-text)" and by_text["Burst 1"].confidence == pytest.approx(0.51)
        tags = catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG)
        assert all(t.state == SUGGESTION_ACCEPTED for t in tags)
        assert set(catalog.tags_of_file(ids["beach1"])) == {"beach", "dog", "family fun", "sunset", "water"}
        for_beach1 = sorted(t.text for t in tags if t.file_id == ids["beach1"])
        assert for_beach1 == ["beach", "dog", "family fun", "sunset", "water"], "lower case, cleaned, deduplicated, at most five"
        assert all(t.evidence["caption"] and t.key == f"tag:{t.file_id}:{t.text}" for t in tags)
        assert not any(t.file_id == ids["xmas3"] for t in tags), "a photo with no caption gets no tags"
        albums = {a.text: a for a in catalog.ai_suggestions(kind=SUGGESTION_KIND_ALBUM)}
        assert set(albums) == {"Beach trips", "Christmas 2019"}, "an empty album and an existing name are dropped"
        assert set(albums["Beach trips"].members) == {ids["beach1"], ids["beach2"], ids["beach3"], ids["xmas1"], ids["xmas2"], ids["xmas3"]}
        assert albums["Beach trips"].evidence["events"] == ["Burst 0", "Burst 1"] and albums["Beach trips"].confidence == 0.7
        assert set(albums["Christmas 2019"].members) == {ids["beach1"], ids["beach2"], ids["beach3"]}
        assert albums["Christmas 2019"].evidence["months"] == ["2019-07"] and albums["Christmas 2019"].confidence == 0.9
        items = sink.of("suggest.item")
        assert {i["outcome"] for i in items} == {"candidate", "named", "suggested"}
        assert sum(1 for i in items if i["outcome"] == "named") == 2

        # A second run asks nothing again: the names are current, every captioned photo was asked, this model's albums are open.
        server.requests.clear()
        again = run(config, catalog, sink)
        assert again.requests == 0 and again.events_named == 0 and again.tags_suggested == 0 and again.albums_suggested == 0
        assert again.events_kept == 2 and server.requests == []
        # A refresh asks for everything again and keeps a decision.
        decline_suggestion(config, suggestion_id=albums["Beach trips"].id, catalog=catalog, sink=sink, stream=io.StringIO())
        server.requests.clear()
        fresh = refresh_suggestions(config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore())
        assert fresh.requests == 3 and fresh.events_named == 2 and fresh.albums_suggested == 1
        assert fresh.tags_suggested == 6, "words a photo already carries do not use up the five; the sixth distinct word is added"
        assert {t.text for t in catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG) if t.file_id == ids["beach1"]} == {"beach", "dog", "family fun", "sunset", "water", "seventh-tag"}
        assert catalog.ai_suggestion_by_key("album:beach trips").state == SUGGESTION_DECLINED, "the declined album is not suggested again"

        card = build_dashboard(config, catalog).suggestions
        assert card.enabled and card.profile.startswith("spark (fake-text, local)")
        assert card.open <= 14 and "No new occasions to name." in card.lines()


def test_stopping_mid_run_sends_no_further_request_and_a_rerun_asks_only_for_the_rest_once(tmp_path: Path, server: FakeTextServer) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_KIND_SUGGEST, RUN_STOPPED

    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True), server=server)
    with catalog:
        _captioned(catalog, ids)
        stopper = StopAfter(sink, "suggest.item", 3)  # two candidates, then the first name: the names request is done
        with stopper.running():
            report = run_suggest(config, catalog=catalog, sink=stopper, stream=io.StringIO(), credentials=NoCredentialStore())
        assert report.status is RunStatus.STOPPED and report.requests == 1 and report.events_named == 2
        assert report.tags_suggested == 0 and report.albums_suggested == 0
        posts = [path for method, path, _body in server.requests if method == "POST"]
        assert posts == ["/v1/chat/completions"], "nothing was asked after the stop"
        from photoflow.suggest import SUGGEST_RUN_ACCOUNT

        run_row = catalog.last_run(SUGGEST_RUN_ACCOUNT, RUN_KIND_SUGGEST)
        assert run_row.finished and run_row.status == RUN_STOPPED

        rerun = run(config, catalog, sink)
        assert rerun.status is RunStatus.OK and rerun.requests == 2 and rerun.events_named == 0
        assert rerun.photos_tagged == 6 and rerun.albums_suggested == 2
        assert len(catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)) == 2, "one event per burst, none twice"
        again = run(config, catalog, sink)
        assert again.requests == 0 and again.tags_suggested == 0 and again.albums_suggested == 0


def test_a_malformed_answer_is_a_counted_failure_and_three_in_a_row_stop_the_run(tmp_path: Path, server: FakeTextServer) -> None:
    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True), server=server)
    with catalog:
        _captioned(catalog, ids)
        catalog.create_album("Holidays", ALBUM_KIND_USER)
        server.propose_existing = True
        server.fail_first = 1
        report = run(config, catalog, sink)
        assert report.status is RunStatus.INCOMPLETE and report.failed == 1 and report.requests == 3
        assert report.events_named == 0 and report.tags_suggested == 30 and report.albums_suggested == 2, "the run goes on past one bad answer"
        failed = sink.of("suggest.failed")
        assert failed == [{"what": "event names", "profile": "spark", "model": "fake-text", "reason": "the answer was not the JSON asked for"}]
        assert "event names: spark answered the answer was not the JSON asked for" in report.message
        assert all(r.text == "" for r in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)), "an unnamed event stays unnamed, never a made-up name"

        server.mode = "malformed"
        # A fresh tagging attempt exercises the three consecutive failures.
        catalog.conn.execute("DELETE FROM tags")
        catalog.conn.execute("DELETE FROM ai_suggestions WHERE kind = 'tag'")
        forget_suggestions(catalog=catalog, sink=sink)
        server.requests.clear()
        report = run(config, catalog, sink)
        assert report.status is RunStatus.INCOMPLETE and report.failed == 3 and report.requests == 3
        assert report.tags_suggested == 0 and report.albums_suggested == 0, "three failures in a row end the run before the albums are asked"
        assert len(catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)) == 2

        server.mode = "error"
        server.requests.clear()
        report = run(config, catalog, sink)
        assert report.failed >= 1 and "HTTP 500" in report.message and "fell over" in report.message
        assert "sk-" not in report.message

    assert parse_json_answer('```json\n{"a": 1}\n```') == {"a": 1} and parse_json_answer('Sure: {"events": []} hope it helps') == {"events": []}
    assert parse_json_answer("no json here") is None and parse_json_answer("[1, 2]") is None and parse_json_answer("{bad") is None
    assert normalize_tag("  Family  Fun! ") == "family fun" and normalize_tag("x" * 60) == "x" * 40 and normalize_tag("!!!") == ""


def test_the_owners_album_and_event_names_never_leave_the_machine_and_a_matching_proposal_is_dropped_locally(tmp_path: Path, server: FakeTextServer) -> None:
    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True), server=server)
    with catalog:
        _captioned(catalog, ids)
        catalog.create_album("PRIVATE OWNER ALBUM SENTINEL", ALBUM_KIND_USER)
        catalog.create_album("holidays", ALBUM_KIND_USER)
        server.propose_existing = True
        # An unnamed candidate accepted under a name the owner typed, with AI off: a name of his, not a model's.
        off = replace(config, ai=AiConfig(enabled=False))
        run(off, catalog, sink)
        xmas = next(r for r in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT) if ids["xmas1"] in r.members)
        accept_suggestion(off, suggestion_id=xmas.id, catalog=catalog, sink=sink, stream=io.StringIO(), name="OWNER TYPED EVENT SENTINEL")
        report = run(config, catalog, sink)
        assert report.status is RunStatus.OK and report.requests == 3, report.message
        sent = "\n".join(server.prompts)
        assert "SENTINEL" not in sent and "PRIVATE" not in sent and "holidays" not in sent.lower()
        albums_payload = json.loads(server.prompts[-1][server.prompts[-1].index("\n\n{") + 2 :])
        assert set(albums_payload) == {"events", "months"}
        assert [e["name"] for e in albums_payload["events"]] == ["Burst 0", "unnamed"], "the accepted event's name is the owner's; the model is told nothing"
        # The fake server proposes "holidays", which the owner already has: dropped here, never recorded.
        albums = {a.text for a in catalog.ai_suggestions(kind=SUGGESTION_KIND_ALBUM)}
        assert "holidays" not in {a.lower() for a in albums} and "Beach trips" in albums
        assert "existing_albums" not in sent


def test_an_album_entry_of_the_wrong_shape_is_skipped_and_audited_not_a_crash(tmp_path: Path, server: FakeTextServer) -> None:
    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True), server=server)
    with catalog:
        _captioned(catalog, ids)
        catalog.create_album("Holidays", ALBUM_KIND_USER)
        server.propose_existing = True
        server.bad_shapes = True
        stream = io.StringIO()
        report = run_suggest(config, catalog=catalog, sink=sink, stream=stream, credentials=NoCredentialStore())
        assert report.status is RunStatus.OK and report.failed == 0 and report.requests == 3, report.message
        assert report.albums_suggested == 2 and report.malformed == 3
        assert {a.text for a in catalog.ai_suggestions(kind=SUGGESTION_KIND_ALBUM)} == {"Beach trips", "Christmas 2019"}, "an infinite or NaN event index is no member"
        malformed = sink.of("suggest.malformed")
        assert [m["reason"] for m in malformed] == [
            "album 'Bad shape': events and months must be lists",
            "album 'Bad months': events and months must be lists",
            "an album entry was not an object",
        ]
        assert all(m["what"] == "albums" and m["profile"] == "spark" and m["model"] == "fake-text" for m in malformed)
        assert ", 3 malformed entry(ies) skipped" in stream.getvalue()
        assert catalog.run(1).status == "complete" and catalog.run(1).counts["malformed"] == 3
        # The same shapes through a refresh, the path the page uses.
        server.requests.clear()
        fresh = refresh_suggestions(config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore())
        assert fresh.status is RunStatus.OK and fresh.malformed == 3 and fresh.albums_suggested == 2


def test_a_refresh_is_scoped_to_the_chosen_provider_and_model(tmp_path: Path, server: FakeTextServer) -> None:
    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True), server=server)
    with catalog:
        _captioned(catalog, ids)
        report = run(config, catalog, sink)
        assert report.albums_suggested == 2 and report.tags_suggested == 30
        other_tag = catalog.record_ai_suggestion(
            kind=SUGGESTION_KIND_TAG, key=f"tag:{ids['lone']}:pancakes", text="pancakes", file_id=ids["lone"],
            provider="other-provider", provider_type="openai_compatible", model="other-model", version="1",
        )
        other_album = catalog.record_ai_suggestion(
            kind=SUGGESTION_KIND_ALBUM, key="album:breakfasts", text="Breakfasts", members=[ids["lone"], ids["xmas2"]],
            provider="other-provider", provider_type="openai_compatible", model="other-model", version="1",
        )
        other_declined = catalog.record_ai_suggestion(
            kind=SUGGESTION_KIND_TAG, key=f"tag:{ids['lone']}:plate", text="plate", file_id=ids["lone"],
            provider="other-provider", provider_type="openai_compatible", model="other-model", version="1",
        )
        decline_suggestion(config, suggestion_id=other_declined.id, catalog=catalog, sink=sink, stream=io.StringIO())
        spark_tag = next(t for t in catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG) if t.provider == "spark" and t.text == "beach")
        assert spark_tag.state == SUGGESTION_ACCEPTED
        spark_declined = next(t for t in catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG) if t.provider == "spark" and t.id != spark_tag.id)
        from photoflow.events import EventRequest, act
        act(config, catalog, EventRequest("word-remove", file_id=spark_declined.file_id, value=spark_declined.text))
        before = len([r for r in catalog.ai_suggestions() if r.provider == "spark" and r.state == SUGGESTION_SUGGESTED])

        stream = io.StringIO()
        fresh = refresh_suggestions(config, catalog=catalog, sink=sink, stream=stream, credentials=NoCredentialStore())
        refreshed = sink.of("suggest.refreshed")[-1]
        assert refreshed == {"deleted": before, "include_declined": False, "provider": "spark", "model": "fake-text", "via": "cli"}
        assert stream.getvalue().startswith(f"suggest refresh: {before} suggestion(s) of spark (fake-text) dropped; running again")
        assert fresh.requests == 3
        # The other provider's open rows and its decline are untouched; spark's decisions stand; spark asked again.
        assert catalog.ai_suggestion(other_tag.id).state == SUGGESTION_SUGGESTED
        assert catalog.ai_suggestion(other_album.id).state == SUGGESTION_SUGGESTED
        assert catalog.ai_suggestion(other_declined.id).state == SUGGESTION_DECLINED
        assert catalog.ai_suggestion(spark_tag.id).state == SUGGESTION_ACCEPTED
        assert catalog.ai_suggestion(spark_declined.id).state == SUGGESTION_DECLINED
        # With the declined included, only spark's decline is undone.
        fresh = refresh_suggestions(config, catalog=catalog, sink=sink, stream=io.StringIO(), include_declined=True, credentials=NoCredentialStore())
        assert catalog.ai_suggestion(other_declined.id).state == SUGGESTION_DECLINED
        assert catalog.ai_suggestion_by_key(spark_declined.key).state == SUGGESTION_ACCEPTED
        assert catalog.ai_suggestion(other_tag.id).state == SUGGESTION_SUGGESTED
        # With AI off there is no provider: the refresh drops only the unnamed candidates, nobody's rows.
        off = replace(config, ai=AiConfig(enabled=False))
        fresh = refresh_suggestions(off, catalog=catalog, sink=sink, stream=io.StringIO())
        assert sink.of("suggest.refreshed")[-1]["provider"] == "" and fresh.requests == 0
        assert catalog.ai_suggestion(other_tag.id).state == SUGGESTION_SUGGESTED
        assert any(r.provider == "spark" and r.state == SUGGESTION_ACCEPTED for r in catalog.ai_suggestions(kind=SUGGESTION_KIND_TAG))


def test_the_anthropic_shape_is_spoken_through_an_injected_opener(tmp_path: Path) -> None:
    calls: list[tuple[str, dict]] = []

    def opener(request, timeout):
        body = json.loads(request.data)
        calls.append((request.full_url, body))
        answer = _answer_for(body["messages"][0]["content"])
        return 200, {}, json.dumps({"content": [{"type": "text", "text": json.dumps(answer)}]}).encode()

    config, catalog, sink, ids = library(tmp_path, ai=AiConfig(enabled=True, preferred={"suggest": "claude"}))
    with catalog:
        profile = add_profile(ProfileSpec("claude", "anthropic", "claude-x", "", ("text",)), catalog=catalog, sink=sink)
        grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=sink)
        report = run_suggest(config, catalog=catalog, sink=sink, stream=io.StringIO(), credentials=NoCredentialStore(), opener=opener)
        assert report.events_named == 2 and report.requests == 2, "no captions, so no tags request"
        assert all(url == "https://api.anthropic.com/v1/messages" for url, _b in calls)
        assert calls[0][1]["max_tokens"] == 600 and calls[0][1]["messages"][0]["role"] == "user"


# ----------------------------------------------------------------------
# Accepting tags and albums; the search; the batch
# ----------------------------------------------------------------------


def _suggested(catalog: Catalog, ids: dict[str, int]):
    tag = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_TAG, key=f"tag:{ids['beach1']}:beach", text="beach", file_id=ids["beach1"], provider="spark", provider_type="openai_compatible", model="m", version="1", confidence=0.8)
    tag2 = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_TAG, key=f"tag:{ids['beach2']}:beach", text="beach", file_id=ids["beach2"], provider="spark", provider_type="openai_compatible", model="m", version="1")
    album = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_ALBUM, key="album:christmas 2019", text="Christmas 2019", members=[ids["xmas1"], ids["xmas2"], ids["xmas3"]], provider="spark", provider_type="openai_compatible", model="m", version="1", evidence={"months": ["2019-12"]})
    return tag, tag2, album


def test_accepting_a_tag_writes_the_row_and_the_search_the_filter_and_the_inspector_read_it(tmp_path: Path) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        tag, tag2, album = _suggested(catalog, ids)
        stream = io.StringIO()
        decided = accept_suggestion(config, suggestion_id=tag.id, catalog=catalog, sink=sink, stream=stream)
        assert decided.state == SUGGESTION_ACCEPTED and catalog.tags_of_file(ids["beach1"]) == ("beach",)
        assert sink.of("suggest.accepted")[-1]["written"] is True and "is tagged 'beach'" in stream.getvalue()
        assert catalog.file_tags() == {ids["beach1"]: ("beach",)} and catalog.tag_counts() == [("beach", 1)]
        # The same tag already on the file: accepted, said so, nothing doubled.
        catalog.add_tag(ids["beach2"], "beach")
        decided2 = accept_suggestion(config, suggestion_id=tag2.id, catalog=catalog, sink=sink, stream=stream)
        assert decided2.state == SUGGESTION_ACCEPTED and "(it already was)" in stream.getvalue() and catalog.tag_counts() == [("beach", 2)]

        index = build_browser(config, catalog)
        by_id = {it.file_id: it for it in index.items}
        assert by_id[ids["beach1"]].tags == ("beach",) and by_id[ids["xmas1"]].tags == () and index.tags == (("beach", 2),)
        narrowed = build_browser(config, catalog, BrowserFilter(tag="Beach"))
        assert {it.file_id for it in narrowed.items} == {ids["beach1"], ids["beach2"]} and narrowed.filter.chips() == (("tag", "Tag Beach"),)
        assert BrowserFilter(tag="beach").without("tag") == BrowserFilter() and "tag" in BrowserFilter.FIELDS
        # The search: a plain word matches a tag, with the reason.
        found = build_browser(config, catalog, BrowserFilter(query="beach pictures"))
        assert {it.file_id for it in found.items} == {ids["beach1"], ids["beach2"]} and all(it.reason == "PhotoFlow noticed 'beach'" for it in found.items)
        # The embedding text carries the tags, so the index sees a new tag as a change.
        assert "; beach;" in catalog_words(by_id[ids["beach1"]]) and "beach" not in catalog_words(by_id[ids["xmas1"]])
        lines = dict(build_inspector(config, catalog, ids["beach1"]).lines())
        assert lines["PhotoFlow noticed"] == "beach"
        # The console's --filter form knows the key.
        from photoflow.batch import file_ids_for_filter, parse_filter

        assert set(file_ids_for_filter(config, catalog, parse_filter("tag=beach"))) == {ids["beach1"], ids["beach2"]}

        # An album suggestion: one of the owner's albums with the members; accepting one of the same name adds to it.
        decided = accept_suggestion(config, suggestion_id=album.id, catalog=catalog, sink=sink, stream=stream)
        made = catalog.album_by_name("Christmas 2019", ALBUM_KIND_USER)
        assert made is not None and made.count == 3 and decided.applied_album_id == made.id
        assert sink.of("suggest.accepted")[-1]["created"] is True and sink.of("suggest.accepted")[-1]["added"] == 3
        more = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_ALBUM, key="album:xmas more", text="Christmas 2019", members=[ids["lone"]], provider="spark", model="m")
        accept_suggestion(config, suggestion_id=more.id, catalog=catalog, sink=sink, stream=stream)
        assert catalog.album_by_name("Christmas 2019", ALBUM_KIND_USER).count == 4 and sink.of("suggest.accepted")[-1]["created"] is False
        # A book year's name is refused like any album add.
        catalog.create_album("2019", "book_year")
        year = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_ALBUM, key="album:2019", text="2019", members=[ids["lone"]], provider="spark", model="m")
        with pytest.raises(SuggestError, match="is a book year"):
            accept_suggestion(config, suggestion_id=year.id, catalog=catalog, sink=sink, stream=stream)
        assert catalog.ai_suggestion(year.id).state == SUGGESTION_SUGGESTED
        with pytest.raises(SuggestError, match="no suggestion with id 999"):
            decline_suggestion(config, suggestion_id=999, catalog=catalog, sink=sink, stream=stream)

        # Two accepted events of one name: the second takes its start date.
        run(config, catalog, sink)
        events = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)
        for row in events:
            accept_suggestion(config, suggestion_id=row.id, catalog=catalog, sink=sink, stream=stream, name="Family day")
        names = sorted(a.name for a in catalog.albums(ALBUM_KIND_EVENT))
        assert names == sorted(["Family day", "Family day (2019-07-04)"]) or names == sorted(["Family day", "Family day (2019-12-25)"])
        # Forget never touches the accepted rows, the albums or the tags.
        assert forget_suggestions(catalog=catalog, sink=sink) == 1
        assert len(catalog.albums(ALBUM_KIND_EVENT)) == 2 and catalog.tag_counts() == [("beach", 2)]
        assert len(catalog.ai_suggestions(state=SUGGESTION_ACCEPTED)) == 6


def test_bulk_accept_and_decline_go_through_the_batch_with_suggestion_ids(tmp_path: Path) -> None:
    config, catalog, sink, ids = library(tmp_path)
    with catalog:
        run(config, catalog, sink)
        tag, tag2, album = _suggested(catalog, ids)
        events = catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT)
        named = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_EVENT, key=events[0].key, text="Named by a model", members=events[0].members, provider="spark", model="m")
        unnamed = events[1]
        decline_suggestion(config, suggestion_id=tag2.id, catalog=catalog, sink=sink, stream=io.StringIO())

        request = validate_request(ACTION_SUGGEST_ACCEPT, None, [tag.id, album.id, named.id, unnamed.id, tag2.id, 999, tag.id])
        assert request.label == "batch accept suggestions over 7 suggestions", "the label counts the ids as given; the report has six items"
        stream = io.StringIO()
        report = run_batch(config, request, catalog=catalog, sink=sink, stream=stream)
        outcomes = {item.file_id: (item.outcome, item.reason) for item in report.items}
        assert outcomes[tag.id][0] == OUTCOME_APPLIED and outcomes[album.id][0] == OUTCOME_APPLIED and outcomes[named.id][0] == OUTCOME_APPLIED
        assert outcomes[unnamed.id] == (OUTCOME_REFUSED, f"event suggestion {unnamed.id} has no name yet; accept it with --name, or run suggest with AI on to have one proposed")
        assert outcomes[tag2.id][0] == OUTCOME_REFUSED and "was declined on" in outcomes[tag2.id][1]
        assert outcomes[999] == (OUTCOME_REFUSED, "no suggestion with id 999")
        assert report.applied == 3 and report.refused == 3 and report.failed == 0 and report.status is RunStatus.INCOMPLETE
        assert len(report.items) == 6, "an id given twice is one item"
        assert report.refused_ids == (unnamed.id, tag2.id, 999)
        assert catalog.tags_of_file(ids["beach1"]) == ("beach",) and catalog.albums(ALBUM_KIND_EVENT)[0].name == "Named by a model"
        assert catalog.album_by_name("Christmas 2019", ALBUM_KIND_USER).count == 3
        audit = [f for f in sink.of("review.batch.item") if f["action"] == ACTION_SUGGEST_ACCEPT]
        assert len(audit) == 6 and {f["outcome"] for f in audit} == {OUTCOME_APPLIED, OUTCOME_REFUSED}
        assert sink.of("review.batch")[-1]["action"] == ACTION_SUGGEST_ACCEPT and sink.of("suggest.accepted")[-1]["via"] == "batch"
        assert stream.getvalue().startswith("batch accept suggestions over 7 suggestions: applied 3, refused 3, failed 0")

        # Rerun: the applied ones are already applied; a decline batch over the rest.
        rerun = run_batch(config, BatchRequest(ACTION_SUGGEST_ACCEPT, (tag.id, named.id)), catalog=catalog, sink=sink, stream=io.StringIO())
        assert [item.outcome for item in rerun.items] == [OUTCOME_ALREADY, OUTCOME_ALREADY] and rerun.ok
        declined = run_batch(config, BatchRequest(ACTION_SUGGEST_DECLINE, (unnamed.id, tag2.id)), catalog=catalog, sink=sink, stream=io.StringIO())
        assert [item.outcome for item in declined.items] == [OUTCOME_APPLIED, OUTCOME_ALREADY]
        assert catalog.ai_suggestion(unnamed.id).state == SUGGESTION_DECLINED
        with pytest.raises(BatchError, match="no suggestions selected"):
            validate_request(ACTION_SUGGEST_ACCEPT, None, [])
        with pytest.raises(BatchError, match="takes no value"):
            validate_request(ACTION_SUGGEST_ACCEPT, "A name", [1])


# ----------------------------------------------------------------------
# Config, schema, the facts upgrade
# ----------------------------------------------------------------------


def write_config(tmp_path: Path, extra: str = "") -> Path:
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
{extra}
[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{(tmp_path / 's').as_posix()}"
''',
        encoding="utf-8",
    )
    return path


def test_the_suggest_table_has_defaults_and_refuses_bad_values(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    assert config.suggest == SuggestConfig(event_gap_hours=4.0, event_distance_km=25.0, min_event_files=3)
    config = load_config(write_config(tmp_path, "[suggest]\nevent_gap_hours = 2\nevent_distance_km = 5.5\nmin_event_files = 2\n"))
    assert config.suggest == SuggestConfig(event_gap_hours=2.0, event_distance_km=5.5, min_event_files=2)
    config = load_config(write_config(tmp_path, '[ai]\nenabled = true\n[ai.tasks]\nsuggest = "spark"\n'))
    assert config.ai.preferred == {"suggest": "spark"}
    for table, message in (
        ("[suggest]\nevent_gap_hours = 0\n", "event_gap_hours must be a number of hours greater than 0"),
        ("[suggest]\nevent_gap_hours = true\n", "event_gap_hours must be a number"),
        ("[suggest]\nevent_distance_km = -1\n", "event_distance_km must be a number of kilometres greater than 0"),
        ("[suggest]\nmin_event_files = 0\n", "min_event_files must be a whole number, 1 or more"),
        ("[suggest]\nmin_event_files = 2.5\n", "min_event_files must be a whole number"),
        ("[suggest]\ngap = 4\n", "has no key 'gap'"),
    ):
        with pytest.raises(ConfigError, match=message):
            load_config(write_config(tmp_path, table))
    with pytest.raises(ConfigError, match=r"config \[suggest\] must be a table"):
        cli._suggest_config({"suggest": 4})
    # The shipped example carries the table and the task.
    example = (Path(__file__).resolve().parents[2] / "config" / "config.example.toml").read_text(encoding="utf-8")
    assert "[suggest]" in example and "event_gap_hours" in example and '# suggest = "spark"' in example


def test_v26_pending_tags_become_search_words_without_reinstating_declines(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as catalog:
        pending = catalog.record_ai_suggestion(kind="tag", key="tag:1:beach", text="beach", file_id=1)
        declined = catalog.record_ai_suggestion(kind="tag", key="tag:1:dog", text="dog", file_id=1)
        catalog.decide_ai_suggestion(declined.id, "declined")
        for table in ("event_days", "event_occasions", "event_settings", "event_undo"):
            catalog.conn.execute(f"DROP TABLE {table}")
        catalog.conn.execute("DELETE FROM schema_version WHERE version > 26")
        catalog.conn.execute("INSERT INTO schema_version (version) VALUES (26)")
    with Catalog(path) as migrated:
        assert migrated.schema_version == 27
        assert migrated.tags_of_file(1) == ("beach",)
        assert migrated.ai_suggestion(pending.id).state == "accepted"
        assert migrated.ai_suggestion(declined.id).state == "declined"
    assert path.with_name(path.name + ".bak-v26").exists()


def test_the_schema_has_the_new_tables_and_a_v15_catalog_is_migrated_with_a_backup(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"ai_suggestions", "ai_suggestion_members", "tags"} <= tables and catalog.schema_version == SCHEMA_VERSION >= 17
        assert ALBUM_KIND_EVENT == "event"
    raw = sqlite3.connect(tmp_path / "c.sqlite")
    for table in ("person_faces", "people", "faces", "face_scans", "ai_suggestions", "ai_suggestion_members", "tags", "comparisons", "comparison_results", "exports", "export_files", "export_exclusions"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version WHERE version > 15")
    raw.execute("INSERT INTO schema_version (version) VALUES (15)")
    raw.commit()
    raw.close()
    with Catalog(tmp_path / "c.sqlite") as catalog:
        assert catalog.schema_version == SCHEMA_VERSION and catalog.ai_suggestion_counts().open == 0
        # A decided row is never overwritten by a later record of the same key.
        row = catalog.record_ai_suggestion(kind="tag", key="tag:1:x", text="x", file_id=1, provider="a", model="m")
        catalog.decide_ai_suggestion(row.id, "accepted")
        same = catalog.record_ai_suggestion(kind="tag", key="tag:1:x", text="y", file_id=1, provider="b", model="n")
        assert same.id == row.id and same.text == "x" and same.provider == "a" and same.state == "accepted"
        # An open row is replaced by another model's text and provenance.
        open_row = catalog.record_ai_suggestion(kind="album", key="album:z", text="Z", members=[1, 2], provider="a", model="m")
        replaced = catalog.record_ai_suggestion(kind="album", key="album:z", text="Zed", members=[2, 3], provider="b", model="n", confidence=0.4)
        assert replaced.id == open_row.id and replaced.text == "Zed" and replaced.model == "n" and replaced.members == (2, 3) and replaced.confidence == 0.4
        assert catalog.delete_ai_suggestions(["accepted"]) == 0, "accepted rows are never deleted"
        with pytest.raises(ValueError):
            catalog.record_ai_suggestion(kind="person", key="k", text="t")
    assert (tmp_path / "c.sqlite.bak-v15").exists()


def test_a_facts_sidecar_from_before_slice_20_is_upgraded_once_from_the_bytes(tmp_path: Path) -> None:
    config, catalog, sink, ids = library(tmp_path, suggest=SuggestConfig(min_event_files=1))
    with catalog:
        data = jpeg_bytes(tiff_bytes(datetime_original="2021:05:01 10:00:00", make="Apple", gps=True))
        old = placed(catalog, config, "IMG_0300.JPG", "2021-05-01T10:00:00", data=data, facts=False)
        copy = catalog.copy_by_id(old)
        cache = ThumbnailCache(thumbnails_root_for(config))
        cache.write_facts(old, copy.sha256, CachedFacts(container="jpeg", has_gps=True, gps_read=False))
        assert cache.facts(old, copy.sha256).latitude is None
        run(config, catalog, sink)
        upgraded = cache.facts(old, copy.sha256)
        assert upgraded.gps_read and upgraded.latitude == pytest.approx(41.875) and upgraded.longitude == pytest.approx(-41.875)
        assert sink.of("suggest.facts_upgraded") == [{"files": 1}]
        row = next(r for r in catalog.ai_suggestions(kind=SUGGESTION_KIND_EVENT) if old in r.members)
        assert row.evidence["location"] == "41.88N 41.88W" and row.evidence["positioned"] == 1
        run(config, catalog, sink)
        assert len(sink.of("suggest.facts_upgraded")) == 1, "once"


# ----------------------------------------------------------------------
# The console
# ----------------------------------------------------------------------


def test_every_console_form_through_main(tmp_path: Path, server: FakeTextServer) -> None:
    config_path = write_config(tmp_path, "[suggest]\nmin_event_files = 2\n")
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        a = placed(catalog, config, "IMG_0001.JPG", "2019-07-04T14:00:00", position=CHICAGO)
        b = placed(catalog, config, "IMG_0002.JPG", "2019-07-04T14:30:00", position=CHICAGO)
        c = placed(catalog, config, "IMG_0101.JPG", "2019-12-25T08:00:00")
        d = placed(catalog, config, "IMG_0102.JPG", "2019-12-25T08:05:00")
        for file_id, caption in ((a, "a beach"), (b, "a lake"), (c, "a tree"), (d, "presents")):
            copy = catalog.copy_by_id(file_id)
            catalog.record_ai_caption(file_id, sha256=copy.sha256, caption=caption, provider="v", provider_type="openai_compatible", model="llava", version="1")

    def run_cli(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        code = main(["--config", str(config_path), *argv], stream=stream)
        return code, stream.getvalue()

    # AI off.
    code, text = run_cli("suggest", "list")
    assert code == 0 and text.strip() == "no suggestions; photoflow suggest run makes the event candidates (and, with AI on, names, tags and albums)"
    code, text = run_cli("suggest", "run")
    assert code == 0 and text.startswith("suggest: ok; 2 event candidate(s) from time and place (2 new, 0 kept, 0 dropped), 0 named") and "AI is off" in text
    code, text = run_cli("suggest", "list", "--kind", "event")
    lines = text.strip().splitlines()
    assert len(lines) == 2 and all("event  suggested  (unnamed; give a name to accept): 2 file(s)" in line and "[time and place," in line for line in lines)
    first, second = (int(line.split()[0]) for line in lines)
    code, text = run_cli("suggest", "accept", str(first))
    assert code == 3 and "has no name yet" in text
    code, text = run_cli("suggest", "accept", str(first), str(second), "--name", "Two")
    assert code == 1 and "--name names one suggestion" in text
    code, text = run_cli("suggest", "accept", str(first), "--name", "Christmas morning")
    assert code == 0 and "is now album" in text and "'Christmas morning'" in text
    code, text = run_cli("albums", "list")
    assert code == 0 and "Christmas morning" in text and "(event)" in text
    code, text = run_cli("suggest", "decline", str(second))
    assert code == 0 and "will not be suggested again" in text
    code, text = run_cli("suggest", "decline", str(second), "999")
    assert code == 3 and "was declined on" in text and "no suggestion with id 999" in text
    code, text = run_cli("suggest", "list", "--state", "accepted")
    assert code == 0 and len(text.strip().splitlines()) == 1 and "accepted   Christmas morning:" in text
    code, text = run_cli("suggest", "run")
    assert code == 0 and "2 event candidate(s) from time and place (0 new, 2 kept, 0 dropped)" in text
    code, text = run_cli("suggest", "forget")
    assert code == 0 and "forgot 0 open suggestion(s)" in text
    code, text = run_cli("suggest", "refresh")
    assert code == 0 and text.startswith("suggest refresh: 0 suggestion(s) dropped; running again") and "0 new, 2 kept" in text
    code, text = run_cli("suggest", "refresh", "--declined")
    assert code == 0 and "1 suggestion(s) dropped, declined included" in text and "1 new, 1 kept" in text
    code, text = run_cli("search", "christmas morning")
    assert code == 0 and f"id {c}" in text and f"id {d}" in text and f"id {a}" not in text
    code, text = run_cli("review", "set", "--ids", "1", "--date", "2020-01-01")  # another command still works beside the new one
    assert code in (0, 3)

    # AI on with a local text profile: names, tags and albums; accept a tag; search finds it.
    config_path = write_config(tmp_path, "[suggest]\nmin_event_files = 2\n[ai]\nenabled = true\n")
    code, text = run_cli("ai", "add", "spark", "--type", "openai_compatible", "--model", "fake-text", "--base-url", server.base_url, "--capabilities", "text")
    assert code == 0, text
    code, text = run_cli("ai", "status")
    assert code == 0 and "task suggest: spark (local)" in text
    code, text = run_cli("suggest", "run")
    assert code == 0, text
    assert "1 named, 20 tag(s) over 4 photo(s), 2 album(s) suggested; 3 request(s), 0 failed, 0 refused by the gate; by spark (fake-text)" in text
    code, text = run_cli("suggest", "list", "--kind", "tag", "--state", "accepted")
    tag_lines = text.strip().splitlines()
    assert len(tag_lines) == 20 and all("[spark (fake-text)," in line for line in tag_lines)
    beach_tag = next(int(line.split()[0]) for line in tag_lines if f"'beach' on file {a}" in line)
    code, text = run_cli("suggest", "accept", str(beach_tag))
    assert code == 3 and "already accepted" in text
    code, text = run_cli("search", "beach")
    assert code == 0 and f"id {a}" in text and "[PhotoFlow noticed 'beach']" in text
    code, text = run_cli("suggest", "list", "--kind", "album")
    assert code == 0 and "Beach trips: 4 file(s) from" in text and "0.70" in text
    audit = [json.loads(line) for line in (tmp_path / "logs" / "photoflow.jsonl").read_text().splitlines()]
    events = [r["event"] for r in audit]
    for wanted in ("suggest.started", "suggest.item", "suggest.finished", "suggest.accepted", "suggest.declined", "suggest.refreshed", "suggest.forgotten", "ai.authorize", "album.created"):
        assert wanted in events, wanted
    assert all(r["outcome"] == "allowed" for r in audit if r["event"] == "ai.authorize")
    assert not any("IMG_0001" in json.dumps(body) for _m, _p, body in server.requests), "no file name was sent"
