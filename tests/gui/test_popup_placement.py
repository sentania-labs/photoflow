"""A panel the code opens by hand stays wholly on the screen it was opened on.

The Photos page's Filter panel used to open with its left edge on the button's
left edge. On a maximised window the button is at the far right, so most of the
panel was past the edge of the screen.
"""
import time

import pytest

pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtCore import QPoint, QRect, QSize
from PySide6.QtWidgets import QScrollArea

from photoflow.gui import popup
from photoflow.gui.popup import place_popup
from test_qt_layer import _browser_index, _window_collecting_jobs, qapp  # noqa: F401


def _inside(inner: QRect, outer: QRect) -> bool:
    return (
        inner.left() >= outer.left()
        and inner.top() >= outer.top()
        and inner.right() <= outer.right()
        and inner.bottom() <= outer.bottom()
    )


# -- the rule, with plain rectangles ------------------------------------------------


def test_a_popup_with_room_opens_under_the_left_edge_of_its_button():
    spot = place_popup(QSize(300, 200), QRect(100, 50, 80, 30), QRect(0, 0, 1000, 700))
    assert spot == QRect(100, 80, 300, 200)


def test_a_popup_with_no_room_on_the_right_opens_leftwards_from_the_buttons_right_edge():
    button = QRect(1800, 20, 80, 30)
    spot = place_popup(QSize(500, 300), button, QRect(0, 0, 1920, 1040))
    assert spot.right() == button.right()
    assert spot.left() == 1800 + 80 - 500


def test_a_popup_with_no_room_below_opens_above_its_button():
    button = QRect(100, 650, 80, 30)
    spot = place_popup(QSize(300, 200), button, QRect(0, 0, 1000, 700))
    assert spot.bottom() < button.top()


def test_a_popup_that_fits_neither_side_is_kept_inside_the_screen():
    spot = place_popup(QSize(300, 600), QRect(100, 300, 80, 30), QRect(0, 0, 1000, 700))
    assert _inside(spot, QRect(0, 0, 1000, 700))


def test_a_popup_bigger_than_the_screen_is_cut_down_to_the_screen():
    screen = QRect(0, 0, 480, 360)
    spot = place_popup(QSize(900, 800), QRect(400, 10, 70, 24), screen)
    assert spot == screen


@pytest.mark.parametrize("screen", [QRect(0, 0, 1366, 728), QRect(1920, 0, 1280, 960), QRect(-1280, 120, 1280, 960)])
def test_the_rule_holds_on_a_screen_that_is_not_at_the_origin(screen):
    # A button hard against each corner of the screen, as a maximised window puts it.
    for x in (screen.left(), screen.right() - 79):
        for y in (screen.top(), screen.bottom() - 29):
            spot = place_popup(QSize(520, 420), QRect(x, y, 80, 30), screen)
            assert _inside(spot, screen), (screen, x, y, spot)


# -- the real Photos page ------------------------------------------------------------


def _photos_tab(qapp, tmp_path):  # noqa: F811
    window, _ = _window_collecting_jobs(qapp)
    window._select_tab("browser")
    tab = window.tab_widgets["browser"]
    index, _ = _browser_index(tmp_path, 6, with_pictures=6)
    tab.render(index, start_pass=False)
    return window, tab


def _fill_the_screen(window, qapp):  # noqa: F811
    """What maximising does: the window takes the whole usable screen."""
    room = qapp.primaryScreen().availableGeometry()
    window.setGeometry(room)
    window.show()
    qapp.processEvents()
    return room


def test_the_filter_panel_is_wholly_on_screen_when_the_window_fills_it(qapp, tmp_path):  # noqa: F811
    window, tab = _photos_tab(qapp, tmp_path)
    try:
        room = _fill_the_screen(window, qapp)
        button = tab.filters.filter_button
        centre = button.mapToGlobal(button.rect().center())
        # The button is at the far right, which is what made the panel run off the screen.
        assert centre.x() > room.left() + room.width() * 2 // 3
        button.click()
        panel = tab.filters.filter_dialog
        assert panel.isVisible()
        assert _inside(panel.frameGeometry(), room), (panel.frameGeometry(), room)
        # Opened leftwards: its right edge is the button's right edge, or the screen's
        # when the window is wider than the screen and the button itself is past it.
        button_right = button.mapToGlobal(QPoint(button.width() - 1, 0)).x()
        assert panel.frameGeometry().right() == min(button_right, room.right())
        # With room to spare nothing is hidden behind a scroll bar: it is as big as its contents.
        area = panel.findChild(QScrollArea)
        assert area.verticalScrollBar().maximum() == 0 and area.horizontalScrollBar().maximum() == 0
        assert panel.frameGeometry().size().expandedTo(area.widget().sizeHint()) == panel.frameGeometry().size()
        panel.close()
    finally:
        window.close()


def test_the_filter_panel_scrolls_instead_of_clipping_on_a_very_small_screen(qapp, tmp_path, monkeypatch):  # noqa: F811
    window, tab = _photos_tab(qapp, tmp_path)
    try:
        room = _fill_the_screen(window, qapp)
        small = QRect(room.left(), room.top(), 420, 300)
        monkeypatch.setattr(popup, "screen_room_for", lambda widget: small)
        tab.filters.filter_button.click()
        panel = tab.filters.filter_dialog
        assert panel.isVisible()
        assert _inside(panel.frameGeometry(), small), (panel.frameGeometry(), small)
        area = panel.findChild(QScrollArea)
        assert area.verticalScrollBar().maximum() > 0 or area.horizontalScrollBar().maximum() > 0
        # Everything in it can still be reached: Done is at the end of the scrolled content.
        done = next(b for b in panel.findChildren(type(tab.filters.clear_button)) if b.text() == "Done")
        area.ensureWidgetVisible(done)
        assert area.viewport().rect().contains(done.mapTo(area.viewport(), done.rect().center()))
        panel.close()
    finally:
        window.close()


def test_the_filter_panel_uses_the_screen_the_button_is_on_not_the_first_one(qapp, tmp_path, monkeypatch):  # noqa: F811
    window, tab = _photos_tab(qapp, tmp_path)
    try:
        room = _fill_the_screen(window, qapp)
        asked: list = []
        # Pretend the window sits on a second monitor to the right of the first.
        second = QRect(room.right() + 1, room.top(), room.width(), room.height())

        def second_screen(widget):
            asked.append(widget)
            return second

        monkeypatch.setattr(popup, "screen_room_for", second_screen)
        button = tab.filters.filter_button
        real_map = button.mapToGlobal
        monkeypatch.setattr(button, "mapToGlobal", lambda point: real_map(point) + QPoint(second.left(), 0))
        button.click()
        panel = tab.filters.filter_dialog
        assert asked and asked[0] is button
        assert _inside(panel.frameGeometry(), second), (panel.frameGeometry(), second)
        panel.close()
    finally:
        window.close()


# -- the other pop-ups the app opens, which Qt itself keeps on screen ----------------


def test_the_people_more_menu_opens_wholly_on_screen_at_the_far_right(qapp):  # noqa: F811
    from PySide6.QtCore import QTimer

    window, _ = _window_collecting_jobs(qapp)
    try:
        window._ai_enabled_changed(True)  # the People page only exists with face finding on
        window._select_tab("people")
        page = window.tab_widgets["people"]
        room = _fill_the_screen(window, qapp)
        assert page.more_button.isVisible()
        seen: list[QRect] = []

        def look():
            seen.append(page.menu.frameGeometry())
            page.menu.close()

        QTimer.singleShot(200, look)
        page.more_button.showMenu()
        for _ in range(60):
            qapp.processEvents()
            if seen:
                break
            time.sleep(0.01)
        assert seen, "the menu never opened"
        assert _inside(seen[0], room), (seen[0], room)
    finally:
        window.close()


def test_the_photo_grid_menu_opens_wholly_on_screen_at_the_bottom_right(qapp, tmp_path):  # noqa: F811
    from PySide6.QtCore import QTimer

    window, tab = _photos_tab(qapp, tmp_path)
    try:
        room = _fill_the_screen(window, qapp)
        tab.grid.select_index(0)
        seen: list[QRect] = []

        def look():
            seen.append(tab._context_menu.frameGeometry())
            tab._context_menu.close()

        # Ask for the menu at the grid's bottom right corner, where it has least room.
        viewport = tab.grid.viewport()
        corner = QPoint(viewport.width() - 2, viewport.height() - 2)
        QTimer.singleShot(200, look)
        tab._selection_menu(corner)
        for _ in range(60):
            qapp.processEvents()
            if seen:
                break
            time.sleep(0.01)
        assert seen, "the menu never opened"
        assert _inside(seen[0], room), (seen[0], room)
    finally:
        window.close()
