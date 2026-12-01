"""`photoflow place` and `photoflow review`: synthetic staging trees moved for real.

Every test stages crafted files through `run_download` with the offline
fake, decides their dates with `run_dates`, then runs the place pass against
the SQLite catalog and a library root in tmp. The bytes on disk, the
`files` rows, the journal, the holds, the audit lines, the run row and the
summary are all asserted. Interruption is simulated by wrapping each step
of the move so it does its real work and then raises, which is what a
process dying immediately after that step looks like to the next run.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from photoflow import place as place_module
from photoflow.catalog import SCHEMA_VERSION, Catalog, DateRow, PlacementTotals, calculate_hash
from photoflow.cli import (
    ConfigError,
    load_config,
    main,
    run_download,
    run_place_command,
    run_review_command,
    run_status,
)
from photoflow.coverage import CoverageRecord
from photoflow.dates import run_dates
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.place import (
    HOLD_AMBIGUOUS,
    HOLD_CONFLICT,
    HOLD_LOW,
    HOLD_NO_EVIDENCE,
    HOLD_UNREADABLE,
    PLACE_SCOPE,
    STEPS,
    CopyFailed,
    library_name,
    run_place,
    year_month,
)
from photoflow.review import parse_review_date
from synthetic_media import heic_bytes, jpeg_bytes, mov_bytes, tiff_bytes

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"
{library}
[period]
timezone = "America/Chicago"
book_year_start_month = 4
book_year_start_day = 1
default = "last-month"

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

    def items(self, outcome: str | None = None) -> list[dict[str, object]]:
        return [f for f in self.of("place.item") if outcome is None or f["outcome"] == outcome]

    def item(self, asset_id: str, role: str = "original") -> dict[str, object]:
        found = [f for f in self.of("place.item") if f["asset_id"] == asset_id and f["role"] == role]
        assert len(found) == 1, found
        return found[0]


def write_config(tmp_path: Path, library: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), library=library), encoding="utf-8"
    )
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
    asset_dates: dict[str, datetime] | None = None,
    period_spec: str = "2025-04",
    sink=None,
):
    """Import one asset per entry of `files` (asset id to bytes), with optional MOV halves."""
    live = live or {}
    filenames = filenames or {}
    asset_dates = asset_dates or {}
    records = [
        make_record_pair(
            asset_id,
            asset_date=asset_dates.get(asset_id, ASSET_DATE),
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
        # One download at a time: with the default two, the files' ids follow
        # whichever transfer finished first, and a test that interrupts "the
        # first file placed" then interrupts a different file from run to run.
        replace(config, download_workers=1),
        account_name=account,
        period_spec=period_spec,
        limit=None,
        full_inventory=False,
        sink=sink or RecordingSink(),
        index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / f"coverage-{account}.json"),
        open_source=lambda **_: FakeSource(records, payloads=payloads),
        password_provider=lambda: "unused",
        stream=io.StringIO(),
    )
    return report


def dates(config, catalog, *, account: str = "primary"):
    report = run_dates(
        config, account_name=account, sink=RecordingSink(), catalog=catalog, stream=io.StringIO()
    )
    return report


def place(config, catalog, sink=None, *, account: str = "primary", dry_run: bool = False):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    report = run_place(
        config, account_name=account, sink=sink, catalog=catalog, stream=stream, dry_run=dry_run
    )
    return report, sink, stream.getvalue()


def copies(catalog, account: str = "primary") -> dict[tuple[str, str], object]:
    return {(c.asset_id, c.role): c for c in catalog.copies_for_account(account)}


def library_files(config) -> list[Path]:
    root = config.library_root
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def staging_files(config, account: str = "primary") -> list[Path]:
    folder = config.staging_root / account
    if not folder.exists():
        return []
    return sorted(p for p in folder.rglob("*") if p.is_file())


def high_heic(content_identifier: str | None = None) -> bytes:
    return heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier=content_identifier))


# ----------------------------------------------------------------------
# Placement
# ----------------------------------------------------------------------


def test_high_and_medium_files_are_placed_by_year_and_month_and_leave_staging(config, catalog) -> None:
    high = high_heic()
    medium = jpeg_bytes(None)  # no EXIF: the iCloud date alone, medium
    stage(config, catalog, {"A": high, "B": medium}, filenames={"B": "IMG_B.JPG"})
    dates(config, catalog)
    before = copies(catalog)
    report, sink, text = place(config, catalog)

    assert report.status is RunStatus.OK and report.exit_code == ExitCode.OK
    assert (report.candidates, report.placed, report.held, report.pending) == (2, 2, 0, 0)
    a_dest = config.library_root / "2025" / "04" / f"IMG_A-{calculate_hash_bytes(high)[:8]}.heic"
    b_dest = config.library_root / "2025" / "04" / f"IMG_B-{calculate_hash_bytes(medium)[:8]}.jpg"
    assert library_files(config) == sorted([a_dest, b_dest])
    assert a_dest.read_bytes() == high and b_dest.read_bytes() == medium
    assert staging_files(config) == []
    after = copies(catalog)
    assert after[("A", "original")].path == a_dest.as_posix()
    assert after[("B", "original")].path == b_dest.as_posix()
    assert after[("A", "original")].id == before[("A", "original")].id
    # The decision is still current: same row, same bytes.
    assert catalog.current_date_for(after[("A", "original")]).confidence == "high"

    item_a, item_b = sink.item("A"), sink.item("B")
    assert item_a["outcome"] == "placed" and item_a["reason"] == "high"
    assert item_a["dest_path"] == a_dest.as_posix() and item_a["path"] == before[("A", "original")].path
    assert (item_a["year"], item_a["month"], item_a["chosen"]) == ("2025", "04", "2025-04-12T07:00:00")
    assert item_b["reason"] == "medium" and item_b["chosen"] == "2025-04-12T12:00:00+00:00"
    assert not any("https://" in json.dumps(f) for f in sink.of("place.item"))

    journal = catalog.placements_for_file(after[("A", "original")].id)
    assert [j.state for j in journal] == ["done"]
    assert journal[0].source_path == before[("A", "original")].path and journal[0].reason == "high"
    assert journal[0].finished_at is not None
    assert catalog.open_placements("primary") == []
    assert catalog.unplaced_files("primary") == []
    assert catalog.placement_totals("primary") == PlacementTotals(placed=2, held=0, pending=0)

    run = catalog.last_run("primary", "place")
    assert run.status == "complete" and run.period == PLACE_SCOPE and run.counts["placed"] == 2
    assert catalog.last_successful_run("primary").kind == "download"
    assert "primary: place ok (candidates 2, placed 2, held 0, pending 0, recovered 0, rolled back 0, failed 0)" in text
    finished = sink.of("place.finished")[0]
    assert finished["placed"] == 2 and finished["status"] == "ok"


def calculate_hash_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_a_rerun_places_nothing_twice_and_a_redownload_recognises_the_library_copy(config, catalog) -> None:
    high = high_heic()
    stage(config, catalog, {"A": high})
    dates(config, catalog)
    place(config, catalog)
    [placed] = library_files(config)

    report, sink, text = place(config, catalog)
    assert (report.candidates, report.placed) == (0, 0) and sink.of("place.item") == []
    assert library_files(config) == [placed] and staging_files(config) == []
    assert "candidates 0, placed 0" in text
    assert catalog.conn.execute("SELECT COUNT(*) FROM placements").fetchone()[0] == 1

    # The same period downloaded again: the adapter recognises the asset by
    # its bytes and source at the library path and keeps that copy.
    download_sink = RecordingSink()
    report = stage(config, catalog, {"A": high}, sink=download_sink)
    assert report.status is RunStatus.OK and report.skipped == 1 and report.downloaded == 0
    assert library_files(config) == [placed] and staging_files(config) == []
    assert copies(catalog)[("A", "original")].path == placed.as_posix()
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


def test_the_folder_comes_from_the_chosen_date_read_in_the_configured_zone(config, catalog) -> None:
    # 03:00 UTC on May 1 is 22:00 on April 30 in Chicago: April's folder.
    late = datetime(2025, 5, 1, 3, tzinfo=UTC)
    stage(config, catalog, {"A": jpeg_bytes(None)}, asset_dates={"A": late}, filenames={"A": "IMG_A.JPG"})
    dates(config, catalog)
    report, sink, _ = place(config, catalog)
    assert report.placed == 1
    assert (sink.item("A")["year"], sink.item("A")["month"]) == ("2025", "04")
    assert library_files(config)[0].parent == config.library_root / "2025" / "04"
    # A wall clock without an offset is taken as written.
    from zoneinfo import ZoneInfo

    assert year_month("2024-12-31T23:30:00", ZoneInfo("America/Chicago")) == ("2024", "12")
    assert year_month("2025-01-01T04:30:00+00:00", ZoneInfo("America/Chicago")) == ("2024", "12")
    assert year_month("2025-01-01", ZoneInfo("America/Chicago")) == ("2025", "01")


def test_a_file_not_yet_decided_is_pending_and_the_run_still_succeeds(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic()})
    report, sink, text = place(config, catalog)
    assert report.status is RunStatus.OK and (report.pending, report.placed) == (1, 0)
    assert sink.item("A")["outcome"] == "pending" and sink.item("A")["reason"] == "undecided"
    assert "photoflow dates --account primary" in text
    assert staging_files(config) != [] and library_files(config) == []
    assert catalog.placement_totals("primary") == PlacementTotals(0, 0, 1)


# ----------------------------------------------------------------------
# Interruption at every step, recovery and rollback
# ----------------------------------------------------------------------


STEP_NAMES = [name for name, _ in STEPS]


def interrupt_after(monkeypatch: pytest.MonkeyPatch, step_name: str) -> None:
    """Make the named step do its real work and then die, once."""
    real = dict(STEPS)[step_name]
    fired = {"done": False}

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        if not fired["done"]:
            fired["done"] = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(place_module, f"_{step_name}" if step_name not in ("copy", "install", "delete") else {
        "copy": "_copy_to_partial", "install": "_install", "delete": "_delete_source",
    }[step_name], wrapped)


@pytest.mark.parametrize("step", STEP_NAMES)
def test_a_process_dying_after_any_step_loses_nothing_and_the_rerun_finishes_the_move(
    config, catalog, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    high = high_heic()
    other = jpeg_bytes(None)
    stage(config, catalog, {"A": high, "B": other}, filenames={"B": "IMG_B.JPG"})
    dates(config, catalog)
    source = Path(copies(catalog)[("A", "original")].path)
    file_id = copies(catalog)[("A", "original")].id

    interrupt_after(monkeypatch, step)
    with pytest.raises(KeyboardInterrupt):
        place(config, catalog)
    run = catalog.last_run("primary", "place")
    assert run.status == "incomplete" and run.counts == {"interrupted": True}

    # The invariant after the crash: at least one intact copy of the bytes
    # exists, the catalog names an intact copy, and no copy exists that
    # neither the catalog nor the journal accounts for.
    row = catalog.copy_by_id(file_id)
    journal = catalog.placements_for_file(file_id)
    assert len(journal) == 1
    dest = Path(journal[0].dest_path)
    partial = Path(journal[0].dest_path + ".partial")
    intact = [p for p in (source, dest, partial) if p.is_file() and calculate_hash(p) == row.sha256]
    assert intact, "the bytes are gone"
    assert Path(row.path).is_file() and calculate_hash(row.path) == row.sha256
    assert Path(row.path) in (source, dest)
    if step in ("journal", "copy", "install", "mark_copied"):
        assert row.path == source.as_posix()
    else:
        assert row.path == dest.as_posix()
    if step in ("delete", "mark_done"):
        assert not source.exists()

    monkeypatch.undo()
    report, sink, _ = place(config, catalog)
    assert report.status is RunStatus.OK
    assert not source.exists() and not partial.exists()
    assert dest.is_file() and dest.read_bytes() == high
    assert catalog.copy_by_id(file_id).path == dest.as_posix()
    # Exactly one library copy of A and one of B, nothing else anywhere.
    assert len(library_files(config)) == 2 and staging_files(config) == []
    states = [j.state for j in catalog.placements_for_file(file_id)]
    assert states[-1] == "done" and states.count("done") == 1
    assert catalog.open_placements("primary") == []
    assert catalog.placement_totals("primary") == PlacementTotals(2, 0, 0)
    if step == "mark_done":
        # The journal already said done: nothing to recover, only B to place.
        assert report.recovered == 0 and report.placed == 1
    elif step in ("record", "delete"):
        assert report.recovered == 1
    elif step in ("install", "mark_copied"):
        # The verified copy at dest is finished from where it stopped.
        assert report.recovered == 1 and report.rolled_back == 0
    else:
        # Nothing verified at dest: rolled back and placed afresh.
        assert report.rolled_back == 1 and report.placed == 2
    recovered = sink.of("place.recovered")
    if step == "mark_done":
        assert recovered == []
    else:
        assert len(recovered) == 1 and recovered[0]["file_id"] == file_id
    # Another rerun: nothing to do.
    report, sink, _ = place(config, catalog)
    assert (report.candidates, report.recovered, report.placed) == (0, 0, 0)


def test_a_copy_that_fails_is_rolled_back_with_the_staging_copy_intact(
    config, catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    high = high_heic()
    stage(config, catalog, {"A": high})
    dates(config, catalog)
    source = Path(copies(catalog)[("A", "original")].path)

    def explode(dest, sha256):
        raise CopyFailed("simulated: the disk is full")

    monkeypatch.setattr(place_module, "_install", explode)
    report, sink, text = place(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.exit_code == ExitCode.INCOMPLETE
    assert (report.failed, report.rolled_back, report.placed) == (1, 1, 0)
    assert source.read_bytes() == high and library_files(config) == []
    [journal] = catalog.placements_for_file(copies(catalog)[("A", "original")].id)
    assert journal.state == "rolled_back" and "disk is full" in journal.note
    item = sink.item("A")
    assert item["outcome"] == "failed" and "disk is full" in item["message"]
    assert copies(catalog)[("A", "original")].path == source.as_posix()
    assert catalog.last_run("primary", "place").status == "incomplete"
    assert "did not finish moving" in text

    monkeypatch.undo()
    report, _, _ = place(config, catalog)
    assert report.status is RunStatus.OK and report.placed == 1 and not source.exists()


def test_a_staging_copy_that_will_not_delete_keeps_the_journal_open_and_the_rerun_finishes_it(
    config, catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Windows sharing violation on the staging copy, after the library copy
    # is verified and recorded. Nothing is rolled back, nothing is finished:
    # the row stays open and the next run that can delete does so.
    high = high_heic()
    stage(config, catalog, {"A": high, "B": jpeg_bytes(None)}, filenames={"B": "IMG_B.JPG"})
    dates(config, catalog)
    a_id = copies(catalog)[("A", "original")].id
    source = Path(copies(catalog)[("A", "original")].path)
    real_unlink = Path.unlink

    def refuse_source(self, *args, **kwargs):
        if self == source:
            raise PermissionError(32, "The process cannot access the file because it is being used")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_source)
    report, sink, text = place(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.exit_code == ExitCode.INCOMPLETE
    assert (report.placed, report.failed, report.rolled_back) == (1, 1, 0)
    item = sink.item("A")
    assert item["outcome"] == "failed" and item["reason"] == "delete_failed"
    assert "staging copy could not be deleted" in item["message"] and "next run retries" in item["message"]
    [journal] = catalog.placements_for_file(a_id)
    dest = Path(journal.dest_path)
    assert journal.state == "recorded" and "could not be deleted" in journal.note
    assert source.read_bytes() == high and dest.read_bytes() == high
    assert catalog.copy_by_id(a_id).path == dest.as_posix()
    assert catalog.last_run("primary", "place").status == "incomplete"
    assert "did not finish moving" in text

    # Still refused: recovery reports it again, and the file is not moved
    # from the library onto itself (no second journal row, no deletion).
    report, sink, _ = place(config, catalog)
    assert report.status is RunStatus.INCOMPLETE
    assert (report.recovered, report.failed, report.placed, report.rolled_back) == (0, 1, 0, 0)
    [recovered] = sink.of("place.recovered")
    assert recovered["outcome"] == "failed" and recovered["file_id"] == a_id
    assert sink.items() == []
    assert len(catalog.placements_for_file(a_id)) == 1
    assert catalog.placements_for_file(a_id)[0].state == "recorded"
    assert source.read_bytes() == high and dest.read_bytes() == high
    assert catalog.placement_totals("primary") == PlacementTotals(1, 0, 1)

    # The lock is gone: the deletion completes the move.
    monkeypatch.undo()
    report, sink, _ = place(config, catalog)
    assert report.status is RunStatus.OK
    assert (report.recovered, report.failed, report.placed, report.candidates) == (1, 0, 0, 0)
    assert not source.exists() and dest.read_bytes() == high
    assert [j.state for j in catalog.placements_for_file(a_id)] == ["done"]
    assert catalog.open_placements("primary") == []
    assert len(library_files(config)) == 2 and staging_files(config) == []
    assert catalog.placement_totals("primary") == PlacementTotals(2, 0, 0)
    report, _, _ = place(config, catalog)
    assert (report.candidates, report.recovered, report.placed) == (0, 0, 0)


def test_a_crash_inside_the_walk_closes_the_run_row_as_failed(config, catalog, monkeypatch) -> None:
    stage(config, catalog, {"A": high_heic()})
    dates(config, catalog)

    def explode(*args, **kwargs):
        raise RuntimeError("simulated")

    monkeypatch.setattr(place_module, "_judge", explode)
    with pytest.raises(RuntimeError):
        place(config, catalog)
    run = catalog.last_run("primary", "place")
    assert run.status == "failed" and run.counts == {"crashed": True}


def test_recovery_when_neither_copy_is_the_recorded_bytes_deletes_nothing_and_reports(config, catalog) -> None:
    high = high_heic()
    stage(config, catalog, {"A": high})
    dates(config, catalog)
    copy = copies(catalog)[("A", "original")]
    dest = config.library_root / "2025" / "04" / "IMG_A-deadbeef.heic"
    pid = catalog.start_placement(
        file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path=dest.as_posix(),
        reason="high", chosen="2025-04-12T07:00:00",
    )
    catalog.set_placement_state(pid, "copied")
    Path(copy.path).write_bytes(b"something else")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"also wrong")

    report, sink, _ = place(config, catalog)
    assert report.status is RunStatus.INCOMPLETE and report.failed == 1
    assert Path(copy.path).read_bytes() == b"something else" and dest.read_bytes() == b"also wrong"
    assert catalog.placement(pid).state == "rolled_back"
    [event] = sink.of("place.recovered")
    assert event["outcome"] == "failed" and "photoflow verify" in event["message"]
    # The file itself is then judged on its own: its bytes are not the
    # catalog's, so it is held unreadable rather than placed on a guess.
    assert sink.item("A")["outcome"] == "held" and sink.item("A")["reason"] == HOLD_UNREADABLE


# ----------------------------------------------------------------------
# Naming: collisions and Live Photo pairs
# ----------------------------------------------------------------------


def test_names_are_deterministic_and_two_different_files_with_one_name_differ(config, catalog) -> None:
    a = high_heic()
    b = heic_bytes(tiff_bytes(datetime_original="2025:04:12 07:00:30"))
    stage(config, catalog, {"A": a, "B": b}, filenames={"A": "IMG_0001.HEIC", "B": "IMG_0001.HEIC"})
    dates(config, catalog)
    report, sink, _ = place(config, catalog)
    assert report.placed == 2
    names = sorted(p.name for p in library_files(config))
    assert names == sorted([
        f"IMG_0001-{calculate_hash_bytes(a)[:8]}.heic",
        f"IMG_0001-{calculate_hash_bytes(b)[:8]}.heic",
    ])
    assert library_name("IMG_0001", "abcdef01", ".heic") == "IMG_0001-abcdef01.heic"
    assert library_name("IMG_0001", "abcdef01", ".heic", 2) == "IMG_0001-abcdef01-2.heic"


def test_identical_bytes_from_two_accounts_are_two_library_files(config, catalog) -> None:
    same = high_heic()
    stage(config, catalog, {"A": same}, filenames={"A": "IMG_0001.HEIC"})
    stage(config, catalog, {"X": same}, account="secondary", filenames={"X": "IMG_0001.HEIC"})
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    reports = run_place_command(
        config, account_name=None, dry_run=False, sink=RecordingSink(), index=catalog, stream=io.StringIO()
    )
    assert [r.placed for r in reports] == [1, 1]
    h8 = calculate_hash_bytes(same)[:8]
    assert sorted(p.name for p in library_files(config)) == sorted([f"IMG_0001-{h8}.heic", f"IMG_0001-{h8}-2.heic"])
    assert copies(catalog)[("A", "original")].path.endswith(f"IMG_0001-{h8}.heic")
    assert copies(catalog, "secondary")[("X", "original")].path.endswith(f"IMG_0001-{h8}-2.heic")
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


def test_a_strangers_file_at_the_destination_is_never_overwritten(config, catalog) -> None:
    high = high_heic()
    stage(config, catalog, {"A": high})
    dates(config, catalog)
    h8 = calculate_hash_bytes(high)[:8]
    stranger = config.library_root / "2025" / "04" / f"IMG_A-{h8}.heic"
    stranger.parent.mkdir(parents=True)
    stranger.write_bytes(b"not photoflow's")
    report, sink, _ = place(config, catalog)
    assert report.placed == 1
    assert stranger.read_bytes() == b"not photoflow's"
    assert sink.item("A")["dest_path"].endswith(f"IMG_A-{h8}-2.heic")
    assert (stranger.parent / f"IMG_A-{h8}-2.heic").read_bytes() == high


def test_live_photo_halves_land_beside_each_other_under_one_fragment(config, catalog) -> None:
    still = high_heic("CID-1")
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    report, sink, _ = place(config, catalog)
    assert report.placed == 2
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2025" / "04"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert (folder / f"IMG_A-{h8}.mov").read_bytes() == video
    assert sink.item("A", "complement")["reason"] == "high"
    assert staging_files(config) == []


def test_a_video_half_arriving_after_its_still_was_placed_joins_it(config, catalog) -> None:
    still = high_heic("CID-2")
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    place(config, catalog)
    video = mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-2")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_A.MOV"})
    dates(config, catalog)
    report, sink, _ = place(config, catalog)
    assert report.placed == 1
    h8 = calculate_hash_bytes(still)[:8]
    assert sorted(p.name for p in library_files(config)) == [f"IMG_A-{h8}.heic", f"IMG_A-{h8}.mov"]


def test_a_video_half_arriving_in_conflict_after_its_still_was_placed_goes_beside_the_still(config, catalog) -> None:
    # The still is in the library; the video's own evidence disagrees with it.
    # The pair is not split and the owner is not asked: the video goes where
    # the still went, and the review listing stays empty.
    still = high_heic("CID-7")
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    place(config, catalog)
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-7")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_A.MOV"})
    dates(config, catalog)
    video_id = copies(catalog)[("B", "original")].id
    assert catalog.current_date_for(catalog.copy_by_id(video_id)).confidence == "conflict"
    report, sink, _ = place(config, catalog)
    assert (report.placed, report.held, report.pending) == (1, 0, 0)
    item = sink.item("B")
    assert item["reason"] == "paired_still" and item["year"] == "2025" and item["month"] == "04"
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2025" / "04"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert catalog.held_for_review("primary") == [] and staging_files(config) == []
    report, _, _ = place(config, catalog)
    assert report.candidates == 0


def test_a_held_video_half_whose_still_was_placed_cannot_be_answered_apart_from_it(config, catalog) -> None:
    # A hold left by an older run on such a video: the answer is refused
    # with the reason, and place moves the video beside the still anyway.
    still = high_heic("CID-10")
    stage(config, catalog, {"A": still})
    dates(config, catalog)
    place(config, catalog)
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-10")
    stage(config, catalog, {"B": video}, filenames={"B": "IMG_A.MOV"})
    dates(config, catalog)
    video = copies(catalog)[("B", "original")]
    from photoflow.catalog import ReviewRow

    catalog.hold_for_review(
        ReviewRow(file_id=video.id, sha256=video.sha256, reason="conflict", confidence="conflict", candidates_json="[]", note="")
    )
    catalog.conn.commit()
    with pytest.raises(ConfigError, match="whose still is already in the library"):
        run_review_command(
            config, action="set", account_name=None, file_id=video.id, value="2020-05-01",
            sink=RecordingSink(), index=catalog, stream=io.StringIO(),
        )
    report, sink, _ = place(config, catalog)
    assert report.placed == 1 and sink.item("B")["reason"] == "paired_still"
    assert {p.parent for p in library_files(config)} == {config.library_root / "2025" / "04"}
    assert catalog.held_for_review("primary") == []


# ----------------------------------------------------------------------
# Needs Review: every class held, nothing moved
# ----------------------------------------------------------------------


def test_low_conflict_and_ambiguous_decisions_are_held_with_their_candidates(config, catalog) -> None:
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    ambiguous = heic_bytes(tiff_bytes(datetime_original="2025:04:12 00:30:00"))
    stage(
        config, catalog, {"C": conflict, "M": ambiguous, "L": heic_bytes(None)},
        filenames={"L": "IMG_20250412_140322.HEIC"},
    )
    # M: only +01:00 would reconcile 00:30 with the iCloud instant. L: no
    # iCloud date and no EXIF, so the filename decides, low.
    catalog.conn.execute(
        "UPDATE icloud_inventory SET asset_date = ? WHERE asset_id = 'M'", ("2025-04-11T23:30:00+00:00",)
    )
    catalog.conn.execute("UPDATE icloud_inventory SET asset_date = NULL WHERE asset_id = 'L'")
    dates(config, catalog)
    assert {c.confidence for c in catalog.dates_for_account("primary")} == {"conflict", "medium", "low"}

    report, sink, text = place(config, catalog)
    assert report.status is RunStatus.OK and report.exit_code == ExitCode.OK
    assert (report.held, report.placed) == (3, 0)
    assert report.held_by_reason == {HOLD_CONFLICT: 1, HOLD_AMBIGUOUS: 1, HOLD_LOW: 1}
    assert library_files(config) == [] and len(staging_files(config)) == 3
    held = {c.asset_id: r for c, r in catalog.held_for_review("primary")}
    assert held["C"].reason == HOLD_CONFLICT and held["C"].confidence == "conflict"
    assert held["M"].reason == HOLD_AMBIGUOUS and held["M"].confidence == "medium"
    assert held["L"].reason == HOLD_LOW and held["L"].confidence == "low"
    values = {(c["source"], c["value"]) for c in json.loads(held["C"].candidates_json)}
    assert ("exif", "2023-01-05T10:00:00") in values and ("icloud_asset_date", "2025-04-12T12:00:00+00:00") in values
    assert "no timezone" in held["M"].note
    item = sink.item("C")
    assert item["outcome"] == "held" and item["reason"] == "conflict" and len(item["candidates"]) >= 2
    assert "a person decides" in item["message"]
    assert sink.item("M")["reason"] == "ambiguous" and sink.item("L")["reason"] == "low"
    assert "3 file(s) held for review (ambiguous 1, conflict 1, low 1). Run: photoflow review --account primary" in text
    assert catalog.placement_totals("primary") == PlacementTotals(0, 3, 0)
    assert catalog.last_run("primary", "place").counts["held_conflict"] == 1

    # A rerun holds them again, once each, with no second row.
    report, sink, _ = place(config, catalog)
    assert report.held == 3 and len(sink.of("place.item")) == 3
    assert catalog.conn.execute("SELECT COUNT(*) FROM needs_review").fetchone()[0] == 3
    assert catalog.conn.execute("SELECT COUNT(*) FROM placements").fetchone()[0] == 0


def test_a_live_photo_in_conflict_holds_both_halves(config, catalog) -> None:
    still = high_heic("CID-3")
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-3")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    report, sink, _ = place(config, catalog)
    assert report.held == 2 and report.placed == 0
    assert sink.item("A")["reason"] == "conflict" and sink.item("A", "complement")["reason"] == "conflict"


def test_an_ambiguous_live_photo_holds_both_halves_and_one_answer_places_them_together(config, catalog) -> None:
    # The still's 00:30 wall clock fits the iCloud instant only under +01:00,
    # so it is the ambiguous-zone medium. Its video half shares that
    # decision and must be held with it, never placed on its own.
    still = heic_bytes(tiff_bytes(datetime_original="2025:04:12 00:30:00", content_identifier="CID-9"))
    video = mov_bytes(creationdate="2025-04-11T23:30:00+0000", content_identifier="CID-9")
    stage(
        config, catalog, {"A": still}, live={"A": video},
        asset_dates={"A": datetime(2025, 4, 11, 23, 30, tzinfo=UTC)},
    )
    dates(config, catalog)
    report, sink, _ = place(config, catalog)
    assert (report.held, report.placed) == (2, 0)
    assert sink.item("A")["reason"] == HOLD_AMBIGUOUS
    assert sink.item("A", "complement")["reason"] == HOLD_AMBIGUOUS
    assert library_files(config) == [] and len(staging_files(config)) == 2
    still_id = copies(catalog)[("A", "original")].id
    video_id = copies(catalog)[("A", "complement")].id
    assert {c.id for c, _ in catalog.held_for_review("primary")} == {still_id, video_id}

    # The owner's answer for the still, in another month, carries the video with it.
    run_review_command(
        config, action="set", account_name=None, file_id=still_id, value="2025-03-31T23:30:00",
        sink=RecordingSink(), index=catalog, stream=io.StringIO(),
    )
    report, sink, _ = place(config, catalog)
    assert report.placed == 2
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2025" / "03"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert staging_files(config) == []


def test_a_held_video_half_follows_a_still_held_by_an_older_dates_run(config, catalog) -> None:
    # A catalog decided before the video's note carried the still's marker:
    # the video is still judged by its still, not by its own note.
    still = heic_bytes(tiff_bytes(datetime_original="2025:04:12 00:30:00", content_identifier="CID-8"))
    video = mov_bytes(creationdate="2025-04-11T23:30:00+0000", content_identifier="CID-8")
    stage(
        config, catalog, {"A": still}, live={"A": video},
        asset_dates={"A": datetime(2025, 4, 11, 23, 30, tzinfo=UTC)},
    )
    dates(config, catalog)
    video_id = copies(catalog)[("A", "complement")].id
    catalog.conn.execute(
        "UPDATE dates SET note = ? WHERE file_id = ?",
        ("Live Photo video half shares the still's decision", video_id),
    )
    catalog.conn.commit()
    report, sink, _ = place(config, catalog)
    assert (report.held, report.placed) == (2, 0)
    assert sink.item("A", "complement")["reason"] == HOLD_AMBIGUOUS


def test_a_decision_with_no_evidence_is_held(config, catalog) -> None:
    stage(config, catalog, {"A": b"nothing"})
    copy = copies(catalog)[("A", "original")]
    catalog.record_dates(
        [DateRow(file_id=copy.id, sha256=copy.sha256, confidence="none", chosen=None, source=None, candidates_json="[]")]
    )
    report, sink, _ = place(config, catalog)
    assert report.held == 1 and sink.item("A")["reason"] == HOLD_NO_EVIDENCE
    assert catalog.review_for(copy.id).reason == HOLD_NO_EVIDENCE


def test_a_file_whose_bytes_changed_or_vanished_is_held_unreadable_and_nothing_is_copied(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic(), "B": high_heic()})
    dates(config, catalog)
    a, b = copies(catalog)[("A", "original")], copies(catalog)[("B", "original")]
    Path(a.path).write_bytes(heic_bytes(tiff_bytes(datetime_original="2020:04:12 07:00:00")))
    Path(b.path).unlink()
    report, sink, text = place(config, catalog)
    assert report.status is RunStatus.OK
    assert report.held == 2 and report.held_by_reason == {HOLD_UNREADABLE: 2}
    assert library_files(config) == []
    assert not any(p.name.endswith(".partial") for p in config.library_root.rglob("*")) if config.library_root.exists() else True
    assert sink.item("A")["reason"] == HOLD_UNREADABLE and "photoflow verify" in sink.item("A")["message"]
    assert sink.item("B")["reason"] == HOLD_UNREADABLE
    # A's move was journaled and rolled back; B never got that far.
    [journal_a] = catalog.placements_for_file(a.id)
    assert journal_a.state == "rolled_back" and "not the bytes" in journal_a.note
    assert catalog.placements_for_file(b.id) == [] or catalog.placements_for_file(b.id)[0].state == "rolled_back"
    assert catalog.review_for(a.id).reason == HOLD_UNREADABLE
    assert catalog.copy_by_id(a.id).path == a.path


def test_a_file_dates_could_not_read_is_held_unreadable_rather_than_pending(config, catalog) -> None:
    # `dates` leaves an unreadable file without a decision. `place` must not
    # send the owner back to `dates` forever: the file is held unreadable
    # with the verify guidance, and shows in the listing.
    stage(config, catalog, {"A": high_heic(), "B": high_heic()})
    a = copies(catalog)[("A", "original")]
    Path(a.path).unlink()
    report = dates(config, catalog)
    assert report.unreadable == 1 and catalog.current_date_for(a) is None
    report, sink, text = place(config, catalog)
    assert (report.placed, report.held, report.pending) == (1, 1, 0)
    assert report.held_by_reason == {HOLD_UNREADABLE: 1}
    item = sink.item("A")
    assert item["outcome"] == "held" and item["reason"] == HOLD_UNREADABLE
    assert "photoflow verify" in item["message"] and item["candidates"] == []
    assert catalog.placements_for_file(a.id) == []
    assert catalog.review_for(a.id).reason == HOLD_UNREADABLE
    assert "held for review (unreadable 1)" in text and "no date decision yet" not in text
    stream = io.StringIO()
    run_review_command(
        config, action=None, account_name="primary", file_id=None, value=None,
        sink=RecordingSink(), index=catalog, stream=stream,
    )
    listing = stream.getvalue()
    assert f"id {a.id}  unreadable" in listing and "fix: photoflow verify --account primary" in listing
    # A dry run reaches the same verdict without writing the hold.
    catalog.conn.execute("DELETE FROM needs_review WHERE file_id = ?", (a.id,))
    catalog.conn.commit()
    report, sink, _ = place(config, catalog, dry_run=True)
    assert report.held == 1 and sink.item("A")["reason"] == HOLD_UNREADABLE
    assert catalog.review_for(a.id) is None


def test_the_review_listing_is_a_clearly_identified_section(config, catalog) -> None:
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    stage(config, catalog, {"C": conflict})
    dates(config, catalog)
    place(config, catalog)
    stream = io.StringIO()
    status = run_review_command(
        config, action=None, account_name=None, file_id=None, value=None,
        sink=RecordingSink(), index=catalog, stream=stream,
    )
    assert status is RunStatus.OK
    lines = stream.getvalue().splitlines()
    file_id = copies(catalog)[("C", "original")].id
    assert lines[0] == "== Needs Review: primary (1 item) =="
    assert lines[1].startswith(f"  id {file_id}  conflict")
    assert any("why: trustworthy date sources disagree" in line for line in lines)
    assert any("candidates: exif:DateTimeOriginal 2023-01-05T10:00:00; icloud_asset_date:asset_date 2025-04-12T12:00:00+00:00" in line for line in lines)
    assert any(f"photoflow review set {file_id} <date>  |  photoflow review accept {file_id} <source>" in line for line in lines)
    assert "== Needs Review: secondary (0 items) ==" in lines
    assert "  nothing held for review" in lines


# ----------------------------------------------------------------------
# Review set or accept, then place
# ----------------------------------------------------------------------


def test_review_set_then_place_moves_the_file_under_the_given_date(config, catalog) -> None:
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    stage(config, catalog, {"C": conflict})
    dates(config, catalog)
    place(config, catalog)
    file_id = copies(catalog)[("C", "original")].id

    sink = RecordingSink()
    stream = io.StringIO()
    status = run_review_command(
        config, action="set", account_name=None, file_id=file_id, value="2023-01-05",
        sink=sink, index=catalog, stream=stream,
    )
    assert status is RunStatus.OK
    assert f"file {file_id} will be placed under 2023-01-05T00:00:00 by the next photoflow place" in stream.getvalue()
    [event] = sink.of("review.set")
    assert event["file_id"] == file_id and event["date"] == "2023-01-05T00:00:00" and event["reason"] == "conflict"
    assert catalog.held_for_review("primary") == []
    assert catalog.placement_totals("primary") == PlacementTotals(0, 0, 1)
    # The evidence is untouched: the decision still says conflict.
    assert catalog.date_for(file_id).confidence == "conflict"

    report, sink, _ = place(config, catalog)
    assert report.placed == 1 and report.held == 0
    item = sink.item("C")
    assert item["reason"] == "review_set" and item["chosen"] == "2023-01-05T00:00:00"
    assert (item["year"], item["month"]) == ("2023", "01")
    [placed] = library_files(config)
    assert placed.parent == config.library_root / "2023" / "01" and placed.read_bytes() == conflict
    assert catalog.placements_for_file(file_id)[-1].reason == "review_set"
    assert catalog.placement_totals("primary") == PlacementTotals(1, 0, 0)

    # Set again on a placed file (slice 12): a correction, not a refusal. The
    # file moves to the new month by the journal and the review answer stands.
    sink = RecordingSink()
    status = run_review_command(
        config, action="set", account_name=None, file_id=file_id, value="2024-01-01",
        sink=sink, index=catalog, stream=io.StringIO(),
    )
    assert status is RunStatus.OK
    [corrected] = library_files(config)
    assert corrected.parent == config.library_root / "2024" / "01" and corrected.read_bytes() == conflict
    assert corrected.name == placed.name, "the same name under the new month"
    assert catalog.placements_for_file(file_id)[-1].reason == "corrected"
    assert catalog.date_for(file_id).source == "owner" and catalog.date_for(file_id).chosen == "2024-01-01T00:00:00"
    assert [e["file_id"] for e in sink.of("review.corrected")] == [file_id]
    assert catalog.review_for(file_id).resolved_date == "2023-01-05T00:00:00"


def test_review_accept_a_candidate_then_place(config, catalog) -> None:
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    stage(config, catalog, {"C": conflict})
    dates(config, catalog)
    place(config, catalog)
    file_id = copies(catalog)[("C", "original")].id
    sink = RecordingSink()
    run_review_command(
        config, action="accept", account_name=None, file_id=file_id, value="icloud_asset_date",
        sink=sink, index=catalog, stream=io.StringIO(),
    )
    [event] = sink.of("review.accepted")
    assert event["source"] == "icloud_asset_date" and event["date"] == "2025-04-12T12:00:00+00:00"
    assert catalog.review_for(file_id).resolved_how == "accepted:icloud_asset_date:asset_date"
    report, sink, _ = place(config, catalog)
    assert report.placed == 1 and sink.item("C")["reason"] == "review_accepted"
    assert library_files(config)[0].parent == config.library_root / "2025" / "04"


def test_setting_a_live_photo_stills_date_answers_for_its_held_video_half(config, catalog) -> None:
    still = high_heic("CID-4")
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-4")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    video_id = copies(catalog)[("A", "complement")].id
    sink = RecordingSink()
    stream = io.StringIO()
    run_review_command(
        config, action="set", account_name=None, file_id=still_id, value="2025-04-12T07:00:00",
        sink=sink, index=catalog, stream=stream,
    )
    assert sink.of("review.set")[0]["also_file_ids"] == [video_id]
    assert f"file {video_id} (Live Photo half) will be placed with it" in stream.getvalue()
    assert catalog.held_for_review("primary") == []
    report, sink, _ = place(config, catalog)
    assert report.placed == 2
    h8 = calculate_hash_bytes(still)[:8]
    assert sorted(p.name for p in library_files(config)) == [f"IMG_A-{h8}.heic", f"IMG_A-{h8}.mov"]
    assert sink.item("A", "complement")["reason"] == "review_set"


def test_setting_a_live_photo_video_halfs_date_answers_for_its_still_and_the_pair_moves_together(config, catalog) -> None:
    # The listing offers both ids. Answering for the video half must not
    # move it alone: the still is answered with it and both land in the
    # month the owner gave.
    still = high_heic("CID-5")
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-5")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    video_id = copies(catalog)[("A", "complement")].id
    sink = RecordingSink()
    stream = io.StringIO()
    run_review_command(
        config, action="set", account_name=None, file_id=video_id, value="2020-05-01",
        sink=sink, index=catalog, stream=stream,
    )
    assert sink.of("review.set")[0]["also_file_ids"] == [still_id]
    assert f"file {still_id} (Live Photo still) will be placed with it" in stream.getvalue()
    assert catalog.held_for_review("primary") == []
    assert catalog.review_for(still_id).resolved_how == f"set (with video half {video_id})"
    assert catalog.review_for(video_id).resolved_how == f"set (with still {still_id})"
    # The still cannot now be answered differently.
    with pytest.raises(ConfigError, match="already has a date set"):
        run_review_command(
            config, action="set", account_name=None, file_id=still_id, value="2025-04-12",
            sink=RecordingSink(), index=catalog, stream=io.StringIO(),
        )
    report, sink, _ = place(config, catalog)
    assert (report.placed, report.held) == (2, 0)
    h8 = calculate_hash_bytes(still)[:8]
    folder = config.library_root / "2020" / "05"
    assert library_files(config) == sorted([folder / f"IMG_A-{h8}.heic", folder / f"IMG_A-{h8}.mov"])
    assert staging_files(config) == []
    assert sink.item("A")["reason"] == "review_set" and sink.item("A", "complement")["reason"] == "review_set"
    report, _, _ = place(config, catalog)
    assert report.candidates == 0


def test_a_video_half_answered_alone_waits_for_its_still(config, catalog) -> None:
    # An answer recorded for the video only (an older catalog, or a direct
    # edit) does not let it leave without the still: it stays held with the
    # still's reason, and the still's later answer carries both.
    still = high_heic("CID-6")
    video = mov_bytes(creationdate="2019-04-12T06:59:58-0500", content_identifier="CID-6")
    stage(config, catalog, {"A": still}, live={"A": video})
    dates(config, catalog)
    place(config, catalog)
    still_id = copies(catalog)[("A", "original")].id
    video_id = copies(catalog)[("A", "complement")].id
    catalog.resolve_review(video_id, date="2020-05-01T00:00:00", how="set")
    catalog.conn.commit()
    report, sink, _ = place(config, catalog)
    assert (report.placed, report.held) == (0, 2)
    assert sink.item("A", "complement")["outcome"] == "held"
    assert sink.item("A", "complement")["reason"] == HOLD_CONFLICT
    assert library_files(config) == [] and len(staging_files(config)) == 2
    run_review_command(
        config, action="set", account_name=None, file_id=still_id, value="2025-04-12",
        sink=RecordingSink(), index=catalog, stream=io.StringIO(),
    )
    report, sink, _ = place(config, catalog)
    assert report.placed == 2
    assert {p.parent for p in library_files(config)} == {config.library_root / "2025" / "04"}


def test_a_hold_that_a_later_run_places_leaves_the_review_listing(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic()})
    dates(config, catalog)
    copy = copies(catalog)[("A", "original")]
    aside = Path(copy.path).with_name("aside.bin")
    Path(copy.path).rename(aside)
    report, _, _ = place(config, catalog)
    assert report.held_by_reason == {HOLD_UNREADABLE: 1}
    assert [c.id for c, _ in catalog.held_for_review("primary")] == [copy.id]

    # The file comes back (a lock released, a sync finished) and the rerun places it.
    aside.rename(Path(copy.path))
    report, _, _ = place(config, catalog)
    assert report.placed == 1 and report.held == 0
    assert catalog.held_for_review("primary") == []
    assert catalog.placement_totals("primary") == PlacementTotals(1, 0, 0)
    stream = io.StringIO()
    run_review_command(
        config, action=None, account_name="primary", file_id=None, value=None,
        sink=RecordingSink(), index=catalog, stream=stream,
    )
    assert "== Needs Review: primary (0 items) ==" in stream.getvalue()
    # Set on the placed file is a correction now (slice 12): it moves the file
    # and leaves the old hold row unanswered, since nothing is held.
    status = run_review_command(
        config, action="set", account_name=None, file_id=copy.id, value="2025-01-01",
        sink=RecordingSink(), index=catalog, stream=io.StringIO(),
    )
    assert status is RunStatus.OK
    assert {p.parent for p in library_files(config)} == {config.library_root / "2025" / "01"}
    assert catalog.date_for(copy.id).source == "owner"
    assert catalog.review_for(copy.id).resolved_date is None


def test_review_refuses_a_bad_id_date_source_or_an_unheld_file(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic(), "C": heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))})
    dates(config, catalog)
    place(config, catalog)
    held_id = copies(catalog)[("C", "original")].id
    placed_id = copies(catalog)[("A", "original")].id

    def attempt(action, file_id, value):
        return run_review_command(
            config, action=action, account_name=None, file_id=file_id, value=value,
            sink=RecordingSink(), index=catalog, stream=io.StringIO(),
        )

    with pytest.raises(ConfigError, match="no file with id 999"):
        attempt("set", 999, "2025-01-01")
    # A placed file is corrected rather than refused (slice 12); an unheld
    # staged file is still refused (tests/place/test_correct.py).
    assert attempt("set", placed_id, "2025-01-01") is RunStatus.OK
    assert catalog.date_for(placed_id).source == "owner"
    with pytest.raises(ConfigError, match="could not read 'yesterday' as a date"):
        attempt("set", held_id, "yesterday")
    with pytest.raises(ConfigError, match="not a plausible date"):
        attempt("set", held_id, "0999-01-01")
    with pytest.raises(ConfigError, match="no candidate 'gps'"):
        attempt("accept", held_id, "gps")
    assert catalog.review_for(held_id).resolved_date is None
    assert parse_review_date("2025-04-12T14:03:22-05:00") == "2025-04-12T14:03:22-05:00"
    assert parse_review_date(" 2025-04-12 ") == "2025-04-12T00:00:00"


# ----------------------------------------------------------------------
# Dry run, two accounts, the CLI and status
# ----------------------------------------------------------------------


def test_a_dry_run_reports_everything_and_writes_nothing(config, catalog) -> None:
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    stage(config, catalog, {"A": high_heic(), "C": conflict, "P": high_heic()})
    dates(config, catalog)
    copy_p = copies(catalog)[("P", "original")]
    catalog.conn.execute("DELETE FROM dates WHERE file_id = ?", (copy_p.id,))
    before = staging_files(config)
    report, sink, text = place(config, catalog, dry_run=True)
    assert report.dry_run and (report.placed, report.held, report.pending) == (1, 1, 1)
    assert staging_files(config) == before and library_files(config) == []
    assert all(f["dry_run"] is True for f in sink.of("place.item"))
    assert sink.item("A")["outcome"] == "placed" and sink.item("A")["dest_path"].startswith(config.library_root.as_posix())
    assert sink.item("C")["outcome"] == "held" and sink.item("P")["outcome"] == "pending"
    assert catalog.conn.execute("SELECT COUNT(*) FROM placements").fetchone()[0] == 0
    assert catalog.conn.execute("SELECT COUNT(*) FROM needs_review").fetchone()[0] == 0
    assert catalog.last_run("primary", "place") is None
    assert "primary: place dry run ok (candidates 3, placed 1, held 1, pending 1" in text
    assert sink.of("place.finished")[0]["run_row"] is None


def test_a_dry_run_through_main_moves_journals_and_holds_nothing_but_logs_every_outcome(tmp_path: Path) -> None:
    # The CLI's catalog and audit log exist for every command; what a dry run
    # promises is that no file moves, no journal row and no hold is written,
    # while the audit log carries the outcomes the owner iterates from.
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    conflict = heic_bytes(tiff_bytes(datetime_original="2023:01:05 10:00:00"))
    with Catalog(config.catalog_path) as catalog:
        stage(config, catalog, {"A": high_heic(), "C": conflict})
    assert main(["--config", str(config_path), "dates", "--account", "primary"], stream=io.StringIO()) == 0
    before = staging_files(config)
    stream = io.StringIO()
    assert main(["--config", str(config_path), "place", "--dry-run"], stream=stream) == 0
    assert "primary: place dry run ok (candidates 2, placed 1, held 1, pending 0" in stream.getvalue()
    assert staging_files(config) == before and library_files(config) == []
    raw = sqlite3.connect(config.catalog_path)
    assert raw.execute("SELECT COUNT(*) FROM placements").fetchone()[0] == 0
    assert raw.execute("SELECT COUNT(*) FROM needs_review").fetchone()[0] == 0
    assert raw.execute("SELECT COUNT(*) FROM runs WHERE kind = 'place'").fetchone()[0] == 0
    raw.close()
    log = config.audit_log_dir / "photoflow.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    items = [r for r in records if r["event"] == "place.item"]
    assert len(items) == 2 and all(r["dry_run"] is True for r in items)
    assert {r["outcome"] for r in items} == {"placed", "held"}
    assert [r for r in records if r["event"] == "place.finished"][-1]["dry_run"] is True
    stream = io.StringIO()
    assert main(["--config", str(config_path), "review"], stream=stream) == 0
    assert "== Needs Review: primary (0 items) ==" in stream.getvalue()


def test_two_accounts_each_get_their_own_pass_and_the_worst_exit_code(config, catalog, monkeypatch) -> None:
    stage(config, catalog, {"A": high_heic()})
    stage(config, catalog, {"S": jpeg_bytes(None)}, account="secondary", filenames={"S": "IMG_S.JPG"})
    dates(config, catalog)
    dates(config, catalog, account="secondary")
    secondary_sha = copies(catalog, "secondary")[("S", "original")].sha256
    real_install = place_module._install

    def fail_for_secondary(dest, sha256):
        if sha256 == secondary_sha:
            raise CopyFailed("simulated")
        return real_install(dest, sha256)

    monkeypatch.setattr(place_module, "_install", fail_for_secondary)
    stream = io.StringIO()
    reports = run_place_command(
        config, account_name=None, dry_run=False, sink=RecordingSink(), index=catalog, stream=stream
    )
    assert [r.status for r in reports] == [RunStatus.OK, RunStatus.INCOMPLETE]
    from photoflow.cli import worst_exit_code

    assert worst_exit_code(reports) == ExitCode.INCOMPLETE
    assert len(catalog.runs_for("primary", "place")) == 1 and len(catalog.runs_for("secondary", "place")) == 1
    assert stream.getvalue().count(": place ") == 2


def test_the_place_and_review_subcommands_through_main_write_the_audit_log_and_status_shows_the_counts(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        stage(
            config, catalog,
            {
                "A": high_heic("CID-9"),
                "B": heic_bytes(tiff_bytes(datetime_original="2020:01:01 00:00:00")),
                "C": jpeg_bytes(None),
            },
            live={"A": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-9")},
            filenames={"C": "IMG_C.JPG"},
        )
    assert main(["--config", str(config_path), "dates", "--account", "primary"], stream=io.StringIO()) == 0

    stream = io.StringIO()
    code = main(["--config", str(config_path), "place", "--account", "primary"], stream=stream)
    assert code == 0, stream.getvalue()
    assert "primary: place ok (candidates 4, placed 3, held 1, pending 0, recovered 0, rolled back 0, failed 0)" in stream.getvalue()
    assert "1 file(s) held for review (conflict 1). Run: photoflow review --account primary" in stream.getvalue()

    log = config.audit_log_dir / "photoflow.jsonl"
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    items = [r for r in records if r["event"] == "place.item"]
    assert len(items) == 4
    by_key = {(r["asset_id"], r["role"]): r for r in items}
    assert by_key[("A", "original")]["outcome"] == "placed" and by_key[("A", "original")]["reason"] == "high"
    assert by_key[("A", "complement")]["dest_path"].endswith(".mov")
    assert by_key[("B", "original")]["outcome"] == "held" and by_key[("B", "original")]["reason"] == "conflict"
    assert by_key[("C", "original")]["reason"] == "medium"
    assert all("ts" in r and "run_id" in r for r in items)
    assert [r for r in records if r["event"] == "place.finished"][-1]["placed"] == 3
    assert not any("https://" in json.dumps(r) for r in items)

    stream = io.StringIO()
    assert main(["--config", str(config_path), "status", "--account", "primary"], stream=stream) == 0
    lines = stream.getvalue().splitlines()
    assert lines[-1].startswith("primary: library: placed 3, held for review 1, pending 0; last place ")
    assert lines[-1].endswith(": complete")

    stream = io.StringIO()
    assert main(["--config", str(config_path), "review"], stream=stream) == 0
    assert stream.getvalue().startswith("== Needs Review: primary (1 item) ==")
    with Catalog(config.catalog_path) as catalog:
        held_id = catalog.held_for_review("primary")[0][0].id

    stream = io.StringIO()
    assert main(["--config", str(config_path), "review", "set", str(held_id), "2020-01-01"], stream=stream) == 0
    assert f"file {held_id} will be placed under 2020-01-01T00:00:00" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "review", "set", str(held_id), "2020-01-01"], stream=stream) == 1
    assert "already has a date set" in stream.getvalue()

    stream = io.StringIO()
    assert main(["--config", str(config_path), "place"], stream=stream) == 0
    assert "primary: place ok (candidates 1, placed 1, held 0" in stream.getvalue()
    assert "secondary: place ok (candidates 0, placed 0" in stream.getvalue()
    assert (config.library_root / "2020" / "01").is_dir()
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r for r in records if r["event"] == "review.set"][0]["file_id"] == held_id

    raw = sqlite3.connect(config.catalog_path)
    assert raw.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == SCHEMA_VERSION
    assert raw.execute("SELECT COUNT(*) FROM placements WHERE state = 'done'").fetchone()[0] == 4
    assert raw.execute("SELECT kind, status FROM runs ORDER BY id DESC LIMIT 1").fetchone() == ("place", "complete")
    raw.close()

    stream = io.StringIO()
    assert main(["--config", str(config_path), "status", "--account", "primary"], stream=stream) == 0
    assert stream.getvalue().splitlines()[-1].startswith("primary: library: placed 4, held for review 0, pending 0")
    stream = io.StringIO()
    assert main(["--config", str(config_path), "place", "--dry-run"], stream=stream) == 0
    assert "primary: place dry run ok (candidates 0" in stream.getvalue()


def test_status_before_any_place_run_counts_everything_as_pending(config, catalog) -> None:
    stage(config, catalog, {"A": jpeg_bytes(None), "B": jpeg_bytes(None)})
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream)
    assert stream.getvalue().splitlines()[-1] == "primary: library: placed 0, held for review 0, pending 2"


def test_the_parser_defaults_place_to_every_account_and_no_dry_run() -> None:
    from photoflow.cli import build_parser

    args = build_parser().parse_args(["place"])
    assert args.command == "place" and args.account is None and args.dry_run is False
    args = build_parser().parse_args(["place", "--account", "primary", "--dry-run"])
    assert args.account == "primary" and args.dry_run is True
    args = build_parser().parse_args(["review", "set", "12", "2025-04-12"])
    assert (args.command, args.review_action, args.id, args.date) == ("review", "set", 12, "2025-04-12")
    args = build_parser().parse_args(["review", "accept", "12", "exif"])
    assert (args.review_action, args.id, args.source) == ("accept", 12, "exif")
    args = build_parser().parse_args(["review"])
    assert args.review_action is None


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


def test_library_root_defaults_beside_the_staging_root_and_may_not_nest(tmp_path: Path) -> None:
    config = load_config(write_config(tmp_path))
    assert config.library_root == tmp_path / "library"
    explicit = load_config(write_config(tmp_path, library=f'library_root = "{tmp_path.as_posix()}/elsewhere/lib"\n'))
    assert explicit.library_root == tmp_path / "elsewhere" / "lib"
    windows = load_config(write_config(tmp_path, library='library_root = "D:\\\\photos\\\\library"\n'))
    assert windows.library_root.as_posix() == "D:/photos/library"
    with pytest.raises(ConfigError, match="neither inside the other"):
        load_config(write_config(tmp_path, library=f'library_root = "{tmp_path.as_posix()}/staging/library"\n'))
    with pytest.raises(ConfigError, match="neither inside the other"):
        load_config(write_config(tmp_path, library=f'library_root = "{tmp_path.as_posix()}"\n'))
    with pytest.raises(ConfigError, match="non-empty path"):
        load_config(write_config(tmp_path, library='library_root = ""\n'))


def test_timestamps_survive_the_move(config, catalog) -> None:
    high = high_heic()
    stage(config, catalog, {"A": high})
    dates(config, catalog)
    source = Path(copies(catalog)[("A", "original")].path)
    when = datetime(2025, 4, 12, 12, tzinfo=UTC).timestamp()
    os.utime(source, (when, when))
    place(config, catalog)
    [placed] = library_files(config)
    assert int(placed.stat().st_mtime) == int(when)


def test_stop_inside_copy_finishes_verify_delete_catalog_and_audit(config, catalog, monkeypatch):
    from threading import Event
    from photoflow import place as module
    from photoflow.stop import stopping_with
    flag = Event()
    stage(config, catalog, {"A": high_heic(), "B": high_heic() + b"different"})
    dates(config, catalog)
    original = module._copy_to_partial

    def stop_inside(*args, **kwargs):
        original(*args, **kwargs)
        flag.set()

    monkeypatch.setattr(module, "_copy_to_partial", stop_inside)
    with stopping_with(flag):
        report, sink, _ = place(config, catalog)
    assert report.status is RunStatus.STOPPED
    assert len(library_files(config)) == 1
    assert len(staging_files(config)) == 1
    assert not catalog.open_placements("primary")
    assert sink.items("placed")
    for copy in catalog.copies_for_account("primary"):
        assert calculate_hash(Path(copy.path)) == copy.sha256
    monkeypatch.setattr(module, "_copy_to_partial", original)
    report, _, _ = place(config, catalog)
    assert report.status is RunStatus.OK
    assert len(library_files(config)) == 2
    assert not staging_files(config)


@pytest.mark.parametrize('kind', ['jpeg', 'heic', 'mov', 'live'])
def test_gps_abroad_files_under_capture_local_day(config, catalog, kind):
    """Paris July 1 00:30 is June 30 at home. Bytes, catalog and path agree."""
    config = replace(config, name_format="{date}-{time}-{id}")
    instant = datetime(2025, 6, 30, 22, 30, tzinfo=UTC)
    still = tiff_bytes(datetime_original='2025:07:01 00:30:00',
                       position=(48.85, 2.35),
                       content_identifier='synthetic-trip' if kind == 'live' else None)
    video = mov_bytes(
        mvhd_seconds=int((instant - datetime(1904, 1, 1, tzinfo=UTC)).total_seconds()),
        location='+48.8500+002.3500/',
        content_identifier='synthetic-trip' if kind == 'live' else None,
    )
    data = video if kind == 'mov' else jpeg_bytes(still) if kind == 'jpeg' else heic_bytes(still)
    filename = 'TRIP.mov' if kind == 'mov' else 'TRIP.jpg' if kind == 'jpeg' else 'TRIP.heic'
    stage(config, catalog, {'trip': data}, filenames={'trip': filename},
          asset_dates={'trip': instant}, live={'trip': video} if kind == 'live' else None,
          period_spec='2025-06')
    report = dates(config, catalog)
    assert report.conflict == 0
    rows = catalog.dates_for_account('primary')
    assert len(rows) == (2 if kind == 'live' else 1)
    assert all(r.confidence == 'high' for r in rows)
    assert all(r.chosen == '2025-07-01T00:30:00' for r in rows)
    report, _, _ = place(config, catalog)
    assert report.held == 0
    placed = library_files(config)
    assert len(placed) == (2 if kind == 'live' else 1)
    assert all(p.relative_to(config.library_root).parts[:2] == ('2025', '07') for p in placed)
    assert all(p.name.startswith('20250701-003000-') for p in placed)
    assert data in [p.read_bytes() for p in placed]
    # A normal dates rerun does not revisit decisions or move already filed bytes.
    assert dates(config, catalog).decided == 0
    assert library_files(config) == placed
