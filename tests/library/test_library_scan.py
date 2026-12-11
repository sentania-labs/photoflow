"""The library scan: a photo copied into the library folder by hand is detected like any other.

Every test builds synthetic Pillow images in a scratch library folder, runs
`photoflow.library_scan.run_library_scan` and asserts the catalog, the audit
lines, the run row and, always, that nothing under the library folder was
moved, renamed or deleted by the scan. No account is configured unless a test
needs an iCloud side, and the scan never calls iCloud.
"""

from __future__ import annotations

import io
import os
import sqlite3
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from photoflow.catalog import (
    LIBRARY_SOURCE,
    PLACEMENT_REASON_ADOPTED,
    RUN_KIND_LIBRARY,
    SCHEMA_VERSION,
    Catalog,
    DateRow,
    calculate_hash,
)
from photoflow.cli import ConfigError, load_config
from photoflow.exit_codes import RunStatus
from photoflow.library_scan import mismatch_for, run_library_scan
from photoflow.place import OUTCOME_DUPLICATE
from photoflow.stop import stopping_with
from tests.local.test_local import (
    RecordingSink,
    dates,
    place,
    stage_icloud,
    write_config,
)

ZERO_ACCOUNT_CONFIG = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"
book_year_start_month = 4
book_year_start_day = 1
default = "last-month"
"""

OLD = 3600  # seconds: an hour-old mtime is past the settling time


def photo(color: tuple[int, int, int], taken: str | None = "2025:06:12 07:00:00") -> bytes:
    """A tiny synthetic JPEG with an EXIF capture date (or none)."""
    exif = Image.Exif()
    if taken:
        ifd = exif.get_ifd(0x8769)
        ifd[0x9003] = taken
        ifd[0x9011] = "-05:00"
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


def put(root: Path, relative: str, data: bytes, *, age: float = OLD) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """Every file under `root` with size, mtime (ns) and hash: the scan must leave this alone."""
    return {
        p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns, calculate_hash(p))
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(ZERO_ACCOUNT_CONFIG.format(root=tmp_path.as_posix()), encoding="utf-8")
    return load_config(path)


@pytest.fixture
def catalog(config):
    with Catalog(config.catalog_path) as catalog:
        yield catalog


@pytest.fixture
def lib(config) -> Path:
    config.library_root.mkdir(parents=True, exist_ok=True)
    return config.library_root


def scan(config, catalog, sink=None, **kwargs):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    report = run_library_scan(config, sink=sink, catalog=catalog, stream=stream, **kwargs)
    return report, sink, stream.getvalue()


def rows(catalog: Catalog, lib: Path):
    return {r.copy.path[len(lib.as_posix()) + 1:]: r for r in catalog.library_files(lib.as_posix() + "/")}


def table_counts(catalog: Catalog) -> dict[str, int]:
    names = (
        "files", "placements", "dates", "local_inventory", "library_removed",
        "library_mismatches", "superseded_hashes", "duplicates", "needs_review",
    )
    return {n: catalog.conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in names}


# ----------------------------------------------------------------------
# New files
# ----------------------------------------------------------------------


def test_a_file_copied_in_by_hand_is_adopted_where_it_sits_and_dated(config, catalog, lib) -> None:
    put(lib, "2025/06/IMG_0001.jpg", photo((10, 20, 30)))
    put(lib, "Trip to somewhere/IMG_0002.jpg", photo((40, 50, 60), "2024:08:01 09:00:00"))
    before = snapshot(lib)
    assert config.accounts == ()

    report, sink, text = scan(config, catalog)

    assert report.status is RunStatus.OK and report.complete
    assert (report.seen, report.new, report.hashed, report.duplicates) == (2, 2, 2, 0)
    assert snapshot(lib) == before, "nothing in the library folder is moved, renamed or deleted"
    found = rows(catalog, lib)
    assert set(found) == {"2025/06/IMG_0001.jpg", "Trip to somewhere/IMG_0002.jpg"}
    for row in found.values():
        assert row.placed and row.adopted and not row.removed
        assert row.copy.account == LIBRARY_SOURCE and row.copy.asset_id == row.copy.sha256
        assert catalog.is_placed(row.copy)
        decision = catalog.current_date_for(row.copy)
        assert decision is not None and decision.chosen is not None
    # Counted like any placed file, with no account configured.
    assert catalog.placement_totals(LIBRARY_SOURCE).placed == 2
    assert catalog.storage_totals().library_files == 2
    assert sorted(d[:7] for d in catalog.library_dates()) == ["2024-08", "2025-06"]
    assert len(catalog.browser_rows()) == 2 and all(r.placed for r in catalog.browser_rows())
    assert report.dates_decided == 2
    # One audit line per new file; a run row of its own kind.
    assert [f["outcome"] for f in sink.of("library.item")] == ["new", "new"]
    run = catalog.last_successful_run(LIBRARY_SOURCE, RUN_KIND_LIBRARY)
    assert run is not None and run.counts["new"] == 2 and run.counts["complete"] is True
    assert "new 2" in text
    # Never touched iCloud or the downloader.
    assert not [e for e, _ in sink.events if e.startswith(("download.", "icloud."))]


def test_a_second_sweep_adds_nothing_and_reads_nothing(config, catalog, lib, monkeypatch) -> None:
    put(lib, "2025/06/IMG_0001.jpg", photo((1, 2, 3)))
    put(lib, "2025/06/IMG_0002.jpg", photo((4, 5, 6)))
    put(lib, "2023/03/IMG_0003.jpg", photo((7, 8, 9)))  # a mismatch, so that table is covered too
    scan(config, catalog)
    first = table_counts(catalog)
    assert first["library_mismatches"] == 1

    import photoflow.library_scan as module

    calls = {"n": 0}
    real = module.calculate_hash

    def counting(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(module, "calculate_hash", counting)
    report, sink, _ = scan(config, catalog)
    assert calls["n"] == 0, "an unchanged folder is not read"
    assert (report.seen, report.unchanged, report.new, report.moved, report.edited, report.removed) == (3, 3, 0, 0, 0, 0)
    assert report.mismatches_new == 0 and report.status is RunStatus.OK
    assert table_counts(catalog) == first
    assert sink.of("library.item") == []


def test_a_photo_with_the_same_bytes_as_another_gets_its_own_row_and_nothing_is_merged(config, catalog, lib) -> None:
    data = photo((9, 9, 9))
    put(lib, "2025/06/IMG_0001.jpg", data)
    scan(config, catalog)
    put(lib, "2025/06/IMG_0001 copy.jpg", data)
    before = snapshot(lib)

    report, sink, _ = scan(config, catalog)

    assert (report.new, report.duplicates, report.moved) == (1, 1, 0)
    assert snapshot(lib) == before
    groups = catalog.duplicate_groups()
    assert len(groups) == 1 and len(groups[0]) == 2
    item = sink.of("library.item")[0]
    assert item["outcome"] == "new" and item["duplicate_of"].endswith("IMG_0001.jpg")


# ----------------------------------------------------------------------
# Moved, renamed, edited
# ----------------------------------------------------------------------


def test_a_renamed_or_moved_file_keeps_its_row_and_its_date(config, catalog, lib) -> None:
    put(lib, "a/IMG_0001.jpg", photo((1, 1, 1)))
    put(lib, "b/IMG_0002.jpg", photo((2, 2, 2), "2024:03:03 10:00:00"))
    scan(config, catalog)
    ids = {rel: row.copy.id for rel, row in rows(catalog, lib).items()}
    decided_before = {i: catalog.date_for(i).decided_at for i in ids.values()}

    # a/ comes before b/ in the walk: the move is into an earlier folder, then a rename in place.
    (lib / "b" / "IMG_0002.jpg").rename(lib / "a" / "IMG_0002.jpg")
    (lib / "a" / "IMG_0001.jpg").rename(lib / "a" / "Beach.jpg")
    before = snapshot(lib)

    report, sink, _ = scan(config, catalog)

    assert (report.moved, report.new, report.removed, report.edited) == (2, 0, 0, 0)
    assert snapshot(lib) == before
    now = rows(catalog, lib)
    assert set(now) == {"a/Beach.jpg", "a/IMG_0002.jpg"}
    assert {rel: row.copy.id for rel, row in now.items()} == {
        "a/Beach.jpg": ids["a/IMG_0001.jpg"], "a/IMG_0002.jpg": ids["b/IMG_0002.jpg"]
    }
    for row in now.values():
        assert row.placed and not row.removed and catalog.is_placed(row.copy)
        assert catalog.date_for(row.copy.id).decided_at == decided_before[row.copy.id], "its date follows it"
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2
    assert {f["outcome"] for f in sink.of("library.item")} == {"moved"}
    assert catalog.placement_totals(LIBRARY_SOURCE).placed == 2


def test_a_file_edited_in_place_takes_the_new_bytes_and_remembers_the_old(config, catalog, lib) -> None:
    put(lib, "2025/06/IMG_0001.jpg", photo((1, 1, 1)))
    scan(config, catalog)
    row = rows(catalog, lib)["2025/06/IMG_0001.jpg"].copy
    old_sha = row.sha256
    assert catalog.has_hash(old_sha)

    put(lib, "2025/06/IMG_0001.jpg", photo((200, 100, 50), "2025:06:20 08:00:00"))
    report, sink, _ = scan(config, catalog)

    assert (report.edited, report.new, report.moved, report.removed) == (1, 0, 0, 0)
    after = rows(catalog, lib)["2025/06/IMG_0001.jpg"]
    assert after.copy.id == row.id and after.copy.sha256 != old_sha and after.placed
    assert catalog.has_hash(old_sha), "the old bytes are still remembered"
    superseded = catalog.conn.execute("SELECT sha256, file_id FROM superseded_hashes").fetchall()
    assert [(r[0], r[1]) for r in superseded] == [(old_sha, row.id)]
    # Dates were redecided from the new bytes.
    decision = catalog.current_date_for(after.copy)
    assert decision is not None and decision.chosen.startswith("2025-06-20")
    assert [f["outcome"] for f in sink.of("library.item")] == ["edited"]
    assert sink.of("library.item")[0]["superseded_sha256"] == old_sha
    # Idempotent: the next sweep sees an unchanged file.
    again, _, _ = scan(config, catalog)
    assert (again.edited, again.hashed, again.unchanged) == (0, 0, 1)


# ----------------------------------------------------------------------
# Removed (decision 3)
# ----------------------------------------------------------------------


def test_a_file_deleted_by_hand_leaves_photos_and_is_remembered(config, catalog, lib) -> None:
    keep = put(lib, "2025/06/IMG_0001.jpg", photo((1, 1, 1)))
    gone = put(lib, "2025/06/IMG_0002.jpg", photo((2, 2, 2)))
    scan(config, catalog)
    gone_row = rows(catalog, lib)["2025/06/IMG_0002.jpg"].copy
    gone.unlink()

    report, sink, _ = scan(config, catalog)

    assert (report.removed, report.new, report.moved, report.guarded) == (1, 0, 0, 0)
    assert keep.exists()
    # The row stays and its hash stays remembered; it is out of the grid and the counts.
    assert catalog.has_hash(gone_row.sha256) and catalog.copy_by_id(gone_row.id) is not None
    assert [r.file_id for r in catalog.browser_rows()] == [rows(catalog, lib)["2025/06/IMG_0001.jpg"].copy.id]
    assert catalog.placement_totals(LIBRARY_SOURCE).placed == 1
    assert catalog.storage_totals().library_files == 1
    assert len(catalog.library_dates()) == 1
    assert [c.id for c in catalog.copies_for_account(LIBRARY_SOURCE)] == [
        rows(catalog, lib)["2025/06/IMG_0001.jpg"].copy.id
    ]
    assert [f["outcome"] for f in sink.of("library.item")] == ["removed"]
    # A sweep after that adds nothing.
    before = table_counts(catalog)
    again, _, _ = scan(config, catalog)
    assert again.removed == 0 and table_counts(catalog) == before


def test_a_deleted_file_that_comes_back_returns_to_photos(config, catalog, lib) -> None:
    data = photo((3, 3, 3))
    path = put(lib, "2025/06/IMG_0001.jpg", data)
    put(lib, "2025/06/IMG_0009.jpg", photo((9, 9, 9)))  # a folder emptied completely trips the guard instead
    scan(config, catalog)
    file_id = rows(catalog, lib)["2025/06/IMG_0001.jpg"].copy.id
    path.unlink()
    scan(config, catalog)
    assert [r.file_id for r in catalog.browser_rows()] != [file_id] and len(catalog.browser_rows()) == 1

    put(lib, "2025/06/IMG_0001.jpg", data)
    report, _, _ = scan(config, catalog)

    assert report.returned == 1 and report.new == 0
    assert file_id in {r.file_id for r in catalog.browser_rows()} and len(catalog.browser_rows()) == 2
    assert catalog.library_removed_ids() == set()


def test_a_deleted_file_that_reappears_under_another_name_is_the_same_photo(config, catalog, lib) -> None:
    data = photo((4, 4, 4))
    path = put(lib, "2025/06/IMG_0001.jpg", data)
    put(lib, "2025/06/IMG_0009.jpg", photo((9, 9, 9)))
    scan(config, catalog)
    file_id = rows(catalog, lib)["2025/06/IMG_0001.jpg"].copy.id
    path.unlink()
    scan(config, catalog)

    put(lib, "2025/06/Restored.jpg", data)
    report, _, _ = scan(config, catalog)

    assert (report.moved, report.returned, report.new) == (1, 1, 0)
    assert file_id in {r.file_id for r in catalog.browser_rows()} and len(catalog.browser_rows()) == 2
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 2


# ----------------------------------------------------------------------
# Safety rules
# ----------------------------------------------------------------------


def test_an_unmounted_library_folder_proves_nothing(config, catalog, lib) -> None:
    put(lib, "2025/06/IMG_0001.jpg", photo((1, 1, 1)))
    scan(config, catalog)
    before = table_counts(catalog)
    moved_away = lib.with_name("library-away")
    lib.rename(moved_away)

    report, _sink, text = scan(config, catalog)

    assert report.status is RunStatus.INCOMPLETE and not report.complete
    assert report.folders_unreadable == 1 and report.removed == 0
    assert "library folder is not there" in text
    assert catalog.library_removed_ids() == set() and len(catalog.browser_rows()) == 1
    assert table_counts(catalog) == before
    run = catalog.last_run(LIBRARY_SOURCE, RUN_KIND_LIBRARY)
    assert run is not None and run.status == "incomplete" and run.finished


def test_an_empty_mount_point_with_known_files_marks_none(config, catalog, lib) -> None:
    for number in range(3):
        put(lib, f"2025/06/IMG_000{number}.jpg", photo((number, 0, 0)))
    scan(config, catalog)
    for path in list(lib.rglob("*.jpg")):
        path.unlink()

    report, sink, text = scan(config, catalog)

    assert report.guarded == 3 and report.removed == 0 and report.status is RunStatus.INCOMPLETE
    assert "too many at once" in text
    assert len(catalog.browser_rows()) == 3
    assert [e for e, _ in sink.events if e == "library.removal_guarded"]


def test_the_mass_removal_guard_holds_a_big_share_and_lets_a_few_through(config, catalog, lib) -> None:
    paths = [put(lib, f"2025/06/IMG_{n:04d}.jpg", photo((n, n, n))) for n in range(1, 13)]
    scan(config, catalog)

    for path in paths[:5]:  # 5 of 12 is more than 20 percent
        path.unlink()
    report, _, _ = scan(config, catalog)
    assert (report.guarded, report.removed) == (5, 0) and report.status is RunStatus.INCOMPLETE
    assert len(catalog.browser_rows()) == 12

    for path in paths[:3]:  # put three back: 2 of 12 vanish, under the share
        data = photo((paths.index(path) + 1,) * 3)
        put(lib, path.relative_to(lib).as_posix(), data)
    report, _, _ = scan(config, catalog)
    assert (report.guarded, report.removed) == (0, 2) and report.status is RunStatus.OK
    assert len(catalog.browser_rows()) == 10


def test_a_copy_in_flight_and_a_partial_are_left_alone_and_an_open_placement_is_recovered_first(config, catalog, lib) -> None:
    settled = put(lib, "2025/06/IMG_0001.jpg", photo((1, 1, 1)))
    scan(config, catalog)
    fresh = put(lib, "2025/06/IMG_0002.jpg", photo((2, 2, 2)), age=1)  # still being copied
    put(lib, "2025/06/IMG_0003.jpg.partial", photo((3, 3, 3)))
    staged = config.staging_root / "x.jpg"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(photo((4, 4, 4)))
    sha = calculate_hash(staged)
    file_id = catalog.adopt_library_file(sha256=sha, path=settled.parent.joinpath("elsewhere.jpg").as_posix(), byte_size=1)
    # An open journal row from a dead process: the scan recovers it before it reads anything.
    placement = catalog.start_placement(
        file_id=file_id, sha256=sha, source_path=staged.as_posix(),
        dest_path=(lib / "2025/06/IMG_0004.jpg").as_posix(), reason="high", chosen="2025-06-12T07:00:00-05:00",
    )

    report, _, _ = scan(config, catalog)

    assert (report.new, report.settling) == (0, 1)
    assert report.skipped >= 1
    assert catalog.placement(placement).state == "rolled_back" and not catalog.open_placements("library-folder")
    assert set(rows(catalog, lib)) == {"2025/06/IMG_0001.jpg", "2025/06/elsewhere.jpg"}
    # The in-flight copy is picked up by a later sweep once it has settled.
    stamp = time.time() - OLD
    os.utime(fresh, (stamp, stamp))
    later, _, _ = scan(config, catalog)
    assert later.new == 1 and "2025/06/IMG_0002.jpg" in rows(catalog, lib)


def test_a_known_file_still_being_rewritten_is_not_called_removed_or_edited(config, catalog, lib) -> None:
    path = put(lib, "2025/06/IMG_0001.jpg", photo((1, 1, 1)))
    scan(config, catalog)
    stamp = time.time()
    path.write_bytes(photo((250, 1, 1)))
    os.utime(path, (stamp, stamp))

    report, _, _ = scan(config, catalog)

    assert (report.settling, report.edited, report.removed) == (1, 0, 0)
    assert len(catalog.browser_rows()) == 1


def test_an_unreadable_file_makes_the_walk_incomplete_and_marks_nothing(config, catalog, lib, monkeypatch) -> None:
    put(lib, "2025/06/IMG_0001.jpg", photo((1, 1, 1)))
    gone = put(lib, "2025/06/IMG_0002.jpg", photo((2, 2, 2)))
    put(lib, "2025/06/IMG_0003.jpg", photo((3, 3, 3)))
    scan(config, catalog)
    gone.unlink()
    put(lib, "2025/06/IMG_0004.jpg", photo((4, 4, 4)))

    import photoflow.library_scan as module

    real = module.calculate_hash

    def failing(path):
        if Path(path).name == "IMG_0004.jpg":
            raise PermissionError("locked")
        return real(path)

    monkeypatch.setattr(module, "calculate_hash", failing)
    report, _, _ = scan(config, catalog)

    assert report.unreadable == 1 and report.status is RunStatus.INCOMPLETE
    assert report.removed == 0 and catalog.library_removed_ids() == set()


def test_stop_ends_the_scan_between_files_and_marks_nothing(config, catalog, lib) -> None:
    for number in range(3):
        put(lib, f"2025/06/IMG_000{number}.jpg", photo((number, 1, 1)))
    scan(config, catalog)
    (lib / "2025/06/IMG_0001.jpg").unlink()
    flag = threading.Event()
    flag.set()

    with stopping_with(flag):
        report, _, _ = scan(config, catalog)

    assert report.status is RunStatus.STOPPED and not report.complete and report.removed == 0
    run = catalog.last_run(LIBRARY_SOURCE, RUN_KIND_LIBRARY)
    assert run is not None and run.status == "stopped"
    # The next uninterrupted sweep finishes the job.
    final, _, _ = scan(config, catalog)
    assert final.removed == 1


def test_hidden_set_aside_and_non_media_are_never_read(config, catalog, lib) -> None:
    put(lib, ".thumbs/IMG_0001.jpg", photo((1, 1, 1)))
    put(lib, "set-aside/2025-01-01/IMG_0002.jpg", photo((2, 2, 2)))
    put(lib, "2025/06/notes.txt", b"hello")
    link_target = put(lib, "2025/06/real.jpg", photo((3, 3, 3)))
    try:
        (lib / "2025/06/alias.jpg").symlink_to(link_target)
    except OSError:
        pass

    report, _, _ = scan(config, catalog)

    assert report.new == 1 and set(rows(catalog, lib)) == {"2025/06/real.jpg"}


# ----------------------------------------------------------------------
# Mismatch (decision 2)
# ----------------------------------------------------------------------


def test_a_photo_in_a_month_folder_that_clearly_does_not_match_it_is_recorded_not_moved(config, catalog, lib) -> None:
    put(lib, "2023/03/IMG_0001.jpg", photo((1, 1, 1), "2025:06:12 07:00:00"))  # wrong month
    put(lib, "2025/06/IMG_0002.jpg", photo((2, 2, 2), "2025:06:12 07:00:00"))  # right
    put(lib, "2023/03/IMG_0003.jpg", photo((3, 3, 3), None))  # no usable date: not judged
    put(lib, "Holiday 2023/IMG_0004.jpg", photo((4, 4, 4), "2025:06:12 07:00:00"))  # named folder: not judged
    put(lib, "2023/IMG_0005.jpg", photo((5, 5, 5), "2025:06:12 07:00:00"))  # year folder, no month: not judged
    put(lib, "2025/06/IMG_0006.jpg", photo((6, 6, 6), "2025:07:02 07:00:00"))  # two days into July: fits June
    before = snapshot(lib)

    report, sink, _ = scan(config, catalog)

    assert snapshot(lib) == before, "a mismatch is recorded, the file stays where it is"
    assert report.mismatches_new == 1
    [mismatch] = catalog.library_mismatches()
    assert mismatch.path.endswith("2023/03/IMG_0001.jpg")
    assert (mismatch.folder_year, mismatch.folder_month) == ("2023", "03")
    assert (mismatch.decided_year, mismatch.decided_month) == ("2025", "06")
    outcomes = [(f["outcome"], f.get("folder"), f.get("dated")) for f in sink.of("library.item") if f["outcome"] == "mismatch"]
    assert outcomes == [("mismatch", "2023/03", "2025/06")]
    # Noted once: the next sweep leaves the row alone.
    first = catalog.library_mismatches()
    again, _, _ = scan(config, catalog)
    assert again.mismatches_new == 0 and catalog.library_mismatches() == first


def test_a_mismatch_clears_when_the_photo_is_moved_to_the_right_folder(config, catalog, lib) -> None:
    path = put(lib, "2023/03/IMG_0001.jpg", photo((1, 1, 1), "2025:06:12 07:00:00"))
    scan(config, catalog)
    assert len(catalog.library_mismatches()) == 1
    (lib / "2025/06").mkdir(parents=True)
    path.rename(lib / "2025/06/IMG_0001.jpg")

    report, _, _ = scan(config, catalog)

    assert report.moved == 1 and report.mismatches_cleared == 1
    assert catalog.library_mismatches() == []


def test_a_deleted_mismatched_photo_drops_its_mismatch(config, catalog, lib) -> None:
    path = put(lib, "2023/03/IMG_0001.jpg", photo((1, 1, 1), "2025:06:12 07:00:00"))
    put(lib, "2025/06/IMG_0002.jpg", photo((2, 2, 2)))
    scan(config, catalog)
    path.unlink()
    scan(config, catalog)
    assert catalog.library_mismatches() == []


CHICAGO = ZoneInfo("America/Chicago")


@pytest.mark.parametrize(
    ("relative", "chosen", "confidence", "note", "expected"),
    [
        ("2023/03/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", (("2023", "03"), ("2025", "06"))),
        ("2025/06/a.jpg", "2025-06-12T07:00:00-05:00", "medium", "", None),
        ("2025/03/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", (("2025", "03"), ("2025", "06"))),  # same year, other month
        ("2025/06/sub/a.jpg", "2025-09-01T07:00:00-05:00", "high", "", (("2025", "06"), ("2025", "09"))),
        # Two days either side of the folder's month are let through; the third is not.
        ("2025/06/a.jpg", "2025-07-02T23:30:00-05:00", "high", "", None),
        ("2025/06/a.jpg", "2025-07-03T00:30:00-05:00", "high", "", (("2025", "06"), ("2025", "07"))),
        ("2025/06/a.jpg", "2025-05-30T00:30:00-05:00", "high", "", None),
        ("2025/06/a.jpg", "2025-05-29T23:30:00-05:00", "high", "", (("2025", "06"), ("2025", "05"))),
        ("2025/01/a.jpg", "2024-12-30T12:00:00-06:00", "high", "", None),  # across the year boundary
        ("2024/12/a.jpg", "2025-01-02T12:00:00-06:00", "high", "", None),
        ("2024/12/a.jpg", "2025-01-03T12:00:00-06:00", "high", "", (("2024", "12"), ("2025", "01"))),
        ("2025/02/a.jpg", "2025-03-02T12:00:00-06:00", "high", "", None),  # a short month
        ("2025/02/a.jpg", "2025-03-03T12:00:00-06:00", "high", "", (("2025", "02"), ("2025", "03"))),
        ("2024/02/a.jpg", "2024-03-02T12:00:00-06:00", "high", "", None),  # a leap February
        ("2024/02/a.jpg", "2024-03-03T12:00:00-06:00", "high", "", (("2024", "02"), ("2024", "03"))),
        # The month is read in the configured zone: 03:00 UTC on Jul 3 is still Jul 2 in Chicago.
        ("2025/06/a.jpg", "2025-07-03T03:00:00+00:00", "high", "", None),
        # Not judged at all.
        ("a.jpg", "2025-06-12T07:00:00-05:00", "high", "", None),
        ("2023/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", None),  # a year folder with no month
        ("Trips/2023/03/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", None),
        ("2023 trip/03/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", None),
        ("2023/13/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", None),
        ("2023/3/a.jpg", "2025-06-12T07:00:00-05:00", "high", "", None),
        ("2023/03/a.jpg", "2025-06-12T07:00:00-05:00", "low", "", None),
        ("2023/03/a.jpg", "2025-06-12T07:00:00-05:00", "conflict", "", None),
        ("2023/03/a.jpg", None, "none", "", None),
        ("2023/03/a.jpg", "2025-06-12T07:00:00-05:00", "medium", "x agree only under an offset other than the configured timezone", None),
    ],
)
def test_the_mismatch_rule_is_conservative(relative, chosen, confidence, note, expected) -> None:
    decision = DateRow(
        file_id=1, sha256="a" * 64, confidence=confidence, chosen=chosen, source="exif",
        candidates_json="[]", note=note,
    )
    assert mismatch_for(relative, decision, CHICAGO) == expected
    assert mismatch_for(relative, None, CHICAGO) is None


# ----------------------------------------------------------------------
# The seam with the downloader
# ----------------------------------------------------------------------


@pytest.fixture
def full_config(tmp_path: Path):
    return load_config(write_config(tmp_path))


@pytest.fixture
def full_catalog(full_config):
    with Catalog(full_config.catalog_path) as catalog:
        yield catalog


def files_under(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def age(path: Path, seconds: float = OLD) -> None:
    """`place` just wrote this file; make it old enough for the scan to trust."""
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def icloud_photo(seed: int) -> bytes:
    return photo((seed, 10, 10), "2025:04:12 07:00:00")


def test_a_download_of_bytes_the_owner_copied_in_by_hand_is_folded_onto_his_copy(full_config, full_catalog) -> None:
    config, catalog = full_config, full_catalog
    data = icloud_photo(7)
    root = config.library_root
    put(root, "Mine/IMG_0001.jpg", data)
    scan(config, catalog)
    holder = rows(catalog, root)["Mine/IMG_0001.jpg"].copy

    stage_icloud(config, catalog, {"A": data})
    assert dates(config, catalog, "primary").status is RunStatus.OK
    report, sink = place(config, catalog, "primary")

    assert (report.placed, report.duplicates) == (0, 1)
    item = next(f for f in sink.of("place.item") if f["outcome"] == OUTCOME_DUPLICATE)
    assert item["reason"] == "library_has_bytes" and item["dest_path"] == holder.path
    assert sorted(p.name for p in root.rglob("*.jpg")) == ["IMG_0001.jpg"], "the library holds the bytes once"
    # `place` never tried to move the adopted file: it is still where the owner put it.
    assert Path(holder.path).is_file()


def test_the_downloader_never_brings_back_a_photo_deleted_by_hand(full_config, full_catalog) -> None:
    config, catalog = full_config, full_catalog
    data = icloud_photo(21)
    stage_icloud(config, catalog, {"A": data})
    dates(config, catalog, "primary")
    place(config, catalog, "primary")
    root = config.library_root
    [placed] = files_under(root)
    age(placed)
    put(root, "Mine/IMG_0001.jpg", photo((8, 8, 8)))  # an emptied folder trips the guard instead
    scan(config, catalog)  # the first sweep trusts the file place made, with no read
    assert len(catalog.browser_rows()) == 2
    placed.unlink()

    report, _, _ = scan(config, catalog)
    assert report.removed == 1 and len(catalog.browser_rows()) == 1
    files_before = catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]

    stage_icloud(config, catalog, {"A": data})  # the next check fetches the same asset again

    assert files_under(config.staging_root / "primary") == [], "nothing is staged again"
    assert files_under(root) == [root / "Mine" / "IMG_0001.jpg"], "nothing is put back in the library"
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == files_before
    assert len(catalog.browser_rows()) == 1


def test_an_iCloud_photo_edited_in_the_library_is_not_fetched_again_as_new(full_config, full_catalog) -> None:
    config, catalog = full_config, full_catalog
    original = icloud_photo(31)
    stage_icloud(config, catalog, {"A": original})
    dates(config, catalog, "primary")
    place(config, catalog, "primary")
    root = config.library_root
    [placed] = files_under(root)
    age(placed)
    scan(config, catalog)
    old_sha = calculate_hash(placed)

    edited = icloud_photo(99)
    stamp = time.time() - OLD
    placed.write_bytes(edited)
    os.utime(placed, (stamp, stamp))
    report, _, _ = scan(config, catalog)
    assert report.edited == 1 and catalog.has_hash(old_sha)
    # `dates` for the iCloud account's edited row was redone by the scan.
    assert catalog.undecided_files("primary") == []

    stage_icloud(config, catalog, {"A": original})

    assert files_under(config.staging_root / "primary") == []
    assert files_under(root) == [placed]
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


def test_a_place_pass_leaves_adopted_files_alone_and_a_file_moved_by_hand_stays_put(full_config, full_catalog) -> None:
    config, catalog = full_config, full_catalog
    stage_icloud(config, catalog, {"A": icloud_photo(41)})
    dates(config, catalog, "primary")
    place(config, catalog, "primary")
    root = config.library_root
    [placed] = files_under(root)
    age(placed)
    scan(config, catalog)
    target = root / "My own folder" / "Beach.jpg"
    target.parent.mkdir()
    placed.rename(target)

    report, _, _ = scan(config, catalog)
    assert report.moved == 1
    again, _ = place(config, catalog, "primary")

    assert (again.candidates, again.placed) == (0, 0)
    assert target.is_file() and files_under(root) == [target]


# ----------------------------------------------------------------------
# Config and schema
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        '\n[[accounts]]\nname = "library-folder"\napple_id = "x@example.invalid"\nsession_dir = "{root}/s"\n',
        '\n[[local_sources]]\nname = "Library-Folder"\npath = "{root}/src"\n',
    ],
)
def test_the_reserved_library_source_name_is_refused_in_the_config(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        ZERO_ACCOUNT_CONFIG.format(root=tmp_path.as_posix()) + extra.format(root=tmp_path.as_posix()),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="reserved"):
        load_config(path)


def test_the_library_source_is_known_to_the_config_but_not_listed_as_configured(config) -> None:
    assert config.source(LIBRARY_SOURCE).name == LIBRARY_SOURCE
    assert LIBRARY_SOURCE not in config.source_names()


LIBRARY_TABLES = {"superseded_hashes", "library_removed", "library_mismatches"}
LISTING_COLUMNS = {"walk_run", "walk_rank", "walk_record_id", "full_run", "full_rank", "full_record_id"}


def _drop_library_step(path: Path) -> None:
    """Put a catalog back to how a v24 one looked: this step's three tables gone."""
    raw = sqlite3.connect(path)
    for table in LIBRARY_TABLES:
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (24)")
    raw.commit()
    raw.close()


def _drop_listing_step(path: Path) -> None:
    """Put a v24 catalog back to how a v23 one looked: the iCloud listing-position step gone."""
    raw = sqlite3.connect(path)
    raw.execute("DROP INDEX icloud_inventory_full_record")
    for column in LISTING_COLUMNS:
        raw.execute(f"ALTER TABLE icloud_inventory DROP COLUMN {column}")
    raw.execute("DROP TABLE icloud_listing_state")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (23)")
    raw.commit()
    raw.close()


def _both_steps_present(catalog: Catalog) -> None:
    """The listing-position step (v24) and the library step (v25) both left their tables."""
    tables = catalog._tables()
    assert LIBRARY_TABLES <= tables and "icloud_listing_state" in tables
    columns = {row[1] for row in catalog.conn.execute("PRAGMA table_info(icloud_inventory)")}
    assert LISTING_COLUMNS <= columns


def test_a_v24_catalog_gains_the_library_tables_and_keeps_what_it_held(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        catalog.record(sha256="a" * 64, path="/x/a.jpg", account="one", asset_id="A", byte_size=3)
        catalog.conn.execute(
            "INSERT INTO icloud_listing_state (account, full_run, read, recorded_at) VALUES ('one', 7, 5, 'then')"
        )
    _drop_library_step(path)

    with Catalog(path) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 29
        _both_steps_present(catalog)
        assert catalog.has_hash("a" * 64) and not catalog.has_hash("b" * 64)
        assert catalog.library_mismatches() == [] and catalog.library_removed_ids() == set()
        # the v24 step was left alone: its row is still there
        assert catalog.conn.execute("SELECT full_run FROM icloud_listing_state").fetchone()[0] == 7
    assert path.with_name(path.name + ".bak-v24").exists()
    assert not path.with_name(path.name + ".bak-v23").exists()


def test_a_v23_catalog_migrates_through_both_steps_with_one_backup_copy(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as catalog:
        catalog.record(sha256="a" * 64, path="/x/a.jpg", account="one", asset_id="A", byte_size=3)
    _drop_library_step(path)
    _drop_listing_step(path)

    with Catalog(path) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 29
        _both_steps_present(catalog)
        assert catalog.has_hash("a" * 64) and not catalog.has_hash("b" * 64)
        assert catalog.library_mismatches() == [] and catalog.library_removed_ids() == set()
        assert catalog.listing_state("one") is None
    assert path.with_name(path.name + ".bak-v23").exists()


def test_the_adopted_reason_counts_as_placed_and_is_not_set_aside(catalog) -> None:
    file_id = catalog.adopt_library_file(sha256="c" * 64, path="/lib/a.jpg", byte_size=5)
    copy = catalog.copy_by_id(file_id)
    assert catalog.is_placed(copy) and not catalog.is_set_aside(copy)
    assert [p.reason for p in catalog.placements_for_file(file_id)] == [PLACEMENT_REASON_ADOPTED]
    assert catalog.adopt_library_file(sha256="c" * 64, path="/lib/a.jpg", byte_size=5) is None
    assert catalog.unplaced_files(LIBRARY_SOURCE) == []
