"""`photoflow.albums`: collections that move no file, and the book years (roadmap slice 16).

Every test builds a synthetic catalog (staged files with decisions, held
files, placed files with real bytes under a tmp library) and asserts the
rows, the audit lines, the console lines and, where a file is placed, that
its bytes and path never change. The book-year tests run the real
`rebuild_book_years` across the configured boundary and the default, twice
(idempotent), and after the real slice 12 correction of a placed file.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from photoflow import cli
from photoflow.albums import (
    AlbumError,
    add_member,
    book_year_label,
    book_year_of,
    book_year_span,
    create_album,
    delete_album,
    ensure_user_album,
    format_book_year_start,
    list_albums,
    parse_book_year_start,
    rebuild_book_years,
    remove_member,
    rename_album,
    resolve_album,
)
from photoflow.batch import (
    ACTION_ALBUM_ADD,
    ACTION_ALBUM_REMOVE,
    OUTCOME_ALREADY,
    OUTCOME_APPLIED,
    OUTCOME_REFUSED,
    BatchError,
    BatchRequest,
    check_file,
    file_ids_for_filter,
    parse_filter,
    run_batch,
    validate_request,
)
from photoflow.browser import BrowserFilter, build_browser, find_album, resolve_album_filter
from photoflow.catalog import (
    ALBUM_KIND_BOOK_YEAR,
    ALBUM_KIND_USER,
    PLACEMENT_DONE,
    SCHEMA_VERSION,
    Catalog,
    DateRow,
    ReviewRow,
)
from photoflow.cli import ConfigError, load_config, main
from photoflow.correct import correct_date
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.adapter import AccountRef
from photoflow.inspector import build_inspector

EXIF = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]'
ZONE = ZoneInfo("America/Chicago")


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


def make_config(tmp_path: Path, *, start: tuple[int, int] = (1, 1)) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=start[0], book_year_start_day=start[1], default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
    )


def _write(path: Path, seed: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = f"bytes of {seed}".encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def staged(catalog: Catalog, config: cli.Config, name: str, *, chosen: str | None = None, account: str = "personal") -> int:
    """A staged file, with a high decision when `chosen` is given, else none."""
    path = config.staging_root / account / name
    sha = _write(path, name)
    catalog.record(sha256=sha, path=str(path), account=account, asset_id=f"asset-{name}", byte_size=path.stat().st_size)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    if chosen is not None:
        catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json=EXIF)])
    return copy.id


def held(catalog: Catalog, config: cli.Config, name: str, *, chosen: str = "2025-04-12T14:03:00") -> int:
    """A staged file with a low decision, held for review."""
    file_id = staged(catalog, config, name)
    copy = catalog.copy_by_id(file_id)
    assert copy is not None
    catalog.record_dates([DateRow(file_id=file_id, sha256=copy.sha256, confidence="low", chosen=chosen, source="filesystem", candidates_json=EXIF)])
    catalog.hold_for_review(ReviewRow(file_id=file_id, sha256=copy.sha256, reason="low", confidence="low", candidates_json=EXIF))
    return file_id


def placed(catalog: Catalog, config: cli.Config, name: str, *, chosen: str = "2025-04-12T14:03:00") -> int:
    """A file in the library under its month with a high decision and the real bytes on disk."""
    moment = datetime.fromisoformat(chosen)
    dest = config.library_root / f"{moment.year:04d}" / f"{moment.month:02d}" / name
    sha = _write(dest, name)
    staging = config.staging_root / "personal" / name
    catalog.record(sha256=sha, path=str(staging), account="personal", asset_id=f"asset-{name}", byte_size=dest.stat().st_size)
    copy = catalog.copy_for_path(str(staging))
    assert copy is not None and copy.id is not None
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=sha, source_path=str(staging), dest_path=dest.as_posix(), reason="high", chosen=chosen
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)
    catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json=EXIF)])
    return copy.id


def snapshot(config: cli.Config) -> dict[str, str]:
    """Every file under staging and the library with its hash: what albums must never change."""
    out: dict[str, str] = {}
    for root in (config.staging_root, config.library_root):
        if root.exists():
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                out[path.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def rebuild(config, catalog, sink=None):
    sink = sink or RecordingSink()
    stream = io.StringIO()
    report = rebuild_book_years(config, catalog=catalog, sink=sink, stream=stream)
    return report, sink, stream.getvalue()


def names(catalog: Catalog, kind: str | None = None) -> list[str]:
    return [album.name for album in catalog.albums(kind)]


def members(catalog: Catalog, name: str) -> list[int]:
    album = catalog.album_by_name(name)
    assert album is not None, name
    return catalog.album_member_ids(album.id)


# ----------------------------------------------------------------------
# The schema
# ----------------------------------------------------------------------


def test_a_fresh_catalog_has_the_album_tables_and_a_v12_catalog_is_migrated_with_a_backup(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION >= 14
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"albums", "album_members"} <= tables
    # Back to v12 by hand: drop the album tables, every later slice's tables and the version rows.
    raw = sqlite3.connect(db)
    raw.execute("DROP TABLE album_members")
    raw.execute("DROP TABLE albums")
    for table in ("person_faces", "people", "faces", "face_scans", "ai_profiles", "ai_validations", "ai_authorizations", "ai_captions", "ai_embeddings", "ai_suggestions", "ai_suggestion_members", "tags", "comparisons", "comparison_results", "exports", "export_files", "export_exclusions"):
        raw.execute(f"DROP TABLE {table}")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version WHERE version > 12")
    raw.execute("INSERT INTO schema_version (version) VALUES (12)")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert catalog.albums() == []
    backup = tmp_path / "catalog.sqlite.bak-v12"
    assert backup.exists()
    old = sqlite3.connect(backup)
    assert old.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 12
    assert "albums" not in {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    old.close()


# ----------------------------------------------------------------------
# Albums the owner makes
# ----------------------------------------------------------------------


def test_create_add_remove_rename_and_delete_touch_rows_and_the_audit_log_and_never_a_file(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    out = io.StringIO()
    with Catalog(config.catalog_path) as catalog:
        a = staged(catalog, config, "a.jpg", chosen="2025-04-12T14:03:00")
        b = placed(catalog, config, "b.jpg")
        before = snapshot(config)

        album = create_album("Holiday 2025", catalog=catalog, sink=sink, stream=out)
        assert album.kind == ALBUM_KIND_USER and album.count == 0 and album.label == "Holiday 2025"
        assert sink.of("album.created") == [{"album_id": album.id, "album": "Holiday 2025", "kind": "user", "note": ""}]
        with pytest.raises(AlbumError, match="already have an album named 'Holiday 2025'"):
            create_album("  Holiday   2025 ", catalog=catalog, sink=sink, stream=out)
        with pytest.raises(AlbumError, match="needs a name"):
            create_album("   ", catalog=catalog, sink=sink, stream=out)
        with pytest.raises(AlbumError, match="reads as an album id"):
            create_album("#7", catalog=catalog, sink=sink, stream=out)

        assert add_member(config, file_id=a, album="Holiday 2025", catalog=catalog, sink=sink, stream=out) == RunStatus.OK
        assert add_member(config, file_id=b, album=f"#{album.id}", catalog=catalog, sink=sink, stream=out) == RunStatus.OK
        assert add_member(config, file_id=a, album="Holiday 2025", catalog=catalog, sink=sink, stream=out) == RunStatus.OK
        assert "already in 'Holiday 2025'" in out.getvalue()
        added = sink.of("album.member.added")
        assert [(e["file_id"], e["album"], e["kind"]) for e in added] == [(a, "Holiday 2025", "user"), (b, "Holiday 2025", "user")]
        assert added[1]["path"].endswith("b.jpg") and added[1]["account"] == "personal"
        assert members(catalog, "Holiday 2025") == [a, b]
        assert catalog.album(album.id).count == 2
        assert [(row.name, row.kind) for row in catalog.albums_of_file(a)] == [("Holiday 2025", "user")]
        with pytest.raises(AlbumError, match="no file 999"):
            add_member(config, file_id=999, album="Holiday 2025", catalog=catalog, sink=sink, stream=out)
        with pytest.raises(AlbumError, match="no album named 'Nope'"):
            add_member(config, file_id=a, album="Nope", catalog=catalog, sink=sink, stream=out)

        # A file in two albums at once: no second physical copy.
        other = create_album("Scans", catalog=catalog, sink=sink, stream=out)
        add_member(config, file_id=a, album="Scans", catalog=catalog, sink=sink, stream=out)
        assert [row.name for row in catalog.albums_of_file(a)] == ["Holiday 2025", "Scans"]
        assert snapshot(config) == before

        assert remove_member(config, file_id=a, album="Holiday 2025", catalog=catalog, sink=sink, stream=out) == RunStatus.OK
        assert remove_member(config, file_id=a, album="Holiday 2025", catalog=catalog, sink=sink, stream=out) == RunStatus.OK
        assert "is not in 'Holiday 2025'" in out.getvalue()
        assert [e["file_id"] for e in sink.of("album.member.removed")] == [a]
        assert members(catalog, "Holiday 2025") == [b]

        renamed = rename_album("Holiday 2025", "Spring break", catalog=catalog, sink=sink, stream=out)
        assert renamed.id == album.id and renamed.name == "Spring break"
        assert sink.of("album.renamed") == [{"album_id": album.id, "album": "Spring break", "kind": "user", "was": "Holiday 2025"}]
        with pytest.raises(AlbumError, match="already have an album named 'Scans'"):
            rename_album("Spring break", "Scans", catalog=catalog, sink=sink, stream=out)
        assert resolve_album(catalog, "Spring break").id == album.id
        assert resolve_album(catalog, album.id).name == "Spring break"
        with pytest.raises(AlbumError, match="no album with id 404"):
            resolve_album(catalog, "#404")

        listing = io.StringIO()
        rows = list_albums(catalog, listing)
        assert [(row.name, row.count) for row in rows] == [("Scans", 1), ("Spring break", 1)]
        assert "Scans" in listing.getvalue() and "1 file" in listing.getvalue()

        gone = delete_album("Spring break", catalog=catalog, sink=sink, stream=out)
        assert gone == 1
        assert sink.of("album.deleted") == [{"album_id": album.id, "album": "Spring break", "kind": "user", "members": 1}]
        assert names(catalog) == ["Scans"]
        assert catalog.albums_of_file(b) == []
        # The deleted album's file is exactly where it was, byte for byte.
        placed_copy = catalog.copy_by_id(b)
        assert placed_copy is not None and catalog.is_placed(placed_copy)
        assert snapshot(config) == before
        assert "no file was touched" in out.getvalue()
        assert list_albums(Catalog(tmp_path / "empty.sqlite"), io.StringIO()) == []


def test_ensure_user_album_finds_or_creates_and_refuses_a_book_years_name(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        staged(catalog, config, "a.jpg", chosen="2025-04-12T14:03:00")
        rebuild(config, catalog)
        assert names(catalog, ALBUM_KIND_BOOK_YEAR) == ["2025"]
        album, created = ensure_user_album("Trip", catalog=catalog, sink=sink, stream=io.StringIO())
        assert created and album.kind == ALBUM_KIND_USER
        same, created_again = ensure_user_album(" Trip ", catalog=catalog, sink=sink, stream=io.StringIO())
        assert same.id == album.id and not created_again
        by_id, _ = ensure_user_album(f"#{album.id}", catalog=catalog, sink=sink, stream=io.StringIO())
        assert by_id.id == album.id
        with pytest.raises(AlbumError, match="'2025' is a book year"):
            ensure_user_album("2025", catalog=catalog, sink=sink, stream=io.StringIO())
        assert len(sink.of("album.created")) == 1


# ----------------------------------------------------------------------
# Book years
# ----------------------------------------------------------------------


def test_the_boundary_words_parse_label_and_span() -> None:
    assert parse_book_year_start("04-01") == (4, 1)
    assert parse_book_year_start(" 4-1 ") == (4, 1)
    assert parse_book_year_start("01-01") == (1, 1)
    for bad, words in (("April 1", "MM-DD"), ("13-01", "month must be"), ("02-30", "not a day"), ("02-29", "03-01"), ("", "MM-DD")):
        with pytest.raises(ValueError, match=words):
            parse_book_year_start(bad)
    assert format_book_year_start(4, 1) == "04-01"
    assert book_year_label(2024, 1, 1) == "2024"
    assert book_year_label(2024, 4, 1) == "2024-2025"
    assert book_year_span(2024, 4, 1) == (datetime(2024, 4, 1).date(), datetime(2025, 3, 31).date())
    assert book_year_span(2024, 1, 1) == (datetime(2024, 1, 1).date(), datetime(2024, 12, 31).date())
    # Across the configured boundary, and the default.
    assert book_year_of("2024-03-31T23:59:59", ZONE, 4, 1) == "2023-2024"
    assert book_year_of("2024-04-01T00:00:00", ZONE, 4, 1) == "2024-2025"
    assert book_year_of("2024-04-01", ZONE, 4, 1) == "2024-2025"
    assert book_year_of("2024-12-31T23:30:00", ZONE, 1, 1) == "2024"
    assert book_year_of("2025-01-01T00:00:00", ZONE, 1, 1) == "2025"
    # An instant with an offset is read in the configured zone, as place reads it.
    assert book_year_of("2024-04-01T04:30:00+00:00", ZONE, 4, 1) == "2023-2024", "still March 31 in Chicago"
    assert book_year_of("2024-04-01T05:00:00+00:00", ZONE, 4, 1) == "2024-2025"


def test_rebuild_files_every_dated_file_by_the_configured_boundary_and_leaves_held_and_undated_out(tmp_path: Path) -> None:
    config = make_config(tmp_path, start=(4, 1))
    with Catalog(config.catalog_path) as catalog:
        march = staged(catalog, config, "march.jpg", chosen="2024-03-31T23:00:00")
        april = staged(catalog, config, "april.jpg", chosen="2024-04-01T06:00:00")
        lib = placed(catalog, config, "lib.jpg", chosen="2025-01-15T12:00:00")
        undated = staged(catalog, config, "undated.jpg")
        waiting = held(catalog, config, "held.jpg", chosen="2024-06-01T00:00:00")
        before = snapshot(config)
        sink = RecordingSink()
        report, _, text = rebuild(config, catalog, sink)
        assert report.status == RunStatus.OK and report.exit_code == ExitCode.OK
        assert report.book_years == {"2023-2024": 1, "2024-2025": 2}
        assert (report.albums_created, report.members_added, report.files_assigned, report.files_unassigned) == (2, 3, 3, 2)
        assert members(catalog, "2023-2024") == [march]
        assert members(catalog, "2024-2025") == [april, lib]
        assert catalog.albums_of_file(undated) == [] and catalog.albums_of_file(waiting) == []
        rows = catalog.albums(ALBUM_KIND_BOOK_YEAR)
        assert [row.label for row in rows] == ["Book year 2023-2024", "Book year 2024-2025"]
        assert rows[0].note == "April 1, 2023 to March 31, 2024"
        lines = sink.of("album.book_years")
        assert [(e["album"], e["created"], e["added_file_ids"], e["removed_file_ids"]) for e in lines] == [
            ("2023-2024", True, [march], []),
            ("2024-2025", True, [april, lib], []),
        ]
        assert "Book year 2023-2024 created, 1 file (+1, -0)" in text
        assert "book years (start 04-01): 2 albums [2023-2024 1, 2024-2025 2]; 3 added, 0 removed, 2 created, 0 dropped; 2 files in no book year" in text
        run = catalog.last_run("library", "albums")
        assert run is not None and run.finished and run.counts["members_added"] == 3 and run.counts["book_year_start"] == "04-01"
        assert snapshot(config) == before

        # Idempotent: the second pass changes nothing and says so.
        again, sink2, text2 = rebuild(config, catalog)
        assert not again.changed and again.book_years == report.book_years
        assert sink2.of("album.book_years") == []
        assert "0 added, 0 removed, 0 created, 0 dropped" in text2

        # The held file answered and placed lands in its year; the answer, not the low guess, decides.
        catalog.resolve_review(waiting, date="2023-05-05T00:00:00", how="set")
        third, _, _ = rebuild(config, catalog)
        assert members(catalog, "2023-2024") == [march, waiting] and third.members_added == 1


def test_calendar_year_boundary_and_a_changed_boundary_relabels_and_drops_empty_years(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    assert config.book_year_start == (1, 1)
    with Catalog(config.catalog_path) as catalog:
        a = staged(catalog, config, "a.jpg", chosen="2024-12-31T23:30:00")
        b = staged(catalog, config, "b.jpg", chosen="2025-01-01T00:30:00")
        report, _, _ = rebuild(config, catalog)
        assert report.book_years == {"2024": 1, "2025": 1}
        assert members(catalog, "2024") == [a] and members(catalog, "2025") == [b]
        # The owner switches to April 1: both files fall in one year under the new labels.
        april = make_config(tmp_path, start=(4, 1))
        sink = RecordingSink()
        changed, _, text = rebuild(april, catalog, sink)
        assert changed.book_years == {"2024-2025": 2}
        assert (changed.albums_created, changed.albums_removed, changed.members_added, changed.members_removed) == (1, 2, 2, 2)
        assert names(catalog, ALBUM_KIND_BOOK_YEAR) == ["2024-2025"]
        dropped = [e for e in sink.of("album.book_years") if e.get("dropped")]
        assert [(e["album"], e["removed_file_ids"]) for e in dropped] == [("2024", [a]), ("2025", [b])]
        assert "Book year 2024 dropped" in text
        # A boundary later in the same year keeps the label and moves the span: the note follows.
        kept = catalog.album_by_name("2024-2025", ALBUM_KIND_BOOK_YEAR)
        assert kept is not None and kept.note == "April 1, 2024 to March 31, 2025"
        may = make_config(tmp_path, start=(5, 1))
        sink = RecordingSink()
        respanned, _, text = rebuild(may, catalog, sink)
        assert respanned.book_years == {"2024-2025": 2} and respanned.changed
        assert (respanned.albums_created, respanned.albums_removed, respanned.albums_respanned) == (0, 0, 1)
        assert respanned.counts()["albums_respanned"] == 1 and "1 respanned" in respanned.message
        after = catalog.album(kept.id)
        assert after is not None and after.note == "May 1, 2024 to April 30, 2025"
        assert [(e["album"], e["respanned"], e["span"]) for e in sink.of("album.book_years")] == [
            ("2024-2025", True, "May 1, 2024 to April 30, 2025")
        ]
        assert "Book year 2024-2025 refreshed, span now May 1, 2024 to April 30, 2025" in text
        again, _, _ = rebuild(may, catalog)
        assert not again.changed and again.albums_respanned == 0


def test_a_corrected_date_moves_the_file_between_book_years_and_a_set_aside_copy_is_in_none(tmp_path: Path) -> None:
    config = make_config(tmp_path, start=(4, 1))
    with Catalog(config.catalog_path) as catalog:
        lib = placed(catalog, config, "lib.jpg", chosen="2025-04-12T14:03:00")
        other = staged(catalog, config, "other.jpg", chosen="2025-05-01T00:00:00")
        report, _, _ = rebuild(config, catalog)
        assert report.book_years == {"2025-2026": 2}
        sink = RecordingSink()
        status = correct_date(config, file_id=lib, date_text="2025-03-30", catalog=catalog, sink=sink, stream=io.StringIO())
        assert status == RunStatus.OK
        moved = catalog.copy_by_id(lib)
        assert moved is not None and "/2025/03/" in moved.path and Path(moved.path).is_file()
        after, sink2, _ = rebuild(config, catalog)
        assert after.book_years == {"2024-2025": 1, "2025-2026": 1}
        assert members(catalog, "2024-2025") == [lib] and members(catalog, "2025-2026") == [other]
        assert [(e["album"], e["added_file_ids"], e["removed_file_ids"]) for e in sink2.of("album.book_years")] == [
            ("2024-2025", [lib], []),
            ("2025-2026", [], [lib]),
        ]
        facts = build_inspector(config, catalog, lib)
        assert facts is not None and facts.albums == (("book_year", "2024-2025"),)
        # A correction within one month moves nothing and writes no journal
        # row; with a boundary on the 15th it still changes the book year,
        # and the owner's word wins over the placement's date.
        mid = make_config(tmp_path, start=(4, 15))
        assert rebuild(mid, catalog)[0].book_years == {"2024-2025": 1, "2025-2026": 1}, "03-30 before April 15, 05-01 after"
        assert correct_date(mid, file_id=lib, date_text="2025-03-10", catalog=catalog, sink=RecordingSink(), stream=io.StringIO()) == RunStatus.OK
        assert catalog.copy_by_id(lib).path == moved.path, "same month: nothing moved"
        assert members(catalog, "2024-2025") == [lib]
        april_file = staged(catalog, config, "april.jpg", chosen="2025-04-10T00:00:00")
        placed_april = placed(catalog, config, "placed-april.jpg", chosen="2025-04-10T00:00:00")
        assert rebuild(mid, catalog)[0].book_years == {"2024-2025": 3, "2025-2026": 1}
        assert correct_date(mid, file_id=placed_april, date_text="2025-04-20", catalog=catalog, sink=RecordingSink(), stream=io.StringIO()) == RunStatus.OK
        assert rebuild(mid, catalog)[0].book_years == {"2024-2025": 2, "2025-2026": 2}
        assert members(catalog, "2025-2026") == [other, placed_april] and april_file in members(catalog, "2024-2025")
        assert rebuild(config, catalog)[0].book_years == {"2024-2025": 1, "2025-2026": 3}, "back to April 1: both April files cross"
        assert ("Book year", "2024-2025") in facts.lines() and ("Albums", "none") in facts.lines()
        # A set-aside copy (a finished move with the set-aside reason at its path) is in no book year.
        aside = catalog.copy_by_id(other)
        assert aside is not None
        dest = config.library_root / "set-aside" / "2026-01-01" / "other.jpg"
        _write(dest, "other.jpg")
        placement_id = catalog.start_placement(
            file_id=other, sha256=aside.sha256, source_path=aside.path, dest_path=dest.as_posix(), reason="set_aside",
            chosen="2025-05-01T00:00:00",
        )
        catalog.record_placed(placement_id, file_id=other, dest_path=dest.as_posix())
        catalog.set_placement_state(placement_id, PLACEMENT_DONE)
        assert catalog.is_set_aside(catalog.copy_by_id(other))
        final, _, _ = rebuild(config, catalog)
        assert final.book_years == {"2024-2025": 1, "2025-2026": 2} and final.albums_removed == 0 and final.files_unassigned == 1
        assert catalog.albums_of_file(other) == []


# ----------------------------------------------------------------------
# The batch forms and the Browser
# ----------------------------------------------------------------------


def test_the_batch_adds_and_removes_members_creates_a_new_album_and_refuses_a_book_year(tmp_path: Path) -> None:
    config = make_config(tmp_path, start=(4, 1))
    with Catalog(config.catalog_path) as catalog:
        a = staged(catalog, config, "a.jpg", chosen="2025-04-12T14:03:00")
        b = placed(catalog, config, "b.jpg")
        c = held(catalog, config, "c.jpg")
        rebuild(config, catalog)
        before = snapshot(config)
        sink = RecordingSink()
        out = io.StringIO()

        request = validate_request(ACTION_ALBUM_ADD, "  Family   trip ", (a, b, c, b))
        assert request.value == "Family trip" and request.label == "batch add to album Family trip over 4 files"
        report = run_batch(config, request, catalog=catalog, sink=sink, stream=out)
        assert report.ok and report.applied == 3 and report.already == 0 and len(report.items) == 3, "an id given twice is one item"
        album = catalog.album_by_name("Family trip", ALBUM_KIND_USER)
        assert album is not None and album.count == 3 and len(sink.of("album.created")) == 1
        assert "albums create: album" in out.getvalue()
        assert [e["outcome"] for e in sink.of("review.batch.item")] == ["applied"] * 3
        assert sink.of("review.batch")[-1]["action"] == "album_add" and sink.of("review.batch")[-1]["value"] == "Family trip"

        # Again: every file is already in it; nothing written, nothing refused.
        again = run_batch(config, BatchRequest(ACTION_ALBUM_ADD, (a, b), "Family trip"), catalog=catalog, sink=sink, stream=io.StringIO())
        assert again.ok and again.already == 2 and again.applied == 0
        assert [item.reason for item in again.items] == ["already in 'Family trip'"] * 2
        assert len(sink.of("album.created")) == 1 and len(sink.of("album.member.added")) == 3

        # Remove two; one of them again is already out; an unknown file is refused.
        removed = run_batch(config, BatchRequest(ACTION_ALBUM_REMOVE, (a, c, 999), "Family trip"), catalog=catalog, sink=sink, stream=io.StringIO())
        assert (removed.applied, removed.already, removed.refused) == (2, 0, 1)
        assert removed.refused_items[0].reason == "no file with id 999 in the catalog" and removed.exit_code == ExitCode.INCOMPLETE
        assert members(catalog, "Family trip") == [b]
        once_more = run_batch(config, BatchRequest(ACTION_ALBUM_REMOVE, (a,), "Family trip"), catalog=catalog, sink=sink, stream=io.StringIO())
        assert once_more.already == 1 and once_more.items[0].reason == "not in 'Family trip'"

        # A book year is refused whole for add (before any file), per file for remove; an unknown album per file.
        with pytest.raises(BatchError, match="'2025-2026' is a book year"):
            run_batch(config, BatchRequest(ACTION_ALBUM_ADD, (a,), "2025-2026"), catalog=catalog, sink=sink, stream=io.StringIO())
        assert check_file(catalog, BatchRequest(ACTION_ALBUM_REMOVE, (a,), "2025-2026"), a) == (
            OUTCOME_REFUSED, "Book year 2025-2026 is a book year; membership follows the file's date, correct the date instead",
        )
        assert check_file(catalog, BatchRequest(ACTION_ALBUM_REMOVE, (a,), "Nope"), a)[0] == OUTCOME_REFUSED
        assert check_file(catalog, BatchRequest(ACTION_ALBUM_ADD, (b,), "Family trip"), b) == (OUTCOME_ALREADY, "already in 'Family trip'")
        assert check_file(catalog, BatchRequest(ACTION_ALBUM_ADD, (a,), "Family trip"), a) == (None, "")
        with pytest.raises(BatchError, match="album add needs an album name"):
            validate_request(ACTION_ALBUM_ADD, "  ", (a,))
        assert members(catalog, "2025-2026") == [a, b], "the book year is as the rebuild left it"
        assert snapshot(config) == before


def test_the_browser_carries_each_items_albums_the_album_filter_and_the_album_list(tmp_path: Path) -> None:
    config = make_config(tmp_path, start=(4, 1))
    with Catalog(config.catalog_path) as catalog:
        a = staged(catalog, config, "a.jpg", chosen="2025-04-12T14:03:00")
        b = placed(catalog, config, "b.jpg", chosen="2024-12-25T10:00:00")
        c = staged(catalog, config, "c.jpg")
        rebuild(config, catalog)
        album = create_album("Zoo", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        add_member(config, file_id=a, album="Zoo", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        index = build_browser(config, catalog)
        assert [(row.label, row.count) for row in index.albums] == [("Book year 2024-2025", 1), ("Book year 2025-2026", 1), ("Zoo", 1)]
        by_id = {item.file_id: item for item in index.items}
        year_2025 = catalog.album_by_name("2025-2026", ALBUM_KIND_BOOK_YEAR)
        assert year_2025 is not None
        assert by_id[a].albums == ((year_2025.id, "2025-2026"), (album.id, "Zoo")), "book years first"
        assert by_id[a].album_names == ("2025-2026", "Zoo") and by_id[c].albums == ()
        narrowed = build_browser(config, catalog, BrowserFilter(album="Zoo"))
        assert [item.file_id for item in narrowed.items] == [a] and narrowed.matched == 1 and narrowed.total == 3
        assert narrowed.filter.chips() == (("album", "Album Zoo"),)
        assert narrowed.filter.without("album") == BrowserFilter()
        assert [item.file_id for item in build_browser(config, catalog, BrowserFilter(album="2024-2025")).items] == [b]
        assert build_browser(config, catalog, BrowserFilter(album="Nothing")).items == ()
        assert [item.file_id for item in build_browser(config, catalog, BrowserFilter(album=f"#{album.id}")).items] == [a]
        assert build_browser(config, catalog, BrowserFilter(album="#999")).items == ()
        assert parse_filter("album=Zoo,source=personal") == BrowserFilter(album="Zoo", source="personal")
        assert "album" in BrowserFilter.FIELDS
        # The same name in both kinds (the review's case): each ref reaches its own album, by id
        # from the Browser's list, and a bare name reaches the owner's album first.
        same = create_album("2024-2025", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        add_member(config, file_id=c, album=f"#{same.id}", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
        year_2024 = catalog.album_by_name("2024-2025", ALBUM_KIND_BOOK_YEAR)
        assert year_2024 is not None and year_2024.id != same.id
        assert [item.file_id for item in build_browser(config, catalog, BrowserFilter(album=f"#{year_2024.id}")).items] == [b]
        assert [item.file_id for item in build_browser(config, catalog, BrowserFilter(album=f"#{same.id}")).items] == [c]
        assert [item.file_id for item in build_browser(config, catalog, BrowserFilter(album="2024-2025")).items] == [c]
        listed = build_browser(config, catalog).albums
        assert find_album(listed, "2024-2025").id == same.id and find_album(listed, f"#{year_2024.id}").id == year_2024.id
        assert find_album(listed, year_2024.id).id == year_2024.id
        assert find_album(listed, "#999") is None and find_album(listed, None) is None and find_album(listed, " ") is None
        assert BrowserFilter(album=f"#{same.id}").chips(listed) == (("album", "Album 2024-2025"),)
        assert BrowserFilter(album=f"#{year_2024.id}").chips(listed) == (("album", "Album Book year 2024-2025"),)
        assert BrowserFilter(album="#999").chips(listed) == (("album", "Album #999"),)
        assert resolve_album_filter(BrowserFilter(album="2024-2025"), listed) == BrowserFilter(album=f"#{same.id}")
        assert resolve_album_filter(BrowserFilter(album="Nothing"), listed) == BrowserFilter(album="Nothing")
        assert file_ids_for_filter(config, catalog, BrowserFilter(album=f"#{year_2024.id}")) == (b,)
        assert file_ids_for_filter(config, catalog, BrowserFilter(album="2024-2025")) == (c,)


# ----------------------------------------------------------------------
# The config and the console
# ----------------------------------------------------------------------

CONFIG_TEMPLATE = """
{library}
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"
library_root = "{root}/library"
[period]
timezone = "America/Chicago"
default = "last-month"
[[accounts]]
name = "personal"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/personal"
"""


def write_config(tmp_path: Path, library: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix(), library=library), encoding="utf-8")
    return path


def test_the_library_table_is_optional_and_a_bad_start_is_a_config_error(tmp_path: Path) -> None:
    assert load_config(write_config(tmp_path)).book_year_start == (4, 1)
    assert load_config(write_config(tmp_path, '[library]\nbook_year_start = "01-01"\n')).book_year_start == (1, 1)
    for text, words in (
        ('[library]\nbook_year_start = "April"\n', "MM-DD"),
        ('[library]\nbook_year_start = 4\n', "must be a string"),
        ('library = 3\n', "must be a table"),
        ('[library]\nbook_year_start = "02-29"\n', "03-01"),
    ):
        with pytest.raises(ConfigError, match=words):
            load_config(write_config(tmp_path, text))
    example = Path(__file__).resolve().parents[2] / "config" / "config.example.toml"
    assert load_config(example).book_year_start == (4, 1)


@pytest.mark.parametrize(("month", "day"), [(13, 1), (2, 29), (4, 31), (0, 1), (4, 0)])
def test_an_invalid_period_book_year_start_is_a_config_error(tmp_path: Path, month: int, day: int) -> None:
    path = write_config(tmp_path)
    path.write_text(path.read_text().replace('timezone = "America/Chicago"', f'timezone = "America/Chicago"\nbook_year_start_month = {month}\nbook_year_start_day = {day}'))
    with pytest.raises(ConfigError, match="book_year_start_month"):
        load_config(path)


def test_the_albums_subcommands_through_main_with_their_exit_codes_and_the_audit_log(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[library]\nbook_year_start = "04-01"\n')
    config = load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        a = staged(catalog, config, "a.jpg", chosen="2025-04-12T14:03:00")
        b = placed(catalog, config, "b.jpg", chosen="2024-12-25T10:00:00")
        c = staged(catalog, config, "c.jpg")
    before = snapshot(config)

    def run(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        code = main(["--config", str(config_path), *argv], stream=stream)
        return code, stream.getvalue()

    code, text = run("albums")
    assert code == 0 and "no albums yet" in text
    code, text = run("albums", "rebuild-book-years")
    assert code == 0 and "2 albums [2024-2025 1, 2025-2026 1]" in text and "1 file in no book year" in text
    code, text = run("albums", "create", "Holiday", "--note", "the beach")
    assert code == 0 and "created" in text
    code, text = run("albums", "add", "Holiday", "--ids", str(a), str(c))
    assert code == 0 and "applied 2, refused 0, failed 0" in text
    code, text = run("albums", "add", "New one", "--filter", f"album=Holiday")
    assert code == 0 and "filter album=Holiday: 2 files" in text and "albums create: album" in text and "applied 2" in text
    code, text = run("albums", "list")
    assert code == 0
    assert "Book year 2024-2025" in text and "Holiday" in text and "the beach" in text and "New one" in text
    assert text.index("Book year 2025-2026") < text.index("Holiday") < text.index("New one"), "book years first, then by name"
    code, text = run("albums", "remove", "Holiday", "--ids", str(c), str(b))
    assert code == 0 and "applied 1, already applied 1, refused 0" in text, "b was never in it: what a rerun finds, not a refusal"
    code, text = run("albums", "rename", "New one", "Beach day")
    assert code == 0 and "is now 'Beach day'" in text
    code, text = run("albums", "delete", "Beach day")
    assert code == 0 and "deleted with its 2 memberships; no file was touched" in text

    # Refusals: exit 1, the reason, nothing changed.
    for argv, words in (
        (("albums", "add", "2025-2026", "--ids", str(a)), "is a book year"),
        (("albums", "delete", "2025-2026"), "is a book year"),
        (("albums", "rename", "2025-2026", "x"), "is a book year"),
        (("albums", "create", "Holiday"), "already have an album"),
        (("albums", "delete", "Nope"), "no album named 'Nope'"),
        (("albums", "add", "Holiday"), "exactly one of --ids and --filter"),
        (("albums", "add", "Holiday", "--filter", "album=Nope"), "no file matches"),
        (("albums", "remove", "Holiday", "--ids", str(a), "--filter", "album=Holiday"), "exactly one of --ids and --filter"),
    ):
        code, text = run(*argv)
        assert code == 1, (argv, text)
        assert words in text, (argv, text)

    with Catalog(config.catalog_path) as catalog:
        assert names(catalog) == ["2024-2025", "2025-2026", "Holiday"]
        assert members(catalog, "Holiday") == [a]
        assert members(catalog, "2025-2026") == [a]
    assert snapshot(config) == before
    audit = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [entry["event"] for entry in audit]
    for wanted in ("album.book_years", "album.created", "album.member.added", "album.member.removed", "album.renamed", "album.deleted", "review.batch"):
        assert wanted in events, wanted


@pytest.mark.parametrize(("canonical", "legacy", "expected", "warn"), [
    (None, "07-15", (7, 15), True),
    ((6, 2), None, (6, 2), False),
    ((6, 2), "06-02", (6, 2), False),
    ((6, 2), "07-15", (6, 2), True),
])
def test_shared_start_migrates_on_save(tmp_path, caplog, canonical, legacy, expected, warn):
    import tomllib
    import logging
    from photoflow.gui.config_writer import write_config_file

    path = write_config(tmp_path, f'[library]\nbook_year_start = "{legacy}"\n' if legacy else "")
    if canonical:
        text = path.read_text().replace('timezone = "America/Chicago"', f'timezone = "America/Chicago"\nbook_year_start_month = {canonical[0]}\nbook_year_start_day = {canonical[1]}')
        path.write_text(text)
    with caplog.at_level(logging.WARNING, logger="photoflow.config"):
        config = load_config(path)
    assert config.book_year_start == expected
    assert len(caplog.records) == int(warn)
    if warn:
        assert legacy in caplog.records[0].getMessage()
    saved = write_config_file(path, config)
    assert saved.book_year_start == expected
    raw = tomllib.loads(path.read_text())
    assert (raw["period"]["book_year_start_month"], raw["period"]["book_year_start_day"]) == expected
    assert "book_year_start" not in raw.get("library", {})
