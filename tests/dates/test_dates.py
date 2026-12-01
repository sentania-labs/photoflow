"""`photoflow dates`: crafted files staged for real, decided against the catalog.

Every test stages files through `run_download` with the offline fake and
the SQLite catalog in tmp, with payloads built by `synthetic_media` so each
file carries exactly the tags the case needs, then runs the dates pass and
asserts the `dates` rows, the audit lines, the run row and the summary.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from photoflow.catalog import SCHEMA_VERSION, Catalog, calculate_hash
from photoflow.cli import ConfigError, load_config, main, run_dates_command, run_download, run_status
from photoflow.coverage import CoverageRecord
from photoflow.dates import DATES_SCOPE, run_dates
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.fake import FakeSource, make_record_pair
from synthetic_media import heic_bytes, jpeg_bytes, mov_bytes, tiff_bytes

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"
book_year_start_month = 4
book_year_start_day = 1
default = "last-month"
{dates}
[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"

[[accounts]]
name = "secondary"
apple_id = "someone.else@example.invalid"
session_dir = "{root}/sessions/secondary"
"""

#: The iCloud asset date every staged record carries: noon UTC, 07:00 in Chicago.
ASSET_DATE = datetime(2025, 4, 12, 12, tzinfo=UTC)
AGREEING_EXIF = "2025:04:12 07:00:00"
AGREEING_QT = "2025-04-12T06:59:58-0500"


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]

    def item(self, role: str = "original", asset_id: str | None = None) -> dict[str, object]:
        items = [
            f for f in self.of("dates.item")
            if f["role"] == role and (asset_id is None or f["asset_id"] == asset_id)
        ]
        assert len(items) == 1, items
        return items[0]


def write_config(tmp_path: Path, dates: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), dates=dates), encoding="utf-8")
    return path


@pytest.fixture
def config(tmp_path: Path):
    return load_config(write_config(tmp_path))


@pytest.fixture
def catalog(config):
    with Catalog(config.catalog_path) as catalog:
        yield catalog


def stage(
    config,
    catalog,
    files: dict[str, bytes],
    *,
    account: str = "primary",
    live: dict[str, bytes] | None = None,
    filenames: dict[str, str] | None = None,
    sink=None,
) -> Path:
    """Import one asset per entry of `files` (asset id to bytes), with optional MOV halves."""
    live = live or {}
    filenames = filenames or {}
    records = [
        make_record_pair(
            asset_id,
            asset_date=ASSET_DATE,
            filename=filenames.get(asset_id, f"IMG_{asset_id}.HEIC"),
            url=f"https://example.invalid/{asset_id}",
            byte_size=len(data),
            with_video_complement=asset_id in live,
            complement_url=f"https://example.invalid/{asset_id}.mov",
            complement_size=len(live.get(asset_id, b"")),
        )
        for asset_id, data in files.items()
    ]
    payloads = {f"https://example.invalid/{a}": d for a, d in files.items()}
    payloads.update({f"https://example.invalid/{a}.mov": d for a, d in live.items()})
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    report = run_download(
        config,
        account_name=account,
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=sink or RecordingSink(),
        index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / f"coverage-{account}.json"),
        open_source=lambda **_: FakeSource(records, payloads=payloads),
        password_provider=lambda: "unused",
        stream=io.StringIO(),
    )
    assert report.status is RunStatus.OK, report
    return config.staging_root / account


def dates(config, catalog, sink=None, *, account: str = "primary"):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    report = run_dates(config, account_name=account, sink=sink, catalog=catalog, stream=stream)
    return report, sink, stream.getvalue()


def rows_for(catalog, account: str = "primary") -> dict[tuple[str, str], object]:
    out = {}
    for copy in catalog.copies_for_account(account):
        out[(copy.asset_id, copy.role)] = catalog.current_date_for(copy)
    return out


# ----------------------------------------------------------------------
# Confidence per file
# ----------------------------------------------------------------------


def test_exif_agreeing_with_the_icloud_asset_date_is_high(config, catalog) -> None:
    heic = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))
    jpeg = jpeg_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, offset_original="-05:00"))
    stage(config, catalog, {"A": heic, "B": jpeg})
    report, sink, text = dates(config, catalog)
    assert report.status is RunStatus.OK and report.exit_code == ExitCode.OK
    assert (report.undecided, report.decided, report.high) == (2, 2, 2)
    rows = rows_for(catalog)
    a, b = rows[("A", "original")], rows[("B", "original")]
    assert a.confidence == "high" and a.source == "exif" and a.chosen == "2025-04-12T07:00:00"
    assert b.confidence == "high" and b.source == "exif" and b.chosen == "2025-04-12T07:00:00-05:00"
    candidates = json.loads(a.candidates_json)
    assert [c["source"] for c in candidates] == ["exif", "icloud_asset_date", "filesystem"]
    assert candidates[1]["value"] == "2025-04-12T12:00:00+00:00"
    item = sink.item(asset_id="A")
    assert item["confidence"] == "high" and item["source"] == "exif"
    assert item["chosen"] == "2025-04-12T07:00:00" and len(item["candidates"]) == 3
    assert "primary: dates ok (undecided 2, decided 2, high 2, medium 0, low 0, conflict 0, paired 0, unreadable 0)" in text
    run = catalog.last_run("primary", "dates")
    assert run is not None and run.status == "complete" and run.period == DATES_SCOPE
    assert run.counts["decided"] == 2 and run.counts["high"] == 2
    # A dates pass is never an account's last successful import.
    assert catalog.last_successful_run("primary").kind == "download"


def test_stopping_mid_pass_returns_after_the_current_asset_and_a_rerun_decides_the_rest_once(config, catalog) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED
    from photoflow.dates import DATES_SCOPE

    stage(
        config,
        catalog,
        {name: heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF[:-1] + str(n))) for n, name in enumerate("ABCDE")},
    )
    assert len(catalog.undecided_files("primary")) == 5

    stopper = StopAfter(RecordingSink(), "dates.item", 2)
    with stopper.running():
        report = run_dates(config, account_name="primary", sink=stopper, catalog=catalog, stream=io.StringIO())
    assert report.status is RunStatus.STOPPED and report.decided == 2
    assert len(stopper.of("dates.item")) == 2, "it returned after the asset it was on"
    run = catalog.last_run("primary", "dates")
    assert run.finished and run.status == RUN_STOPPED and run.period == DATES_SCOPE
    assert len(catalog.undecided_files("primary")) == 3, "the assets before the stop are decided whole, the rest are untouched"

    rerun, sink, _ = dates(config, catalog)
    assert rerun.status is RunStatus.OK and rerun.undecided == 3 and rerun.decided == 3
    assert len(sink.of("dates.item")) == 3 and catalog.undecided_files("primary") == []
    assert catalog.last_run("primary", "dates").status == "complete"
    again, _, _ = dates(config, catalog)
    assert again.undecided == 0 and again.decided == 0


def test_a_file_with_no_readable_tags_has_only_the_icloud_date_and_is_medium(config, catalog) -> None:
    stage(config, catalog, {"A": b"not a photo at all", "B": jpeg_bytes(None)})
    report, sink, _ = dates(config, catalog)
    assert report.medium == 2
    row = rows_for(catalog)[("A", "original")]
    assert row.confidence == "medium" and row.source == "icloud_asset_date"
    assert row.chosen == "2025-04-12T12:00:00+00:00"
    assert "unrecognised container" in row.note
    assert "no EXIF segment" in rows_for(catalog)[("B", "original")].note


def test_exif_disagreeing_with_the_icloud_asset_date_is_a_conflict_with_nothing_chosen(config, catalog) -> None:
    stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))})
    report, sink, text = dates(config, catalog)
    assert report.status is RunStatus.OK and report.conflict == 1
    row = rows_for(catalog)[("A", "original")]
    assert row.confidence == "conflict" and row.chosen is None and row.source is None
    values = {(c["source"], c["value"]) for c in json.loads(row.candidates_json)}
    assert ("exif", "2023-01-05T10:00:00") in values
    assert ("icloud_asset_date", "2025-04-12T12:00:00+00:00") in values
    assert sink.item()["confidence"] == "conflict" and sink.item()["chosen"] is None
    assert catalog.dates_for_account("primary", "conflict")[0].file_id == row.file_id
    assert "conflict 1" in text


def test_the_configured_tolerance_decides_agreement(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path, dates='\n[dates]\ntolerance_seconds = 5\n'))
    assert config.dates.tolerance.total_seconds() == 5
    with Catalog(config.catalog_path) as catalog:
        # 07:00:30 local against 12:00:00Z: 30 seconds apart.
        stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original="2025:04:12 07:00:30"))})
        report, _, _ = dates(config, catalog)
        assert report.conflict == 1
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, dates='\n[dates]\ntolerance_seconds = "two minutes"\n'))
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, dates='\n[dates]\ntolerance_seconds = -1\n'))


def test_without_metadata_or_an_inventory_date_the_filename_then_the_mtime_decide_low(config, catalog) -> None:
    # Rows written straight into the catalog, as a local-folder source (slice 6)
    # or a v1 migration leaves them: no inventory entry, so no iCloud date.
    folder = config.staging_root / "primary"
    folder.mkdir(parents=True)
    named = folder / "IMG_20250412_140322.HEIC"
    named.write_bytes(heic_bytes(None))
    plain = folder / "IMG_0001.HEIC"
    plain.write_bytes(b"\x00\x01\x02")
    when = datetime(2025, 4, 12, 19, 3, 22, tzinfo=UTC).timestamp()
    os.utime(plain, (when, when))
    for path in (named, plain):
        catalog.record(
            sha256=calculate_hash(path), path=path.as_posix(), account="primary",
            asset_id=path.stem, byte_size=path.stat().st_size,
        )
    report, sink, _ = dates(config, catalog)
    assert report.low == 2 and report.status is RunStatus.OK
    rows = rows_for(catalog)
    by_name = rows[("IMG_20250412_140322", "original")]
    assert by_name.confidence == "low" and by_name.source == "filename"
    assert by_name.chosen == "2025-04-12T14:03:22"
    by_mtime = rows[("IMG_0001", "original")]
    assert by_mtime.confidence == "low" and by_mtime.source == "filesystem"
    assert by_mtime.chosen == "2025-04-12T19:03:22+00:00"


def test_the_original_filename_from_the_inventory_is_the_one_searched(config, catalog) -> None:
    # iCloud's original name carries the date; the staged name carries the id7 suffix too.
    stage(config, catalog, {"A": jpeg_bytes(None)}, filenames={"A": "2024-07-04 18.30.00.jpg"})
    row_before = catalog.inventory_entry("primary", "A")
    assert row_before is not None and row_before.filename == "2024-07-04 18.30.00.jpg"
    # Remove the iCloud date so the filename is what is left to decide from.
    catalog.conn.execute("UPDATE icloud_inventory SET asset_date = NULL WHERE asset_id = 'A'")
    report, _, _ = dates(config, catalog)
    row = rows_for(catalog)[("A", "original")]
    assert row.confidence == "low" and row.source == "filename" and row.chosen == "2024-07-04T18:30:00"


# ----------------------------------------------------------------------
# Live Photo pairs
# ----------------------------------------------------------------------


def test_a_live_photo_video_half_shares_the_stills_decision(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-1"))
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")
    stage(config, catalog, {"A": still}, live={"A": video})
    report, sink, text = dates(config, catalog)
    assert (report.decided, report.high, report.paired) == (2, 2, 1)
    rows = rows_for(catalog)
    still_row, video_row = rows[("A", "original")], rows[("A", "complement")]
    assert still_row.confidence == "high" and still_row.content_identifier == "CID-1"
    assert video_row.confidence == "high" and video_row.source == "exif"
    assert video_row.chosen == still_row.chosen
    assert video_row.paired_with == still_row.file_id
    assert video_row.content_identifier == "CID-1"
    # The video's own evidence is still what its candidates show.
    assert [c["source"] for c in json.loads(video_row.candidates_json)] == [
        "quicktime", "icloud_asset_date", "filesystem",
    ]
    assert sink.item("complement")["paired_with"] == still_row.file_id
    assert "paired 1" in text


def test_a_live_photo_whose_halves_disagree_is_a_conflict_on_both(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-2"))
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-2")
    stage(config, catalog, {"A": still}, live={"A": video})
    report, sink, _ = dates(config, catalog)
    assert report.conflict == 2 and report.paired == 0 and report.high == 0
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("A", "complement")].confidence == "conflict"
    assert rows[("A", "complement")].paired_with == rows[("A", "original")].file_id
    assert "halves disagree" in rows[("A", "original")].note
    assert catalog.date_totals("primary").conflict == 2


def test_halves_with_different_identifiers_are_decided_on_their_own(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-3"))
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-other")
    stage(config, catalog, {"A": still}, live={"A": video})
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "high"
    # The video's own quicktime date disagrees with the iCloud date: its own conflict.
    assert rows[("A", "complement")].confidence == "conflict"
    assert rows[("A", "complement")].paired_with is None
    assert report.paired == 0


def test_a_video_half_decided_later_still_pairs_with_its_recorded_still(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-4"))
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-4")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    still_row = rows_for(catalog)[("A", "original")]
    # The video half is re-staged with new bytes: undecided again, alone.
    video_copy = next(c for c in catalog.copies_for_account("primary") if c.role == "complement")
    new_video = mov_bytes(creationdate="2025-04-12T06:59:50-0500", content_identifier="CID-4")
    Path(video_copy.path).write_bytes(new_video)
    catalog.record(
        sha256=calculate_hash(video_copy.path), path=video_copy.path, account="primary",
        asset_id="A", byte_size=len(new_video), role="complement",
    )
    assert [c.role for c in catalog.undecided_files("primary")] == ["complement"]
    report, _, _ = dates(config, catalog)
    assert report.paired == 1
    video_row = rows_for(catalog)[("A", "complement")]
    assert video_row.paired_with == still_row.file_id and video_row.chosen == still_row.chosen


# ----------------------------------------------------------------------
# Resumability and the catalog
# ----------------------------------------------------------------------


class InterruptAfter:
    """A sink that raises KeyboardInterrupt after N `dates.item` records."""

    def __init__(self, inner: RecordingSink, after: int) -> None:
        self.inner = inner
        self.after = after

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.inner.emit(event, fields)
        if event == "dates.item" and len(self.inner.of("dates.item")) == self.after:
            raise KeyboardInterrupt


def test_an_interrupted_pass_is_recorded_incomplete_and_the_rerun_finishes_it(config, catalog) -> None:
    files = {
        f"A{i}": heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF)) for i in range(4)
    }
    stage(config, catalog, files)
    inner = RecordingSink()
    with pytest.raises(KeyboardInterrupt):
        run_dates(
            config, account_name="primary", sink=InterruptAfter(inner, 2), catalog=catalog,
            stream=io.StringIO(),
        )
    run = catalog.last_run("primary", "dates")
    assert run is not None and run.status == "incomplete" and run.counts == {"interrupted": True}
    # The audit item for the second file was emitted before the interrupt,
    # but its asset's transaction never committed: it is still undecided.
    # Only whole assets are ever on disk.
    decided_before = {r.file_id for r in catalog.dates_for_account("primary")}
    assert len(decided_before) == 1
    assert len(catalog.undecided_files("primary")) == 3

    report, sink, _ = dates(config, catalog)
    assert report.status is RunStatus.OK
    assert (report.undecided, report.decided) == (3, 3)
    assert len(catalog.dates_for_account("primary")) == 4
    assert catalog.undecided_files("primary") == []
    assert catalog.conn.execute("SELECT COUNT(*) FROM dates").fetchone()[0] == 4
    assert catalog.last_run("primary", "dates").status == "complete"

    # A third pass has nothing to do and says so.
    report, sink, text = dates(config, catalog)
    assert (report.undecided, report.decided) == (0, 0)
    assert sink.of("dates.item") == []
    assert "undecided 0, decided 0" in text


def test_a_file_that_cannot_be_read_is_left_undecided_and_the_run_is_incomplete(config, catalog) -> None:
    folder = stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF)), "B": jpeg_bytes(None)})
    copy_b = next(c for c in catalog.copies_for_account("primary") if c.asset_id == "B")
    Path(copy_b.path).unlink()
    report, sink, text = dates(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.exit_code == ExitCode.INCOMPLETE
    assert (report.decided, report.unreadable) == (1, 1)
    assert sink.of("dates.unreadable")[0]["asset_id"] == "B"
    assert [c.asset_id for c in catalog.undecided_files("primary")] == ["B"]
    assert catalog.last_run("primary", "dates").status == "incomplete"
    assert "could not be read" in text and "photoflow verify --account primary" in text
    assert catalog.date_totals("primary").undecided == 1


def test_a_file_restaged_with_other_bytes_is_undecided_again(config, catalog) -> None:
    stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))})
    dates(config, catalog)
    copy = catalog.copies_for_account("primary")[0]
    first = catalog.date_for(copy.id)
    assert first.confidence == "high"
    changed = heic_bytes(tiff_bytes(datetime_original="2021:02:03 04:05:06"))
    Path(copy.path).write_bytes(changed)
    catalog.record(
        sha256=calculate_hash(copy.path), path=copy.path, account="primary", asset_id="A",
        byte_size=len(changed),
    )
    assert catalog.current_date_for(catalog.copies_for_account("primary")[0]) is None
    assert catalog.date_totals("primary").undecided == 1
    report, _, _ = dates(config, catalog)
    assert report.decided == 1
    second = catalog.date_for(copy.id)
    assert second.confidence == "conflict" and second.sha256 != first.sha256
    # One row per file, replaced, never duplicated.
    assert catalog.conn.execute("SELECT COUNT(*) FROM dates").fetchone()[0] == 1


def test_bytes_that_differ_from_the_catalog_are_not_decided_under_the_recorded_hash(config, catalog) -> None:
    # The file is overwritten on disk without the catalog hearing of it. A
    # decision made from those bytes must not be stamped with the recorded
    # hash: the file is left undecided and reported, and once the original
    # bytes are back the rerun decides them.
    original = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))
    stage(config, catalog, {"A": original})
    copy = catalog.copies_for_account("primary")[0]
    Path(copy.path).write_bytes(heic_bytes(tiff_bytes(datetime_original="2020:04:12 07:00:00")))
    report, sink, text = dates(config, catalog)
    assert report.status is RunStatus.INCOMPLETE
    assert (report.decided, report.unreadable) == (0, 1)
    assert "not the bytes the catalog recorded" in sink.of("dates.unreadable")[0]["message"]
    assert catalog.date_for(copy.id) is None
    assert catalog.date_totals("primary").undecided == 1

    Path(copy.path).write_bytes(original)
    report, _, _ = dates(config, catalog)
    assert report.status is RunStatus.OK and report.decided == 1
    assert catalog.current_date_for(copy).confidence == "high"


def test_a_naive_exif_clock_that_only_another_zone_would_reconcile_is_medium(config, catalog) -> None:
    # 00:30 with no OffsetTime against an iCloud instant of 18:30 Chicago the
    # evening before: only +01:00 fits. Possible agreement is not agreement.
    stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original="2025:04:12 00:30:00"))})
    catalog.conn.execute(
        "UPDATE icloud_inventory SET asset_date = ? WHERE asset_id = 'A'", ("2025-04-11T23:30:00+00:00",)
    )
    report, _, _ = dates(config, catalog)
    assert (report.medium, report.high, report.conflict) == (1, 0, 0)
    row = rows_for(catalog)[("A", "original")]
    assert row.chosen == "2025-04-12T00:30:00" and "no timezone" in row.note


def test_a_still_whose_offset_is_z_agrees_with_the_icloud_date_without_a_hold(config, catalog) -> None:
    # iOS writes "Z" for Greenwich time: 12:00 with Z is the iCloud instant of 12:00Z,
    # whatever the configured zone, so the file is high and nothing waits for review.
    stage(config, catalog, {"A": heic_bytes(tiff_bytes(
        datetime_original="2025:04:12 12:00:00", offset_original="Z",
        create_date="2025:04:12 12:00:00", offset_digitized="Z",
    ))})
    report, _, _ = dates(config, catalog)
    assert (report.high, report.medium, report.conflict) == (1, 0, 0)
    row = rows_for(catalog)[("A", "original")]
    assert row.confidence == "high" and row.chosen == "2025-04-12T12:00:00+00:00"


def test_files_held_ambiguous_before_z_was_understood_are_judged_again_on_reopen(config, catalog) -> None:
    from photoflow.catalog import DATE_SOURCE_OWNER
    from photoflow.metadata import AMBIGUOUS_ZONE_NOTE

    stage(config, catalog, {"A": heic_bytes(tiff_bytes(
        datetime_original="2025:04:12 12:00:00", offset_original="Z"
    )), "B": heic_bytes(tiff_bytes(datetime_original="2025:04:12 12:00:00", offset_original="Z", make="Other"))})
    dates(config, catalog)
    file_a, file_b = (catalog.current_date_for(c).file_id for c in catalog.copies_for_account("primary"))
    # The state an older version left: both held ambiguous, B by the owner's own correction.
    note = f"exif has no timezone; {AMBIGUOUS_ZONE_NOTE}"
    catalog.conn.execute("UPDATE dates SET confidence = 'medium', note = ?", (note,))
    catalog.conn.execute("UPDATE dates SET source = ? WHERE file_id = ?", (DATE_SOURCE_OWNER, file_b))
    catalog.conn.execute("UPDATE schema_version SET version = 22")
    catalog.conn.commit()

    with Catalog(config.catalog_path) as reopened:
        assert reopened.schema_version == SCHEMA_VERSION
        assert [c.id for c in reopened.undecided_files("primary")] == [file_a]
        report, _, _ = dates(config, reopened)
        assert (report.decided, report.high) == (1, 1)
        assert reopened.dates_for_account("primary", "high")[0].file_id == file_a
        owner = next(r for r in reopened.dates_for_account("primary") if r.file_id == file_b)
        assert owner.source == DATE_SOURCE_OWNER and owner.confidence == "medium"


def test_two_accounts_each_get_their_own_pass_and_the_worst_exit_code(config, catalog) -> None:
    stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))})
    stage(config, catalog, {"S": jpeg_bytes(None)}, account="secondary")
    copy_s = catalog.copies_for_account("secondary")[0]
    Path(copy_s.path).unlink()
    sink = RecordingSink()
    stream = io.StringIO()
    reports = run_dates_command(config, account_name=None, sink=sink, index=catalog, stream=stream)
    assert [r.status for r in reports] == [RunStatus.OK, RunStatus.INCOMPLETE]
    from photoflow.cli import worst_exit_code

    assert worst_exit_code(reports) == ExitCode.INCOMPLETE
    assert len(catalog.runs_for("primary", "dates")) == 1
    assert len(catalog.runs_for("secondary", "dates")) == 1
    assert stream.getvalue().count(": dates ") == 2


def test_a_crash_inside_the_walk_closes_the_run_row_as_failed(config, catalog, monkeypatch) -> None:
    stage(config, catalog, {"A": heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF))})

    def explode(*args, **kwargs):
        raise RuntimeError("simulated")

    monkeypatch.setattr("photoflow.dates.decide_file", explode)
    with pytest.raises(RuntimeError):
        dates(config, catalog)
    run = catalog.last_run("primary", "dates")
    assert run.status == "failed" and run.counts == {"crashed": True}


# ----------------------------------------------------------------------
# The CLI and status
# ----------------------------------------------------------------------


def test_the_dates_subcommand_through_main_writes_the_audit_log_and_status_shows_the_counts(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        stage(
            config,
            catalog,
            {
                "A": heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-9")),
                "B": heic_bytes(tiff_bytes(datetime_original="2020:01:01 00:00:00")),
                "C": b"nothing",
            },
            live={"A": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-9")},
        )
    stream = io.StringIO()
    code = main(["--config", str(config_path), "dates", "--account", "primary"], stream=stream)
    assert code == 0, stream.getvalue()
    assert "primary: dates ok (undecided 4, decided 4, high 2, medium 1, low 0, conflict 1, paired 1, unreadable 0)" in stream.getvalue()

    log = config.audit_log_dir / "photoflow.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    items = [r for r in records if r["event"] == "dates.item"]
    assert len(items) == 4
    by_key = {(r["asset_id"], r["role"]): r for r in items}
    assert by_key[("A", "original")]["confidence"] == "high"
    assert by_key[("A", "complement")]["paired_with"] == by_key[("A", "original")]["file_id"]
    assert by_key[("B", "original")]["confidence"] == "conflict"
    assert by_key[("C", "original")]["source"] == "icloud_asset_date"
    assert all("ts" in r and "run_id" in r for r in items)
    finished = [r for r in records if r["event"] == "dates.finished"]
    assert finished[-1]["status"] == "ok" and finished[-1]["conflict"] == 1
    assert not any("https://" in json.dumps(r) for r in items)

    stream = io.StringIO()
    assert main(["--config", str(config_path), "status", "--account", "primary"], stream=stream) == 0
    lines = stream.getvalue().splitlines()
    assert lines[-2] == "primary: dates: high 2, medium 1, low 0, conflict 1, not yet decided 0"
    assert lines[-1] == "primary: library: placed 0, held for review 0, pending 4"

    # The run row and the schema, as sqlite sees them.
    raw = sqlite3.connect(config.catalog_path)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION
    assert raw.execute("SELECT kind, status FROM runs ORDER BY id DESC LIMIT 1").fetchone() == ("dates", "complete")
    raw.close()

    # A second invocation decides nothing and still exits 0.
    stream = io.StringIO()
    assert main(["--config", str(config_path), "dates"], stream=stream) == 0
    assert "primary: dates ok (undecided 0, decided 0" in stream.getvalue()
    assert "secondary: dates ok (undecided 0, decided 0" in stream.getvalue()


def test_status_before_any_dates_pass_counts_everything_as_not_yet_decided(config, catalog) -> None:
    stage(config, catalog, {"A": jpeg_bytes(None), "B": jpeg_bytes(None)})
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream)
    assert stream.getvalue().splitlines()[-2] == (
        "primary: dates: high 0, medium 0, low 0, conflict 0, not yet decided 2"
    )


# ----------------------------------------------------------------------
# Live Photo pairs decided on different passes
# ----------------------------------------------------------------------


def test_halves_delivered_as_separate_assets_pair_by_identifier(config, catalog) -> None:
    # iCloud hands the still and the video over as two assets, no role
    # label joining them. The identifier in the bytes does. The video is a
    # year off: both halves are the conflict, the still's agreement with
    # its own iCloud date notwithstanding.
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-9"))
    video = mov_bytes(creationdate="2024-04-12T06:59:58-0500", content_identifier="CID-9")
    stage(config, catalog, {"A": still, "B": video}, filenames={"B": "IMG_B.MOV"})
    report, sink, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("B", "original")].confidence == "conflict"
    assert rows[("B", "original")].paired_with == rows[("A", "original")].file_id
    assert "halves disagree" in rows[("A", "original")].note
    # The still was written high with its own asset, then rewritten with
    # the pair: counted once, under its final decision.
    assert (report.decided, report.high, report.conflict, report.paired) == (2, 0, 2, 0)
    assert {f["asset_id"] for f in sink.of("dates.item")} == {"A", "B"}


def test_a_counterpart_asset_decided_on_an_earlier_pass_is_paired_when_its_half_arrives(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-10"))
    stage(config, catalog, {"A": still})
    report, _, _ = dates(config, catalog)
    assert report.high == 1
    still_row = rows_for(catalog)[("A", "original")]

    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-10")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_B.MOV"})
    assert [c.asset_id for c in catalog.undecided_files("primary")] == ["B"]
    report, sink, _ = dates(config, catalog)
    assert report.paired == 1
    rows = rows_for(catalog)
    assert rows[("B", "original")].paired_with == still_row.file_id
    assert rows[("B", "original")].chosen == still_row.chosen
    assert rows[("B", "original")].confidence == "high"
    # Both rows were written this pass and both have an audit line.
    assert {f["asset_id"] for f in sink.of("dates.item")} == {"A", "B"}


def test_two_stills_under_one_identifier_are_decided_on_their_own(config, catalog) -> None:
    # A HEIC and a JPEG export share an identifier; neither is a video half.
    a = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-11"))
    b = jpeg_bytes(tiff_bytes(datetime_original="2019:04:12 07:00:00", content_identifier="CID-11"))
    stage(config, catalog, {"A": a, "B": b}, filenames={"B": "IMG_B.JPG"})
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "high"
    assert rows[("B", "original")].confidence == "conflict"  # its own, against the iCloud date
    assert rows[("B", "original")].paired_with is None and report.paired == 0


def test_a_video_that_only_another_zone_would_fit_to_a_confirmed_still_is_a_conflict(config, catalog) -> None:
    # The still's wall clock (no OffsetTime) is confirmed by the iCloud
    # date in the configured zone: 07:00 Chicago is 12:00Z. The video says
    # 14:00Z. An offset of -07:00 would fit the wall clock, but the still's
    # zone is known, so the halves disagree and both are the conflict.
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-12"))
    video = mov_bytes(creationdate="2025-04-12T09:00:00-0500", content_identifier="CID-12")
    stage(config, catalog, {"A": still}, live={"A": video})
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("A", "complement")].confidence == "conflict"
    assert report.conflict == 2 and report.paired == 0 and report.high == 0


def test_an_unreadable_counterpart_leaves_the_new_half_undecided_and_the_run_incomplete(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-13"))
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    still_copy = catalog.copies_for_account("primary")[0]
    Path(still_copy.path).rename(still_copy.path + ".aside")

    video = mov_bytes(creationdate="2025-04-12T09:00:00-0500", content_identifier="CID-13")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_B.MOV"})
    report, sink, text = dates(config, catalog)
    assert report.status is RunStatus.INCOMPLETE
    assert (report.decided, report.unreadable) == (0, 1)
    unreadable = sink.of("dates.unreadable")[0]
    assert unreadable["asset_id"] == "A" and "counterpart" in unreadable["message"]
    assert [c.asset_id for c in catalog.undecided_files("primary")] == ["B"]
    assert "photoflow verify" in text

    Path(still_copy.path + ".aside").rename(still_copy.path)
    report, _, _ = dates(config, catalog)
    assert report.status is RunStatus.OK
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("B", "original")].confidence == "conflict"
    assert rows[("B", "original")].paired_with == rows[("A", "original")].file_id


def test_a_jpeg_export_arriving_later_does_not_dissolve_an_established_pair(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-14"))
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-14")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == rows[("A", "complement")].confidence == "conflict"

    export = jpeg_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-14"))
    stage(config, catalog, {"C": export}, filenames={"C": "IMG_C.JPG"})
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    # The video still pairs with the still from its own asset; the export
    # is decided on its own.
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("A", "complement")].confidence == "conflict"
    assert rows[("A", "complement")].paired_with == rows[("A", "original")].file_id
    assert rows[("C", "original")].confidence == "high" and rows[("C", "original")].paired_with is None
    assert report.paired == 0


def test_one_identifier_across_three_assets_counts_each_video_once(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-15"))
    good = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-15")
    stage(config, catalog, {"A": still, "B": good, "C": good}, filenames={"B": "IMG_B.MOV", "C": "IMG_C.MOV"})
    report, _, _ = dates(config, catalog)
    assert report.paired == 2 and report.decided == 3 and report.high == 3
    rows = rows_for(catalog)
    assert rows[("B", "original")].paired_with == rows[("C", "original")].paired_with == rows[("A", "original")].file_id


def test_a_still_in_conflict_with_one_video_puts_every_video_it_pairs_with_in_conflict(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-16"))
    good = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-16")
    bad = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-16")
    stage(config, catalog, {"A": still, "B": good, "C": bad}, filenames={"B": "IMG_B.MOV", "C": "IMG_C.MOV"})
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert {rows[k].confidence for k in (("A", "original"), ("B", "original"), ("C", "original"))} == {"conflict"}
    assert report.conflict == 3 and report.paired == 0 and report.high == 0


def test_a_still_restored_after_its_video_was_decided_is_paired_on_the_rerun(config, catalog) -> None:
    # Pass one cannot read the still: the video is decided alone, in its
    # own conflict. Pass two, after the still is back, judges the pair whole.
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-5"))
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-5")
    stage(config, catalog, {"A": still}, live={"A": video})
    still_copy = next(c for c in catalog.copies_for_account("primary") if c.role == "original")
    Path(still_copy.path).rename(still_copy.path + ".aside")
    report, _, _ = dates(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.unreadable == 1
    assert rows_for(catalog)[("A", "complement")].paired_with is None

    Path(still_copy.path + ".aside").rename(still_copy.path)
    report, sink, _ = dates(config, catalog)
    assert report.status is RunStatus.OK
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("A", "complement")].confidence == "conflict"
    assert rows[("A", "complement")].paired_with == rows[("A", "original")].file_id
    assert "halves disagree" in rows[("A", "original")].note
    # Both halves were written on this pass and both have an audit line.
    assert {f["role"] for f in sink.of("dates.item")} == {"original", "complement"}


def test_a_still_restaged_with_a_new_date_takes_its_video_half_with_it(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-6"))
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-6")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == rows[("A", "complement")].confidence == "high"

    still_copy = next(c for c in catalog.copies_for_account("primary") if c.role == "original")
    changed = heic_bytes(tiff_bytes(datetime_original="2025:04:12 09:00:00", offset_original="-05:00", content_identifier="CID-6"))
    Path(still_copy.path).write_bytes(changed)
    catalog.record(
        sha256=calculate_hash(still_copy.path), path=still_copy.path, account="primary",
        asset_id="A", byte_size=len(changed),
    )
    assert [c.role for c in catalog.undecided_files("primary")] == ["original"]
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    # The still now disagrees with the iCloud date: its own conflict, and
    # the video no longer shares a decision the still does not have.
    assert rows[("A", "original")].confidence == "conflict"
    assert rows[("A", "complement")].confidence == "conflict"
    assert rows[("A", "complement")].paired_with == rows[("A", "original")].file_id
    assert report.paired == 0


def test_a_video_half_fixed_later_clears_the_pairs_stale_conflict(config, catalog) -> None:
    still = heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier="CID-7"))
    bad_video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-7")
    stage(config, catalog, {"A": still}, live={"A": bad_video})
    dates(config, catalog)
    assert rows_for(catalog)[("A", "original")].confidence == "conflict"

    video_copy = next(c for c in catalog.copies_for_account("primary") if c.role == "complement")
    good_video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-7")
    Path(video_copy.path).write_bytes(good_video)
    catalog.record(
        sha256=calculate_hash(video_copy.path), path=video_copy.path, account="primary",
        asset_id="A", byte_size=len(good_video), role="complement",
    )
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "high"
    assert rows[("A", "complement")].confidence == "high"
    assert rows[("A", "complement")].paired_with == rows[("A", "original")].file_id
    assert report.paired == 1


def test_a_still_with_only_a_weak_date_does_not_put_its_pair_in_a_fake_conflict(config, catalog) -> None:
    # The still carries the identifier but no date tag; with no iCloud date
    # its evidence is the mtime. The video has a real date. No conflict.
    still = heic_bytes(tiff_bytes(content_identifier="CID-8"))
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-8")
    stage(config, catalog, {"A": still}, live={"A": video})
    catalog.conn.execute("UPDATE icloud_inventory SET asset_date = NULL WHERE asset_id = 'A'")
    report, _, _ = dates(config, catalog)
    rows = rows_for(catalog)
    assert rows[("A", "original")].confidence == "low"
    assert rows[("A", "complement")].confidence == "low"
    assert rows[("A", "complement")].paired_with == rows[("A", "original")].file_id
    assert report.conflict == 0
