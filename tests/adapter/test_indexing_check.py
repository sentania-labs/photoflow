"""iCloud's readiness check, seen through the vendored library and photoflow's seam.

Offline: a stub session answers the CloudKit queries the library makes when it is
built (`CheckIndexingState`, `zones/list`), so the real vendored code runs.

What is pinned here:
* the four things that print as one refusal stay apart in the audit trail;
* a library that moved to `PrimarySync1` is found;
* a check that keeps saying RUNNING, or FAILED on a missing index, no longer stops a
  download walk, and is flagged so the walk cannot claim anything;
* every other answer, and every walk nobody opted in, still stops.
"""

from __future__ import annotations

import importlib
import json
from typing import Any

import pytest

from photoflow.icloud.adapter import _import_upstream, _UpstreamSource
from photoflow.icloud.reasons import (
    Reason,
    message_for,
    reason_for_exception,
    refusal_kind,
)

MISSING_INDEX = "CKCloudDBException:No index with requested name: CPLContainerRelationNotHiddenOrDeletedByAddedDate"


@pytest.fixture
def photos_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    _import_upstream()
    module = importlib.import_module("pyicloud_ipd.services.photos")
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return module


def _state(value: str, error: str | None = None, record_type: str = "CheckIndexingState") -> dict[str, Any]:
    fields: dict[str, Any] = {"state": {"value": value}}
    if error is not None:
        fields["error"] = {"value": error}
    return {"records": [{"recordType": record_type, "fields": fields}]}


class _Reply:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _Session:
    """Answers `CheckIndexingState` from a script, one answer per call (the last one repeats)."""

    def __init__(self, answers: list[Any], zones: list[str] | None = None) -> None:
        self.answers = list(answers)
        self.zones = zones or ["PrimarySync"]
        self.indexing_calls: list[str] = []

    def post(self, url: str, data: str = "", headers: Any = None) -> _Reply:
        if url.split("?")[0].endswith("/zones/list"):
            return _Reply({"zones": [{"zoneID": {"zoneName": name}} for name in self.zones]})
        body = json.loads(data) if data else {}
        if body.get("query", {}).get("recordType") != "CheckIndexingState":
            return _Reply({"records": []})  # any photo page: the library is empty
        zone = body["zoneID"]["zoneName"]
        self.indexing_calls.append(zone)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict) and answer.get("zone_only") and zone != answer["zone_only"]:
            raise _not_activated("ZONE_NOT_FOUND")
        return _Reply(answer["payload"] if isinstance(answer, dict) and "payload" in answer else answer)


def _not_activated(code: str | None) -> Exception:
    # By name, not by import statement: only the adapter module may import the vendored packages.
    _import_upstream()
    exceptions = importlib.import_module("pyicloud_ipd.exceptions")
    return exceptions.PyiCloudServiceNotActivatedException("setup is not complete", code)


def _service(photos_module: Any, session: _Session, *, ignore: bool) -> Any:
    return photos_module.PhotosService("https://example.invalid", session, {}, ignore_indexing_state=ignore)


# -- (a) the conditions stay apart ----------------------------------------------------------------


def test_the_four_conditions_behind_one_refusal_are_told_apart_in_the_log(photos_module: Any) -> None:
    kinds = {
        "indexing": refusal_kind(_not_activated(None)),
        "zone": refusal_kind(_not_activated("ZONE_NOT_FOUND")),
        "sign_in": refusal_kind(_not_activated("AUTHENTICATION_FAILED")),
        "service": refusal_kind(_not_activated("ckdatabasews")),
        "other": refusal_kind(_not_activated("SOMETHING_ELSE")),
    }
    assert kinds == {
        "indexing": "indexing_check",
        "zone": "zone_not_found",
        "sign_in": "sign_in_refused",
        "service": "no_photos_service",
        "other": "other",
    }
    assert refusal_kind(RuntimeError("x")) is None


def test_the_kind_is_a_fixed_word_never_the_providers_text() -> None:
    exc = _not_activated("a code with https://example.invalid/secret?token=abc")
    assert refusal_kind(exc) == "other"


def test_a_refusal_at_the_first_photo_request_is_logged_with_its_kind(photos_module: Any) -> None:
    from photoflow.icloud.adapter import AccountRef, ICloudAdapter
    from pathlib import Path

    events: list[tuple[str, dict[str, object]]] = []

    class Sink:
        def emit(self, event: str, fields: Any) -> None:
            events.append((event, dict(fields)))

    class Refusing:
        def iter_records(self) -> Any:
            raise _not_activated("ZONE_NOT_FOUND")
            yield  # pragma: no cover

    from photoflow.period import resolve_period

    adapter = ICloudAdapter(AccountRef("Nora", "nora@example.invalid", Path("/nonexistent")), Sink())
    result = adapter.enumerate_period(Refusing(), resolve_period("2025-04", timezone="America/New_York"))
    assert result.complete is False and result.reason is Reason.PROVIDER_NOT_ACTIVATED
    [(name, fields)] = [e for e in events if e[0] == "enumeration.incomplete"]
    assert fields["refusal_kind"] == "zone_not_found" and fields["reason"] == "provider_not_activated"
    assert "setup" not in str(fields)


# -- (b) the library that moved --------------------------------------------------------------------


def test_a_library_that_moved_to_primarysync1_is_found_instead_of_refused(photos_module: Any) -> None:
    finished = _state("FINISHED")
    session = _Session([{"payload": finished, "zone_only": "PrimarySync1"}], zones=["PrimarySync1", "SharedCollection-1"])
    service = _service(photos_module, session, ignore=False)
    assert service.zone_id == {"zoneName": "PrimarySync1"}
    assert session.indexing_calls == ["PrimarySync", "PrimarySync1"]


# -- (c) RUNNING or FAILED after the retry does not stop a walk that opted in ----------------------


def test_a_check_that_keeps_saying_running_stops_a_walk_nobody_opted_in(photos_module: Any) -> None:
    session = _Session([_state("RUNNING")])
    with pytest.raises(Exception) as caught:
        _service(photos_module, session, ignore=False)
    assert reason_for_exception(caught.value) is Reason.PROVIDER_NOT_ACTIVATED
    assert refusal_kind(caught.value) == "indexing_check"
    assert len(session.indexing_calls) == photos_module.INDEXING_STATE_ATTEMPTS


def test_a_check_that_keeps_saying_running_lets_an_opted_in_walk_go_ahead_flagged_as_partial(photos_module: Any) -> None:
    session = _Session([_state("RUNNING")])
    service = _service(photos_module, session, ignore=True)
    assert len(session.indexing_calls) == photos_module.INDEXING_STATE_ATTEMPTS, "the existing retry still runs first"
    assert service.indexing_state_ignored is True


def test_failed_on_a_missing_index_lets_an_opted_in_walk_go_ahead_flagged(photos_module: Any) -> None:
    session = _Session([_state("FAILED", MISSING_INDEX), _state("RUNNING")])
    service = _service(photos_module, session, ignore=True)
    assert service.indexing_check_failed_on_missing_index is True and service.indexing_state_ignored is True


def test_failed_on_anything_else_still_stops_even_when_opted_in(photos_module: Any) -> None:
    for answer in (
        _state("FAILED", "CKCloudDBException:Something else entirely"),
        _state("FAILED"),
        _state("RUNNING", record_type="Other"),
        _state("PENDING"),
    ):
        with pytest.raises(Exception) as caught:
            _service(photos_module, _Session([answer]), ignore=True)
        assert reason_for_exception(caught.value) is Reason.PROVIDER_NOT_ACTIVATED


def test_a_check_that_finishes_on_a_later_try_is_not_flagged(photos_module: Any) -> None:
    session = _Session([_state("RUNNING"), _state("RUNNING"), _state("FINISHED")])
    service = _service(photos_module, session, ignore=True)
    assert service.indexing_state_ignored is False and service.indexing_check_failed_on_missing_index is False
    assert session.indexing_calls == ["PrimarySync"] * 3


# -- the seam: only a walk that asks gets the option, and it reports what happened -------------------


class _Service:
    """Just enough of the upstream service for `_UpstreamSource`."""

    def __init__(self, photos_module: Any, answers: list[Any]) -> None:
        self.session_data: dict[str, str] = {}
        self.ignore_indexing_state = False
        self._photos: Any = None
        self._answers = answers
        self._module = photos_module

    @property
    def photos(self) -> Any:
        if self._photos is None:
            self._photos = _service(self._module, _Session(self._answers), ignore=self.ignore_indexing_state)
        return self._photos


def test_a_source_nobody_opted_in_is_refused_exactly_as_before(photos_module: Any) -> None:
    source = _UpstreamSource(_Service(photos_module, [_state("RUNNING")]))
    with pytest.raises(Exception) as caught:
        next(source.iter_records())
    assert reason_for_exception(caught.value) is Reason.PROVIDER_NOT_ACTIVATED
    assert source.listing_may_be_partial is False


def test_an_opted_in_source_reports_that_its_list_may_be_partial_and_which_answer_it_saw(photos_module: Any) -> None:
    source = _UpstreamSource(_Service(photos_module, [_state("RUNNING")]))
    source.accept_partial_listing = True
    assert list(source.iter_records()) == []
    assert source.listing_may_be_partial is True and source.indexing_note == "running"


def test_a_missing_index_is_reported_as_its_own_answer(photos_module: Any) -> None:
    source = _UpstreamSource(_Service(photos_module, [_state("FAILED", MISSING_INDEX)]))
    source.accept_partial_listing = True
    assert list(source.iter_records()) == []
    assert source.listing_may_be_partial is True and source.indexing_note == "failed_missing_index"


def test_a_source_whose_check_passed_reports_a_complete_list(photos_module: Any) -> None:
    source = _UpstreamSource(_Service(photos_module, [_state("FINISHED")]))
    source.accept_partial_listing = True
    assert list(source.iter_records()) == []
    assert source.listing_may_be_partial is False and source.indexing_note == ""


def test_the_reason_text_says_what_happened_and_never_that_the_library_is_still_being_prepared() -> None:
    for reason in (Reason.PROVIDER_NOT_ACTIVATED, Reason.PROVIDER_PARTIAL_LISTING):
        text = message_for(reason)
        assert "finished indexing" not in text and "\u2014" not in text
    assert message_for(Reason.PROVIDER_PARTIAL_LISTING).startswith("iCloud would only give a partial list")
