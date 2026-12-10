"""Photo books and Photos speak plainly, and the Photos "To do" entry comes and goes.

The two screens are for someone at home: no word for how the app works inside
may reach them. The scan walks every widget on each screen (hidden ones too,
because they show in some state) and fails on a banned term.
"""
from __future__ import annotations

import json

import re
from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtWidgets import (
    QAbstractButton,
    QComboBox,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from photoflow.gui.export import ExportView
from test_export_view import _sample_state
from test_qt_layer import _browser_index, _placed_facts, _window_collecting_jobs, qapp

#: What must never appear in front of the person on these two screens.
BANNED = re.compile(r"export|variant|derived|manifest|\bsync|staging|catalog|dashboard|file id", re.IGNORECASE)


def _tree_texts(tree: QTreeWidget) -> list[str]:
    out: list[str] = []

    def walk(item: QTreeWidgetItem) -> None:
        out.append(item.text(0))
        out.append(item.toolTip(0))
        for i in range(item.childCount()):
            walk(item.child(i))

    for i in range(tree.topLevelItemCount()):
        walk(tree.topLevelItem(i))
    return out


def visible_strings(root: QWidget) -> list[str]:
    """Every string a widget under `root` can show: text, tooltips, placeholders, choices, tree rows."""
    out: list[str] = [root.windowTitle(), root.toolTip()]
    for widget in root.findChildren(QWidget):
        out.append(widget.toolTip())
        out.append(widget.windowTitle())
        if isinstance(widget, QLabel):
            out.append(widget.text())
        if isinstance(widget, QAbstractButton):
            out.append(widget.text())
        if isinstance(widget, QGroupBox):
            out.append(widget.title())
        if isinstance(widget, QLineEdit):
            out.append(widget.placeholderText())
        if isinstance(widget, QComboBox):
            out.extend(widget.itemText(i) for i in range(widget.count()))
        if isinstance(widget, QListWidget):
            out.extend(widget.item(i).text() for i in range(widget.count()))
        if isinstance(widget, QTreeWidget):
            out.extend(_tree_texts(widget))
    return [text for text in out if text]


def assert_plain(root: QWidget, where: str) -> None:
    offenders = sorted({text for text in visible_strings(root) if BANNED.search(re.sub(r"<[^>]+>", "", text))})
    assert not offenders, f"{where} shows words a person should not see: {offenders}"


def test_photo_books_shows_no_system_words_in_any_state(qapp, tmp_path):
    view = ExportView(None, None)
    view.show()
    # The folder the person chose is their own text, so the sample names it neutrally.
    base = replace(_sample_state(tmp_path), root=tmp_path / "Family books")
    view.render(base)
    view.change_button.click()
    assert_plain(view, "Photo books, with Change open")

    for state_name, extra in (
        ("writing", {"writing_target": "April 2026 to March 2027", "total_files": 10, "done_files": 3,
                     "current_file": "IMG_1.HEIC", "eta_text": "about 1 min left"}),
        ("done", {"done_message": "10 photos copied."}),
        ("empty", {}),
        ("folder_error", {"root_error": "The photo book folder cannot be used right now."}),
    ):
        view.render(replace(base, state=state_name, **extra))
        assert_plain(view, f"Photo books, {state_name}")
    view.request_stop()
    assert_plain(view, "Photo books, stopping")


def test_the_photo_books_page_is_one_dropdown_and_one_main_button(qapp, tmp_path):
    view = ExportView(None, None)
    view.show()
    view.render(_sample_state(tmp_path))
    qapp.processEvents()
    main = [b for b in view.page_normal.findChildren(QAbstractButton)
            if b.isVisibleTo(view.page_normal) and b.property("variant") == "primary"]
    assert [b.text() for b in main] == ["Make the photo book folder"]
    combos = [c for c in view.page_normal.findChildren(QComboBox) if c.isVisibleTo(view.page_normal)]
    assert len(combos) == 1
    assert not view.change_panel.isVisibleTo(view.page_normal), "the other choices stay behind Change"


def test_photos_shows_plain_words_and_events_without_ai(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6, with_pictures=6)
        tab.render(replace(index, queue_counts={"dates": 5, "variants": 3, "duplicates": 2, "missing": 1}),
                   start_pass=False)
        window.show()
        qapp.processEvents()
        assert_plain(tab, "Photos")
        assert_plain(window.subnav, "Photos sub-navigation")
        assert list(window.subnav_buttons) == ["browser", "suggestions"], "Events needs no AI"
        assert window.subnav.isVisible()

        for mode in ("dates", "variants", "duplicates", "missing"):
            tab.open_queue(mode)
            tab.render(replace(index, queue_counts=tab._queue_counts, filter=tab.filter), start_pass=False)
            assert_plain(tab, f"Photos, {mode} queue")

        tab.inspector.show_facts(_placed_facts(), 5)
        assert_plain(tab.inspector, "the photo panel")
        tab.inspector.details_button.click()
        assert_plain(tab.inspector, "the photo panel with details")
    finally:
        window.close()


def test_photos_with_ai_on_keeps_people_and_suggestions_but_never_the_health_page(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window.ai_enabled = True
        window._select_tab("browser")
        assert "dashboard" not in window.subnav_buttons
        assert "suggestions" in window.subnav_buttons
        window.ai_enabled = False
        window._select_tab("browser")
        assert "suggestions" in window.subnav_buttons and "dashboard" not in window.subnav_buttons
    finally:
        window.close()


def _todo_rows(tab) -> list[str]:
    return [tab.tree.topLevelItem(i).text(0) for i in range(tab.tree.topLevelItemCount())
            if tab.tree.topLevelItem(i).text(0).startswith("To do")]


def test_the_to_do_entry_appears_only_when_something_waits(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6)

        tab.render(replace(index, queue_counts={"dates": 0, "variants": 0, "duplicates": 0, "missing": 0}),
                   start_pass=False)
        assert _todo_rows(tab) == [], "nothing waits, so there is no To do entry"
        texts = _tree_texts(tab.tree)
        assert not any("Needs you" in t or "Looks the same" in t for t in texts)

        tab.render(replace(index, queue_counts={"dates": 5, "variants": 3, "duplicates": 0, "missing": 1}),
                   start_pass=False)
        assert _todo_rows(tab) == ["To do (6)"], "copies to clean up are not a to-do: they have their own entry"
        assert "Duplicates (3)" in _tree_texts(tab.tree)

        tab.render(replace(index, queue_counts={"dates": 0, "variants": 0, "duplicates": 0, "missing": 0}),
                   start_pass=False)
        assert _todo_rows(tab) == [], "and it goes away when the last thing is done"
    finally:
        window.close()


def test_clicking_to_do_opens_the_first_thing_waiting_and_switches_between_them(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6)
        counts = {"dates": 2, "variants": 3, "duplicates": 0, "missing": 1}
        tab.render(replace(index, queue_counts=counts), start_pass=False)
        item = next(tab.tree.topLevelItem(i) for i in range(tab.tree.topLevelItemCount())
                    if tab.tree.topLevelItem(i).text(0).startswith("To do"))
        tab._tree_clicked(item, 0)
        assert tab._queue_mode == "dates"
        tab.render(replace(index, queue_counts=counts, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        switch = [b.text() for b in tab.review_host.findChildren(QAbstractButton) if b.isVisibleTo(tab.review_host)]
        assert "Needs a date (2)" in switch and "Changed or removed (1)" in switch
        assert "Look-alikes (3)" not in switch, "the copies are under Duplicates, not To do"
    finally:
        window.close()


def test_the_needs_a_date_card_says_how_many_and_offers_use_this_date(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        candidates = '[{"source":"exif","key":"DateTimeOriginal","value":"2026-11-01T00:00:00"}]'
        item = replace(index.items[0], needs_review=True, review_reason="no_evidence", candidates_json=candidates)
        tab.open_queue("dates")
        tab.render(replace(index, items=(item,), matched=1, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        texts = [w.text() for w in tab.review_host.findChildren(QLabel) if w.isVisibleTo(tab.review_host)]
        buttons = [w.text() for w in tab.review_host.findChildren(QAbstractButton) if w.isVisibleTo(tab.review_host)]
        assert any("1 photo needs a date" in t for t in texts)
        assert "Use Nov 1, 2026" in buttons
        assert not any("Sync" in b or "organize" in b for b in buttons), "no button that cannot help a photo that needs a date"
        assert not any("Downloads" in t for t in texts)
    finally:
        window.close()


def test_the_check_this_date_card_shows_each_distinct_time_once_and_no_download_date(qapp, tmp_path):
    window, _submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        # Three EXIF fields and the iCloud date are one moment (written as UTC, "Z"); the
        # file's modification time is the day it was downloaded.
        candidates = json.dumps([
            {"source": "exif", "key": "DateTimeOriginal", "value": "2025-06-10T12:00:00+00:00"},
            {"source": "exif", "key": "CreateDate", "value": "2025-06-10T12:00:00+00:00"},
            {"source": "exif", "key": "DateTime", "value": "2025-06-10T12:00:00+00:00"},
            {"source": "icloud_asset_date", "key": "asset_date", "value": "2025-06-10T07:00:00-05:00"},
            {"source": "exif", "key": "Other", "value": "2025-06-10T09:30:00+00:00"},
            {"source": "filesystem", "key": "mtime", "value": "2026-11-28T09:00:00"},
        ])
        item = replace(index.items[0], needs_review=True, review_reason="ambiguous", candidates_json=candidates)
        tab.open_queue("dates")
        tab.render(replace(index, items=(item,), matched=1, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        buttons = [w.text() for w in tab.review_host.findChildren(QAbstractButton) if w.isVisibleTo(tab.review_host)]
        uses = [b for b in buttons if b.startswith("Use ") and "camera date" not in b]
        assert len(uses) == 2 and len(set(uses)) == 2, uses
        assert not any("Nov 28, 2026" in b for b in buttons)
        assert "Mark as screenshot and use the file date" in buttons and "Another date…" in buttons
    finally:
        window.close()


def test_two_different_moments_that_read_alike_stay_apart_and_say_their_offset(qapp, tmp_path):
    window, _submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        # The clocks went back in Chicago on 2025-11-02: 1:30 AM happened twice, an hour apart.
        # The index zone is America/Chicago, so both read "Nov 2, 2025, 1:30 AM".
        candidates = json.dumps([
            {"source": "exif", "key": "DateTimeOriginal", "value": "2025-11-02T01:30:00-05:00"},
            {"source": "icloud_asset_date", "key": "asset_date", "value": "2025-11-02T07:30:00+00:00"},
            {"source": "exif", "key": "CreateDate", "value": "2025-11-02T01:30:00-05:00"},
        ])
        item = replace(index.items[0], needs_review=True, review_reason="ambiguous", candidates_json=candidates)
        tab.open_queue("dates")
        tab.render(replace(index, items=(item,), matched=1, timezone="America/Chicago", filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        buttons = [w.text() for w in tab.review_host.findChildren(QAbstractButton) if w.isVisibleTo(tab.review_host)]
        uses = [b for b in buttons if b.startswith("Use ") and "camera date" not in b]
        assert len(uses) == 2, uses
        assert any("-05:00" in b for b in uses) and any("+00:00" in b for b in uses), uses
    finally:
        window.close()


def test_setting_extra_copies_aside_takes_one_click_because_nothing_is_deleted(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        first = replace(index.items[0], placed=True, duplicate=True)
        second = replace(index.items[1], placed=True, duplicate=True, sha256=first.sha256)
        tab.open_queue("duplicates")
        tab.render(replace(index, items=(replace(first, members=(second,)),), filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        buttons = tab.review_host.findChildren(QAbstractButton)
        assert not any(b.text() == "Confirm set aside" for b in buttons)
    finally:
        window.close()


def test_every_route_to_an_ai_page_lands_on_photos_while_ai_is_off(qapp, tmp_path):
    """Home's "Look" button goes through the same navigation signal as everything else."""
    window, _ = _window_collecting_jobs(qapp)
    try:
        assert not window.ai_enabled
        for key in ("people", "compare"):
            window.home.navigate.emit(key)
            qapp.processEvents()
            assert window.tabs.currentWidget().widget() is window.tab_widgets["browser"], key
            assert window.navigation["Photos"].isChecked()
        window.home.navigate.emit("home")
        window.ai_enabled = True
        window.home.navigate.emit("suggestions")
        assert window.tabs.currentWidget().widget() is window.tab_widgets["suggestions"]
    finally:
        window.close()
