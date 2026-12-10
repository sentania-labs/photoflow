"""The three library screens in the window: Remove and Removed, the Duplicates workspace, and Your videos.

The window runs offscreen with a stand-in for the worker that only collects
the jobs it is given, so every test asserts what a click asks the worker to
do and what the screen says when the worker answers. Synthetic items only.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QDialog, QFileDialog, QLabel, QPushButton

from photoflow.batch import ACTION_CONSOLIDATE
from photoflow.browser import STATE_SET_ASIDE, BrowserFilter, BrowserIndex
from photoflow.catalog import ALBUM_KIND_USER, AlbumRow
from photoflow.duplicates import HOW_KEEP_ALL, HOW_NOT_SAME, KIND_EXACT, KIND_LOOKALIKE, build_duplicates
from photoflow.gui import home_status, library_model
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.library_model import (
    DELETE,
    DISMISS,
    MOVE,
    PUT_BACK,
    REMOVE,
    RESTORE,
    SEEN,
    RemovedRequest,
    RemovedResult,
    VideosRequest,
    VideosResult,
)
from photoflow.gui.tabs import removed as removed_ui
from photoflow.remove import Coverage, RemovedGroup, RemovedView
from test_home_plain import NOW
from test_qt_layer import _browser_index, _dashboard, _finished, _window_collecting_jobs, qapp  # noqa: F401
from test_settings import _delete_windows_after_each_test, _sample_config, _window  # noqa: F401


def answer(monkeypatch, *, accept: bool = True, act=None) -> list:
    """Answer every dialog the page asks: record it, optionally act on it, accept or cancel."""
    asked: list = []

    def ask(dialog) -> int:
        asked.append(dialog)
        if act is not None:
            act(dialog)
            return dialog.result() if dialog.result() else QDialog.DialogCode.Accepted
        return QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected

    monkeypatch.setattr(removed_ui, "ask", ask)
    return asked


def placed_index(tmp_path, count: int = 6, **changes):
    index, _cache = _browser_index(tmp_path, count, with_pictures=min(count, 2))
    items = tuple(replace(item, placed=True, needs_review=False, duplicate=False, video=False, byte_size=1_000_000) for item in index.items)
    return replace(index, items=items, **changes)


def browser(qapp):
    window, submitted = _window_collecting_jobs(qapp)
    window._select_tab("browser")
    return window, submitted, window.tab_widgets["browser"]


def last(submitted, kind: str) -> Job:
    return next(job for job in reversed(submitted) if job.kind == kind)


def removed_result(*groups: RemovedGroup, coverage=None, **extra) -> RemovedResult:
    view = RemovedView(
        groups=tuple(groups), files=sum(len(g.file_ids) for g in groups), bytes=sum(g.bytes for g in groups),
        folder="C:/Pictures/Library/set-aside",
    )
    return RemovedResult(view=view, coverage=coverage or {}, **extra)


def group(ref_id: int, ids: tuple[int, ...], label: str = "3 photos: Screenshots, 2025", kind: str = "removal") -> RemovedGroup:
    return RemovedGroup(kind=kind, id=ref_id, label=label, when="2026-12-09T15:00:00+00:00", who="owner", file_ids=ids, bytes=1_000_000 * len(ids))


# ----------------------------------------------------------------------
# Remove
# ----------------------------------------------------------------------


def test_a_small_removal_is_one_click_and_the_notice_offers_to_put_it_back(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    asked = answer(monkeypatch)
    try:
        index = placed_index(tmp_path)
        tab.render(index, start_pass=False)
        window.show()
        tab.select_ids([index.items[0].file_id, index.items[1].file_id])
        qapp.processEvents()
        assert tab.selection_tools.isVisible() and tab.selection_remove.isVisibleTo(tab) and tab.selection_remove.isEnabled()
        assert tab.selection_remove.text() == "Remove…" and tab.selection_count.text() == "2 selected"

        tab.selection_remove.click()

        assert asked == [], "two plain photos go to Removed without a question: one click puts them back"
        job = last(submitted, JobKind.REMOVED_ACTION)
        assert job.removed.action == REMOVE and job.removed.ids == (index.items[0].file_id, index.items[1].file_id)
        assert job.removed.label == "2 photos" and job.label == "Remove 2 photos"
        assert tab.selected_ids() == ()

        result = removed_result(group(4, job.removed.ids), action=REMOVE, done=2, removal_ref="r4")
        window.controller.job_finished.emit(_finished(job, result))
        qapp.processEvents()
        assert tab.removal_notice.isVisible() and tab.removal_text.text() == "2 photos moved to Removed."
        assert last(submitted, JobKind.BROWSER) is not None, "the grid is read again"

        tab.removal_undo.click()
        undo = last(submitted, JobKind.REMOVED_ACTION)
        assert undo.removed == RemovedRequest(RESTORE, group="r4") and not tab.removal_notice.isVisible()
    finally:
        window.close()


def test_the_delete_key_and_the_menu_remove_too_and_a_photo_waiting_for_a_date_is_not_offered(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    answer(monkeypatch)
    try:
        index = placed_index(tmp_path)
        waiting = replace(index.items[2], placed=False)
        index = replace(index, items=(*index.items[:2], waiting, *index.items[3:]))
        tab.render(index, start_pass=False)
        window.show()
        tab.select_ids([waiting.file_id])
        qapp.processEvents()
        assert not tab.selection_remove.isEnabled(), "nothing in the selection is in the folders yet"
        tab.remove_selected()
        assert not any(job.kind == JobKind.REMOVED_ACTION for job in submitted)
        assert "waiting for a date" in tab.notice.text()

        tab.select_ids([index.items[0].file_id, waiting.file_id])
        tab.grid.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier))
        job = last(submitted, JobKind.REMOVED_ACTION)
        assert job.removed.ids == (index.items[0].file_id,), "only the photo that is in the folders"
        assert "1 photo still waiting for a date left alone" in tab.notice.text()
    finally:
        window.close()


def test_a_large_or_notable_removal_asks_first_and_cancel_removes_nothing(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    try:
        index = placed_index(tmp_path, 30)
        album = AlbumRow(id=7, name="Lake trip", kind=ALBUM_KIND_USER, created_at="2026-01-01T00:00:00+00:00")
        items = (replace(index.items[0], albums=((7, "Lake trip"),)), replace(index.items[1], confidence="low"), *index.items[2:])
        index = replace(index, items=items, albums=(album,), filter=BrowserFilter(kind="screenshot", year="2026"))
        tab.filter = index.filter
        tab.render(index, start_pass=False)
        window.show()
        qapp.processEvents()
        # With a filter on and nothing selected, the row offers the whole filtered set.
        assert tab.selection_tools.isVisible() and tab.selection_all.isVisible() and tab.selection_all.text() == "Select all 30"
        assert not tab.selection_remove.isVisible()
        tab.selection_all.click()
        qapp.processEvents()
        assert len(tab.selected_ids()) == 30 and not tab.selection_all.isVisible()

        asked = answer(monkeypatch, accept=False)
        tab.selection_remove.click()
        [dialog] = asked
        assert dialog.title.text() == "Remove 30 photos?"
        body = dialog.body.text()
        assert "They go to Removed" in body and "1 of these is only a guess" in body and "1 is in an album and will leave it" in body
        assert "iCloud is not touched" in body and dialog.action_button.text() == "Remove 30"
        assert dialog.cancel_button.isDefault() and not dialog.action_button.isDefault()
        assert not any(job.kind == JobKind.REMOVED_ACTION for job in submitted), "Cancel removed nothing"
        assert len(tab.selected_ids()) == 30

        answer(monkeypatch, accept=True)
        tab.selection_remove.click()
        job = last(submitted, JobKind.REMOVED_ACTION)
        assert len(job.removed.ids) == 30 and job.removed.label.startswith("30 photos: ")
    finally:
        window.close()


def test_the_words_for_a_removal() -> None:
    assert library_model.remove_confirmation(20) is None and library_model.remove_confirmation(1) is None
    title, body, button = library_model.remove_confirmation(21)
    assert (title, button) == ("Remove 21 photos?", "Remove 21") and "put them back any time" in body
    title, body, button = library_model.remove_confirmation(1, in_book=1)
    assert title == "Remove 1 photo?" and "It goes to Removed" in body and "1 is in a photo book year" in body
    refused = removed_result(action=REMOVE, done=0, refused=((5, "not in your folders yet"),))
    assert library_model.removed_words(refused) == "Nothing was removed. 1 photo could not be changed: not in your folders yet."
    assert library_model.removed_words(removed_result(action=RESTORE, done=3, gone=1)) == (
        "3 photos put back. 1 file was no longer in the Removed folder."
    )
    assert library_model.removed_words(removed_result(action=DELETE, done=2, recycled=2)) == "2 photos deleted. They are in the Recycle Bin."
    assert library_model.size_words(340 * 1024) == "340 KB" and library_model.size_words(int(1.25 * 1024**3)) == "1.2 GB"


# ----------------------------------------------------------------------
# Removed
# ----------------------------------------------------------------------


def open_removed(qapp, tmp_path, submitted, tab, result, count: int = 4):
    index = placed_index(tmp_path, count)
    removed_items = tuple(replace(item, placed=False, set_aside=True) for item in index.items)
    tab.render(replace(index, items=(), total=0, matched=0, removed=count, removed_bytes=count * 1_000_000), start_pass=False)
    entry = next(tab.tree.topLevelItem(i) for i in range(tab.tree.topLevelItemCount()) if tab.tree.topLevelItem(i).text(0).startswith("Removed"))
    assert entry.text(0) == f"Removed ({count})"
    tab._tree_clicked(entry, 0)
    assert tab.filter == BrowserFilter(state=STATE_SET_ASIDE)
    listing = last(submitted, JobKind.REMOVED_LIST)
    tab.render(BrowserIndex(removed_items, "UTC", index.thumbnails_root, filter=tab.filter, removed=count), start_pass=False)
    tab._on_job_finished(_finished(listing, result))
    return removed_items


def test_the_removed_entry_lists_each_removal_with_put_back_and_delete(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    try:
        result = removed_result(group(4, (1, 2, 3)), group(2, (4,), "1 extra copy of IMG_0003.JPG", kind="consolidation"))
        window.show()
        open_removed(qapp, tmp_path, submitted, tab, result)
        qapp.processEvents()
        page = tab.removed_page
        assert tab.pages.currentWidget() is page
        assert page.summary.text().startswith("4 photos, 3.8 MB.") and "never empties this on its own" in page.summary.text()
        texts = [label.text() for label in page.host.findChildren(QLabel)]
        assert "3 photos: Screenshots, 2025" in texts and "1 extra copy of IMG_0003.JPG" in texts
        assert "Removed Dec 9, 2026 · 3 photos · 2.9 MB" in texts and "Extra copies, removed Dec 9, 2026 · 1 photo · 977 KB" in texts
        assert not tab.selection_tools.isVisible(), "the grid's row has no place in Removed"

        page.findChild(QPushButton, "put-back-r4").click()
        job = last(submitted, JobKind.REMOVED_ACTION)
        assert job.removed == RemovedRequest(RESTORE, group="r4")
        after = removed_result(group(2, (4,), "1 extra copy of IMG_0003.JPG", kind="consolidation"), action=RESTORE, done=3)
        window.controller.job_finished.emit(_finished(job, after))
        qapp.processEvents()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert page.status.text() == "3 photos put back." and page.findChild(QPushButton, "put-back-r4") is None

        page.restore_all.click()
        assert last(submitted, JobKind.REMOVED_ACTION).removed == RemovedRequest(RESTORE, everything=True)

        # Leaving Removed for the photos puts the grid back.
        tab._tree_clicked(tab.tree.topLevelItem(0), 0)
        assert not tab._removed_open and tab.filter == BrowserFilter()
    finally:
        window.close()


def test_delete_forever_names_the_only_copies_defaults_to_cancel_and_can_spare_them(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    try:
        coverage = {"r4": Coverage(in_icloud=(1,), elsewhere=(2,), only_copy=(3,)), "": Coverage(in_icloud=(1,), elsewhere=(2,), only_copy=(3,))}
        open_removed(qapp, tmp_path, submitted, tab, removed_result(group(4, (1, 2, 3)), coverage=coverage), count=3)
        page = tab.removed_page
        before = sum(1 for job in submitted if job.kind == JobKind.REMOVED_ACTION)

        asked = answer(monkeypatch, accept=False)
        page.findChild(QPushButton, "delete-r4").click()
        [dialog] = asked
        assert dialog.title.text() == "Delete 3 photos forever? (2.9 MB)"
        body = dialog.body.text()
        assert body.startswith("1 of these exists nowhere else that PhotoFlow knows of. Deleting it deletes the only copy.")
        assert "1 is still in iCloud." in body and "1 has another copy" in body and "PhotoFlow will not download them again." in body
        assert dialog.cancel_button.isDefault() and not dialog.delete_button.isDefault() and not dialog.delete_button.autoDefault()
        assert dialog.but_only_button.text() == "Delete all but those 1" and dialog.delete_button.text() == "Delete 3 forever"
        assert sum(1 for job in submitted if job.kind == JobKind.REMOVED_ACTION) == before, "Cancel deleted nothing"

        answer(monkeypatch, act=lambda d: d.but_only_button.click())
        page.findChild(QPushButton, "delete-r4").click()
        assert last(submitted, JobKind.REMOVED_ACTION).removed == RemovedRequest(DELETE, ids=(1, 2))

        page._busy = False
        answer(monkeypatch, act=lambda d: d.delete_button.click())
        page.empty_button.click()
        assert last(submitted, JobKind.REMOVED_ACTION).removed == RemovedRequest(DELETE, ids=(1, 2, 3))
    finally:
        window.close()


def test_the_delete_question_says_recycle_bin_only_where_there_is_one() -> None:
    title, body, only = library_model.delete_confirmation(2, 2_000_000, Coverage(in_icloud=(1, 2)), recycle=True)
    assert only == 0 and "Windows Recycle Bin" in body and "cannot be undone" not in body
    _title, body, _only = library_model.delete_confirmation(2, 2_000_000, Coverage(in_icloud=(1, 2)), recycle=False)
    assert "This cannot be undone." in body and "Recycle Bin" not in body
    _title, body, only = library_model.delete_confirmation(2, 2_000_000, None, recycle=False)
    assert only == 0 and "could not check where else these exist" in body


# ----------------------------------------------------------------------
# Duplicates
# ----------------------------------------------------------------------


def duplicate_index(tmp_path, tab):
    """Two sets of exact copies (four files) and one plain photo."""
    index = placed_index(tmp_path, 5)
    a1, a2, b1, b2, plain = index.items
    a2 = replace(a2, sha256=a1.sha256, account="work")
    b2 = replace(b2, sha256=b1.sha256, albums=((7, "Lake trip"),))
    items = (replace(a1, members=(a2,), copies=2), replace(b1, members=(b2,), copies=2), plain)
    counts = {"dates": 0, "variants": 0, "duplicates": 2, "missing": 0}
    return replace(index, items=items, queue_counts=counts, filter=tab.filter), (a1, a2, b1, b2)


def test_duplicates_has_its_own_entry_with_totals_and_one_approval_for_every_exact_copy(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    try:
        index, (a1, a2, b1, b2) = duplicate_index(tmp_path, tab)
        tab.render(index, start_pass=False)
        entry = next(tab.tree.topLevelItem(i) for i in range(tab.tree.topLevelItemCount()) if tab.tree.topLevelItem(i).text(0).startswith("Duplicates"))
        assert entry.text(0) == "Duplicates (2)"
        assert not any(tab.tree.topLevelItem(i).text(0).startswith("To do") for i in range(tab.tree.topLevelItemCount()))
        tab._tree_clicked(entry, 0)
        assert tab._queue_mode == "duplicates"
        tab.render(replace(index, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        assert tab.pages.currentWidget() is tab.review_scroll and tab.summary.text() == "Duplicates: Exact copies"
        assert tab.duplicates_total.text() == "2 extra exact copies. Removing the extras frees about 1.9 MB."
        assert tab.remove_exact_button.text() == "Remove all 2 extra exact copies (1.9 MB)"
        shown = [label.text() for label in tab.review_host.findChildren(QLabel)]
        assert "Identical files: the same photo, byte for byte · frees 977 KB" in shown
        assert "From: personal  |  work" in shown and "Albums: none  |  Lake trip" in shown

        asked = answer(monkeypatch, accept=False)
        tab.remove_exact_button.click()
        assert asked[0].title.text() == "Remove 2 extra copies?" and "stays in every album the others were in" in asked[0].body.text()
        assert not any(job.kind == JobKind.BATCH for job in submitted)
        answer(monkeypatch)
        tab.remove_exact_button.click()
        job = last(submitted, JobKind.BATCH)
        assert job.batch.action == ACTION_CONSOLIDATE and set(job.batch.file_ids) == {a1.file_id, b1.file_id}
    finally:
        window.close()


def test_a_card_can_be_compared_side_by_side_and_left_alone(qapp, tmp_path, monkeypatch) -> None:
    window, submitted, tab = browser(qapp)
    try:
        tab.open_queue("duplicates")
        index, (a1, a2, b1, b2) = duplicate_index(tmp_path, tab)
        tab.render(index, start_pass=False)
        window.show()
        qapp.processEvents()
        compare = [b for b in tab.review_host.findChildren(QPushButton) if b.text() == "Compare…"]
        leave = [b for b in tab.review_host.findChildren(QPushButton) if b.text() == "Keep all"]
        assert len(compare) == 2 and len(leave) == 2

        # Compare: the dialog shows what differs; keeping the right one removes the rest.
        seen = []

        def keep_right(dialog):
            seen.append(dialog)
            dialog.keep_right.click()

        answer(monkeypatch, act=keep_right)
        compare[0].click()
        [dialog] = seen
        assert dialog.group.kind == KIND_EXACT and dialog.windowTitle() == "Compare"
        assert dialog.dismiss_button.text() == "Keep all of them" and not dialog.previous_button.isVisibleTo(dialog)
        facts = [label.text() for label in dialog.table_host.findChildren(QLabel)]
        assert "From" in facts and "personal" in facts and "work" in facts
        job = last(submitted, JobKind.CONSOLIDATE)
        assert job.file_id == a2.file_id and job.value == "d" + a1.sha256

        # "Keep all": nothing moves, the group is recorded as left alone.
        tab._pending_card = None
        tab._render_queue()
        leave = [b for b in tab.review_host.findChildren(QPushButton) if b.text() == "Keep all"]
        leave[1].click()
        job = last(submitted, JobKind.REMOVED_ACTION)
        assert job.removed.action == DISMISS and job.removed.kind == KIND_EXACT and job.removed.how == HOW_KEEP_ALL
        assert set(job.removed.ids) == {b1.file_id, b2.file_id}
        assert tab.notice.text() == "PhotoFlow will not suggest those again."
    finally:
        window.close()


def test_the_compare_dialog_steps_through_the_others_and_answers_by_key(qapp, tmp_path) -> None:
    index = placed_index(tmp_path, 3)
    first, second, third = (
        replace(item, variant_group=5, variant_keeper=n == 0, width=4000 >> n, height=3000 >> n) for n, item in enumerate(index.items)
    )
    [found] = build_duplicates([first, second, third]).lookalike
    dialog = removed_ui.CompareCopiesDialog(found, lambda item, size: QLabel(item.name))
    dialog.show()
    qapp.processEvents()
    assert dialog.position.text() == "Comparing with copy 1 of 2" and dialog.other.file_id == second.file_id
    assert dialog.dismiss_button.text() == "Not the same photo"
    dialog.step(1)
    assert dialog.other.file_id == third.file_id and dialog.position.text() == "Comparing with copy 2 of 2"
    dialog.step(1)
    assert dialog.other.file_id == second.file_id
    sizes = [label.text() for label in dialog.table_host.findChildren(QLabel)]
    assert "Size" in sizes and "4000 x 3000" in sizes and "2000 x 1500" in sizes
    dialog._dismiss()
    assert dialog.decision == ("dismiss", HOW_NOT_SAME)
    again = removed_ui.CompareCopiesDialog(found, lambda item, size: QLabel(item.name))
    again._keep(0)
    assert again.decision == ("keep", first.file_id)
    blocked = removed_ui.CompareCopiesDialog(replace(found, blocked=True), lambda item, size: QLabel(item.name))
    blocked._keep(0)
    assert blocked.decision is None and not blocked.keep_left.isEnabled()


# ----------------------------------------------------------------------
# Your videos
# ----------------------------------------------------------------------


def settings(qapp, tmp_path, **changes):
    config = replace(_sample_config(tmp_path), **changes)
    window, config_file = _window(qapp, tmp_path, config)
    submitted: list = []
    window.controller.submit = lambda job: submitted.append(job) or True
    window._select_tab("settings")
    return window, config_file, submitted, window.settings_page.places


def test_your_videos_is_off_until_a_folder_is_chosen_and_then_offers_to_move_what_is_there(qapp, tmp_path, monkeypatch) -> None:
    from photoflow.cli import load_config

    window, config_file, submitted, places = settings(qapp, tmp_path)
    try:
        window.show()
        qapp.processEvents()
        assert places.vid_row.title.text() == "Your videos"
        assert places.vid_row.sub.text() == "Off. Videos go in your photos folder with everything else."
        assert places.vid_change.text() == "Choose..." and not places.vid_open.isVisible() and not places.vid_off.isVisible()
        assert not places.clips_row.isVisible()

        videos = tmp_path / "Videos"
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(videos))
        places.vid_change.click()
        qapp.processEvents()
        saved = load_config(config_file)
        assert saved.videos_root == videos and saved.live_clips_with_photo is True
        assert places.vid_row.sub.text() == str(videos) and places.vid_change.text() == "Change..."
        assert places.vid_off.isVisible() and places.clips_row.isVisible() and places.clips_toggle.isChecked()
        question = last(submitted, JobKind.VIDEOS_STATE)
        assert question.videos == VideosRequest(root=str(videos), clips_with_photo=True, previous_root=None)

        # The worker says 41 videos are among the photos: the one-time offer, with "only new ones" as the other answer.
        asked = answer(monkeypatch, accept=False)
        plan = VideosResult(root=str(videos), to_videos=41, bytes=3 * 1024**3, free=200 * 1024**3, clips_staying=12)
        window.controller.job_finished.emit(_finished(question, plan))
        [dialog] = asked
        assert dialog.title.text() == "Move the videos you already have?"
        body = dialog.body.text()
        assert "41 videos (3.0 GB) are in your photos folder now." in body and "12 Live Photo clips stay with their photos." in body
        assert "There is 200 GB free there." in body and "OneDrive" in body and "copied, checked" in body
        assert dialog.cancel_button.text() == "Only new videos from now on" and dialog.action_button.text() == "Move 41 videos"
        assert not any(job.kind == JobKind.VIDEOS_ACTION for job in submitted), "the other answer moves nothing"

        # Asked again (the clips switch), and this time the answer is to move them.
        answer(monkeypatch)
        places.clips_toggle.click()
        qapp.processEvents()
        assert load_config(config_file).live_clips_with_photo is False
        question = last(submitted, JobKind.VIDEOS_STATE)
        assert question.videos.clips_with_photo is False and question.videos.previous_root == str(videos)
        window.controller.job_finished.emit(_finished(question, replace(plan, to_videos=12, clips_staying=0)))
        move = last(submitted, JobKind.VIDEOS_ACTION)
        assert move.videos == VideosRequest(action=MOVE, previous_root=str(videos)) and move.label == "Move videos"
        window.controller.job_finished.emit(_finished(move, VideosResult(action=MOVE, root=str(videos), moved=12)))
        assert window.settings_page.status.text() == "12 videos moved."

        # Turning it off asks about moving them back, from the folder it was.
        places.vid_off.click()
        qapp.processEvents()
        assert load_config(config_file).videos_root is None
        assert last(submitted, JobKind.VIDEOS_STATE).videos.previous_root == str(videos)
        assert places.vid_row.sub.text().startswith("Off.")
    finally:
        window.close()


def test_a_videos_folder_inside_the_photos_folder_is_refused_and_nothing_is_saved(qapp, tmp_path, monkeypatch) -> None:
    from photoflow.cli import load_config

    window, config_file, submitted, places = settings(qapp, tmp_path)
    try:
        inside = load_config(config_file).library_root / "Videos"
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(inside))
        places.vid_change.click()
        qapp.processEvents()
        assert load_config(config_file).videos_root is None
        assert "Those folders overlap" in window.settings_page.status.text() and "your videos" in window.settings_page.status.text()
        assert places.vid_row.sub.text().startswith("Off.") and not any(job.kind == JobKind.VIDEOS_STATE for job in submitted)
    finally:
        window.close()


def test_the_words_for_a_videos_folder() -> None:
    assert library_model.videos_offer(VideosResult(root="V", clips_staying=3))[2] is None
    title, body, button = library_model.videos_offer(VideosResult(root="V", to_videos=2, bytes=10, available=False))
    assert button is None and "can't be reached right now" in body
    title, body, button = library_model.videos_offer(VideosResult(root="V", to_videos=2, bytes=10 * 1024**3, free=1024**3, fits=False))
    assert button is None and "There is only 1.0 GB free there" in body
    title, body, button = library_model.videos_offer(VideosResult(root=None, to_photos=3, bytes=2 * 1024**3))
    assert title == "Move these videos back with your photos?" and button == "Move 3 videos"
    assert "3 videos (2.0 GB) are in your videos folder now" in body and "Leaving them where they are is fine too." in body
    assert library_model.videos_offer(VideosResult(root=None))[0] == "Videos will be filed with your photos from now on"
    assert library_model.videos_offer(VideosResult(root=None, to_photos=1, bytes=5, fits=False))[2] is None
    assert library_model.videos_row_words("E:/Videos", reachable=False) == (
        "E:/Videos can't be reached right now. New videos wait until it is back; photos carry on."
    )
    assert library_model.videos_result_words(VideosResult(action=MOVE, moved=3, failed=1)) == (
        "3 videos moved. 1 video could not be moved and stayed where it was."
    )
    assert library_model.videos_result_words(VideosResult(action=MOVE, message="not enough room: nothing was moved")) == (
        "Not enough room: nothing was moved."
    )


def test_home_mentions_found_videos_and_an_unreachable_videos_folder(qapp) -> None:
    from photoflow.gui.app import build_offline_config

    view = home_status.build_view(replace(_dashboard(), videos_found=2), build_offline_config(), now=NOW)
    row = next(row for row in view.also if row.button.kind == home_status.VIDEOS_FOUND)
    assert row.title == "2 videos you put in your photos folder were moved to your videos folder"
    assert row.button.label == "Show them" and "put them back" in row.detail

    view = home_status.build_view(replace(_dashboard(), videos_unreachable=True, videos_waiting=3), build_offline_config(), now=NOW)
    row = next(row for row in view.also if row.title == "Your videos folder can't be reached")
    assert row.detail == "3 new videos are waiting for it. Photos carry on as usual." and row.button.kind == home_status.SETTINGS
    assert not any(row.button.kind == home_status.VIDEOS_FOUND for row in view.also)


def test_show_them_lists_the_found_videos_and_puts_them_back_or_marks_them_seen(qapp, monkeypatch) -> None:
    window, submitted = _window_collecting_jobs(qapp)
    try:
        home = window.home
        home.press(home_status.Do("Show them", home_status.VIDEOS_FOUND))
        question = last(submitted, JobKind.VIDEOS_STATE)
        found = VideosResult(root="E:/Videos", found=((11, "holiday.mov"), (12, "beach.mov")))

        asked = answer(monkeypatch, act=lambda d: d.back_button.click())
        home.on_finished(_finished(question, found))
        [dialog] = asked
        assert dialog.windowTitle() == "Videos moved to your videos folder" and dialog.back_button.text() == "Put them back"
        assert last(submitted, JobKind.VIDEOS_ACTION).videos == VideosRequest(action=PUT_BACK, ids=(11, 12))

        home.press(home_status.Do("Show them", home_status.VIDEOS_FOUND))
        answer(monkeypatch, act=lambda d: d.ok_button.click())
        home.on_finished(_finished(last(submitted, JobKind.VIDEOS_STATE), found))
        assert last(submitted, JobKind.VIDEOS_ACTION).videos == VideosRequest(action=SEEN, ids=(11, 12))

        # A videos read nobody asked Home for opens nothing.
        before = len(submitted)
        answer(monkeypatch)
        home.on_finished(_finished(Job(JobKind.VIDEOS_STATE, EVERY_SOURCE, videos=VideosRequest()), found))
        assert len(submitted) == before
    finally:
        window.close()
