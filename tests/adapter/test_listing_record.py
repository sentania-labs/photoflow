"""What iCloud said about a library is recorded next to what PhotoFlow read (recording only).

Offline: a stubbed service answers the readiness question, the count query and the pages.
Nothing here asserts how a listing is judged complete or partial; that did not change.
"""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_indexing_check import MISSING_INDEX, _Service as _CheckService, _state

from photoflow.cli import AccountRef as ConfigAccount, Config, PeriodConfig
from photoflow.help_report import build_report, listing_summaries
from photoflow.icloud.adapter import AccountRef, ICloudAdapter, _UpstreamSource, _import_upstream
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.reasons import Reason
from photoflow.period import resolve_period

PERIOD = resolve_period("2025-04", timezone="America/New_York")


class Sink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, event: str, fields: Any) -> None:
        self.events.append((event, dict(fields)))

    def of(self, name: str) -> list[dict[str, Any]]:
        return [fields for event, fields in self.events if event == name]


def _adapter(sink: Sink) -> ICloudAdapter:
    return ICloudAdapter(AccountRef("Nora", "nora@example.invalid", Path("/nonexistent")), sink)


class _Page:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = records

    def json(self) -> dict[str, Any]:
        return {"records": self._records}


def _master(name: str) -> dict[str, Any]:
    return {"recordType": "CPLMaster", "recordName": name, "fields": {}}


def _asset(name: str, master: str) -> dict[str, Any]:
    return {"recordType": "CPLAsset", "recordName": name, "fields": {"masterRef": {"value": {"recordName": master}}}}


class _CountSession:
    def __init__(self, count: int | Exception) -> None:
        self.count = count

    def post(self, url: str, data: str = "", headers: Any = None) -> Any:
        if isinstance(self.count, Exception):
            raise self.count
        payload = {"batch": [{"records": [{"fields": {"itemCount": {"value": self.count}}}]}]}
        return type("R", (), {"json": lambda _self: payload})()


class _WalkService:
    """A library whose pages are canned, whose count query answers `count`, and whose check said `answers`."""

    def __init__(self, pages: list[list[dict[str, Any]]], count: int | Exception, answers: list[dict[str, Any]]) -> None:
        _import_upstream()
        photos = importlib.import_module("pyicloud_ipd.services.photos")
        album = photos.PhotoAlbum({}, _CountSession(count), "https://example.invalid", "All", "l", "CPLAssetByAssetDateWithoutHiddenOrDeleted")
        remaining = list(pages)
        album.photos_request = lambda: _Page(remaining.pop(0) if remaining else [])
        self.photos = type("Photos", (), {"all": album})()
        self._photos = type("Library", (), {"indexing_answers": answers})()
        self.session_data: dict[str, str] = {}


def _answers() -> list[dict[str, Any]]:
    return [
        {"attempt": 1, "state": "RUNNING", "kind": None, "at": "2026-11-28T19:22:01+00:00"},
        {"attempt": 2, "state": "FAILED", "kind": "failed_missing_index", "at": "2026-11-28T19:22:05+00:00"},
    ]


def _walk(source: _UpstreamSource) -> tuple[Sink, list[Any]]:
    sink = Sink()
    source.set_timing_sink(lambda event, fields: sink.emit(event, fields))
    return sink, list(source.iter_records())


# -- the real source -----------------------------------------------------------------------------


def test_the_source_records_each_answer_the_total_and_what_it_skipped() -> None:
    pages = [[_master("m1"), _master("m2"), _asset("a1", "m1"), _asset("a2", "m1"), _asset("a3", "m2"), _asset("a4", "gone")]]
    source = _UpstreamSource(_WalkService(pages, 55790, _answers()))
    sink, walked = _walk(source)

    assert [m["recordName"] for m, _ in walked] == ["m1", "m2"]
    answers = sink.of("provider.indexing_answer")
    assert [(a["attempt"], a["state"]) for a in answers] == [(1, "RUNNING"), (2, "FAILED")]
    assert answers[1]["kind"] == "failed_missing_index" and answers[0]["at"] == "2026-11-28T19:22:01+00:00"
    assert sink.of("provider.library_count") == [
        {"count_kind": "CPLAssetByAssetDateWithoutHiddenOrDeleted", "ok": True, "server_count": 55790}
    ]
    facts = source.listing_facts()
    assert facts["server_count"] == 55790 and facts["walked"] == 4
    assert facts["skipped_same_master"] == 1 and facts["skipped_master_missing"] == 1
    assert facts["pages"] == 2 and len(walked) + 1 + 1 == facts["walked"]


def test_the_source_remembers_each_position_and_only_a_digest_of_the_sync_token() -> None:
    first = [_master("m1"), _master("m2"), _asset("a1", "m1"), _asset("a2", "m2")]
    service = _WalkService([first], 2, [])
    answers = [
        {"records": first, "syncToken": "SECRET-TOKEN-ONE"},
        {"records": [], "syncToken": "SECRET-TOKEN-TWO"},
    ]
    service.photos.all.photos_request = lambda: type("R", (), {"json": lambda _s, body=answers.pop(0): body})()
    source = _UpstreamSource(service)
    seen = []
    for master, asset in source.iter_records():
        seen.append((source.last_position, master["recordName"]))

    assert seen == [(("m1", 0, "a1"), "m1"), (("m2", 1, "a2"), "m2")]
    facts = source.listing_facts()
    assert (facts["first_rank"], facts["last_rank"]) == (0, 1)
    started, ended = source.sync_token_digests()
    assert started and ended and started != ended
    assert "SECRET" not in json.dumps([facts, started, ended])


def test_a_count_that_cannot_be_asked_is_recorded_by_family_and_the_walk_goes_on() -> None:
    boom = ConnectionError("Max retries exceeded with url: https://p12-ckdatabasews.icloud.com/x?token=SECRET")
    boom.response = type("Response", (), {"status_code": 503})()  # type: ignore[attr-defined]
    source = _UpstreamSource(_WalkService([[_master("m1"), _asset("a1", "m1")]], boom, []))
    sink, walked = _walk(source)

    assert len(walked) == 1
    [count] = sink.of("provider.library_count")
    assert count["ok"] is False and count["error_family"] == "ConnectionError"
    assert count["http_status"] == 503
    assert "SECRET" not in json.dumps(count) and "icloud.com" not in json.dumps(count) and "error" not in count
    assert source.listing_facts()["server_count"] is None


def test_every_answer_is_recorded_even_when_the_check_ends_the_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    _import_upstream()
    photos = importlib.import_module("pyicloud_ipd.services.photos")
    monkeypatch.setattr(photos.time, "sleep", lambda _s: None)
    source = _UpstreamSource(_CheckService(photos, [_state("RUNNING"), _state("FAILED", MISSING_INDEX), _state("RUNNING")]))
    sink = Sink()
    source.set_timing_sink(lambda event, fields: sink.emit(event, fields))
    with pytest.raises(Exception):
        next(source.iter_records())

    answers = sink.of("provider.indexing_answer")
    assert len(answers) == photos.INDEXING_STATE_ATTEMPTS
    assert [a["state"] for a in answers[:3]] == ["RUNNING", "FAILED", "RUNNING"]
    assert answers[1]["kind"] == "failed_missing_index" and all(a["at"] for a in answers)
    assert source.listing_facts()["last_request"] == "readiness_check"


def test_an_answer_that_finishes_is_recorded_too() -> None:
    _import_upstream()
    photos = importlib.import_module("pyicloud_ipd.services.photos")
    service = _CheckService(photos, [_state("FINISHED")])
    library = service.photos
    assert [(a["attempt"], a["state"]) for a in library.indexing_answers] == [(1, "FINISHED")]


# -- the adapter's one record per listing -----------------------------------------------------------


def _pairs(*ids: str) -> list[Any]:
    return [make_record_pair(i, asset_date=datetime(2025, 4, 12, tzinfo=UTC), url=f"https://example.invalid/{i}", byte_size=5) for i in ids]


def test_a_listing_that_reached_the_end_says_so_with_the_totals_side_by_side() -> None:
    sink = Sink()
    answers = [{"attempt": 1, "state": "RUNNING", "kind": None, "at": "t"}]
    source = FakeSource(_pairs("A", "B"), server_count=3, indexing_answers=answers)
    result = _adapter(sink).enumerate_period(source, PERIOD)

    [summary] = sink.of("enumeration.listing_summary")
    assert summary["account"] == "Nora" and summary["read"] == 2 and summary["server_count"] == 3
    assert summary["ended"] == "reached_end" and summary["walked"] == 2
    assert sink.of("provider.library_count")[0]["server_count"] == 3
    assert sink.of("provider.indexing_answer")[0]["state"] == "RUNNING"
    assert result.complete is True, "recording only: the verdict is untouched"


def test_a_listing_that_stopped_on_an_error_says_which_request_and_how_far() -> None:
    sink = Sink()
    source = FakeSource(_pairs("A", "B", "C"), fail_after=2, failure=ConnectionError("down"), server_count=9)
    result = _adapter(sink).enumerate_period(source, PERIOD)

    [summary] = sink.of("enumeration.listing_summary")
    assert summary["ended"] == "stopped_on_error" and summary["read"] == 2
    assert isinstance(summary["exception_family"], str)
    assert summary["failed_request"] == "page" and summary["server_count"] == 9
    assert result.complete is False and result.reason is not Reason.SELECTED


def test_a_count_that_failed_is_in_the_summary_as_a_failure_not_a_zero() -> None:
    sink = Sink()
    source = FakeSource(_pairs("A"), server_count_failure=TimeoutError("slow"))
    _adapter(sink).enumerate_period(source, PERIOD)
    [summary] = sink.of("enumeration.listing_summary")
    assert summary["server_count"] is None and summary["server_count_error_family"] == "TimeoutError"
    assert sink.of("provider.library_count")[0]["ok"] is False


def test_a_source_that_records_nothing_still_gets_a_summary() -> None:
    sink = Sink()

    class Bare:
        def iter_records(self) -> Any:
            return iter(_pairs("A"))

    _adapter(sink).enumerate_period(Bare(), PERIOD)
    [summary] = sink.of("enumeration.listing_summary")
    assert summary["read"] == 1 and summary["ended"] == "reached_end"


# -- the help report -----------------------------------------------------------------------------


def _config(tmp_path: Path) -> Config:
    return Config(
        accounts=(ConfigAccount("Nora", "nora.smith@example.invalid", tmp_path / "sessions" / "Nora"),),
        period=PeriodConfig("America/Chicago", 4, 1, "last-month"),
        staging_root=tmp_path / "waiting",
        catalog_path=tmp_path / "records.sqlite",
        audit_log_dir=tmp_path / "logs",
        library_root=tmp_path / "photos",
    )


def _log(config: Config, events: list[dict[str, Any]]) -> None:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    (config.audit_log_dir / "photoflow.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


def test_the_help_report_puts_iclouds_total_beside_what_was_read(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _log(config, [
        {"event": "sync.started"},
        {"event": "provider.indexing_answer", "account": "Nora", "attempt": 1, "state": "RUNNING", "kind": None, "at": "2026-11-28T19:22:01+00:00"},
        {"event": "provider.indexing_answer", "account": "Nora", "attempt": 2, "state": "FAILED", "kind": "failed_missing_index", "at": "2026-11-28T19:22:05+00:00"},
        {"event": "provider.library_count", "account": "Nora", "ok": True, "server_count": 55790},
        {"event": "enumeration.listing_summary", "account": "Nora", "read": 55772, "server_count": 55790, "skipped_same_master": 12,
         "skipped_master_missing": 2, "pages": 558, "ended": "reached_end"},
        {"event": "sync.finished"},
    ])
    text = build_report(config, version="1", now=datetime(2026, 11, 28, 12, 0))
    section = text.split("What iCloud said about each library")[1].split("Photos that did not come down")[0]
    assert "iCloud's own total: 55,790" in section and "PhotoFlow read: 55,772" in section
    assert "12 extra copies" in section and "2 with no original" in section
    assert "iCloud's total minus that: +4" in section
    assert "it reached the end, after 558 page(s)" in section
    assert "asked 2 time(s): RUNNING x1, FAILED x1" in section and "#2 2026-11-28T19:22:05+00:00 UTC: FAILED (failed_missing_index)" in section


def test_the_help_report_names_a_failed_count_and_a_walk_that_stopped(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _log(config, [
        {"event": "sync.started"},
        {"event": "provider.library_count", "account": "Nora", "ok": False, "error_family": "ConnectionError", "http_status": 503},
        {"event": "enumeration.listing_summary", "account": "Nora", "read": 5698, "server_count": None, "skipped_same_master": 0,
         "skipped_master_missing": 0, "pages": 58, "ended": "stopped_on_error", "exception_family": "PyiCloudConnectionErrorException",
         "failed_request": "page"},
        {"event": "sync.finished"},
    ])
    section = "\n".join(listing_summaries(config))
    assert "could not be asked (ConnectionError, HTTP 503)" in section
    assert "stopped on an error (PyiCloudConnectionErrorException) during the page request, after 5,698 photos and 58 page(s)" in section
    assert "no answers recorded" in section


def test_the_help_report_copes_with_a_log_that_has_none_of_it(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _log(config, [{"event": "sync.started"}, {"event": "sync.finished"}])
    assert "nothing was recorded" in "\n".join(listing_summaries(config))


# -- no provider text reaches the audit log or the help report the documented contract --------------------------


def test_no_provider_or_exception_text_reaches_the_audit_events_or_the_help_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "nora.smith@example.invalid token=SECRET https://p12-ckdatabasews.icloud.com/x"
    _import_upstream()
    photos = importlib.import_module("pyicloud_ipd.services.photos")
    monkeypatch.setattr(photos.time, "sleep", lambda _s: None)
    answers = [_state("RUNNING"), _state("FAILED", secret), _state(secret, secret)]
    answers += [_state("RUNNING")] * (photos.INDEXING_STATE_ATTEMPTS - len(answers))
    check_sink = Sink()
    check_source = _UpstreamSource(_CheckService(photos, answers))
    check_source.set_timing_sink(lambda event, fields: check_sink.emit(event, fields))
    with pytest.raises(Exception):
        next(check_source.iter_records())

    class Boom(Exception):
        pass

    boom = Boom(secret)
    boom.response = type("Response", (), {"status_code": 429})()  # type: ignore[attr-defined]
    count_sink, _ = _walk(_UpstreamSource(_WalkService([[_master("m1")]], boom, [])))

    events = check_sink.of("provider.indexing_answer") + count_sink.of("provider.library_count")
    assert [a["state"] for a in check_sink.of("provider.indexing_answer")[:3]] == ["RUNNING", "FAILED", "other"]
    assert [a["kind"] for a in check_sink.of("provider.indexing_answer")[:3]] == [None, None, None]
    assert count_sink.of("provider.library_count")[0]["error_family"] == "other"
    assert count_sink.of("provider.library_count")[0]["http_status"] == 429
    for name in ("SECRET", "example.invalid", "icloud.com", "nora.smith"):
        assert name not in json.dumps(events)

    config = _config(tmp_path)
    logged = [{"event": "provider.indexing_answer", "account": "Nora", **a} for a in check_sink.of("provider.indexing_answer")]
    logged += [{"event": "provider.library_count", "account": "Nora", **c} for c in count_sink.of("provider.library_count")]
    _log(config, [{"event": "sync.started"}, *logged, {"event": "sync.finished"}])
    text = build_report(config, version="1", now=datetime(2026, 11, 28, 12, 0))
    for name in ("SECRET", "nora.smith", "icloud.com"):
        assert name not in text
    assert "could not be asked (other, HTTP 429)" in text
