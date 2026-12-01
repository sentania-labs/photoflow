"""A walk iCloud would only partly list: it downloads what it can and claims nothing.

iCloud's readiness check can keep saying "not ready" for a library its own website
lists fine. The download goes ahead anyway, and because the list may be short, the
run must (1) never mark any photo "gone from iCloud" and (2) never record the period
as covered, so the next run looks at the same period again. PhotoFlow never deletes
from iCloud, so these two records are the only exposure, and both are pinned here.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from test_cli import CONFIG_TEMPLATE, MemoryIndex, RecordingSink, _catalog, _payloads, _records, in_april, run

from photoflow.cli import load_config
from photoflow.coverage import CoverageRecord
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.reasons import Reason, message_for


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return load_config(path)


def _partial(*ids: str) -> FakeSource:
    return FakeSource(_records(*ids), payloads=_payloads(*ids), partial_listing=True)


def test_the_photos_it_could_list_are_still_downloaded(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    report, _ = run(config, _partial("A", "B"), sink, index)
    assert report.downloaded == 2 and report.failed == 0
    assert sorted(copy.asset_id for copy in index.copies) == ["A", "B"]


def test_the_run_is_incomplete_and_says_in_plain_words_that_the_list_was_partial(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    report, output = run(config, _partial("A"), sink, index)
    assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
    assert report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)
    assert "got what it could" in report.message
    [event] = sink.of("enumeration.partial_listing")
    assert event["reason"] == "provider_partial_listing" and event["indexing"] == "running" and event["observed"] == 1
    assert sink.of("enumeration.coverage")[0]["complete"] is False


def test_a_partial_walk_never_marks_a_photo_gone_from_icloud(config) -> None:
    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        # iCloud's list this time is short: B is missing from it, which does not mean B is gone.
        report, _ = run(config, _partial("A"), sink, catalog)
        assert report.status is RunStatus.INCOMPLETE and report.walk_complete is False
        assert report.inventory_gone == 0
        assert all(row["gone_at"] is None for row in catalog.inventory_for("primary"))
        assert catalog.last_run("primary").counts["inventory_gone"] == 0


def test_a_partial_walk_never_records_the_period_as_covered_so_the_next_run_looks_again(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")
    run(config, _partial("A"), sink, index, coverage=coverage)
    assert not (config.audit_log_dir / "coverage.json").exists()
    # And a complete walk afterwards does record it, so the guard is about this walk, not the period.
    run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, index, coverage=coverage)
    assert (config.audit_log_dir / "coverage.json").exists()


def test_a_partial_walk_is_not_a_run_the_since_last_sync_window_counts_from(config) -> None:
    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, _partial("A"), sink, catalog)
        assert catalog.last_successful_run("primary") is None
        assert catalog.last_run("primary").status == "incomplete"


def test_a_source_nobody_opted_in_keeps_the_strict_behaviour(config) -> None:
    # Only a source that is asked to accept a partial list can produce one.
    source = FakeSource(_records("A"), payloads=_payloads("A"), partial_listing=True)
    assert source.listing_may_be_partial is False
    source.accept_partial_listing = True
    assert source.listing_may_be_partial is True


def test_a_connection_that_drops_mid_list_after_a_partial_list_says_partial_not_offline(config) -> None:
    # The recorded shape of a real run: iCloud's readiness check never passed,
    # the walk went ahead, and the connection then dropped part-way through. The
    # stored reason must be the partial-list one, because iCloud was reachable.
    class ConnectionError(Exception):  # the family name is what the reason table reads
        pass

    sink, index = RecordingSink(), MemoryIndex()
    source = FakeSource(
        _records("A", "B", "C"), payloads=_payloads("A", "B", "C"), partial_listing=True, fail_after=2, failure=ConnectionError("down")
    )
    report, _ = run(config, source, sink, index)
    assert report.status is RunStatus.INCOMPLETE
    assert report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)
    # The log still keeps what happened, so a person helping can see the drop.
    assert sink.of("enumeration.incomplete")[0]["reason"] == "provider_connection_error"
    assert sink.of("enumeration.partial_listing")


def test_a_connection_that_drops_with_no_partial_list_still_asks_about_the_computer(config) -> None:
    class ConnectionError(Exception):
        pass

    sink, index = RecordingSink(), MemoryIndex()
    source = FakeSource(_records("A", "B"), payloads=_payloads("A", "B"), fail_after=1, failure=ConnectionError("down"))
    report, _ = run(config, source, sink, index)
    assert report.message == message_for(Reason.PROVIDER_CONNECTION_ERROR)


# ----------------------------------------------------------------------
# A list that proves itself complete is not partial, whatever the readiness check said.
# ----------------------------------------------------------------------


def _readiness_failed(ids, **options) -> FakeSource:
    """iCloud's readiness check never passed for this library (the owner's own account)."""
    return FakeSource(
        _records(*ids),
        payloads=_payloads(*ids),
        partial_listing=True,
        indexing_answers=[
            {"attempt": 1, "state": "running", "kind": None, "at": "2026-11-30T12:00:00Z"},
            {"attempt": 2, "state": "failed", "kind": "failed_missing_index", "at": "2026-11-30T12:00:30Z"},
        ],
        **options,
    )


class _Skipping(FakeSource):
    def listing_facts(self):
        return {**super().listing_facts(), "skipped_same_master": 2, "skipped_master_missing": 1}


def _text_of(sink: RecordingSink) -> str:
    return "\n".join(f"{name} {fields}" for name, fields in sink.events).lower()


def test_a_list_read_to_the_end_whose_counts_match_iclouds_total_is_complete_even_when_the_readiness_check_failed(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    report, output = run(config, _readiness_failed(["A", "B", "C"], server_count=3), sink, index)
    assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
    assert report.walk_complete is True and report.message == ""
    assert report.downloaded == 3
    [coverage] = sink.of("enumeration.coverage")
    assert coverage["complete"] is True and coverage["reason"] == "selected"
    # No partial wording, in the record of the run or in what it printed.
    assert not sink.of("enumeration.partial_listing") and not sink.of("enumeration.incomplete")
    assert "partial" not in _text_of(sink) and "partial" not in output.lower()
    assert "got what it could" not in _text_of(sink)
    # The readiness check was still asked for and recorded, as it was.
    states = [fields["state"] for fields in sink.of("provider.indexing_answer")]
    assert states == ["running", "failed"]
    [proof] = sink.of("enumeration.listing_proved_complete")
    assert proof == {"account": "primary", "observed": 3, "indexing": "running"}


def test_a_list_that_proves_itself_complete_may_say_what_was_gone_and_records_the_period_as_covered(config) -> None:
    sink = RecordingSink()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        report, _ = run(config, _readiness_failed(["A"], server_count=1), sink, catalog, coverage=coverage)
        assert report.status is RunStatus.OK and report.walk_complete is True
        assert report.inventory_gone == 1
        assert catalog.last_run("primary").status == "complete"
        assert catalog.last_successful_run("primary") is not None
    assert (config.audit_log_dir / "coverage.json").exists()


def test_photos_skipped_on_purpose_count_towards_the_proof(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    ids = ["A", "B", "C", "D", "E"]
    report, _ = run(config, _Skipping(_records(*ids), payloads=_payloads(*ids), partial_listing=True, server_count=8), sink, index)
    assert report.status is RunStatus.OK and report.walk_complete is True


def test_a_readiness_failed_list_shorter_than_iclouds_total_stays_partial_with_the_same_words(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    report, _ = run(config, _readiness_failed(["A", "B"], server_count=3), sink, index)
    assert report.status is RunStatus.INCOMPLETE and report.walk_complete is False
    assert report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)
    assert sink.of("enumeration.coverage")[0]["complete"] is False
    assert len(sink.of("enumeration.partial_listing")) == 1 and not sink.of("enumeration.listing_proved_complete")
    # Skipped on purpose does not hide a gap either.
    sink = RecordingSink()
    ids = ["A", "B", "C", "D", "E"]
    report, _ = run(config, _Skipping(_records(*ids), payloads=_payloads(*ids), partial_listing=True, server_count=9), sink, MemoryIndex())
    assert report.status is RunStatus.INCOMPLETE and report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)


def test_a_readiness_failed_list_longer_than_iclouds_total_stays_partial(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    report, _ = run(config, _readiness_failed(["A", "B", "C"], server_count=2), sink, index)
    assert report.status is RunStatus.INCOMPLETE and report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)


def test_a_readiness_failed_list_with_no_total_from_iclouds_stays_partial(config) -> None:
    for options in ({}, {"server_count_failure": RuntimeError("no total")}):
        sink, index = RecordingSink(), MemoryIndex()
        report, _ = run(config, _readiness_failed(["A", "B"], **options), sink, index)
        assert report.status is RunStatus.INCOMPLETE and report.walk_complete is False
        assert report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)
        assert len(sink.of("enumeration.partial_listing")) == 1 and not sink.of("enumeration.listing_proved_complete")


def test_a_total_of_nothing_proves_nothing(config) -> None:
    # An empty answer is what a library that is not ready gives, so an empty list does not prove itself.
    sink = RecordingSink()
    report, _ = run(config, _readiness_failed([], server_count=0), sink, MemoryIndex())
    assert report.status is RunStatus.INCOMPLETE and report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)


def test_a_walk_that_stopped_early_stays_partial_even_when_the_counts_would_match(config) -> None:
    class ConnectionError(Exception):
        pass

    sink, index = RecordingSink(), MemoryIndex()
    source = _readiness_failed(["A", "B", "C"], server_count=3, fail_after=2, failure=ConnectionError("down"))
    report, _ = run(config, source, sink, index)
    assert report.status is RunStatus.INCOMPLETE and report.message == message_for(Reason.PROVIDER_PARTIAL_LISTING)
    assert not sink.of("enumeration.listing_proved_complete")


def test_a_walk_stopped_on_request_stays_unfinished_even_when_the_counts_match(config, monkeypatch) -> None:
    import photoflow.icloud.adapter as adapter_module

    source = _readiness_failed(["A", "B", "C"], server_count=3)
    monkeypatch.setattr(adapter_module, "stop_requested", lambda: source.last_position is not None)
    sink = RecordingSink()
    report, _ = run(config, source, sink, MemoryIndex())
    assert report.status is not RunStatus.OK
    assert not sink.of("enumeration.listing_proved_complete")


def test_the_proof_is_one_definition_for_the_verdict_and_the_position_recording() -> None:
    from photoflow.icloud import listing_proof

    facts = {"server_count": 8, "skipped_same_master": 2, "skipped_master_missing": 1}
    assert listing_proof.counts_match(facts, 5) is True and listing_proof.proven_complete(facts, read=5, reached_end=True)
    assert not listing_proof.proven_complete(facts, read=5, reached_end=False)
    assert not listing_proof.proven_complete(facts, read=4, reached_end=True)
    assert not listing_proof.proven_complete({**facts, "server_count": None}, read=5, reached_end=True)
    assert not listing_proof.proven_complete({"server_count": 5}, read=5, reached_end=True)  # skips unknown
    assert not listing_proof.proven_complete({"server_count": 0}, read=0, reached_end=True)
    assert listing_proof.counts_match({"server_count": True, "skipped_same_master": 0, "skipped_master_missing": 0}, 1) is None
