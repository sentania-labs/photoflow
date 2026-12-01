"""How iCloud's list positions and ids behave from one walk to the next is recorded, and only recorded.

Offline: a fake library is walked more than once, and each walk's comparison with
the previous full walk is read from the audit record. Nothing here asserts how a
listing is judged complete (that did not change); it asserts what is written down.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from test_cli import CONFIG_TEMPLATE, RecordingSink, _catalog, _payloads, _records, in_april, run

from photoflow.catalog import Catalog
from photoflow.cli import load_config
from photoflow.exit_codes import RunStatus
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.listing_positions import EVENT, SAMPLE_PER_KIND, report_lines

IDS = ["A", "B", "C", "D", "E"]


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return load_config(path)


def _walk(config, catalog, ids, *, sink=None, **source_options):
    sink = sink or RecordingSink()
    source = FakeSource(_records(*ids), payloads=_payloads(*ids), **source_options)
    report, _ = run(config, source, sink, catalog)
    [event] = sink.of(EVENT)
    return report, event, sink


def _moves(event, direction="moved_earlier"):
    return {name: count for name, count in event[direction].items() if count}


def test_the_first_walk_has_nothing_to_compare_with_and_records_where_it_started_and_ended(config) -> None:
    with _catalog(config) as catalog:
        report, event, _ = _walk(config, catalog, IDS, server_count=5, sync_token="t1")
        assert report.status is RunStatus.OK
        assert event["compared_with"] == "none" and event["complete"] is True
        assert (event["first_rank"], event["last_rank"], event["read"], event["server_count"]) == (0, 4, 5, 5)
        assert event["sync_token_since_previous"] == "first_walk"
        assert event["absent"] is None and event["same_position"] == 0
        assert [row["walk_rank"] for row in catalog.inventory_for("primary")] == [0, 1, 2, 3, 4]
        assert catalog.listing_state("primary").last_rank == 4


def test_an_unchanged_library_has_every_photo_in_the_same_place(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, IDS, sync_token="t1")
        _, event, _ = _walk(config, catalog, IDS, sync_token="t1")
    assert event["compared_with"] == "last_full_walk"
    assert event["same_position"] == 5 and not _moves(event) and not _moves(event, "moved_later")
    assert (event["new_after_previous_end"], event["new_among_older"], event["known_not_in_previous"], event["absent"]) == (0, 0, 0, 0)
    assert (event["record_remapped"], event["master_record_changed"]) == (0, 0)
    assert event["sync_token_since_previous"] == "unchanged" and event["sync_token_during_walk"] == "unchanged"


def test_photos_added_at_the_end_are_new_after_the_old_last_place(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, IDS[:3])
        _, event, _ = _walk(config, catalog, IDS)
    assert event["same_position"] == 3 and event["new_after_previous_end"] == 2 and event["new_among_older"] == 0
    assert event["previous_read"] == 3 and event["previous_last_rank"] == 2


def test_a_photo_added_among_older_ones_pushes_the_ones_after_it_later(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, ["A", "B", "C"])
        _, event, _ = _walk(config, catalog, ["A", "X", "B", "C"])
    assert event["same_position"] == 1 and _moves(event, "moved_later") == {"1": 2}
    assert event["new_among_older"] == 1 and event["new_after_previous_end"] == 0
    assert any(s["kind"] == "new_among_older" and s["asset_id"] == "X" for s in event["sample"])


def test_a_photo_deleted_from_the_middle_closes_the_places_up_when_the_list_does(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, IDS)
        _, event, _ = _walk(config, catalog, ["A", "B", "D", "E"])
    assert event["same_position"] == 2 and _moves(event) == {"1": 2}
    assert event["absent"] == 1
    assert {"kind": "absent", "asset_id": "C", "rank": None, "previous_rank": 2} in event["sample"]


def test_a_photo_deleted_from_the_middle_leaves_a_hole_when_the_list_keeps_its_places(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, IDS)
        _, event, _ = _walk(config, catalog, ["A", "B", "D", "E"], ranks=[0, 1, 3, 4])
    assert event["same_position"] == 4 and not _moves(event) and event["absent"] == 1
    assert event["last_rank"] == 4 and event["read"] == 4


def test_a_photo_that_returns_is_known_but_was_not_in_the_last_full_walk(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, ["A", "B", "C"])
        _, gone, _ = _walk(config, catalog, ["A", "C"])
        _, back, _ = _walk(config, catalog, ["A", "B", "C"])
    assert gone["absent"] == 1 and _moves(gone) == {"1": 1}
    assert back["known_not_in_previous"] == 1 and back["new_among_older"] == 0 and back["new_after_previous_end"] == 0
    assert back["same_position"] == 1 and _moves(back, "moved_later") == {"1": 1} and back["absent"] == 0


def test_how_far_a_photo_moved_is_a_small_set_of_buckets_with_a_direction(config) -> None:
    ids = [f"P{n:04d}" for n in range(1200)]
    with _catalog(config) as catalog:
        _walk(config, catalog, ids)
        # The first photo is deleted and the places close up: every other one moves earlier by one.
        # A photo moves from the very end to the very start: it moves earlier by more than a thousand.
        shuffled = [ids[-1], *ids[:-1]]
        _, event, _ = _walk(config, catalog, shuffled)
    assert _moves(event, "moved_later") == {"1": 1199}
    assert _moves(event) == {"1000_or_more": 1}


def test_an_id_that_now_names_a_different_original_is_counted(config) -> None:
    def pair(master: str, record: str):
        master_record, asset_record = make_record_pair(master, asset_date=in_april(), url=f"https://example.invalid/{master}", byte_size=5)
        asset_record["recordName"] = record
        return master_record, asset_record

    def walk(catalog, pairs):
        sink = RecordingSink()
        run(config, FakeSource(pairs, payloads=_payloads("A", "Z")), sink, catalog)
        return sink.of(EVENT)[0]

    with _catalog(config) as catalog:
        walk(catalog, [pair("A", "rec-1")])
        event = walk(catalog, [pair("Z", "rec-1")])
        assert event["record_remapped"] == 1 and event["new_after_previous_end"] == 0 and event["new_among_older"] == 1
        # And the same original under a different asset record id.
        event = walk(catalog, [pair("Z", "rec-2")])
        assert event["master_record_changed"] == 1 and event["same_position"] == 1


def test_a_walk_that_did_not_finish_never_replaces_what_the_next_walk_is_compared_with(config) -> None:
    class Down(Exception):
        pass

    with _catalog(config) as catalog:
        _walk(config, catalog, IDS)
        sink = RecordingSink()
        run(config, FakeSource(_records("A", "B", "X", "Y"), payloads=_payloads("A", "B", "X", "Y"), fail_after=3, failure=Down("down")), sink, catalog)
        [cut] = sink.of(EVENT)
        assert cut["complete"] is False and cut["absent"] is None and "positions_kept" not in cut
        assert cut["read"] == 3 and cut["new_among_older"] == 1
        assert catalog.listing_state("primary").read == 5
        _, event, _ = _walk(config, catalog, IDS)
        assert event["same_position"] == 5 and event["known_not_in_previous"] == 0


def test_a_partial_listing_is_not_kept_as_the_walk_to_compare_with(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, IDS)
        source = FakeSource(_records("A"), payloads=_payloads("A"), partial_listing=True)
        sink = RecordingSink()
        run(config, source, sink, catalog)
        assert sink.of(EVENT)[0]["complete"] is False
        assert catalog.listing_state("primary").read == 5


def test_a_walk_iclouds_readiness_check_failed_on_but_that_read_to_the_end_is_compared_and_kept(config) -> None:
    """The owner's case: read plus skipped is iCloud's total and the walk reached the end, so the listing is complete (and kept)."""
    with _catalog(config) as catalog:
        report, first, _ = _walk(config, catalog, IDS, server_count=5, partial_listing=True)
        assert report.walk_complete is True and report.status is RunStatus.OK
        assert (first["complete"], first["reached_end"], first["counts_match"], first["full_read"]) == (True, True, True, True)
        assert first["readiness_failed"] is True and first["positions_kept"] == 5
        assert catalog.listing_state("primary").read == 5
        _, second, _ = _walk(config, catalog, IDS, server_count=5, partial_listing=True)
        assert second["compared_with"] == "last_full_walk" and second["same_position"] == 5 and second["absent"] == 0
        _, third, _ = _walk(config, catalog, ["A", "B", "D", "E", "F"], server_count=5, partial_listing=True)
    assert third["same_position"] == 2 and _moves(third) == {"1": 2} and third["absent"] == 1 and third["new_among_older"] == 1
    assert third["full_read"] is True


def test_a_walk_that_stopped_early_is_not_kept_even_when_the_readiness_check_also_failed(config) -> None:
    class Down(Exception):
        pass

    with _catalog(config) as catalog:
        _walk(config, catalog, IDS, server_count=5)
        sink = RecordingSink()
        source = FakeSource(_records(*IDS), payloads=_payloads(*IDS), fail_after=3, failure=Down("down"), server_count=5, partial_listing=True)
        run(config, source, sink, catalog)
        [cut] = sink.of(EVENT)
        assert (cut["complete"], cut["reached_end"], cut["full_read"]) == (False, False, False)
        assert cut["absent"] is None and "positions_kept" not in cut
        assert catalog.listing_state("primary").read == 5
        assert "did not reach the end" in "\n".join(report_lines(cut))


def test_a_walk_whose_counts_do_not_match_iclouds_total_is_not_kept(config) -> None:
    with _catalog(config) as catalog:
        _, short, _ = _walk(config, catalog, IDS, server_count=7, partial_listing=True)
        _, unknown, _ = _walk(config, catalog, IDS, partial_listing=True)
        assert catalog.listing_state("primary") is None
    assert (short["reached_end"], short["counts_match"], short["full_read"]) == (True, False, False)
    assert (unknown["reached_end"], unknown["counts_match"], unknown["full_read"]) == (True, None, False)
    assert "reached the end, but read plus skipped does not match iCloud's total" in "\n".join(report_lines(short))
    assert "reached the end, but iCloud's total was not known" in "\n".join(report_lines(unknown))
    assert "did not reach the end" not in "\n".join(report_lines(short) + report_lines(unknown))


def test_photos_skipped_on_purpose_count_towards_iclouds_total(config) -> None:
    class Skipping(FakeSource):
        def listing_facts(self):
            return {**super().listing_facts(), "skipped_same_master": 2, "skipped_master_missing": 1}

    with _catalog(config) as catalog:
        sink = RecordingSink()
        run(config, Skipping(_records(*IDS), payloads=_payloads(*IDS), server_count=8, partial_listing=True), sink, catalog)
        [event] = sink.of(EVENT)
        assert event["full_read"] is True and catalog.listing_state("primary").server_count == 8
        sink = RecordingSink()
        run(config, Skipping(_records(*IDS), payloads=_payloads(*IDS), server_count=9, partial_listing=True), sink, catalog)
        assert sink.of(EVENT)[0]["full_read"] is False and catalog.listing_state("primary").server_count == 8


def test_the_report_line_never_says_a_read_did_not_reach_the_end_when_it_did(config) -> None:
    with _catalog(config) as catalog:
        _, event, _ = _walk(config, catalog, IDS, server_count=5, partial_listing=True)
    # A record written when the listing's own verdict was still cleared by a failed check (before the list proved itself).
    event = {**event, "complete": False}
    text = "\n".join(report_lines(event))
    assert "iCloud's readiness check failed, but the list was read to its end" in text
    assert "so this read is kept as the one to compare the next with" in text
    assert "did not reach the end" not in text and "ICloud" not in text
    other = "\n".join(report_lines({**event, "readiness_failed": False}))
    assert "The check was marked incomplete for another reason, but the list was read to its end" in other
    # A complete read says nothing extra, and a record from before the walk's own end was written down stays truthful.
    assert not any("kept as the one" in line for line in report_lines({**event, "complete": True}))
    old = "\n".join(report_lines({"compared_with": "none", "complete": False}))
    assert "did not reach the end" not in old and "was not kept as the one to compare the next with" in old


def test_the_sync_token_is_reported_only_as_changed_or_unchanged_and_never_written(config) -> None:
    with _catalog(config) as catalog:
        _, first, _ = _walk(config, catalog, IDS, sync_token="SECRET-TOKEN-ONE")
        _, same, _ = _walk(config, catalog, IDS, sync_token="SECRET-TOKEN-ONE")
        _, moved, _ = _walk(config, catalog, IDS, sync_token="SECRET-TOKEN-TWO", sync_token_end="SECRET-TOKEN-THREE")
        _, unknown, _ = _walk(config, catalog, IDS)
        dumped = json.dumps([first, same, moved, unknown])
        raw = "".join(str(tuple(row)) for row in catalog.conn.execute("SELECT * FROM icloud_listing_state"))
    assert (same["sync_token_since_previous"], same["sync_token_during_walk"]) == ("unchanged", "unchanged")
    assert (moved["sync_token_since_previous"], moved["sync_token_during_walk"]) == ("changed", "changed")
    assert (unknown["sync_token_since_previous"], unknown["sync_token_during_walk"]) == ("unknown", "unknown")
    assert "SECRET" not in dumped and "SECRET" not in raw


def test_the_audit_log_gets_one_record_per_library_walk_and_a_bounded_sample(config) -> None:
    ids = [f"N{n:03d}" for n in range(40)]
    with _catalog(config) as catalog:
        _walk(config, catalog, ["A"])
        _, event, sink = _walk(config, catalog, ["A", *ids])
    assert len(sink.of(EVENT)) == 1
    kinds = [s["kind"] for s in event["sample"]]
    assert kinds.count("new_after_previous_end") == SAMPLE_PER_KIND and len(event["sample"]) <= 4 * SAMPLE_PER_KIND
    assert event["new_after_previous_end"] == 40


def test_recording_never_changes_what_a_walk_downloads_or_how_it_ends(config, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("catalog trouble")

    with _catalog(config) as catalog:
        _walk(config, catalog, IDS)
        monkeypatch.setattr(Catalog, "positions_before", boom)
        report, event, sink = _walk(config, catalog, IDS + ["F"])
    assert report.status is RunStatus.OK and report.walk_complete is True and report.observed == 6
    assert event["compare_errors"] >= 1 and event["complete"] is True


def test_a_failure_writing_or_promoting_the_positions_never_shortens_the_walk(config, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("catalog trouble SECRET-DETAIL")

    with _catalog(config) as catalog:
        _walk(config, catalog, IDS)
        monkeypatch.setattr(Catalog, "promote_walk", boom)
        report, event, sink = _walk(config, catalog, IDS + ["F"])
        monkeypatch.undo()
        # The walk before the failed promotion is still the one the next walk is compared with.
        assert catalog.listing_state("primary").read == 5
    assert report.status is RunStatus.OK and report.walk_complete is True and report.observed == 6
    assert event["recorded"] is False and event["compare_errors"] >= 1
    assert "SECRET-DETAIL" not in json.dumps(event)


def test_a_failure_writing_the_audit_record_never_breaks_the_walk(config) -> None:
    class RefusingSink(RecordingSink):
        def emit(self, event, fields) -> None:
            if event == EVENT:
                raise OSError("audit log unwritable")
            super().emit(event, fields)

    with _catalog(config) as catalog:
        sink = RefusingSink()
        report, _ = run(config, FakeSource(_records(*IDS), payloads=_payloads(*IDS)), sink, catalog)
        assert report.status is RunStatus.OK and report.walk_complete is True and report.observed == 5
        assert not sink.of(EVENT)
        assert catalog.listing_state("primary").read == 5


def test_the_help_report_gets_plain_numbers_and_closed_words_only(config) -> None:
    with _catalog(config) as catalog:
        _walk(config, catalog, IDS, server_count=5, sync_token="SECRET-TOKEN-ONE")
        _, event, _ = _walk(config, catalog, ["A", "B", "D", "E", "Q"], server_count=5, sync_token="SECRET-TOKEN-TWO")
    text = "\n".join(report_lines(event))
    assert "same place 2" in text and "moved earlier 2 (2 by 1)" in text and "no longer listed 1" in text
    assert "changed since the last full read" in text
    assert "SECRET" not in text and "asset" not in text and "rec-" not in text
    assert not re.search(r"\b(C|Q|A-asset)\b", text), "a sampled id reached the help report"
    assert report_lines(None) == []
    assert "could not be recorded" in report_lines({"recorded": False})[0]
    # A record with words nobody wrote falls back to "not known" instead of echoing them.
    odd = report_lines({"compared_with": "last_full_walk", "sync_token_since_previous": "free text from iCloud", "absent": "x"})
    assert "free text" not in "\n".join(odd) and "not known" in "\n".join(odd)


def test_the_help_report_section_carries_each_librarys_comparison_from_the_audit_log(config) -> None:
    from photoflow.help_report import listing_summaries

    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    from photoflow.audit import AuditLog

    log = config.audit_log_dir / "photoflow.jsonl"
    with _catalog(config) as catalog:
        sink = AuditLog(log)
        for ids in (IDS, ["A", "B", "D", "E"]):
            run(config, FakeSource(_records(*ids), payloads=_payloads(*ids), server_count=len(ids)), sink, catalog)
        sink.close()
    text = "\n".join(listing_summaries(config))
    assert "Compared with the last full read (5 photos" in text and "no longer listed 1" in text
    assert "iCloud's own total: 4" in text
    assert "C" not in "".join(re.findall(r"\b[A-Z]\b", text))


def test_a_catalog_from_before_the_positions_were_kept_is_migrated_with_a_backup(tmp_path: Path) -> None:
    from photoflow.catalog import SCHEMA_VERSION

    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        catalog.conn.execute("DROP INDEX icloud_inventory_full_record")
        for column in ("walk_run", "walk_rank", "walk_record_id", "full_run", "full_rank", "full_record_id"):
            catalog.conn.execute(f"ALTER TABLE icloud_inventory DROP COLUMN {column}")
        catalog.conn.execute("DROP TABLE icloud_listing_state")
        catalog.conn.execute("UPDATE schema_version SET version = 23")
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 27
        columns = {row[1] for row in catalog.conn.execute("PRAGMA table_info(icloud_inventory)")}
        assert {"walk_rank", "walk_record_id", "full_rank", "full_record_id"} <= columns
        assert catalog.listing_state("primary") is None
    assert (tmp_path / "catalog.sqlite.bak-v23").exists()


def test_the_help_report_shows_a_readiness_failed_walk_as_kept_and_then_compared(config) -> None:
    from photoflow.audit import AuditLog
    from photoflow.help_report import listing_summaries

    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    log = config.audit_log_dir / "photoflow.jsonl"
    with _catalog(config) as catalog:
        sink = AuditLog(log)
        run(config, FakeSource(_records(*IDS), payloads=_payloads(*IDS), server_count=5, partial_listing=True), sink, catalog)
        sink.close()
        first = "\n".join(listing_summaries(config))
        sink = AuditLog(log)
        run(config, FakeSource(_records(*IDS), payloads=_payloads(*IDS), server_count=5, partial_listing=True), sink, catalog)
        sink.close()
    assert "it reached the end" in first and "none to compare with, so this read is the start of the record" in first
    assert "iCloud's readiness check did not pass, but the whole list was read and matched iCloud's total" in first
    assert "did not reach the end, so" not in first and "partial" not in first.lower()
    both = "\n".join(listing_summaries(config))
    assert "Compared with the last full read (5 photos" in both and "same place 5" in both
    assert "did not reach the end, so" not in both
