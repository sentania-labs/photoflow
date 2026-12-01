'Wrong-folder review actions and bounded rendering on synthetic fixtures.'

import os
import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QLabel, QPushButton, QWidget
from test_qt_layer import _dashboard, qapp  # noqa: F401 - fixture

from photoflow.gui import home_status, mismatch_model
from photoflow.gui.app import build_offline_config
from photoflow.gui.engine import Job, JobKind
from photoflow.gui.home_status import build_view
from photoflow.gui.mismatch_model import MismatchResult
from photoflow.gui.tabs.wrongfolder import GROUPS_MOST, LEFT_MOST, STRIP_MOST, WrongFolderPage
from photoflow.mismatch import MismatchGroup, MismatchItem, MismatchView

NOW = datetime(2026, 10, 24, 15, 0, tzinfo=ZoneInfo("UTC"))
#: Words the owner is never shown on these screens.
BANNED = re.compile(r"\b(librar\w*|mismatch\w*|catalog|staging|sha\w*|journal\w*|path\w*)\b|[/\\]", re.IGNORECASE)


def item(file_id, folder=("2023", "03"), dated=("2025", "06"), name=None, left=False):
    return MismatchItem(
        file_id=file_id, sha256="a" * 64, name=name or f"IMG_{file_id}.JPG", folder=folder, dated=dated,
        chosen=f"{dated[0]}-{dated[1]}-14T10:00:00-05:00", noticed="2026-11-24", left=left,
    )


def view(*groups, left=()):
    return MismatchView(groups=tuple(MismatchGroup(g[0], g[1], tuple(g[2])) for g in groups), left=tuple(left))


class Controller:
    """Stands in for the engine's controller: records the jobs the page submits."""

    def __init__(self):
        self.jobs = []
        self.busy = False
        from PySide6.QtCore import QObject, Signal

        class Signals(QObject):
            job_finished = Signal(object)
            idle_changed = Signal(bool)

        self._signals = Signals()
        self.job_finished = self._signals.job_finished
        self.idle_changed = self._signals.idle_changed

    def submit(self, job):
        self.jobs.append(job)
        return True


def texts(widget):
    """What the screen says now: widgets the page replaced are hidden (and deleted later), so they are skipped."""
    return [w.text() for w in widget.findChildren(QLabel) if w.text() and not w.isHidden()] + [
        w.text() for w in widget.findChildren(QPushButton) if w.text() and not w.isHidden()
    ]


def buttons(widget, text):
    return [b for b in widget.findChildren(QPushButton) if b.text() == text and not b.isHidden()]


def button(widget, text):
    return buttons(widget, text)[0]


_made: list[QWidget] = []


@pytest.fixture(autouse=True)
def _delete_pages(qapp):
    """Delete every page a test built before the next test, not at interpreter exit.

    A parentless page left to Python's exit-time clean-up is torn down after Qt's own shutdown,
    which segfaulted the whole run (exit 139) after every test had passed.
    """
    yield
    while _made:
        _made.pop().deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def page(qapp):
    controller = Controller()
    widget = WrongFolderPage(controller, build_offline_config())
    widget.resize(900, 600)
    _made.append(widget)
    return widget, controller


def actions(controller):
    return [(j.mismatch.action, j.mismatch.ids) for j in controller.jobs if j.kind == JobKind.MISMATCH_ACTION]


# -- Home ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("count", "title", "detail"),
    [
        (12, "12 photos you added may be in the wrong folder", "Their dates don't match the folders they are in. Nothing has been moved."),
        (1, "1 photo you added may be in the wrong folder", "Its date doesn't match the folder it is in. Nothing has been moved."),
    ],
)
def test_home_shows_a_quiet_row_with_one_button(count, title, detail):
    view_ = build_view(_dashboard(wrong_folder=count), build_offline_config(), now=NOW)
    row = next(r for r in view_.also if r.title == title)
    assert row.detail == detail and row.button.label == "Take a look" and row.button.kind == home_status.WRONG_FOLDER
    # It never turns the message into a problem message.
    assert view_.message.tone.name == "GOOD"
    assert not BANNED.search(row.title + row.detail)


def test_home_has_no_row_when_nothing_is_in_the_wrong_folder():
    view_ = build_view(_dashboard(wrong_folder=0), build_offline_config(), now=NOW)
    assert not [r for r in view_.also if "wrong folder" in r.title]


# -- the many-photos screen --------------------------------------------------------


def test_many_photos_are_grouped_and_each_button_submits_exactly_its_photos(qapp):
    widget, controller = page(qapp)
    a = [item(1), item(2), item(3)]
    b = [item(4, folder=("2024", "12"), dated=("2019", "08"))]
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), a), (("2024", "12"), ("2019", "08"), b))))

    shown = texts(widget)
    assert "4 photos may be in the wrong folder" in shown
    assert "In 2023 › March" in shown and "Dated 2025 › June" in shown and "3 photos" in shown
    assert "In 2024 › December" in shown and "Dated 2019 › August" in shown and "1 photo" in shown
    assert "Move all 4" in shown and "Leave all here" in shown and "Move these 3" in shown
    assert not [t for t in shown if BANNED.search(t)]
    assert [j for j in controller.jobs if j.kind != JobKind.THUMBNAILS] == [], "looking asks only for pictures"

    button(widget, "Move these 3").click()
    button(widget, "Move all 4").click()
    button(widget, "Leave all here").click()
    buttons(widget, "Leave here")[1].click()
    assert actions(controller) == [
        ("move", (1, 2, 3)), ("move", (1, 2, 3, 4)), ("leave", (1, 2, 3, 4)), ("leave", (4,)),
    ]


def test_clicking_a_photo_opens_it_on_its_own_and_back_returns_to_the_list(qapp):
    widget, controller = page(qapp)
    pics = [item(1), item(2)]
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), pics))))
    widget._open_one(pics[1])

    shown = texts(widget)
    assert "This photo may be in the wrong folder" in shown
    assert "Taken June 14, 2025" in shown and "It's in" in shown and "2023 › March" in shown
    assert "Its date says" in shown and "2025 › June" in shown
    assert "Move it to 2025 › June" in shown and "Leave it here" in shown and "The date is wrong" in shown
    assert "IMG_2.JPG · you added it Nov 24" in shown
    assert widget.back.text().startswith("‹ All photos")
    button(widget, "Move it to 2025 › June").click()
    button(widget, "Leave it here").click()
    assert actions(controller) == [("move", (2,)), ("leave", (2,))]

    widget._go_back()
    assert "2 photos may be in the wrong folder" in texts(widget)


def test_one_photo_opens_straight_to_its_own_screen_and_the_date_is_wrong_asks_for_it(qapp):
    widget, controller = page(qapp)
    asked = []
    widget.date_requested.connect(asked.append)
    widget.open_notice()
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), [item(7)]))))

    assert "This photo may be in the wrong folder" in texts(widget)
    assert widget.back.text() == "‹ Home"
    button(widget, "The date is wrong").click()
    assert asked == [7]
    assert [j for j in controller.jobs if j.kind == JobKind.MISMATCH_ACTION] == []


# -- Leave here, See them, Mention it again ------------------------------------------


def test_see_them_lists_the_photos_left_and_mention_it_again_takes_it_back(qapp):
    widget, controller = page(qapp)
    left = [item(8, left=True), item(9, left=True)]
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), [item(1), item(2)]), left=left)))

    assert "2 photos you chose to leave where they are." in texts(widget)
    button(widget, "See them").click()
    shown = texts(widget)
    assert "Photos you chose to leave where they are" in shown
    assert shown.count("Mention it again") == 2
    assert "It's in 2023 › March. Its date says 2025 › June." in shown
    assert widget.back.text() == "‹ Back"
    buttons(widget, "Mention it again")[1].click()
    assert actions(controller) == [("again", (9,))]
    widget._go_back()
    assert "2 photos may be in the wrong folder" in texts(widget)


def test_see_them_is_still_offered_when_one_photo_is_open(qapp):
    widget, controller = page(qapp)
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), [item(1)]), left=[item(8, left=True)])))

    assert "This photo may be in the wrong folder" in texts(widget)
    button(widget, "See them").click()
    buttons(widget, "Mention it again")[0].click()
    assert actions(controller) == [("again", (8,))]


def test_after_a_move_the_screen_says_what_happened_and_shows_the_list_as_it_now_is(qapp):
    widget, controller = page(qapp)
    pics = [item(1), item(2), item(3)]
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), pics))))

    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), pics[2:])), action="move", moved=2))
    shown = texts(widget)
    assert "2 photos were moved to the folder its date says." in shown
    # One photo is left, so it opens on its own screen, with what the click did above it.
    assert "This photo may be in the wrong folder" in shown and "Taken June 14, 2025" in shown

    widget.render(MismatchResult(view=view(), action="move", moved=1))
    assert "No photos may be in the wrong folder" in texts(widget)
    assert "1 photo was moved to the folder its date says." in texts(widget)

    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), [item(5)])), action="move", moved=0, failed=1))
    assert any("could not be moved and stayed where it was" in t for t in texts(widget))


def test_back_goes_home(qapp):
    widget, _ = page(qapp)
    gone = []
    widget.navigate.connect(gone.append)
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), [item(1), item(2)]))))
    widget.back.click()
    assert gone == ["home"]


def test_the_words_have_no_path_and_name_months_in_full():
    assert mismatch_model.folder_words(("2025", "06")) == "2025 › June"
    assert mismatch_model.taken_words("2025-06-14T10:00:00-05:00") == "June 14, 2025"
    assert mismatch_model.move_label(5) == "Move these 5"
    assert mismatch_model.move_label(1, ("2025", "06")) == "Move it to 2025 › June"
    assert mismatch_model.added_caption(replace(item(1), noticed="")) == "IMG_1.JPG"


# -- the window ----------------------------------------------------------------------


def test_the_window_has_the_screens_the_badge_and_the_route(qapp):
    from photoflow.gui.main_window import MainWindow

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    try:
        assert "wrongfolder" in window.tab_widgets
        window._show_wrong_folder_count(12)
        assert window.photos_badge.text() == "12" and not window.photos_badge.isHidden()
        window._show_wrong_folder_count(0)
        assert window.photos_badge.isHidden()
        window._open_review("wrongfolder")
        assert window.tabs.currentWidget() is window.wrongfolder
        # The sub-navigation never offers it as a page of its own.
        assert "wrongfolder" not in window.subnav_buttons
    finally:
        window.hide()


def test_a_wrong_folder_job_is_a_query_for_the_list_and_stoppable_for_the_click():
    assert JobKind.MISMATCH_LIST in JobKind.QUIET
    assert JobKind.MISMATCH_ACTION in JobKind.STOPPED_BY_CLOSE and JobKind.MISMATCH_ACTION not in JobKind.QUIET
    with pytest.raises(ValueError):
        Job(JobKind.MISMATCH_ACTION, "*")
    assert Job(JobKind.MISMATCH_LIST, "*").label == "read photos in the wrong folder"


# -- a way back to "See them" when nothing is left in question ---------------------


def test_home_keeps_a_way_back_to_see_them_when_every_photo_was_left_where_it_is():
    view_ = build_view(_dashboard(wrong_folder=0, wrong_folder_left=3), build_offline_config(), now=NOW)
    row = next(r for r in view_.also if r.button is not None and r.button.kind == home_status.SEE_LEFT)
    assert row.title == "3 photos you chose to leave where they are" and row.button.label == "See them"
    assert not BANNED.search(row.title + row.detail)
    # While some are still in question, the one row is enough: See them is on that screen.
    both = build_view(_dashboard(wrong_folder=2, wrong_folder_left=3), build_offline_config(), now=NOW)
    assert [r.button.kind for r in both.also if r.button is not None and "folder" in r.icon] == [home_status.WRONG_FOLDER]
    none = build_view(_dashboard(wrong_folder=0, wrong_folder_left=0), build_offline_config(), now=NOW)
    assert not [r for r in none.also if r.icon == "folder"]


def test_the_see_them_button_opens_the_list_even_with_nothing_left_in_question(qapp):
    from photoflow.gui.main_window import MainWindow

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    try:
        left = [item(8, left=True), item(9, left=True)]
        window.wrongfolder.render(MismatchResult(view=view(left=left)))
        window._open_review("wrongfolder-left")
        assert window.tabs.currentWidget() is window.wrongfolder
        shown = texts(window.wrongfolder)
        assert "Photos you chose to leave where they are" in shown and shown.count("Mention it again") == 2
        assert window.wrongfolder.back.text() == "‹ Home"
        # Take one back: the list now has one, and one photo is in question again.
        buttons(window.wrongfolder, "Mention it again")[0].click()
    finally:
        window.hide()


def test_a_group_of_many_photos_wraps_inside_the_window_and_the_page_scrolls(qapp):
    from PySide6.QtWidgets import QApplication

    widget, _controller = page(qapp)
    widget.resize(630, 420)  # the window's narrowest (800 wide, less the sidebar)
    pics = [item(n) for n in range(1, 41)]
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), pics))))
    widget.show()
    for _ in range(5):
        QApplication.processEvents()

    def drawn():
        return [w for w in widget.many_page.findChildren(QLabel) if w.toolTip().startswith("IMG_") and not w.isHidden()]

    assert len(drawn()) == STRIP_MOST, "a group draws its first pictures, not all of them"
    button(widget, "Show the other 16").click()
    for _ in range(5):
        QApplication.processEvents()
    tiles = drawn()
    assert len(tiles) == 40 and not buttons(widget, "Show the other 16")
    rows = {tile.mapTo(widget, tile.rect().topLeft()).y() for tile in tiles}
    assert len(rows) > 1, "forty photos are not laid in one row"
    right = max(tile.mapTo(widget, tile.rect().topRight()).x() for tile in tiles)
    assert right <= widget.width(), "no photo is pushed past the window's edge"
    # The page is taller than the window, and it scrolls to reach the buttons below.
    assert widget.scroll.verticalScrollBar().maximum() > 0
    widget.scroll.verticalScrollBar().setValue(widget.scroll.verticalScrollBar().maximum())
    widget.hide()


# -- a folder of thousands: what is drawn is bounded, what a button moves is not --------------


def _pictures(widget):
    return [w for w in widget.findChildren(QLabel) if w.toolTip().startswith("IMG_") and not w.isHidden()]


def _press(widget, text):
    """Press a button, then let Qt delete what the page replaced, so only what is on screen now is counted."""
    button(widget, text).click()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_two_thousand_photos_in_one_folder_draw_a_screenful_and_move_these_still_moves_them_all(qapp):
    widget, controller = page(qapp)
    pics = [item(n) for n in range(1, 2001)]
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), pics))))

    assert len(_pictures(widget)) == STRIP_MOST, "two thousand pictures at once stopped the window answering"
    shown = texts(widget)
    assert "2,000 photos may be in the wrong folder" in shown and "Move all 2,000" in shown and "Move these 2,000" in shown
    more = f"Show {STRIP_MOST} more (1,976 not shown)"
    assert more in shown
    thumbnails = [j for j in controller.jobs if j.kind == JobKind.THUMBNAILS]
    assert [len(j.file_ids) for j in thumbnails] == [STRIP_MOST], "pictures are asked for only for what is drawn"

    button(widget, more).click()
    assert len(_pictures(widget)) == 2 * STRIP_MOST and f"Show {STRIP_MOST} more (1,952 not shown)" in texts(widget)
    assert [len(j.file_ids) for j in controller.jobs if j.kind == JobKind.THUMBNAILS] == [STRIP_MOST, STRIP_MOST]

    # The number on a button is the number it moves, drawn or not.
    button(widget, "Move these 2,000").click()
    assert actions(controller) == [("move", tuple(range(1, 2001)))]


def test_many_folders_are_drawn_a_page_at_a_time_with_the_rest_counted(qapp):
    widget, controller = page(qapp)
    groups = [((f"{2000 + n // 12}", f"{n % 12 + 1:02d}"), ("2025", "06"), [item(n * 10 + 1), item(n * 10 + 2)]) for n in range(GROUPS_MOST * 2 + 5)]
    widget.render(MismatchResult(view=view(*groups)))

    assert len(buttons(widget, "Move these 2")) == GROUPS_MOST
    said = f"Showing {GROUPS_MOST} of {len(groups)} folders. The other {GROUPS_MOST + 5} hold {2 * (GROUPS_MOST + 5)} photos."
    assert said in texts(widget) and f"Move all {2 * len(groups)}" in texts(widget)
    _press(widget, "Show more")
    assert len(buttons(widget, "Move these 2")) == 2 * GROUPS_MOST
    _press(widget, "Show more")
    assert len(buttons(widget, "Move these 2")) == len(groups) and not buttons(widget, "Show more")
    button(widget, f"Move all {2 * len(groups)}").click()
    assert len(actions(controller)[-1][1]) == 2 * len(groups)

    # Coming to the list again starts from the first page.
    widget.open_notice()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(buttons(widget, "Move these 2")) == GROUPS_MOST


def test_the_left_here_list_is_drawn_a_page_at_a_time(qapp):
    widget, _controller = page(qapp)
    left = [item(n, left=True) for n in range(1, LEFT_MOST * 2 + 11)]
    widget.render(MismatchResult(view=view(left=left)))
    widget.open_left()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(buttons(widget, "Mention it again")) == LEFT_MOST and f"Showing {LEFT_MOST} of {len(left)} photos." in texts(widget)
    _press(widget, "Show more")
    _press(widget, "Show more")
    assert len(buttons(widget, "Mention it again")) == len(left) and not buttons(widget, "Show more")


def test_a_finished_thumbnail_batch_touches_nothing_while_the_page_is_not_on_screen(qapp, monkeypatch):
    """Thumbnails are made in the background all the time; a hidden page must not look at its pictures for each batch."""
    from photoflow.exit_codes import ExitCode, RunStatus
    from photoflow.gui.engine import JobResult

    widget, controller = page(qapp)
    widget.render(MismatchResult(view=view((("2023", "03"), ("2025", "06"), [item(1), item(2)]))))
    calls = []
    monkeypatch.setattr(widget, "_fill_pictures", lambda: calls.append(1))
    batch = JobResult(Job(JobKind.THUMBNAILS, "*", limit=2, file_ids=(1, 2)), RunStatus.OK, ExitCode.OK)
    assert not widget.isVisible()
    controller.job_finished.emit(batch)
    assert calls == []
    widget.show()
    assert calls == [1], "coming on screen looks once, for what was made meanwhile"
    controller.job_finished.emit(batch)
    assert calls == [1, 1]
    widget.hide()
