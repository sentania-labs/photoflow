"""The library following its folder layout and file name format (`photoflow.reorganize`). Synthetic files only."""

from __future__ import annotations

import io
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from photoflow import place as place_module
from photoflow import stop as stop_module
from photoflow.catalog import SCHEMA_VERSION, Catalog, CatalogConflict, calculate_hash
from photoflow.consolidate import set_aside_root
from photoflow.exit_codes import RunStatus
from photoflow.library_scan import run_library_scan
from photoflow.naming import (
    DEFAULT_FOLDER_LAYOUT,
    FolderLayoutError,
    layout_caution,
    render_folder,
    validate_folder_layout,
)
from photoflow.place import PLACED_REORGANIZED
from photoflow.reorganize import apply_change, earlier_layouts, plan_moves, reorganize
from synthetic_media import mov_bytes
from test_place import (  # noqa: F401  (the fixtures `config` and `catalog` ride along)
    RecordingSink,
    catalog,
    config,
    copies,
    dates,
    library_files,
    place,
    stage,
)
from test_consolidate import high_heic
from test_place import AGREEING_QT
from test_remove import distinct, remove

NAMED = "{year}/{month}-{month_name}"


def placed(config, catalog, count: int = 3) -> list:
    stage(config, catalog, {f"P{n}": distinct(n) for n in range(count)})
    dates(config, catalog)
    place(config, catalog)
    return [copies(catalog)[(f"P{n}", "original")] for n in range(count)]


def change(config, catalog, *, folder_layout=None, name_format=None):
    """What the Settings sheet and `photoflow layout set` do: the new config, and the change recorded."""
    new = replace(
        config,
        folder_layout=folder_layout if folder_layout is not None else config.folder_layout,
        name_format=name_format if name_format is not None else config.name_format,
    )
    apply_change(
        catalog, RecordingSink(), folder_layout=new.folder_layout, name_format=new.name_format,
        prev_folder_layout=config.folder_layout, prev_name_format=config.name_format,
    )
    return new


def run(config, catalog, **kwargs):
    sink = RecordingSink()
    return reorganize(config, catalog=catalog, sink=sink, stream=io.StringIO(), **kwargs), sink


def paths(catalog) -> dict[int, str]:
    return {c.id: c.path for c in catalog.placed_copies()}


# -- the layout template ------------------------------------------------


def test_a_layout_renders_folder_names_with_english_month_names() -> None:
    moment = datetime(2026, 4, 3, 10, 0, 0)
    assert render_folder(DEFAULT_FOLDER_LAYOUT, moment) == ("2026", "04")
    assert render_folder(NAMED, moment) == ("2026", "04-April")
    assert render_folder("{year}/{month_short}/{day}", moment) == ("2026", "Apr", "03")
    assert validate_folder_layout("{year}\\{month}-{month_name}") == NAMED


@pytest.mark.parametrize(
    "bad",
    ["", "  ", "{yaer}", "..", "{year}/..", "/{year}", "{year}/", "a//b", "C:/x", "a<b", "x|y", "CON", "{year}/NUL",
     "set-aside", "{year", "a/b/c/d/e/f/g", " x", "x.", "x" * 121, "{year}/\x01"],
)
def test_a_layout_that_could_leave_the_folder_or_break_windows_is_refused(bad: str) -> None:
    with pytest.raises(FolderLayoutError):
        validate_folder_layout(bad)


def test_an_odd_layout_is_allowed_and_only_cautioned() -> None:
    for odd in ("{year}", "Photos", "{month_name}", "{year}-{month}"):
        assert validate_folder_layout(odd) == odd
    assert layout_caution("{year}") and layout_caution("Photos") and layout_caution("{month_name}")
    assert layout_caution(NAMED) is None and layout_caution("{year}-{month}") is None


# -- the plan -----------------------------------------------------------


def test_a_freshly_placed_library_has_nothing_to_move_under_its_own_layout(config, catalog) -> None:
    placed(config, catalog)
    plan = plan_moves(config, catalog)
    assert plan.moves == [] and plan.in_place == 3


def test_a_plan_for_a_layout_not_saved_yet_moves_nothing(config, catalog) -> None:
    files = placed(config, catalog)
    before = paths(catalog)
    plan = plan_moves(config, catalog, folder_layout=NAMED)
    assert len(plan.moves) == 3 and plan.photos == 3 and plan.videos == 0
    assert all("04-April" in move.dest.as_posix() for move in plan.moves)
    assert plan.samples()[0][0] == files[0].path
    assert paths(catalog) == before and all(Path(p).is_file() for p in before.values())


# -- the move -----------------------------------------------------------


def test_a_new_layout_moves_every_file_and_removes_the_emptied_folders(config, catalog) -> None:
    files = placed(config, catalog)
    old_folder = Path(files[0].path).parent
    new = change(config, catalog, folder_layout=NAMED)

    report, sink = run(new, catalog)

    assert report.status is RunStatus.OK and report.moved == 3 and report.failed == 0
    for file in files:
        now = catalog.copy_by_id(file.id)
        assert Path(now.path).parent.name == "04-April" and Path(now.path).name == Path(file.path).name
        assert calculate_hash(Path(now.path)) == file.sha256 and not Path(file.path).exists()
        assert catalog.placements_for_file(file.id)[-1].reason == PLACED_REORGANIZED
    assert not old_folder.exists(), "the emptied month folder is removed"
    assert config.library_root.is_dir()
    assert plan_moves(new, catalog).moves == []
    assert catalog.open_layout_change() is None
    assert [name for name, _ in sink.events if name.startswith("reorganize.")] == ["reorganize.started", "reorganize.progress", "reorganize.finished"]


def test_a_new_name_format_renames_the_files_already_there(config, catalog) -> None:
    files = placed(config, catalog)
    new = change(config, catalog, name_format="{date}_{time}_{stem}")

    report, _ = run(new, catalog)

    assert report.moved == 3
    for file in files:
        now = Path(catalog.copy_by_id(file.id).path)
        assert now.parent == Path(file.path).parent and now.name.startswith("2025") and now.name != Path(file.path).name
        assert calculate_hash(now) == file.sha256


def test_going_back_to_the_earlier_layout_puts_every_file_where_it_was(config, catalog) -> None:
    placed(config, catalog)
    before = paths(catalog)
    new = change(config, catalog, folder_layout="{year}/{month}/{day}", name_format="{date}_{time}_{stem}")
    run(new, catalog)
    assert paths(catalog) != before
    [earlier] = earlier_layouts(new, catalog)
    assert (earlier.folder_layout, earlier.name_format) == (config.folder_layout, config.name_format)

    back = change(new, catalog, folder_layout=earlier.folder_layout, name_format=earlier.name_format)
    report, _ = run(back, catalog)

    assert report.status is RunStatus.OK and paths(catalog) == before
    assert sorted(p.as_posix() for p in library_files(config)) == sorted(before.values())
    kept = earlier_layouts(back, catalog)
    assert [(e.folder_layout, e.name_format) for e in kept] == [("{year}/{month}/{day}", "{date}_{time}_{stem}")]


def test_a_live_photo_and_its_clip_stay_side_by_side(config, catalog) -> None:
    stage(config, catalog, {"L": high_heic("CID-1")}, live={"L": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")})
    dates(config, catalog)
    place(config, catalog)
    new = change(config, catalog, folder_layout=NAMED, name_format="{date}_{time}")

    run(new, catalog)

    still, clip = Path(copies(catalog)[("L", "original")].path), Path(copies(catalog)[("L", "complement")].path)
    assert still.parent == clip.parent and still.stem == clip.stem and still.is_file() and clip.is_file()


def test_a_file_that_is_not_a_photo_stays_and_its_folder_is_left_and_reported(config, catalog) -> None:
    files = placed(config, catalog)
    old_folder = Path(files[0].path).parent
    note = old_folder / "notes.txt"
    note.write_text("mine")
    new = change(config, catalog, folder_layout=NAMED)

    report, _ = run(new, catalog)

    assert report.moved == 3 and note.read_text() == "mine"
    assert report.folders_left == [old_folder.as_posix()]


def test_removed_is_not_reorganized(config, catalog) -> None:
    files = placed(config, catalog)
    remove(config, catalog, [files[0].id])
    aside = catalog.copy_by_id(files[0].id).path
    new = change(config, catalog, folder_layout=NAMED)

    report, _ = run(new, catalog)

    assert report.moved == 2 and catalog.copy_by_id(files[0].id).path == aside and Path(aside).is_file()
    assert set_aside_root(config.library_root).is_dir()


def test_a_photo_put_back_after_the_layout_changed_lands_in_the_new_layout(config, catalog) -> None:
    from photoflow.remove import restore_files

    files = placed(config, catalog)
    remove(config, catalog, [files[0].id])
    new = change(config, catalog, folder_layout=NAMED)
    run(new, catalog)

    report = restore_files(new, file_ids=[files[0].id], catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert report.restored == [files[0].id]
    now = Path(catalog.copy_by_id(files[0].id).path)
    assert now.is_file() and now.parent.name == "04-April" and catalog.is_placed(catalog.copy_by_id(files[0].id))
    assert not (config.library_root / "2025" / "04").exists()


def test_a_file_copied_in_by_hand_keeps_its_name_and_follows_the_layout(config, catalog) -> None:
    placed(config, catalog, 1)
    hand = config.library_root / "2025" / "04" / "Grandma at 80.heic"
    hand.write_bytes(distinct(50))
    run_library_scan(config, sink=RecordingSink(), catalog=catalog, settle_seconds=0)
    from photoflow.catalog import LIBRARY_SOURCE

    dates(config, catalog, account=LIBRARY_SOURCE)
    new = change(config, catalog, folder_layout=NAMED)

    run(new, catalog)

    assert (config.library_root / "2025" / "04-April" / "Grandma at 80.heic").is_file() and not hand.exists()


def test_a_folder_of_the_owners_own_making_is_left_alone(config, catalog) -> None:
    placed(config, catalog, 1)
    hand = config.library_root / "Vacation" / "beach.heic"
    hand.parent.mkdir(parents=True)
    hand.write_bytes(distinct(51))
    run_library_scan(config, sink=RecordingSink(), catalog=catalog, settle_seconds=0)
    new = change(config, catalog, folder_layout=NAMED)

    report, _ = run(new, catalog)

    assert report.moved == 1 and hand.is_file()


def test_a_hand_filed_photo_keeps_the_month_the_owner_chose_whatever_its_date(config, catalog) -> None:
    placed(config, catalog, 1)
    hand = config.library_root / "2019" / "12" / "scan.heic"  # its own date says April 2025
    hand.parent.mkdir(parents=True)
    hand.write_bytes(distinct(52))
    run_library_scan(config, sink=RecordingSink(), catalog=catalog, settle_seconds=0)
    new = change(config, catalog, folder_layout=NAMED)

    run(new, catalog)

    assert (config.library_root / "2019" / "12-December" / "scan.heic").is_file()


# -- stopping, crashing, and what comes next --------------------------------


def test_a_stopped_reorganize_stays_owed_and_the_next_placement_finishes_it_first(config, catalog, monkeypatch) -> None:
    files = placed(config, catalog)
    new = change(config, catalog, folder_layout=NAMED)
    calls = iter([False, True])
    monkeypatch.setattr("photoflow.reorganize.stop_requested", lambda: next(calls, True))
    report, _ = run(new, catalog)
    assert report.status is RunStatus.STOPPED and report.moved == 1
    assert catalog.open_layout_change() is not None
    for file in files:  # every file is at one path or the other
        assert Path(catalog.copy_by_id(file.id).path).is_file()
    monkeypatch.undo()

    stage(new, catalog, {"N": distinct(90)})
    dates(new, catalog)
    placed_report, _sink, _out = place(new, catalog)

    assert placed_report.status is RunStatus.OK and catalog.open_layout_change() is None
    assert all("04-April" in path for path in paths(catalog).values()) and len(paths(catalog)) == 4


@pytest.mark.parametrize("step", ["_mark_copied", "_record", "_mark_done"])
def test_a_reorganize_interrupted_at_any_step_loses_nothing(config, catalog, monkeypatch, step: str) -> None:
    [file] = placed(config, catalog, 1)
    new = change(config, catalog, folder_layout=NAMED)
    real = getattr(place_module, step)

    def dies(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(place_module, step, dies)
    with pytest.raises(KeyboardInterrupt):
        run(new, catalog)
    monkeypatch.setattr(place_module, step, real)
    on_disk = [p for p in library_files(config) if p.suffix == ".heic"]
    assert len(on_disk) == 1 and calculate_hash(on_disk[0]) == file.sha256

    report, _ = run(new, catalog)

    assert report.status is RunStatus.OK
    now = Path(catalog.copy_by_id(file.id).path)
    assert now.is_file() and now.parent.name == "04-April" and calculate_hash(now) == file.sha256
    assert [p for p in library_files(config) if p.suffix == ".heic"] == [now]
    assert catalog.open_layout_change() is None


def test_a_rename_the_catalog_refuses_is_moved_back_and_never_deleted(config, catalog, monkeypatch) -> None:
    [file] = placed(config, catalog, 1)
    new = change(config, catalog, folder_layout=NAMED)

    def refuses(*args, **kwargs):
        raise CatalogConflict("the name was taken")

    monkeypatch.setattr(place_module, "_record", refuses)
    report, _ = run(new, catalog)

    assert report.status is RunStatus.INCOMPLETE and report.failed == 1
    assert Path(file.path).is_file() and calculate_hash(Path(file.path)) == file.sha256
    assert catalog.copy_by_id(file.id).path == file.path
    assert catalog.open_layout_change() is not None


def test_a_folder_that_cannot_be_reached_moves_nothing(config, catalog, monkeypatch) -> None:
    placed(config, catalog)
    before = paths(catalog)
    new = change(config, catalog, folder_layout=NAMED)
    monkeypatch.setattr("photoflow.reorganize.root_available", lambda root: False)

    report, _ = run(new, catalog)

    assert report.status is RunStatus.INCOMPLETE and report.moved == 0 and paths(catalog) == before


def test_a_corrected_date_follows_a_layout_with_a_day_folder(config, catalog) -> None:
    from photoflow.correct import correct_date

    [file] = placed(config, catalog, 1)
    new = change(config, catalog, folder_layout="{year}/{month}/{day}")
    run(new, catalog)
    day = Path(catalog.copy_by_id(file.id).path).parent.name
    other = "11" if day != "11" else "12"

    correct_date(new, file_id=file.id, date_text=f"2025-04-{other} 09:00:00", catalog=catalog, sink=RecordingSink(), stream=io.StringIO())

    assert Path(catalog.copy_by_id(file.id).path).parent.name == other


def test_the_schema_carries_the_layout_changes(config, catalog) -> None:
    assert catalog.schema_version == SCHEMA_VERSION == 29
    change(config, catalog, folder_layout=NAMED)
    row = catalog.layout_changes()[0]
    assert (row.folder_layout, row.prev_folder_layout, row.finished_at) == (NAMED, DEFAULT_FOLDER_LAYOUT, None)


def test_a_layout_changed_in_the_config_file_by_hand_is_applied_by_the_next_placement(config, catalog) -> None:
    files = placed(config, catalog)
    edited = replace(config, folder_layout=NAMED, name_format="{date}_{time}_{stem}")

    report, _sink, _out = place(edited, catalog)

    assert report.status is RunStatus.OK
    for file in files:
        now = Path(catalog.copy_by_id(file.id).path)
        assert now.is_file() and now.parent.name == "04-April" and now.name.startswith("2025")
    [earlier] = earlier_layouts(edited, catalog)
    assert (earlier.folder_layout, earlier.name_format) == (DEFAULT_FOLDER_LAYOUT, config.name_format)


def test_the_window_asks_what_a_layout_would_move_and_then_applies_the_saved_one(config, catalog) -> None:
    """The two worker jobs behind Settings: the question reads only, the action follows the saved settings."""
    from photoflow.gui import engine
    from photoflow.gui.library_model import APPLY, LayoutRequest

    files = placed(config, catalog)
    before = paths(catalog)

    plan = engine._layout_state(config, catalog, LayoutRequest(folder_layout=NAMED, name_format=config.name_format))
    assert plan.planned and plan.photos == 3 and plan.videos == 0 and plan.available and not plan.owed
    assert len(plan.samples) == 2 and all(not Path(a).is_absolute() and "04-April" in b for a, b in plan.samples)
    assert paths(catalog) == before and catalog.open_layout_change() is None, "asking changes nothing"

    facts = engine._layout_state(config, catalog, LayoutRequest())
    assert not facts.planned and not facts.owed

    new = replace(config, folder_layout=NAMED)
    done, status = engine._layout_action(new, catalog, RecordingSink(), io.StringIO())
    assert status is RunStatus.OK and done.action == APPLY and done.moved == 3 and not done.stopped and not done.owed
    assert all(Path(catalog.copy_by_id(f.id).path).parent.name == "04-April" for f in files)
    assert [e[:2] for e in done.earlier] == [(config.folder_layout, config.name_format)]


# -- found in review ----------------------------------------------------


def test_a_live_photo_keeps_one_name_when_only_the_name_format_changes(config, catalog) -> None:
    stage(config, catalog, {"L": high_heic("CID-1")}, live={"L": mov_bytes(creationdate=AGREEING_QT, content_identifier="CID-1")})
    dates(config, catalog)
    place(config, catalog)
    new = change(config, catalog, name_format="{date}_{time}")

    report, _ = run(new, catalog)

    still, clip = (Path(copies(catalog)[("L", role)].path) for role in ("original", "complement"))
    assert report.status is RunStatus.OK and still.stem == clip.stem == "20250412_070000"
    assert plan_moves(new, catalog).moves == []


def test_a_file_that_cannot_move_does_not_stop_new_photos_being_placed(config, catalog) -> None:
    files = placed(config, catalog)
    Path(files[0].path).unlink()  # the owner deleted one in Explorer
    new = change(config, catalog, folder_layout=NAMED)
    stage(new, catalog, {"N": distinct(90)})
    dates(new, catalog)

    place(new, catalog)

    fresh = copies(catalog)[("N", "original")]
    assert catalog.is_placed(fresh) and Path(fresh.path).is_file()
    assert all(Path(catalog.copy_by_id(f.id).path).parent.name == "04-April" for f in files[1:])
    assert catalog.open_layout_change() is not None, "the one that did not move is still owed"


def test_a_hand_filed_photo_stays_hand_filed_through_a_change_and_back(config, catalog) -> None:
    from photoflow.catalog import LIBRARY_SOURCE

    placed(config, catalog, 1)
    hand = config.library_root / "2019" / "12" / "scan.heic"  # its own date is April 2025
    hand.parent.mkdir(parents=True)
    hand.write_bytes(distinct(52))
    run_library_scan(config, sink=RecordingSink(), catalog=catalog, settle_seconds=0)
    dates(config, catalog, account=LIBRARY_SOURCE)
    new = change(config, catalog, folder_layout=NAMED)
    run(new, catalog)
    moved = config.library_root / "2019" / "12-December" / "scan.heic"
    record = catalog.copy_for_path(moved.as_posix())
    assert moved.is_file() and record is not None and catalog.is_adopted(record)

    run(change(new, catalog, folder_layout=config.folder_layout), catalog)

    assert catalog.copy_by_id(record.id).path == hand.as_posix() and hand.is_file()


def test_a_renamed_file_goes_back_when_another_record_claims_its_new_path(config, catalog, monkeypatch) -> None:
    from photoflow import reorganize as reorganize_module

    [a, b] = placed(config, catalog, 2)
    new = change(config, catalog, folder_layout=NAMED)
    real = reorganize_module.move_one

    def racing(copy, move, **kwargs):
        if copy.id == a.id:  # another writer records b at a's planned path just before the move
            catalog.conn.execute("UPDATE files SET dest_path = ? WHERE id = ?", (move.dest.as_posix(), b.id))
        return real(copy, move, **kwargs)

    monkeypatch.setattr(reorganize_module, "move_one", racing)
    run(new, catalog)

    now = catalog.copy_by_id(a.id)
    assert now.path == a.path and calculate_hash(Path(now.path)) == a.sha256


def test_a_link_inside_the_library_is_never_followed_out_of_it(config, catalog, tmp_path) -> None:
    import os
    import shutil

    files = placed(config, catalog)
    year = Path(files[0].path).parent.parent
    outside = tmp_path / "outside"
    shutil.move(str(year), str(outside))
    try:
        os.symlink(outside, year, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot make links")
    before = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))

    report, _ = run(change(config, catalog, folder_layout=NAMED), catalog)

    assert report.moved == 0 and report.failed == 3
    assert sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")) == before, "nothing outside is touched"
    assert year.is_symlink()


def test_a_layout_row_that_is_not_a_layout_is_passed_over(config, catalog) -> None:
    from photoflow.reorganize import _known_layouts

    placed(config, catalog)
    catalog.conn.execute(
        "INSERT INTO layout_changes (folder_layout, name_format, prev_folder_layout, prev_name_format, started_at, finished_at)"
        " VALUES ('{year}/{year.__class__}', '{stem}', '../x', '{stem}', 'x', 'x')"
    )
    known = _known_layouts(NAMED, config, catalog)
    assert NAMED in known and all("__" not in layout and ".." not in layout for layout in known)


def test_a_file_reached_through_a_link_out_of_the_library_is_never_moved(config, catalog, tmp_path) -> None:
    import os
    import shutil

    files = placed(config, catalog)
    year = Path(files[0].path).parent.parent
    outside = tmp_path / "outside"
    shutil.move(str(year), str(outside))
    try:
        os.symlink(outside, year, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot make links")
    before = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))

    # A layout whose folders are not under the link: only the files' own paths go through it.
    report, _ = run(change(config, catalog, folder_layout="Photos {year}"), catalog)

    assert report.moved == 0 and report.failed == 3
    assert sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*")) == before
    assert not (config.library_root / "Photos 2025").exists()


def test_a_hand_filed_month_survives_a_layout_without_months(config, catalog) -> None:
    from photoflow.catalog import LIBRARY_SOURCE

    placed(config, catalog, 1)
    hand = config.library_root / "2025" / "12" / "scan.heic"  # its own date is April 2025
    hand.parent.mkdir(parents=True)
    hand.write_bytes(distinct(52))
    run_library_scan(config, sink=RecordingSink(), catalog=catalog, settle_seconds=0)
    dates(config, catalog, account=LIBRARY_SOURCE)
    record = catalog.copy_for_path(hand.as_posix())

    yearly = change(config, catalog, folder_layout="{year}")
    run(yearly, catalog)
    assert catalog.copy_by_id(record.id).path == (config.library_root / "2025" / "scan.heic").as_posix()

    run(change(yearly, catalog, folder_layout=config.folder_layout), catalog)
    assert catalog.copy_by_id(record.id).path == hand.as_posix() and hand.is_file()
