"""`photoflow.remove`: files removed from the library, put back, and deleted for good, moved for real.

Every test stages crafted files with the offline fake, decides and places
them, then removes through the function the engine and the console both
call and asserts the bytes on disk, the `files` rows, the removal rows, the
journal and the audit lines. The acceptance test the feature rests on is
that a removed photo stays removed: the next download, place and verify
leave it alone, before and after it is deleted for good.
"""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest

from photoflow import place as place_module
from photoflow.browser import STATE_SET_ASIDE, BrowserFilter, build_browser
from photoflow.catalog import (
    REMOVAL_DELETED,
    REMOVAL_GONE,
    REMOVAL_REMOVED,
    REMOVAL_RESTORED,
    SCHEMA_VERSION,
    Catalog,
    calculate_hash,
)
from photoflow.cloud_coverage import CloudCoverage
from photoflow.consolidate import set_aside_root
from photoflow.exit_codes import RunStatus
from photoflow.place import PLACED_RESTORED, PLACED_SET_ASIDE, CopyFailed
from photoflow.remove import (
    coverage_of,
    delete_forever,
    reconcile,
    remove_files,
    removed_view,
    restore_files,
)
from photoflow.trash import DELETED, send_to_trash
from synthetic_media import mov_bytes
from test_consolidate import consolidate, duplicate_pair
from test_place import (  # noqa: F401  (the fixtures `config` and `catalog` ride along)
    AGREEING_EXIF,
    AGREEING_QT,
    STEP_NAMES,
    RecordingSink,
    catalog,
    config,
    copies,
    dates,
    heic_bytes,
    high_heic,
    interrupt_after,
    library_files,
    place,
    stage,
    staging_files,
    tiff_bytes,
)


def distinct(marker: int) -> bytes:
    """A dated HEIC whose bytes differ per marker."""
    return heic_bytes(tiff_bytes(datetime_original=AGREEING_EXIF, content_identifier=f"X-{marker}"))


def placed(config, catalog, count: int = 3) -> list:
    stage(config, catalog, {f"P{n}": distinct(n) for n in range(count)})
    dates(config, catalog)
    report, _, _ = place(config, catalog)
    assert report.placed == count
    return [copies(catalog)[(f"P{n}", "original")] for n in range(count)]


def in_library(config) -> list[Path]:
    """The files in the library proper: everything under the root but the Removed folder."""
    aside = set_aside_root(config.library_root)
    return [path for path in library_files(config) if not path.is_relative_to(aside)]


def removed_files(config) -> list[Path]:
    root = set_aside_root(config.library_root)
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


def remove(config, catalog, ids, sink=None, **kwargs):
    sink = sink or RecordingSink()
    return remove_files(config, ids, catalog=catalog, sink=sink, stream=io.StringIO(), **kwargs), sink


# ----------------------------------------------------------------------
# Remove
# ----------------------------------------------------------------------


def test_the_catalog_is_schema_28_with_the_removal_tables(catalog) -> None:
    assert catalog.schema_version == SCHEMA_VERSION == 28
    assert {"removals", "removal_members", "duplicate_dismissals"} <= catalog._tables()


def test_removing_moves_the_files_out_by_the_journal_and_records_the_decision(config, catalog) -> None:
    first, second, third = placed(config, catalog)

    report, sink = remove(config, catalog, [first.id, second.id], label="2 screenshots from 2025", via="browser")

    assert report.status is RunStatus.OK and report.removed == [first.id, second.id]
    assert report.bytes == first.byte_size + second.byte_size
    assert in_library(config) == [Path(third.path)]
    for before in (first, second):
        now = catalog.copy_by_id(before.id)
        assert Path(now.path).is_relative_to(set_aside_root(config.library_root))
        assert Path(now.path).parts[-3:-1] == ("2025", "04")
        assert calculate_hash(Path(now.path)) == before.sha256
        assert catalog.is_set_aside(now) and not catalog.is_placed(now)
        assert catalog.placements_for_file(before.id)[-1].reason == PLACED_SET_ASIDE
    row = catalog.owner_removal(report.removal_id)
    assert row.label == "2 screenshots from 2025" and row.via == "browser" and row.active
    assert [(m.file_id, m.state, m.library_path) for m in row.members] == [
        (first.id, REMOVAL_REMOVED, first.path), (second.id, REMOVAL_REMOVED, second.path),
    ]
    [recorded] = sink.of("remove.recorded")
    assert recorded["file_ids"] == [first.id, second.id] and recorded["label"] == "2 screenshots from 2025"


def test_a_removed_file_leaves_the_browser_and_is_listed_under_removed(config, catalog) -> None:
    first, second, _third = placed(config, catalog)
    remove(config, catalog, [first.id], label="one")

    shown = {item.file_id for item in build_browser(config, catalog).items}
    assert first.id not in shown and second.id in shown
    index = build_browser(config, catalog)
    assert index.total == 2 and index.removed == 1 and index.removed_bytes == first.byte_size
    listed = build_browser(config, catalog, BrowserFilter(state=STATE_SET_ASIDE))
    assert [item.file_id for item in listed.items] == [first.id]
    view = removed_view(config, catalog)
    assert view.files == 1 and view.bytes == first.byte_size
    [group] = view.groups
    assert (group.kind, group.ref, group.label, group.file_ids) == ("removal", f"r{group.id}", "one", (first.id,))


def test_a_live_photo_is_removed_and_put_back_whole(config, catalog) -> None:
    stage(config, catalog, {"A": high_heic("CID-R")}, live={"A": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-R")})
    dates(config, catalog)
    place(config, catalog)
    still = copies(catalog)[("A", "original")]
    half = copies(catalog)[("A", "complement")]

    report, _ = remove(config, catalog, [still.id])
    assert sorted(report.removed) == sorted([still.id, half.id])
    assert in_library(config) == []

    back = restore_files(config, file_ids=[still.id, half.id], catalog=catalog, sink=RecordingSink())
    assert sorted(back.restored) == sorted([still.id, half.id])
    assert sorted(in_library(config)) == sorted([Path(still.path), Path(half.path)])


def test_a_file_still_in_staging_is_refused_and_nothing_moves(config, catalog) -> None:
    stage(config, catalog, {"A": distinct(1)})
    staged = copies(catalog)[("A", "original")]

    report, sink = remove(config, catalog, [staged.id, 9999])

    assert report.removed == [] and report.removal_id is None
    assert [file_id for file_id, _ in report.refused] == [staged.id, 9999]
    assert "waiting for a date" in report.refused[0][1]
    assert staging_files(config) == [Path(staged.path)] and removed_files(config) == []
    assert sink.of("remove.recorded") == [] and catalog.owner_removals() == []


def test_removing_what_is_already_removed_does_nothing(config, catalog) -> None:
    first, *_ = placed(config, catalog)
    remove(config, catalog, [first.id])
    before = removed_files(config)

    report, _ = remove(config, catalog, [first.id])

    assert report.removed == [] and report.already == [first.id] and report.removal_id is None
    assert removed_files(config) == before and len(catalog.owner_removals()) == 1


def test_a_move_that_fails_leaves_the_file_in_the_library_and_the_row_says_so(config, catalog, monkeypatch) -> None:
    first, second, _ = placed(config, catalog)

    def fails(*args, **kwargs):
        raise CopyFailed("disk full")

    monkeypatch.setattr(place_module, "_copy_to_partial", fails)
    report, _ = remove(config, catalog, [first.id, second.id])

    assert report.status is RunStatus.INCOMPLETE and report.failed == [first.id, second.id] and report.removed == []
    assert Path(first.path).is_file() and catalog.is_placed(catalog.copy_by_id(first.id))
    assert removed_files(config) == []
    row = catalog.owner_removal(report.removal_id)
    assert not row.active and {m.state for m in row.members} == {REMOVAL_RESTORED}
    assert removed_view(config, catalog).files == 0


@pytest.mark.parametrize("step", STEP_NAMES)
def test_a_removal_interrupted_at_any_step_loses_nothing(config, catalog, monkeypatch, step: str) -> None:
    first, *_ = placed(config, catalog, count=1)
    interrupt_after(monkeypatch, step)
    with pytest.raises(KeyboardInterrupt):
        remove(config, catalog, [first.id])
    monkeypatch.undo()

    # Whatever the next command is, recovery finishes or rolls back the move
    # and the row is brought into line with where the file is.
    report, _ = remove(config, catalog, [first.id])

    now = catalog.copy_by_id(first.id)
    on_disk = [p for p in (Path(first.path), *removed_files(config)) if p.is_file()]
    assert len(on_disk) == 1 and calculate_hash(on_disk[0]) == first.sha256
    assert catalog.is_set_aside(now) and Path(now.path) == on_disk[0]
    assert removed_view(config, catalog).files == 1
    active = [row for row in catalog.owner_removals() if row.active]
    assert len(active) == 1 and [m.file_id for m in active[0].removed_members] == [first.id]
    assert report.removed == [first.id] or report.already == [first.id]


# ----------------------------------------------------------------------
# Put back
# ----------------------------------------------------------------------


def test_put_back_returns_each_file_to_the_path_it_left(config, catalog) -> None:
    first, second, third = placed(config, catalog)
    report, _ = remove(config, catalog, [first.id, second.id])
    sink = RecordingSink()

    back = restore_files(config, group=f"r{report.removal_id}", catalog=catalog, sink=sink)

    assert back.status is RunStatus.OK and sorted(back.restored) == sorted([first.id, second.id])
    assert in_library(config) == sorted(Path(c.path) for c in (first, second, third))
    assert removed_files(config) == []
    now = catalog.copy_by_id(first.id)
    assert now.path == first.path and catalog.is_placed(now) and not catalog.is_set_aside(now)
    assert catalog.placements_for_file(first.id)[-1].reason == PLACED_RESTORED
    row = catalog.owner_removal(report.removal_id)
    assert not row.active and {m.state for m in row.members} == {REMOVAL_RESTORED}
    assert removed_view(config, catalog).groups == ()
    assert sink.of("remove.restored")[0]["restored_file_ids"] == back.restored


def test_put_back_takes_the_next_free_name_when_the_old_path_is_taken(config, catalog) -> None:
    first, *_ = placed(config, catalog, count=1)
    remove(config, catalog, [first.id])
    Path(first.path).write_bytes(b"something the owner put here meanwhile")

    back = restore_files(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink())

    assert back.restored == [first.id]
    now = Path(catalog.copy_by_id(first.id).path)
    assert now != Path(first.path) and now.parent == Path(first.path).parent
    assert calculate_hash(now) == first.sha256
    assert Path(first.path).read_bytes() == b"something the owner put here meanwhile"


def test_a_removed_copy_deleted_by_hand_cannot_be_put_back_and_the_row_says_gone(config, catalog) -> None:
    first, second, _ = placed(config, catalog)
    report, _ = remove(config, catalog, [first.id, second.id])
    Path(catalog.copy_by_id(first.id).path).unlink()

    back = restore_files(config, everything=True, catalog=catalog, sink=RecordingSink())

    assert back.gone == [first.id] and back.restored == [second.id]
    states = {m.file_id: m.state for m in catalog.owner_removal(report.removal_id).members}
    assert states == {first.id: REMOVAL_GONE, second.id: REMOVAL_RESTORED}


def test_putting_back_an_extra_copy_undoes_its_consolidation(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    [group] = removed_view(config, catalog).groups
    assert group.kind == "consolidation" and group.file_ids == (second.id,) and "extra copy of" in group.label

    back = restore_files(config, file_ids=[second.id], catalog=catalog, sink=RecordingSink())

    assert back.restored == [second.id]
    assert catalog.is_placed(catalog.copy_by_id(second.id))
    assert not catalog.consolidations()[0].active


def test_reconcile_marks_a_row_whose_file_never_left(config, catalog) -> None:
    first, *_ = placed(config, catalog, count=1)
    removal_id = catalog.record_removal(
        label="died before the move", who="owner", via="cli",
        members=[(first.id, first.sha256, first.path, "/nowhere/else.heic")],
    )
    assert catalog.owner_removal(removal_id).active

    assert reconcile(catalog) == 1

    row = catalog.owner_removal(removal_id)
    assert not row.active and row.members[0].state == REMOVAL_RESTORED


# ----------------------------------------------------------------------
# Delete for good
# ----------------------------------------------------------------------


def test_delete_forever_deletes_only_removed_files_and_remembers_them(config, catalog) -> None:
    first, second, third = placed(config, catalog)
    report, _ = remove(config, catalog, [first.id])
    gone_path = Path(catalog.copy_by_id(first.id).path)
    sink = RecordingSink()

    deleted = delete_forever(config, file_ids=[first.id, second.id], catalog=catalog, sink=sink)

    assert deleted.deleted == [first.id] and deleted.bytes == first.byte_size
    assert [file_id for file_id, _ in deleted.refused] == [second.id]
    assert "only a removed file" in deleted.refused[0][1]
    assert not gone_path.exists() and removed_files(config) == []
    assert not gone_path.parent.exists()  # the emptied folders go too
    assert set_aside_root(config.library_root).exists()
    assert in_library(config) == sorted([Path(second.path), Path(third.path)])
    assert catalog.owner_removal(report.removal_id).members[0].state == REMOVAL_DELETED
    assert first.id in catalog.library_removed_ids()
    assert catalog.copy_by_id(first.id).sha256 == first.sha256  # the hash stays remembered
    assert removed_view(config, catalog).files == 0
    assert build_browser(config, catalog, BrowserFilter(state=STATE_SET_ASIDE)).items == ()
    [audit] = sink.of("remove.deleted")
    assert audit["file_id"] == first.id and audit["how"] == DELETED and audit["sha256"] == first.sha256


def test_a_file_that_is_not_the_one_removed_is_left_alone(config, catalog) -> None:
    first, *_ = placed(config, catalog, count=1)
    remove(config, catalog, [first.id])
    path = Path(catalog.copy_by_id(first.id).path)
    path.write_bytes(b"not the photo PhotoFlow removed")

    deleted = delete_forever(config, everything=True, catalog=catalog, sink=RecordingSink())

    assert deleted.deleted == [] and "not the one PhotoFlow removed" in deleted.refused[0][1]
    assert path.read_bytes() == b"not the photo PhotoFlow removed"
    assert first.id not in catalog.library_removed_ids()


def test_a_link_out_of_the_removed_folder_is_never_followed(config, catalog, tmp_path: Path) -> None:
    first, *_ = placed(config, catalog, count=1)
    remove(config, catalog, [first.id])
    path = Path(catalog.copy_by_id(first.id).path)
    precious = tmp_path / "precious.heic"
    precious.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(precious)

    deleted = delete_forever(config, everything=True, catalog=catalog, sink=RecordingSink())

    assert deleted.deleted == [] and len(deleted.refused) == 1
    assert precious.is_file()


def test_a_path_outside_the_removed_folder_is_refused(config, catalog, tmp_path: Path) -> None:
    first, *_ = placed(config, catalog, count=1)
    remove(config, catalog, [first.id])
    moved_config = replace(config, library_root=tmp_path / "another-library")

    deleted = delete_forever(moved_config, everything=True, catalog=catalog, sink=RecordingSink())

    assert deleted.deleted == [] and "not inside the Removed folder" in deleted.refused[0][1]
    assert len(removed_files(config)) == 1


def test_a_removed_copy_already_missing_is_recorded_as_deleted(config, catalog) -> None:
    first, *_ = placed(config, catalog, count=1)
    remove(config, catalog, [first.id])
    Path(catalog.copy_by_id(first.id).path).unlink()

    deleted = delete_forever(config, everything=True, catalog=catalog, sink=RecordingSink())

    assert deleted.deleted == [] and deleted.gone == [first.id]
    assert first.id in catalog.library_removed_ids()


def test_a_delete_that_fails_leaves_the_file_and_the_rows(config, catalog) -> None:
    first, *_ = placed(config, catalog, count=1)
    report, _ = remove(config, catalog, [first.id])

    def refuses(path: Path) -> str:
        raise PermissionError("in use")

    deleted = delete_forever(config, everything=True, catalog=catalog, sink=RecordingSink(), trash=refuses)

    assert deleted.status is RunStatus.INCOMPLETE and deleted.failed[0][0] == first.id
    assert len(removed_files(config)) == 1
    assert catalog.owner_removal(report.removal_id).members[0].state == REMOVAL_REMOVED
    assert first.id not in catalog.library_removed_ids()


def test_deleting_an_extra_copy_marks_its_consolidation_member(config, catalog) -> None:
    first, second = duplicate_pair(config, catalog)
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)

    deleted = delete_forever(config, group="c1", catalog=catalog, sink=RecordingSink())

    assert deleted.deleted == [second.id]
    member = catalog.consolidations()[0].members[0]
    assert member.state == "gone" and "deleted for good" in member.note
    assert in_library(config) == [Path(first.path)]


def test_send_to_trash_deletes_the_file(tmp_path: Path) -> None:
    target = tmp_path / "x.bin"
    target.write_bytes(b"x")
    assert send_to_trash(target) == DELETED
    assert not target.exists()


# ----------------------------------------------------------------------
# It stays removed
# ----------------------------------------------------------------------


@pytest.mark.parametrize("deleted_for_good", [False, True])
def test_a_removed_photo_is_never_downloaded_placed_or_repaired_again(config, catalog, deleted_for_good: bool) -> None:
    from photoflow.verify import run_verify

    data = distinct(7)
    stage(config, catalog, {"A": data})
    dates(config, catalog)
    place(config, catalog)
    photo = copies(catalog)[("A", "original")]
    remove(config, catalog, [photo.id])
    if deleted_for_good:
        assert delete_forever(config, everything=True, catalog=catalog, sink=RecordingSink()).deleted == [photo.id]

    sink = RecordingSink()
    report = stage(config, catalog, {"A": data}, sink=sink)
    assert report.downloaded == 0 and report.skipped == 1 and report.restored == 0
    assert staging_files(config) == []
    placed_again, place_sink, _ = place(config, catalog)
    assert placed_again.candidates == 0 and place_sink.items() == []
    assert in_library(config) == []
    verify = run_verify(
        config, account_name="primary", repair=True, sink=RecordingSink(), catalog=catalog,
        open_source=lambda **_: None, password_provider=lambda: "unused", stream=io.StringIO(),
    )
    assert verify.status is RunStatus.OK and verify.missing == 0
    assert in_library(config) == [] and staging_files(config) == []
    assert photo.id not in {item.file_id for item in build_browser(config, catalog).items}


# ----------------------------------------------------------------------
# What a deletion would cost
# ----------------------------------------------------------------------


def test_coverage_tells_an_extra_copy_from_an_only_copy(config, catalog, monkeypatch) -> None:
    first, second = duplicate_pair(config, catalog)
    consolidate(config, catalog, f"d{first.sha256[:12]}", first.id)
    stage(config, catalog, {"L": distinct(9)})
    dates(config, catalog)
    place(config, catalog)
    lone = copies(catalog)[("L", "original")]
    remove(config, catalog, [lone.id])

    # Both came from the offline fake account, whose listing is fresh: iCloud holds them.
    assert coverage_of(config, catalog, [second.id, lone.id]).in_icloud == (second.id, lone.id)

    # With no iCloud check to lean on, the extra copy has its kept copy and the other has nothing.
    monkeypatch.setattr("photoflow.cloud_coverage.build_cloud_coverage", lambda *args, **kwargs: CloudCoverage({}, {}, {}))
    coverage = coverage_of(config, catalog, [second.id, lone.id])

    assert coverage.elsewhere == (second.id,)
    assert coverage.only_copy == (lone.id,)
    assert coverage.in_icloud == ()


# ----------------------------------------------------------------------
# Stop, the console, the migration
# ----------------------------------------------------------------------


def test_a_stop_between_files_leaves_the_rest_in_the_library(config, catalog, monkeypatch) -> None:
    from photoflow import remove as remove_module

    first, second, third = placed(config, catalog)
    answers = iter([False, True, True])
    monkeypatch.setattr(remove_module, "stop_requested", lambda: next(answers))

    report, _ = remove(config, catalog, [first.id, second.id, third.id])

    assert report.status is RunStatus.STOPPED and report.stopped and report.removed == [first.id]
    assert in_library(config) == sorted([Path(second.path), Path(third.path)])
    states = {m.file_id: m.state for m in catalog.owner_removal(report.removal_id).members}
    assert states == {first.id: REMOVAL_REMOVED, second.id: REMOVAL_RESTORED, third.id: REMOVAL_RESTORED}
    assert removed_view(config, catalog).files == 1


def test_the_remove_and_removed_commands_through_main(config, catalog, tmp_path: Path) -> None:
    from photoflow.cli import main

    first, second, third = placed(config, catalog)
    catalog.close()
    base = ["--config", str(tmp_path / "config.toml")]

    def run(*argv: str) -> tuple[int, str]:
        stream = io.StringIO()
        return main([*base, *argv], stream=stream), stream.getvalue()

    code, text = run("removed")
    assert code == 0 and "nothing is in Removed" in text
    code, text = run("remove", "--ids", str(first.id), str(second.id), "--label", "two I do not want")
    assert code == 0 and "removed 2 file(s) (removal r1)" in text
    code, text = run("removed")
    assert code == 0 and "r1: two I do not want; 2 file(s)" in text and f"file {first.id}:" in text
    # A refused file makes the run incomplete (exit 3) with the reason; the rest of the request still happens.
    code, text = run("remove", "--ids", "9999", str(third.id))
    assert code == 3 and "refused" in text and "removed 1 file(s) (removal r2)" in text
    code, text = run("remove")
    assert code == 1 and "exactly one of --ids and --filter" in text
    code, text = run("removed", "restore")
    assert code == 1 and "exactly one of --ids, --removal and --all" in text
    code, text = run("removed", "restore", "--removal", "r2")
    assert code == 0 and "put back 1 file(s)" in text
    assert Path(third.path).is_file()

    # Delete says what would go and deletes nothing without --yes.
    code, text = run("removed", "delete", "--all")
    assert code == 0 and "would delete 2 file(s) for good" in text and "nothing was deleted" in text
    assert len(removed_files(config)) == 2
    code, text = run("removed", "delete", "--removal", "x7", "--yes")
    assert code == 1 and "is not a removal" in text
    code, text = run("removed", "delete", "--ids", str(first.id), "--yes")
    assert code == 0 and "deleted 1 file(s) for good" in text
    assert len(removed_files(config)) == 1
    code, text = run("removed", "delete", "--all", "--yes")
    assert code == 0 and removed_files(config) == []
    code, text = run("remove", "--filter", "state=placed")
    assert code == 0 and "filter state=placed: 1 file" in text and "removed 1 file(s)" in text


def test_a_v27_catalog_gains_the_removal_tables_and_keeps_what_it_held(config, catalog) -> None:
    first, *_ = placed(config, catalog, count=1)
    path = config.catalog_path
    for table in ("removals", "removal_members", "duplicate_dismissals", "video_notices"):
        catalog.conn.execute(f"DROP TABLE {table}")
    catalog.conn.execute("DELETE FROM schema_version WHERE version > 26")
    catalog.conn.execute("INSERT INTO schema_version (version) VALUES (27)")
    catalog.conn.commit()
    catalog.close()

    with Catalog(path) as migrated:
        assert migrated.schema_version == 28
        assert {"removals", "removal_members", "duplicate_dismissals", "video_notices"} <= migrated._tables()
        assert migrated.is_placed(migrated.copy_by_id(first.id))
        assert migrated.owner_removals() == [] and migrated.dismissed_duplicate_groups() == {}
    assert path.with_name(path.name + ".bak-v27").exists()


def test_removing_a_photo_takes_every_library_copy_of_it_and_put_back_returns_them_all(config, catalog) -> None:
    # The grid shows exact copies as one picture and hands over one id. If
    # only that file left, the other copy would stand in its place and the
    # photo would look as if it had not been removed.
    first, second = duplicate_pair(config, catalog)
    placed(config, catalog, 1)

    report, sink = remove(config, catalog, [first.id])

    assert report.removed == [first.id, second.id]
    assert len(in_library(config)) == 1 and len(removed_files(config)) == 2
    row = catalog.owner_removal(report.removal_id)
    assert [m.file_id for m in row.members] == [first.id, second.id]
    assert {first.id, second.id}.isdisjoint(item.file_id for item in build_browser(config, catalog).items)
    # Neither account's next pass files anything.
    for account in ("primary", "secondary"):
        again, _, _ = place(config, catalog, account=account)
        assert again.placed == 0
    restored = restore_files(config, file_ids=[first.id, second.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert sorted(restored.restored) == [first.id, second.id]
    assert {Path(first.path), Path(second.path)} <= set(in_library(config))


# ----------------------------------------------------------------------
# A drive that is not there, a path that leads elsewhere
# ----------------------------------------------------------------------


def test_an_unreachable_removed_folder_is_not_gone_and_nothing_is_recorded(config, catalog) -> None:
    # The library on a drive that is unplugged: Put back and Delete forever
    # must fail and leave the record alone, so both work when it returns.
    first, _second, _third = placed(config, catalog)
    report, _ = remove(config, catalog, [first.id])
    library = Path(config.library_root)
    away = library.with_name("unplugged")
    library.rename(away)

    back = restore_files(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert back.restored == [] and back.gone == [] and [i for i, _why in back.refused] == [first.id]
    gone = delete_forever(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert gone.deleted == [] and gone.gone == [] and [i for i, _why in gone.failed] == [first.id]
    assert "can't be reached" in gone.failed[0][1] and gone.status is RunStatus.INCOMPLETE
    assert catalog.owner_removal(report.removal_id).members[0].state == REMOVAL_REMOVED
    assert first.id not in catalog.library_removed_ids()

    away.rename(library)
    back = restore_files(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    assert back.restored == [first.id] and Path(first.path).is_file()


def test_a_removed_folder_the_owner_emptied_by_hand_is_gone_not_stuck(config, catalog) -> None:
    import shutil

    first, _second, _third = placed(config, catalog)
    remove(config, catalog, [first.id])
    shutil.rmtree(set_aside_root(config.library_root))

    gone = delete_forever(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert gone.gone == [first.id] and gone.failed == [] and first.id in catalog.library_removed_ids()
    assert removed_view(config, catalog).files == 0


def test_put_back_writes_only_inside_the_folders_the_settings_name(config, catalog, tmp_path: Path) -> None:
    first, _second, _third = placed(config, catalog)
    report, _ = remove(config, catalog, [first.id])
    outside = tmp_path / "elsewhere" / "startup.heic"
    catalog.conn.execute("UPDATE removal_members SET library_path = ? WHERE file_id = ?", (outside.as_posix(), first.id))
    catalog.conn.commit()

    back = restore_files(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert back.restored == [] and [i for i, _why in back.refused] == [first.id]
    assert "not in your photos or videos folder" in back.refused[0][1]
    assert not outside.exists() and not outside.parent.exists() and len(removed_files(config)) == 1


def test_a_folder_swapped_for_a_link_after_the_checks_deletes_nothing_elsewhere(config, catalog, tmp_path: Path) -> None:
    # The hash of a long video takes seconds. If the folder is replaced by a
    # link in that time, the delete must not land on the file the link leads to.
    first, _second, _third = placed(config, catalog)
    remove(config, catalog, [first.id])
    removed_path = Path(catalog.copy_by_id(first.id).path)
    victim_folder = tmp_path / "somewhere-else"
    victim_folder.mkdir()
    victim = victim_folder / removed_path.name
    victim.write_bytes(b"not PhotoFlow's file")
    real_hash = calculate_hash

    def swap_then_hash(path, *args, **kwargs):
        digest = real_hash(path, *args, **kwargs)
        if Path(path) == removed_path:
            parked = removed_path.parent.with_name("parked")
            removed_path.parent.rename(parked)
            removed_path.parent.symlink_to(victim_folder, target_is_directory=True)
        return digest

    import photoflow.remove as remove_module

    original = remove_module.calculate_hash
    remove_module.calculate_hash = swap_then_hash
    try:
        report = delete_forever(config, file_ids=[first.id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    finally:
        remove_module.calculate_hash = original

    assert report.deleted == [] and [i for i, _why in report.refused] == [first.id]
    assert victim.read_bytes() == b"not PhotoFlow's file"
    assert first.id not in catalog.library_removed_ids()
