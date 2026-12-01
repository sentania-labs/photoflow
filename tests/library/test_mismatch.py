"""Photos in the wrong folder: the list, Leave here, and Move (the only thing that touches a file).

Synthetic Pillow images in a scratch library, scanned by `run_library_scan`.
"""

from __future__ import annotations

import io
import threading

import pytest

from photoflow import place as place_module
from photoflow.catalog import PLACEMENT_COPIED, PLACEMENT_DONE, calculate_hash
from photoflow.correct import correct_date
from photoflow.mismatch import (
    PLACED_MISMATCH_MOVED,
    build_mismatch_view,
    evaluate,
    leave_here,
    mention_again,
    move_mismatched,
    open_count,
)
from photoflow.stop import stopping_with
from tests.library.test_library_scan import (
    RecordingSink,
    catalog,  # noqa: F401
    config,  # noqa: F401 - fixtures
    lib,  # noqa: F401
    photo,
    put,
    rows,
    scan,
    snapshot,
)

JUNE = "2025:06:14 10:00:00"


def seed(config, catalog, lib):
    """Five hand-placed photos in the wrong folder (two groups), one that fits, one with no date."""
    put(lib, "2023/03/a.jpg", photo((1, 1, 1), JUNE))
    put(lib, "2023/03/b.jpg", photo((2, 2, 2), JUNE))
    put(lib, "2023/03/c.jpg", photo((3, 3, 3), JUNE))
    put(lib, "2024/12/d.jpg", photo((4, 4, 4), "2019:08:20 10:00:00"))
    put(lib, "2025/06/fits.jpg", photo((5, 5, 5), JUNE))
    put(lib, "2023/03/nodate.jpg", photo((6, 6, 6), None))
    scan(config, catalog)


def test_the_view_groups_photos_by_where_they_sit_and_where_their_date_points(config, catalog, lib) -> None:
    seed(config, catalog, lib)

    view = build_mismatch_view(config, catalog)

    assert view.open == 4 and open_count(config, catalog) == 4
    assert [(g.folder, g.dated, len(g.items)) for g in view.groups] == [
        (("2023", "03"), ("2025", "06"), 3),
        (("2024", "12"), ("2019", "08"), 1),
    ]
    first = view.groups[0].items[0]
    assert first.name == "a.jpg" and first.chosen.startswith("2025-06-14") and not first.left
    assert view.left == ()
    # A path is never part of what the screens are given beyond the file's own name.
    assert all("/" not in item.name for item in view.items())


def test_leave_here_is_permanent_for_that_photo_and_can_be_taken_back(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    ids = {rel: r.copy.id for rel, r in rows(catalog, lib).items()}

    assert leave_here(config, catalog, [ids["2023/03/a.jpg"], ids["2024/12/d.jpg"]]) == 2
    scan(config, catalog)  # a later sweep keeps the owner's word

    view = build_mismatch_view(config, catalog)
    assert open_count(config, catalog) == 2
    assert sorted(i.name for i in view.left) == ["a.jpg", "d.jpg"]
    assert view.open == 2

    assert mention_again(config, catalog, [ids["2023/03/a.jpg"]]) == 1
    assert open_count(config, catalog) == 3
    assert [i.name for i in build_mismatch_view(config, catalog).left] == ["d.jpg"]


def test_a_left_photo_is_judged_again_when_it_is_moved_or_dated_again(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    ids = {rel: r.copy.id for rel, r in rows(catalog, lib).items()}
    leave_here(config, catalog, [ids["2023/03/a.jpg"], ids["2023/03/b.jpg"]])
    assert open_count(config, catalog) == 2

    # a.jpg is moved by hand to another wrong month folder; b.jpg gets a new date.
    (lib / "2022/07").mkdir(parents=True)
    (lib / "2023/03/a.jpg").rename(lib / "2022/07/a.jpg")
    put(lib, "2023/03/b.jpg", photo((2, 20, 2), "2025:09:09 10:00:00"))
    scan(config, catalog)

    view = build_mismatch_view(config, catalog)
    assert view.left == ()
    assert {(i.name, i.folder, i.dated) for i in view.items() if i.name in ("a.jpg", "b.jpg")} == {
        ("a.jpg", ("2022", "07"), ("2025", "06")),
        ("b.jpg", ("2023", "03"), ("2025", "09")),
    }


def test_nothing_moves_until_the_owner_clicks_move(config, catalog, lib) -> None:
    before = None
    seed(config, catalog, lib)
    before = snapshot(lib)
    for _ in range(3):
        scan(config, catalog)
        build_mismatch_view(config, catalog)
        evaluate(config, catalog)
    assert snapshot(lib) == before


def test_move_files_a_photo_where_its_date_says_by_the_journal_and_keeps_its_name(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    target = rows(catalog, lib)["2023/03/a.jpg"].copy
    sha = target.sha256
    sink = RecordingSink()

    report = move_mismatched(config, catalog, sink, [target.id])

    assert (report.moved, report.skipped, report.failed) == (1, 0, 0)
    new = lib / "2025/06/a.jpg"
    assert new.is_file() and calculate_hash(new) == sha
    assert not (lib / "2023/03/a.jpg").exists(), "the old copy goes only after the new one is checked"
    assert not list(lib.rglob("*.partial"))
    moved = catalog.copy_by_id(target.id)
    assert moved.path == new.as_posix() and moved.sha256 == sha and catalog.is_placed(moved)
    journal = [p for p in catalog.placements_for_file(target.id) if p.state == PLACEMENT_DONE]
    assert journal[-1].reason == PLACED_MISMATCH_MOVED and journal[-1].dest_path == new.as_posix()
    assert [i.name for i in build_mismatch_view(config, catalog).items()] == ["b.jpg", "c.jpg", "d.jpg"]
    assert [f["outcome"] for f in sink.of("place.item")] == ["placed"]
    # The rest were not touched.
    assert (lib / "2023/03/b.jpg").is_file() and (lib / "2024/12/d.jpg").is_file()
    # A scan after the move adds and removes nothing.
    again, _, _ = scan(config, catalog)
    assert (again.new, again.moved, again.removed, again.edited) == (0, 0, 0, 0)
    assert open_count(config, catalog) == 3


def test_move_a_group_and_move_all(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    group = build_mismatch_view(config, catalog).groups[0]

    report = move_mismatched(config, catalog, RecordingSink(), [i.file_id for i in group.items])
    assert report.moved == 3
    assert sorted(p.name for p in (lib / "2025/06").iterdir()) == ["a.jpg", "b.jpg", "c.jpg", "fits.jpg"]
    assert open_count(config, catalog) == 1

    rest = [i.file_id for i in build_mismatch_view(config, catalog).items()]
    assert move_mismatched(config, catalog, RecordingSink(), rest).moved == 1
    assert (lib / "2019/08/d.jpg").is_file()
    assert open_count(config, catalog) == 0
    assert build_mismatch_view(config, catalog).groups == ()


def test_a_taken_name_gets_a_number_and_nothing_is_overwritten(config, catalog, lib) -> None:
    put(lib, "2025/06/a.jpg", photo((9, 9, 9), JUNE))  # already there, a different photo
    put(lib, "2023/03/a.jpg", photo((1, 1, 1), JUNE))
    scan(config, catalog)
    stranger_before = (lib / "2025/06/a.jpg").read_bytes()
    target = rows(catalog, lib)["2023/03/a.jpg"].copy

    assert move_mismatched(config, catalog, RecordingSink(), [target.id]).moved == 1

    assert (lib / "2025/06/a.jpg").read_bytes() == stranger_before
    assert (lib / "2025/06/a-2.jpg").is_file()


def test_a_click_on_a_stale_screen_moves_nothing_that_was_fixed_meanwhile(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    target = rows(catalog, lib)["2023/03/a.jpg"].copy
    fixed = lib / "2025/06"
    (lib / "2023/03/a.jpg").rename(fixed / "a.jpg")
    scan(config, catalog)  # the owner moved it himself

    report = move_mismatched(config, catalog, RecordingSink(), [target.id, 99999])

    assert (report.moved, report.skipped) == (0, 2)
    assert (fixed / "a.jpg").is_file()


def test_a_failed_move_is_rolled_back_and_the_old_copy_is_untouched(config, catalog, lib, monkeypatch) -> None:
    seed(config, catalog, lib)
    target = rows(catalog, lib)["2023/03/a.jpg"].copy
    before = snapshot(lib)

    def boom(*_args, **_kwargs):
        raise place_module.CopyFailed("disk full")

    monkeypatch.setattr(place_module, "_copy_to_partial", boom)
    report = move_mismatched(config, catalog, RecordingSink(), [target.id])

    assert (report.moved, report.failed) == (0, 1)
    assert snapshot(lib) == before
    assert catalog.copy_by_id(target.id).path == target.path
    assert open_count(config, catalog) == 4


def test_stop_ends_a_move_between_photos(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    ids = [i.file_id for i in build_mismatch_view(config, catalog).items()]
    flag = threading.Event()
    flag.set()

    with stopping_with(flag):
        report = move_mismatched(config, catalog, RecordingSink(), ids)

    assert report.stopped and report.moved == 0
    assert open_count(config, catalog) == 4


def test_a_new_date_does_not_move_a_hand_placed_photo_and_the_notice_follows_the_date(config, catalog, lib) -> None:
    seed(config, catalog, lib)
    target = rows(catalog, lib)["2023/03/a.jpg"].copy
    before = snapshot(lib)

    # The date was wrong: set the one the folder fits. The photo does not move or get renamed.
    correct_date(
        config, file_id=target.id, date_text="2023-03-10", catalog=catalog,
        sink=RecordingSink(), stream=io.StringIO(),
    )

    assert snapshot(lib) == before
    assert open_count(config, catalog) == 3
    assert "a.jpg" not in [i.name for i in build_mismatch_view(config, catalog).items()]

    # A date that still does not fit the folder keeps it listed, still unmoved.
    other = rows(catalog, lib)["2023/03/b.jpg"].copy
    correct_date(
        config, file_id=other.id, date_text="2024-10-10", catalog=catalog,
        sink=RecordingSink(), stream=io.StringIO(),
    )
    assert snapshot(lib) == before
    item = next(i for i in build_mismatch_view(config, catalog).items() if i.name == "b.jpg")
    assert item.dated == ("2024", "10")


@pytest.mark.parametrize("which", ["library", "none"])
def test_nothing_to_show_with_no_hand_placed_photos(config, catalog, lib, which) -> None:
    if which == "library":
        put(lib, "2025/06/fits.jpg", photo((5, 5, 5), JUNE))
        scan(config, catalog)
    view = build_mismatch_view(config, catalog)
    assert view.groups == () and view.left == () and open_count(config, catalog) == 0


def _crash_mid_move(config, catalog, lib):
    """A Move that died after the verified copy and before the record: the journal says `copied`."""
    import shutil

    seed(config, catalog, lib)
    target = rows(catalog, lib)["2023/03/a.jpg"].copy
    dest = lib / "2025/06/a.jpg"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target.path, dest)
    placement = catalog.start_placement(
        file_id=target.id, sha256=target.sha256, source_path=target.path, dest_path=dest.as_posix(),
        reason=PLACED_MISMATCH_MOVED, chosen="2025-06-14T10:00:00-05:00",
    )
    catalog.set_placement_state(placement, PLACEMENT_COPIED)
    return target, dest


def test_a_scan_finishes_a_move_that_died_mid_way_instead_of_skipping_it_forever(config, catalog, lib) -> None:
    target, dest = _crash_mid_move(config, catalog, lib)

    scan(config, catalog)

    assert dest.is_file() and not (lib / "2023/03/a.jpg").exists()
    assert catalog.copy_by_id(target.id).path == dest.as_posix()
    assert not catalog.open_placements("library-folder")
    assert open_count(config, catalog) == 3


def test_a_move_click_finishes_an_earlier_unfinished_move_and_leaves_no_duplicate(config, catalog, lib) -> None:
    target, dest = _crash_mid_move(config, catalog, lib)

    report = move_mismatched(config, catalog, RecordingSink(), [target.id])

    assert (report.moved, report.failed) == (0, 0) and report.skipped == 1
    assert dest.is_file() and not (lib / "2025/06/a-2.jpg").exists() and not (lib / "2023/03/a.jpg").exists()
    assert not catalog.open_placements("library-folder")


def test_the_dashboard_counts_what_is_in_question_and_what_was_left(config, catalog, lib) -> None:
    from photoflow.dashboard import build_dashboard

    seed(config, catalog, lib)
    ids = [i.file_id for i in build_mismatch_view(config, catalog).items()]
    dash = build_dashboard(config, catalog)
    assert (dash.wrong_folder, dash.wrong_folder_left) == (4, 0)

    leave_here(config, catalog, ids)
    dash = build_dashboard(config, catalog)
    assert (dash.wrong_folder, dash.wrong_folder_left) == (0, 4), "nothing in question, and the way back stays"

    mention_again(config, catalog, ids[:1])
    dash = build_dashboard(config, catalog)
    assert (dash.wrong_folder, dash.wrong_folder_left) == (1, 3)
