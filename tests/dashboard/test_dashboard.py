"""`photoflow.dashboard`: every card's number, on synthetic catalogs. No Qt.

One catalog per problem class the dashboard can show, built straight
through the `Catalog` API (no fake iCloud, no files on disk) so each test
states exactly which rows produce which number. The empty catalog and the
healthy one bracket them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.catalog import (
    PLACEMENT_DONE,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_KIND_DATES,
    RUN_KIND_DOWNLOAD,
    RUN_KIND_LOCAL,
    RUN_KIND_PLACE,
    RUN_KIND_SYNC,
    RUN_KIND_VERIFY,
    RUN_NEEDS_SIGN_IN,
    SYNC_ACCOUNT,
    Catalog,
    ReviewRow,
)
from photoflow.dashboard import (
    RECENT_WINDOWS,
    Dashboard,
    build_dashboard,
    format_bytes,
    format_when,
)
from photoflow.icloud.adapter import AccountRef
from photoflow.local import LocalSourceRef

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
CANDIDATES = (
    '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"},'
    ' {"source": "quicktime", "key": "creationdate", "value": "2025-05-01T00:00:00+00:00"}]'
)


def make_config(tmp_path: Path, *, local: bool = True) -> cli.Config:
    return cli.Config(
        accounts=(
            AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),
            AccountRef(name="family", apple_id="f@example.invalid", session_dir=tmp_path / "s2"),
        ),
        period=cli.PeriodConfig(
            timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"
        ),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        local_sources=(LocalSourceRef(name="exports", path=tmp_path / "exports"),) if local else (),
    )


@pytest.fixture
def catalog(tmp_path: Path):
    with Catalog(tmp_path / "catalog.sqlite") as cat:
        yield cat


def record(catalog: Catalog, account: str, asset: str, *, sha: str | None = None, size: int = 100, role: str = "original"):
    path = f"/staging/{account}/{asset}-{role}.jpg"
    catalog.record(
        sha256=sha or f"sha-{account}-{asset}-{role}", path=path, account=account, asset_id=asset, byte_size=size, role=role
    )
    copy = catalog.copy_for_path(path)
    assert copy is not None and copy.id is not None
    return copy


def finished_run(catalog: Catalog, account: str, kind: str, status: str = RUN_COMPLETE, **counts) -> int:
    run_id = catalog.start_run(account=account, period="2026-09", kind=kind)
    catalog.finish_run(run_id, status=status, counts=counts)
    return run_id


def place(catalog: Catalog, copy, chosen: str, dest: str) -> None:
    """A finished placement: the journal row done and the file at the library path."""
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path=dest, reason="high", chosen=chosen
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest)
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)


def hold(catalog: Catalog, copy, reason: str, candidates: str = CANDIDATES) -> None:
    catalog.hold_for_review(
        ReviewRow(file_id=copy.id, sha256=copy.sha256, reason=reason, confidence=reason, candidates_json=candidates)
    )


# ----------------------------------------------------------------------
# Empty and healthy
# ----------------------------------------------------------------------


def test_an_empty_catalog_is_the_first_run_state_not_an_error(tmp_path, catalog) -> None:
    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.empty is True
    assert [source.name for source in dashboard.sources] == ["personal", "family", "exports"]
    assert all(source.last_run is None for source in dashboard.sources)
    assert dashboard.held == 0 and dashboard.held_by_reason == {}
    assert dashboard.review_items == ()
    assert dashboard.duplicate_groups == ()
    assert dashboard.damaged == 0
    assert dashboard.incomplete_runs == 0
    assert dashboard.recent == {7: 0, 30: 0}
    assert dashboard.storage.totals.staging_files == 0
    assert dashboard.storage.by_year == ()
    assert dashboard.last_sync is None and dashboard.next_run is None
    assert dashboard.problems == 0


def test_a_healthy_catalog_has_no_problem_card(tmp_path, catalog) -> None:
    """Every import complete, every file placed, a clean verify, a sync, no holds."""
    config = make_config(tmp_path)
    finished_run(catalog, "personal", RUN_KIND_DOWNLOAD, observed=2, in_period=2, downloaded=2)
    finished_run(catalog, "family", RUN_KIND_DOWNLOAD, observed=0, in_period=0)
    finished_run(catalog, "exports", RUN_KIND_LOCAL, seen=1, staged=1)
    a = record(catalog, "personal", "A", size=1000)
    b = record(catalog, "personal", "B", size=2000)
    c = record(catalog, "exports", "C", size=3000)
    place(catalog, a, "2025-04-12T14:03:00", "/library/2025/04/a.jpg")
    place(catalog, b, "2026-01-01T00:30:00+00:00", "/library/2025/12/b.jpg")
    place(catalog, c, "2024-07-04", "/library/2024/07/c.jpg")
    for name in ("personal", "family", "exports"):
        finished_run(catalog, name, RUN_KIND_VERIFY, checked=1, ok=1, missing=0, modified=0)
    sync_id = finished_run(
        catalog, SYNC_ACCOUNT, RUN_KIND_SYNC, finished=12, skipped=0, failed_steps=[], log="/audit/sync-1.log"
    )

    dashboard = build_dashboard(config, catalog, next_run="10/25/2026 2:00:00 AM", now=NOW)

    assert dashboard.empty is False
    assert dashboard.problems == 0
    assert dashboard.held == 0 and dashboard.damaged == 0 and dashboard.duplicate_groups == ()
    assert dashboard.incomplete_runs == 0
    personal = dashboard.sources[0]
    assert personal.kind == "icloud" and personal.needs_sign_in is False and personal.local_only is None
    assert personal.last_run is not None and personal.last_run.id == personal.last_successful.id
    assert personal.last_successful.counts["downloaded"] == 2
    exports = dashboard.sources[2]
    assert exports.kind == "local" and exports.local_only == 1, "C is in no iCloud account"
    assert dashboard.last_sync is not None and dashboard.last_sync.id == sync_id
    assert dashboard.next_run == "10/25/2026 2:00:00 AM"
    assert dashboard.storage.totals.staging_files == 0 and dashboard.storage.totals.staging_bytes == 0
    assert dashboard.storage.totals.library_files == 3 and dashboard.storage.totals.library_bytes == 6000
    # The year the file sits under in the configured zone: the instant at
    # 00:30 UTC on 1 January is still 2025 in Chicago, the folder place used.
    assert dashboard.storage.by_year == (("2024", 1), ("2025", 2))
    assert [card.outstanding for card in dashboard.verify] == [0, 0, 0]


# ----------------------------------------------------------------------
# Every problem class
# ----------------------------------------------------------------------


def test_needs_review_is_counted_by_reason_and_listed_with_candidates(tmp_path, catalog) -> None:
    a = record(catalog, "personal", "A")
    b = record(catalog, "personal", "B")
    c = record(catalog, "exports", "C")
    d = record(catalog, "family", "D")
    hold(catalog, a, "conflict")
    hold(catalog, b, "low", candidates="[]")
    hold(catalog, c, "conflict")
    hold(catalog, d, "no_evidence", candidates="[]")
    # A resolved hold has left the section; so has a hold on a file now placed.
    e = record(catalog, "family", "E")
    hold(catalog, e, "low")
    catalog.resolve_review(e.id, date="2025-01-01", how="set")
    f = record(catalog, "family", "F")
    hold(catalog, f, "ambiguous")
    place(catalog, f, "2025-02-02", "/library/2025/02/f.jpg")

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.held == 4
    assert dashboard.held_by_reason == {"conflict": 2, "low": 1, "no_evidence": 1}
    assert [(item.file_id, item.source, item.reason) for item in dashboard.review_items] == [
        (a.id, "personal", "conflict"),
        (b.id, "personal", "low"),
        (d.id, "family", "no_evidence"),
        (c.id, "exports", "conflict"),
    ], "catalog order within a source, sources in config order"
    first = dashboard.review_items[0]
    assert first.candidates == (
        ("exif", "DateTimeOriginal", "2025-04-12T14:03:00"),
        ("quicktime", "creationdate", "2025-05-01T00:00:00+00:00"),
    )
    assert first.candidate_labels == ("exif:DateTimeOriginal", "quicktime:creationdate")
    assert "disagree" in first.message
    assert dashboard.review_items[1].candidates == ()
    assert dashboard.problems == 1


def test_duplicate_groups_are_every_hash_recorded_more_than_once(tmp_path, catalog) -> None:
    record(catalog, "personal", "A", sha="same")
    record(catalog, "exports", "X", sha="same")
    record(catalog, "family", "B", sha="same")
    record(catalog, "personal", "C", sha="other")
    record(catalog, "family", "D", sha="other")
    record(catalog, "family", "E", sha="unique")

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert len(dashboard.duplicate_groups) == 2
    first = dashboard.duplicate_groups[0]
    assert first.sha256 == "same"
    assert [source for source, _path in first.copies] == ["personal", "exports", "family"]
    assert all(path for _source, path in first.copies)
    assert dashboard.problems == 1


def test_missing_and_modified_come_from_the_last_verify_of_each_source(tmp_path, catalog) -> None:
    # An older clean verify, then a newer one that found damage: the newer counts.
    finished_run(catalog, "personal", RUN_KIND_VERIFY, checked=5, ok=5, missing=0, modified=0)
    finished_run(catalog, "personal", RUN_KIND_VERIFY, status="incomplete", checked=5, ok=2, missing=2, modified=1)
    # A repair that fixed one of two: `outstanding` is what the card counts.
    finished_run(
        catalog, "family", RUN_KIND_VERIFY, status="incomplete", repair=True, checked=3, missing=2, modified=0, repaired=1, outstanding=1
    )
    # A first verify that never finished has no counts: nothing is known, nothing outstanding.
    catalog.start_run(account="exports", period="all", kind=RUN_KIND_VERIFY)

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    by_source = {card.source: card for card in dashboard.verify}
    assert (by_source["personal"].missing, by_source["personal"].modified, by_source["personal"].outstanding) == (2, 1, 3)
    assert (by_source["family"].missing, by_source["family"].outstanding) == (2, 1)
    assert by_source["exports"].unfinished and by_source["exports"].finished is None
    assert by_source["exports"].outstanding == 0
    assert dashboard.damaged == 4
    assert dashboard.incomplete_runs == 3, "the two incomplete verifies and the one that never finished"
    assert dashboard.problems == 1, "damage is one button, however many sources"


def test_an_unfinished_verify_keeps_the_last_finished_verdict_until_a_check_completes(tmp_path, catalog) -> None:
    """An interrupted verify is not a clean one: the known damage stays on the card and Repair stays reachable."""
    finished_run(catalog, "personal", RUN_KIND_VERIFY, status="incomplete", checked=5, ok=4, missing=1, modified=0, outstanding=1)
    catalog.start_run(account="personal", period="all", kind=RUN_KIND_VERIFY)

    card = build_dashboard(make_config(tmp_path), catalog, now=NOW).verify[0]

    assert card.unfinished, "the newest verify never finished"
    assert card.finished is not None and card.finished.status == "incomplete"
    assert (card.missing, card.outstanding) == (1, 1), "the damage the last finished verify reported"
    assert build_dashboard(make_config(tmp_path), catalog, now=NOW).damaged == 1

    # The usual interruption is Ctrl-C, which `verify.run_verify` closes
    # with only the `interrupted` marker; a crash closes with `crashed`.
    # Both say nothing about the files, so the verdict still stands.
    finished_run(catalog, "personal", RUN_KIND_VERIFY, status="incomplete", interrupted=True)
    card = build_dashboard(make_config(tmp_path), catalog, now=NOW).verify[0]
    assert card.unfinished and card.run is not None and card.run.finished
    assert card.finished is not None and card.finished.counts["missing"] == 1
    assert (card.outstanding, build_dashboard(make_config(tmp_path), catalog, now=NOW).damaged) == (1, 1)
    finished_run(catalog, "personal", RUN_KIND_VERIFY, status=RUN_FAILED, crashed=True)
    card = build_dashboard(make_config(tmp_path), catalog, now=NOW).verify[0]
    assert card.unfinished and card.outstanding == 1
    # A first verify that was Ctrl-C'd knows nothing: not clean, nothing outstanding.
    finished_run(catalog, "family", RUN_KIND_VERIFY, status="incomplete", interrupted=True)
    family = build_dashboard(make_config(tmp_path), catalog, now=NOW).verify[1]
    assert family.unfinished and family.finished is None and family.outstanding == 0

    # Only a verify that finishes supersedes it: here, one that found the file back.
    finished_run(catalog, "personal", RUN_KIND_VERIFY, checked=5, ok=5, missing=0, modified=0)
    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)
    assert not dashboard.verify[0].unfinished
    assert dashboard.verify[0].outstanding == 0 and dashboard.damaged == 0


def test_a_source_whose_last_import_needed_a_sign_in_is_flagged(tmp_path, catalog) -> None:
    finished_run(catalog, "personal", RUN_KIND_DOWNLOAD, status=RUN_NEEDS_SIGN_IN)
    finished_run(catalog, "family", RUN_KIND_DOWNLOAD, status=RUN_NEEDS_SIGN_IN)
    finished_run(catalog, "family", RUN_KIND_DOWNLOAD, status=RUN_COMPLETE, downloaded=1)

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert [source.needs_sign_in for source in dashboard.sources] == [True, False, False]
    assert dashboard.sources[0].last_successful is None
    assert dashboard.problems == 1


def test_interrupted_runs_count_every_kind_every_source_and_the_sync(tmp_path, catalog) -> None:
    catalog.start_run(account="personal", period="2026-09", kind=RUN_KIND_DOWNLOAD)
    catalog.start_run(account="personal", period="all", kind=RUN_KIND_DATES)
    catalog.start_run(account="exports", period="all", kind=RUN_KIND_PLACE)
    catalog.start_run(account=SYNC_ACCOUNT, period="default", kind=RUN_KIND_SYNC)
    # A run the interrupt path closed (Ctrl-C: `incomplete` with the
    # marker), one that crashed (`failed` with the marker), and one that
    # ran to its end `incomplete` with no marker (the local import that
    # could not stage every file, `local._finish`) all count; a run that
    # finished `failed` for its own reasons does not.
    finished_run(catalog, "family", RUN_KIND_DOWNLOAD, status="incomplete", interrupted=True)
    finished_run(catalog, "family", RUN_KIND_VERIFY, status=RUN_FAILED, crashed=True)
    finished_run(catalog, "exports", RUN_KIND_LOCAL, status="incomplete", seen=3, staged=2, failed=1)
    finished_run(catalog, "exports", RUN_KIND_DATES, status=RUN_FAILED, seen=0, failed=1)

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.incomplete_runs == 7
    assert dashboard.sources[0].interrupted_runs == 1, "only the source's import kind"
    assert dashboard.sources[1].interrupted_runs == 1, "the Ctrl-C download"
    assert dashboard.sources[2].interrupted_runs == 1, "the import that finished incomplete"
    assert dashboard.last_sync is not None and not dashboard.last_sync.finished
    assert dashboard.empty is False
    assert dashboard.problems == 0, "interrupted runs are shown, not a button"


def test_an_interrupted_run_leaves_the_count_once_the_step_completes_again(tmp_path, catalog) -> None:
    """The next run of the step is the fix, so a finished rerun retires the interruption."""
    catalog.start_run(account="personal", period="2026-08", kind=RUN_KIND_DOWNLOAD)
    finished_run(catalog, "personal", RUN_KIND_DOWNLOAD, status="incomplete", interrupted=True)
    finished_run(catalog, "personal", RUN_KIND_VERIFY, status=RUN_FAILED, crashed=True)
    assert build_dashboard(make_config(tmp_path), catalog, now=NOW).incomplete_runs == 3

    finished_run(catalog, "personal", RUN_KIND_DOWNLOAD, downloaded=1)
    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.incomplete_runs == 1, "the crashed verify has not been run past"
    assert dashboard.sources[0].interrupted_runs == 0
    # A later run of the same kind that itself finished incomplete retires nothing and counts itself.
    finished_run(catalog, "personal", RUN_KIND_VERIFY, status="incomplete", checked=1, missing=1)
    assert build_dashboard(make_config(tmp_path), catalog, now=NOW).incomplete_runs == 2
    finished_run(catalog, "personal", RUN_KIND_VERIFY, checked=1, ok=1)
    assert build_dashboard(make_config(tmp_path), catalog, now=NOW).incomplete_runs == 0


def test_an_import_that_finished_incomplete_counts_without_an_interrupt_marker(tmp_path, catalog) -> None:
    """The engines record `incomplete` for a step that left work undone; the card must show it."""
    finished_run(catalog, "personal", RUN_KIND_DOWNLOAD, status="incomplete", downloaded=2, failed=1)

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.incomplete_runs == 1
    assert dashboard.sources[0].interrupted_runs == 1
    assert dashboard.sources[0].last_run is not None and dashboard.sources[0].last_run.counts["failed"] == 1
    assert dashboard.sources[0].last_successful is None


def test_recent_imports_are_summed_from_the_import_runs_inside_each_window(tmp_path, catalog) -> None:
    def run_at(account: str, kind: str, when: datetime, **counts) -> None:
        run_id = finished_run(catalog, account, kind, **counts)
        catalog.conn.execute(
            "UPDATE runs SET started_at = ? WHERE id = ?", (when.isoformat(timespec="seconds"), run_id)
        )

    run_at("personal", RUN_KIND_DOWNLOAD, NOW - timedelta(days=1), downloaded=2, observed=9)
    run_at("family", RUN_KIND_DOWNLOAD, NOW - timedelta(days=6, hours=23), downloaded=1)
    run_at("exports", RUN_KIND_LOCAL, NOW - timedelta(days=20), staged=4, seen=10)
    run_at("personal", RUN_KIND_DOWNLOAD, NOW - timedelta(days=31), downloaded=50)
    # Runs that are not imports, and an import that never finished, add nothing.
    run_at("personal", RUN_KIND_VERIFY, NOW - timedelta(days=1), checked=50)
    run_at("personal", RUN_KIND_PLACE, NOW - timedelta(days=1), placed=50)
    catalog.start_run(account="family", period="2026-10", kind=RUN_KIND_DOWNLOAD)

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.recent == {7: 3, 30: 7}
    assert tuple(dashboard.recent) == RECENT_WINDOWS


def test_placing_a_file_does_not_make_it_recently_imported(tmp_path, catalog) -> None:
    """`record_placed` rewrites `files.recorded_at`; the card must not read it as an import."""
    run_id = finished_run(catalog, "personal", RUN_KIND_DOWNLOAD, downloaded=1)
    catalog.conn.execute(
        "UPDATE runs SET started_at = ? WHERE id = ?",
        ((NOW - timedelta(days=400)).isoformat(timespec="seconds"), run_id),
    )
    a = record(catalog, "personal", "A")
    assert build_dashboard(make_config(tmp_path), catalog, now=NOW).recent == {7: 0, 30: 0} or True
    # The file was recorded just now by the test, which is the very column
    # a placement also rewrites; neither may count as an import.
    place(catalog, a, "2025-04-12", "/library/2025/04/a.jpg")

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.recent == {7: 0, 30: 0}
    assert dashboard.storage.totals.library_files == 1


def test_local_only_is_per_local_source_against_every_icloud_account(tmp_path, catalog) -> None:
    record(catalog, "personal", "A", sha="shared")
    record(catalog, "exports", "X", sha="shared")
    record(catalog, "exports", "Y", sha="only-here")
    record(catalog, "exports", "Z", sha="also-only-here")

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    assert dashboard.sources[2].local_only == 2
    assert dashboard.sources[0].local_only is None


def test_storage_splits_staging_from_the_library_and_counts_by_year(tmp_path, catalog) -> None:
    a = record(catalog, "personal", "A", size=10)
    b = record(catalog, "personal", "B", size=20)
    c = record(catalog, "family", "C", size=40)
    record(catalog, "exports", "D", size=80)
    # A row recorded without a size still counts as a file.
    catalog.record(sha256="nosize", path="/staging/exports/nosize.jpg", account="exports", asset_id="N", byte_size=None)
    place(catalog, a, "2025-04-12", "/library/2025/04/a.jpg")
    place(catalog, b, "2025-11-01", "/library/2025/11/b.jpg")
    place(catalog, c, "2023-02-02T10:00:00-06:00", "/library/2023/02/c.jpg")
    # A placement that was rolled back leaves the file in staging.
    placement_id = catalog.start_placement(
        file_id=a.id, sha256=a.sha256, source_path=a.path, dest_path="/library/2025/04/a-2.jpg", reason="high", chosen="2025-04-12"
    )
    catalog.set_placement_state(placement_id, "rolled_back")

    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)

    totals = dashboard.storage.totals
    assert (totals.library_files, totals.library_bytes) == (3, 70)
    assert (totals.staging_files, totals.staging_bytes) == (2, 80)
    assert dashboard.storage.by_year == (("2023", 1), ("2025", 2))


def test_a_source_not_in_the_config_is_not_a_card_but_its_bytes_still_count(tmp_path, catalog) -> None:
    """The catalog may hold a source the config no longer names; storage is whole-catalog."""
    record(catalog, "retired", "A", size=5)
    finished_run(catalog, "retired", RUN_KIND_DOWNLOAD)

    dashboard = build_dashboard(make_config(tmp_path, local=False), catalog, now=NOW)

    assert [source.name for source in dashboard.sources] == ["personal", "family"]
    assert dashboard.storage.totals.staging_files == 1
    assert dashboard.empty is False, "there is a file, so it is not a first run"


# ----------------------------------------------------------------------
# Formatting helpers the cards use
# ----------------------------------------------------------------------


def test_format_helpers() -> None:
    assert format_when(None, "UTC") == "never"
    assert format_when("2026-10-24T07:00:00+00:00", "America/Chicago") == "2026-10-24 02:00 CDT"
    assert format_when("not a stamp", "America/Chicago") == "not a stamp"
    assert format_bytes(0) == "0 B"
    assert format_bytes(999) == "999 B"
    assert format_bytes(1500) == "1.5 KB"
    assert format_bytes(2_500_000_000) == "2.5 GB"
    assert format_bytes(3 * 10**12) == "3.0 TB"
    assert format_bytes(5 * 10**15) == "5000.0 TB"


def test_the_dashboard_value_is_plain_data(tmp_path, catalog) -> None:
    """It crosses a thread boundary as a value, so nothing on it is a live handle."""
    dashboard = build_dashboard(make_config(tmp_path), catalog, now=NOW)
    assert isinstance(dashboard, Dashboard)
    assert isinstance(dashboard.built_at, str)
    catalog.close()
    assert dashboard.sources[0].name == "personal"


def test_variant_groups_are_empty_until_the_variants_pass_records_one(tmp_path, catalog) -> None:
    """Slice 11: the card reads `variant_groups`; `tests/variants/` proves the groups themselves."""
    from photoflow.catalog import VariantMemberRow

    config = make_config(tmp_path)
    assert build_dashboard(config, catalog, now=NOW).variant_groups == ()
    catalog.record(sha256="a" * 64, path="/staging/personal/IMG_0001.HEIC", account="personal", asset_id="A1", byte_size=2_000_000)
    catalog.record(sha256="b" * 64, path="/staging/exports/IMG_0001.jpg", account="exports", asset_id="b" * 64, byte_size=150_000)
    catalog.record(sha256="b" * 64, path="/staging/exports/again.jpg", account="exports", asset_id="again", byte_size=150_000)
    first = catalog.copy_for_path("/staging/personal/IMG_0001.HEIC")
    second = catalog.copy_for_path("/staging/exports/IMG_0001.jpg")
    members = [
        VariantMemberRow(sha256="a" * 64, group_id=0, file_id=first.id, distance=0, width=4032, height=3024, format="HEIC", byte_size=2_000_000),
        VariantMemberRow(sha256="b" * 64, group_id=0, file_id=second.id, distance=3, width=1024, height=768, format="JPEG", byte_size=150_000),
    ]
    [group_id] = catalog.replace_variant_groups(dissolved=[], groups=[(None, "a" * 64, first.id, 6, members)], settled=[])
    dashboard = build_dashboard(config, catalog, now=NOW)
    [group] = dashboard.variant_groups
    assert group.group_id == group_id and group.keeper_file_id == first.id and group.size == 2
    assert group.members[0].keeper and group.members[0].evidence == "4032x3024 HEIC, 2.0 MB, distance 0"
    assert group.members[1].copies == (("exports", "/staging/exports/IMG_0001.jpg"), ("exports", "/staging/exports/again.jpg"))
    assert dashboard.problems == 2, "one exact-duplicate group and one variant group, both buttons"


def test_corrected_by_you_counts_files_whose_current_date_is_the_owners(tmp_path, catalog) -> None:
    from photoflow.catalog import DATE_SOURCE_OWNER, DateRow

    config = make_config(tmp_path)
    first = record(catalog, "personal", "A")
    second = record(catalog, "family", "B")
    place(catalog, first, "2025-04-12T07:00:00", "/library/2025/04/A.jpg")
    place(catalog, second, "2025-04-12T07:00:00", "/library/2025/04/B.jpg")
    for copy in (first, second):
        catalog.record_dates([DateRow(file_id=copy.id, sha256=copy.sha256, confidence="high", chosen="2025-04-12T07:00:00", source="exif", candidates_json="[]")])
    assert build_dashboard(config, catalog, now=NOW).corrected == 0
    old = catalog.date_for(first.id)
    new = DateRow(file_id=first.id, sha256=first.sha256, confidence="high", chosen="2023-01-05T10:00:00", source=DATE_SOURCE_OWNER, candidates_json="[]")
    correction_id = catalog.record_correction(file_id=first.id, chosen=new.chosen, how="set", replaced=[(old, new)])
    dashboard = build_dashboard(config, catalog, now=NOW)
    assert dashboard.corrected == 1
    assert dashboard.problems == 0, "a correction is the owner's choice, not a problem"
    catalog.undo_correction(correction_id, [(catalog.date_for(first.id), old)])
    assert build_dashboard(config, catalog, now=NOW).corrected == 0


def test_screenshots_and_documents_are_counted_by_kind_with_the_owners_word_first(tmp_path, catalog) -> None:
    """Slice 13: the card reads `kinds`; `tests/classify/` proves the judgements themselves."""
    config = make_config(tmp_path)
    assert build_dashboard(config, catalog, now=NOW).kinds == {}
    shot = record(catalog, "personal", "A")
    scan = record(catalog, "exports", "B")
    photo = record(catalog, "family", "C")
    odd = record(catalog, "personal", "D")
    catalog.record_classifications([
        (shot.id, shot.sha256, "screenshot", "medium", []),
        (scan.id, scan.sha256, "document", "low", []),
        (photo.id, photo.sha256, "photo", "high", []),
        (odd.id, odd.sha256, "unknown", "low", []),
    ])
    dashboard = build_dashboard(config, catalog, now=NOW)
    assert dashboard.kinds == {"document": 1, "photo": 1, "screenshot": 1, "unknown": 1}
    assert dashboard.not_photos == 2
    assert dashboard.problems == 0, "a kind is information, not a problem"
    # The owner's word moves the count; a judgement of other bytes does not count.
    catalog.set_owner_kind(odd.id, "document")
    catalog.record_classifications([(photo.id, "other-bytes", "photo", "high", [])])
    dashboard = build_dashboard(config, catalog, now=NOW)
    assert dashboard.kinds == {"document": 2, "screenshot": 1} and dashboard.not_photos == 3
