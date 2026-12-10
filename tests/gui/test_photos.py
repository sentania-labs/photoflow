"""Photos screen behaviours with synthetic library entries."""
from dataclasses import replace

import pytest
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton

from photoflow.browser import BrowserFilter, BrowserIndex, chosen_moment, friendly_date
from photoflow.gui.engine import JobKind
from photoflow.gui.theme import apply_theme
from test_qt_layer import _browser_index, _window_collecting_jobs, qapp


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1000, 1280])
def test_photos_layout_and_empty_states(qapp, tmp_path, theme, width):
    window, _ = _window_collecting_jobs(qapp)
    try:
        apply_theme(qapp, theme)
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        window.resize(width, 800)
        index, _ = _browser_index(tmp_path, 6, with_pictures=6)
        tab.render(index, start_pass=False)
        window.show()
        qapp.processEvents()
        assert window.width() == width
        assert tab.grid.horizontalScrollBar().maximum() == 0
        assert tab.inspector.isVisibleTo(tab)
        assert tab.tree.topLevelItem(0).text(0) == "All photos"
        tab.size_slider.setValue(120)
        assert tab.grid.model.cell == 120
        tab.filters.filter_button.click()
        assert tab.filters.filter_dialog.isVisible()
        tab.filters.filter_dialog.close()
        tab.render(BrowserIndex((), "UTC", index.thumbnails_root), start_pass=False)
        assert "No photos yet" in tab.empty_text.text()
        tab.render(BrowserIndex((), "UTC", index.thumbnails_root, total=6, matched=0,
                                filter=BrowserFilter(query="holiday")), start_pass=False)
        assert "No photos match" in tab.empty_text.text()
        assert tab.clear_empty_button.isVisibleTo(tab)
    finally:
        window.close()


def test_date_cards_submit_candidate_and_preserve_thumbnails(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        item = replace(index.items[0], needs_review=True, review_reason="conflict", candidates_json='[{"source":"exif","key":"DateTimeOriginal","value":"2025-04-12T14:03:00"}]')
        tab.open_queue("dates")
        tab.render(BrowserIndex((item,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        assert tab.pages.currentWidget() is tab.review_scroll
        assert any(label.pixmap() and not label.pixmap().isNull() for label in tab.review_host.findChildren(QLabel))
        candidate = next(button for button in tab.review_host.findChildren(QPushButton) if "Apr 12, 2025" in button.text())
        candidate.click()
        assert submitted[-1].kind == JobKind.REVIEW_ACCEPT
        assert submitted[-1].file_id == item.file_id
    finally:
        window.close()


def test_date_card_buttons_wrap_their_text_at_narrow_widths(qapp, tmp_path):
    window, _submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        candidates = '[{"source":"exif","key":"DateTimeOriginal","value":"2025-04-12T14:03:00"},{"source":"filesystem","key":"mtime","value":"2026-01-05T09:00:00"}]'
        item = replace(index.items[0], needs_review=True, review_reason="conflict", candidates_json=candidates)
        tab.open_queue("dates")
        tab.render(BrowserIndex((item,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        for width in (1000, 1280):
            window.resize(width, 700)
            window.show()
            qapp.processEvents()
            buttons = [b for b in tab.review_host.findChildren(QPushButton)
                       if b.isVisibleTo(tab.review_host) and (b.text().startswith("Use ") and "camera date" not in b.text() or b.text().startswith("Mark as screenshot"))]
            assert len(buttons) == 2  # the camera date and the screenshot choice; no download-date button
            for button in buttons:
                assert button.height() >= button.heightForWidth(button.width()), button.text()
        screenshot = next(b for b in buttons if b.text().startswith("Mark as screenshot"))
        tab.review_host.setFixedWidth(260)
        qapp.processEvents()
        assert screenshot.height() > screenshot.fontMetrics().height() * 2
    finally:
        window.close()


def test_review_cards_do_not_overlap_and_missing_copy_is_shown(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        damaged = replace(index.items[0], verify_class="missing")
        copy = replace(index.items[1], sha256=damaged.sha256)
        group = replace(damaged, members=(copy,))
        tab.open_queue("dates")
        tab.render(BrowserIndex((damaged,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        old_cards = [widget for widget in tab.review_host.findChildren(QLabel) if "need" in widget.text() and "a date" in widget.text()]
        tab.open_queue("missing")
        tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        window.resize(1000, 800)
        window.show()
        qapp.processEvents()
        assert all(not label.isVisible() for label in old_cards)
        assert any(label.text() == "Another copy in your collection" for label in tab.review_host.findChildren(QLabel))
        repair = next(button for button in tab.review_host.findChildren(QPushButton) if button.text() == "Repair from this copy")
        repair.click()
        assert submitted[-1].kind == JobKind.LOCAL_REPAIR
        assert submitted[-1].file_id == damaged.file_id and submitted[-1].value == str(copy.file_id)
        assert tab.review_scroll.horizontalScrollBar().maximum() == 0
    finally:
        window.close()


def test_group_card_requires_choice_then_queues_keeper_after_inspection(qapp, tmp_path):
    from test_qt_layer import _finished, _placed_facts

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        first = replace(index.items[0], placed=True, duplicate=True)
        second = replace(index.items[1], placed=True, duplicate=True, sha256=first.sha256)
        group = replace(first, members=(second,))
        tab.open_queue("duplicates")
        tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        buttons = tab.review_host.findChildren(QPushButton)
        keepers = [button for button in buttons if button.text() == "Keep this one"]
        action = next(button for button in buttons if button.text() == "Remove the rest")
        assert len(keepers) == 2 and not action.isEnabled()
        keepers[1].click()
        assert action.isEnabled()
        action.click()
        assert not any(b.text() == "Confirm set aside" for b in tab.review_host.findChildren(QPushButton))
        job = next(job for job in submitted if job.kind == JobKind.CONSOLIDATE)
        assert job.file_id == second.file_id
        assert job.value == "d" + first.sha256
    finally:
        window.close()


def _tree_texts(tab, parent_text):
    root = next(tab.tree.topLevelItem(i) for i in range(tab.tree.topLevelItemCount()) if tab.tree.topLevelItem(i).text(0) == parent_text)
    return [root.child(i).text(0) for i in range(root.childCount())], root


def test_library_tree_keeps_every_year_while_a_year_is_filtered(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6)
        older = replace(index.items[0], file_id=100, year="2024", month="03", chosen="2024-03-02T12:00:00")
        full = BrowserIndex((*index.items, older), "UTC", index.thumbnails_root)
        tab.render(full, start_pass=False)
        years, _root = _tree_texts(tab, "All photos")
        assert years == ["2026", "2024"]
        filtered = BrowserFilter(year="2026")
        tab.filter = filtered
        tab.render(BrowserIndex(index.items, "UTC", index.thumbnails_root, total=7, matched=6, years=full.years, months=full.months, filter=filtered), start_pass=False)
        years, library = _tree_texts(tab, "All photos")
        assert years == ["2026", "2024"]
        older_year = library.child(1)
        assert older_year.child(0).text(0) == "March (1)"
        tab._tree_clicked(older_year.child(0), 0)
        assert tab.filter == BrowserFilter(year="2024", month="03")
    finally:
        window.close()


def test_missing_card_does_not_offer_another_damaged_file_as_the_copy(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        damaged = replace(index.items[0], verify_class="missing")
        other = replace(index.items[1], sha256=damaged.sha256, verify_class="missing")
        tab.open_queue("missing")
        tab.render(BrowserIndex((damaged, other), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        texts = [label.text() for label in tab.review_host.findChildren(QLabel)]
        assert "Another copy in your collection" not in texts
        assert texts.count("PhotoFlow has no other copy of this photo.") == 2
    finally:
        window.close()


def test_tree_shows_months_when_the_first_read_is_already_filtered(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6)
        filtered = BrowserFilter(state="needs_review")
        tab.filter = filtered
        tab.render(BrowserIndex(index.items[:1], "UTC", index.thumbnails_root, total=6, matched=1,
                                years=("2026",), months=(("2026", "10", 2), ("2026", "09", 2), ("2026", "08", 2)),
                                filter=filtered), start_pass=False)
        _years, library = _tree_texts(tab, "All photos")
        assert [library.child(0).child(i).text(0) for i in range(3)] == ["October (2)", "September (2)", "August (2)"]
    finally:
        window.close()


def test_exact_copy_and_variant_cards_show_format_dimensions_and_size(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        first = replace(index.items[0], placed=True, byte_size=2_500_000, width=4000, height=3000)
        second = replace(index.items[1], placed=True, byte_size=2_500_000, sha256=first.sha256)
        for mode in ("duplicates", "variants"):
            tab.open_queue(mode)
            tab.render(BrowserIndex((replace(first, members=(second,)),), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
            texts = [label.text() for label in tab.review_host.findChildren(QLabel) if "JPEG" in label.text()]
            assert any("JPEG · 4000x3000 · 2.5 MB" in text for text in texts)
            assert any("JPEG · 2.5 MB" in text for text in texts)
    finally:
        window.close()


def test_loading_then_cant_read_offers_try_again(qapp, tmp_path):
    from photoflow.exit_codes import ExitCode, RunStatus
    from photoflow.gui.engine import JobResult

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        tab.request_refresh()
        assert tab.pages.currentWidget() is tab.empty_page
        assert tab.empty_text.text() == "Loading your photos…"
        assert not tab.retry_button.isVisibleTo(tab.empty_page)
        job = submitted[-1]
        tab._on_job_finished(JobResult(job=job, status=RunStatus.CONFIG_ERROR, exit_code=ExitCode.CONFIG_ERROR, payload=None))
        assert tab.pages.currentWidget() is tab.empty_page
        assert tab.retry_button.isVisibleTo(tab.empty_page)
        before = len(submitted)
        tab.retry_button.click()
        assert len(submitted) == before + 1 and submitted[-1].kind == JobKind.BROWSER
        assert tab.empty_text.text() == "Loading your photos…"
        index, _ = _browser_index(tmp_path, 3)
        tab.render(index, start_pass=False)
        assert tab.pages.currentWidget() is tab.grid
    finally:
        window.close()


def test_tree_lists_albums_events_and_people_from_the_read_and_clicks_filter(qapp, tmp_path):
    from photoflow.catalog import ALBUM_KIND_EVENT, ALBUM_KIND_USER, AlbumRow

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 3)
        albums = (
            AlbumRow(1, "Holidays", ALBUM_KIND_USER, "t", count=2),
            AlbumRow(2, "Beach day", ALBUM_KIND_EVENT, "t", note="2026-06-14 to 2026-06-14", count=3),
        )
        tab.render(BrowserIndex(index.items, "UTC", index.thumbnails_root, albums=albums), start_pass=False)
        assert tab.album_labels() == ["Holidays (2)"] and tab.event_labels() == ["Beach day (3)"]
        events, _root = _tree_texts(tab, "Events")
        assert events == ["2026"]
        _names, event_root = _tree_texts(tab, "Events")
        tab._tree_clicked(event_root.child(0).child(0), 0)
        assert tab.filter == BrowserFilter(album="#2")
        assert submitted[-1].kind == JobKind.BROWSER and submitted[-1].filter == BrowserFilter(album="#2")
    finally:
        window.close()


def test_choose_date_starts_from_the_first_candidate_then_the_chosen_date(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2)
        with_candidate = replace(index.items[0], candidates_json='[{"source":"exif","key":"DateTimeOriginal","value":"2025-04-12T14:03:00"}]')
        without = replace(index.items[1], candidates_json=None, chosen="2024-02-03T04:05:06")
        tab.render(BrowserIndex((with_candidate, without), "UTC", index.thumbnails_root), start_pass=False)
        assert tab._starting_date(with_candidate.file_id).toString("yyyy-MM-ddTHH:mm:ss") == "2025-04-12T14:03:00"
        assert tab._starting_date(without.file_id).toString("yyyy-MM-ddTHH:mm:ss") == "2024-02-03T04:05:06"
    finally:
        window.close()


def test_review_cards_render_a_page_at_a_time_and_show_more_requests_only_new_thumbnails(qapp, tmp_path):
    from photoflow.gui.tabs.browser import REVIEW_PAGE_SIZE

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        count = REVIEW_PAGE_SIZE * 2 + 5
        index, _ = _browser_index(tmp_path, count)
        items = tuple(replace(item, needs_review=True, review_reason="low", candidates_json=None) for item in index.items)
        tab.open_queue("dates")
        tab.render(BrowserIndex(items, "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)

        def shown(text):
            return [b for b in tab.review_host.findChildren(QPushButton) if b.text() == text and b.isVisibleTo(tab.review_host)]

        def requested():
            return [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids is not None]

        assert len(shown("Another date…")) == REVIEW_PAGE_SIZE
        assert len(requested()[-1].file_ids) == REVIEW_PAGE_SIZE
        assert any(label.text() == f"Showing {REVIEW_PAGE_SIZE} of {count}" for label in tab.review_host.findChildren(QLabel) if label.isVisibleTo(tab.review_host))
        first_card_button = shown("Another date…")[0]
        first_ids = set(requested()[-1].file_ids)
        shown("Show more")[0].click()
        assert len(shown("Another date…")) == REVIEW_PAGE_SIZE * 2
        assert shown("Another date…")[0] is first_card_button
        assert len(requested()[-1].file_ids) == REVIEW_PAGE_SIZE
        assert first_ids.isdisjoint(requested()[-1].file_ids)
        shown("Show more")[0].click()
        assert len(shown("Another date…")) == count and not shown("Show more")
        tab.render(BrowserIndex(items[:3], "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        assert len(shown("Another date…")) == 3 and not shown("Show more")
    finally:
        window.close()


def test_keeper_choice_survives_a_new_browser_read(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        first = replace(index.items[0], placed=True, duplicate=True)
        second = replace(index.items[1], placed=True, duplicate=True, sha256=first.sha256)
        group = replace(first, members=(second,))
        tab.open_queue("duplicates")
        for _read in range(2):
            tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
            buttons = [b for b in tab.review_host.findChildren(QPushButton) if b.isVisibleTo(tab.review_host)]
            keepers = [button for button in buttons if button.text() == "Keep this one"]
            action = next(button for button in buttons if button.text() == "Remove the rest")
            assert len(keepers) == 2
            if _read == 0:
                assert not action.isEnabled()
                keepers[1].click()
        assert keepers[1].isChecked() and not keepers[0].isChecked() and action.isEnabled()
    finally:
        window.close()


def test_exact_copy_card_never_targets_variant_group_and_hides_staged_action(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 3)
        first = replace(index.items[0], placed=True, duplicate=True, variant_group=4)
        copy = replace(index.items[1], placed=True, duplicate=True, sha256=first.sha256, variant_group=4)
        variant = replace(index.items[2], placed=True, variant_group=4)
        tab.open_queue("duplicates")
        tab.render(BrowserIndex((replace(first, members=(copy,), variants=(variant,)),), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        window.show()
        qapp.processEvents()
        buttons = [b for b in tab.review_host.findChildren(QPushButton) if b.text() == "Keep this one" and b.isVisible()]
        assert len(buttons) == 2
        buttons[0].click()
        next(b for b in tab.review_host.findChildren(QPushButton) if b.text() == "Remove the rest" and b.isVisible()).click()
        assert not any(b.text() == "Confirm set aside" for b in tab.review_host.findChildren(QPushButton))
        job = next(j for j in submitted if j.kind == JobKind.CONSOLIDATE)
        assert job.value == "d" + first.sha256
        # A copy not yet judged, still outside the folders: the card says so and offers no removal.
        staged = replace(copy, placed=False, duplicate=False)
        tab.render(BrowserIndex((replace(first, members=(staged,), variants=()),), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        qapp.processEvents()
        assert not any(b.isVisible() for b in tab.review_host.findChildren(QPushButton) if b.text() == "Remove the rest")
        assert any("waiting to be put in folders" in l.text() for l in tab.review_host.findChildren(QLabel) if l.isVisible())
        # A copy kept out of the folders on purpose, because the library has the photo, is no duplicate to decide.
        waiting = replace(copy, placed=False, duplicate=True)
        tab.render(BrowserIndex((replace(first, members=(waiting,), variants=()),), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        qapp.processEvents()
        assert tab._queue_rendered == 0
        assert not any(b.text() == "Keep this one" and b.isVisible() for b in tab.review_host.findChildren(QPushButton))
    finally:
        window.close()


def test_photo_panel_wraps_and_displays_friendly_facts(qapp, tmp_path):
    from test_qt_layer import _placed_facts
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        window.resize(1000, 800)
        window.show()
        tab.inspector.show_facts(_placed_facts(5))
        qapp.processEvents()
        assert tab.inspector.content.width() <= tab.inspector.scroll.viewport().width()
        shown = tab.inspector.overview.text()
        assert "Apr" in shown and "Your folders / 2025 / 04" in shown
        assert "/library/" not in shown and "2025-04-12T" not in shown and "SHA-256" not in shown
        tab.inspector.details_button.click()
        assert "run classify" not in tab.inspector.body.text() and "[ai]" not in tab.inspector.body.text()
    finally:
        window.close()


def test_friendly_date_reads_offsets_in_the_configured_zone():
    assert friendly_date("2026-04-01T02:00:00+00:00", "America/Chicago") == "Mar 31, 2026, 9:00 PM"
    assert friendly_date("2026-04-01T02:00:00", "America/Chicago") == "Apr 1, 2026, 2:00 AM"
    assert friendly_date("2026-04-01", "America/Chicago") == "Apr 1, 2026"
    assert friendly_date("2026-04-01T02:00:00+00:00", "America/Chicago", with_time=False) == "Mar 31, 2026"
    assert friendly_date(None) == "Date unknown" and friendly_date("nonsense") == "Date unknown"
    assert chosen_moment("2026-04-01T02:00:00Z", "America/Chicago") < chosen_moment("2026-04-01T01:00:00", "UTC")


def test_photo_panel_reads_the_date_in_the_configured_zone(qapp, tmp_path):
    from test_qt_layer import _placed_facts
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        facts = replace(_placed_facts(5), chosen="2026-04-01T02:00:00+00:00")
        tab.inspector.show_facts(facts, timezone="America/Chicago")
        shown = tab.inspector.overview.text()
        assert "Your folders / 2026 / 03" in shown and "Mar 31, 2026, 9:00 PM" in shown
    finally:
        window.close()


def test_another_date_calendar_opens_on_the_configured_zone_wall_clock(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 3)
        offset = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2026-04-01T02:00:00+00:00"}]'
        item = replace(index.items[0], candidates_json=offset, chosen="2026-04-01T02:00:00+00:00")
        tab.index = BrowserIndex((item,), "America/Chicago", index.thumbnails_root)
        started = tab._starting_date(item.file_id)
        assert started.toString("yyyy-MM-ddTHH:mm:ss") == "2026-03-31T21:00:00"
    finally:
        window.close()


def test_photo_panel_candidate_days_are_read_in_the_configured_zone(qapp, tmp_path):
    from test_qt_layer import _placed_facts
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        candidates = (("exif", "DateTimeOriginal", "2026-04-01T02:00:00+00:00"),)
        facts = replace(
            _placed_facts(5), chosen="2026-04-01T02:00:00+00:00", candidates=candidates,
            held=True, review_reason="low", review_candidates=candidates,
        )
        tab.inspector.show_facts(facts, timezone="America/Chicago")
        for combo in (tab.inspector.candidates, tab.inspector.correction_candidates):
            assert [combo.itemText(i) for i in range(combo.count())] == ["Camera: 2026-03-31"]
    finally:
        window.close()


def test_set_aside_group_leaves_review_queue(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 3)
        first = replace(index.items[0], placed=True, variant_group=8)
        second = replace(index.items[1], placed=True, variant_group=8, set_aside=True)
        third = replace(index.items[2], placed=True, variant_group=8, set_aside=True)
        tab.open_queue("variants")
        tab.render(BrowserIndex((replace(first, variants=(second, third)),), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        assert not any(button.isVisibleTo(tab.review_host) for button in tab.review_host.findChildren(QPushButton) if button.text() == "Remove the rest")
        assert any(label.text() == "Nothing to do here." for label in tab.review_host.findChildren(QLabel))
    finally:
        window.close()


def test_variant_group_retained_while_multiple_distinct_versions_remain(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 3)
        first = replace(index.items[0], placed=True, variant_group=8)
        second = replace(index.items[1], placed=True, variant_group=8)
        third = replace(index.items[2], placed=True, variant_group=8, set_aside=True)
        tab.open_queue("variants")
        tab.render(BrowserIndex((replace(first, variants=(second, third)),), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        assert any(button.isVisibleTo(tab.review_host) for button in tab.review_host.findChildren(QPushButton) if button.text() == "Remove the rest")
        assert not any(label.text() == "Nothing to do here." for label in tab.review_host.findChildren(QLabel))
    finally:
        window.close()


def test_queue_switch_shows_loading_instead_of_previous_actions(qapp, tmp_path):
    from photoflow.exit_codes import ExitCode, RunStatus
    from photoflow.gui.engine import Job, JobResult
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2)
        tab.open_queue("dates")
        tab.render(BrowserIndex(index.items, "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        tab._refresh_pending = False
        tab.open_queue("duplicates")
        assert tab.pages.currentWidget() is tab.empty_page
        assert "Loading" in tab.empty_text.text()
        job = next(j for j in reversed(submitted) if j.kind == JobKind.BROWSER)
        tab._on_job_finished(JobResult(job, RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR, message="database is locked"))
        assert tab.pages.currentWidget() is tab.empty_page and tab.retry_button.isVisibleTo(tab.empty_page)
        assert "another program" in tab.empty_text.text().lower()
    finally:
        window.close()


def test_selection_controls_fit_at_1000_and_panel_summarizes_selection(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 4)
        tab.render(index, start_pass=False)
        window.resize(1000, 800)
        window.show()
        tab.select_ids([1, 2, 3])
        qapp.processEvents()
        assert window.width() == 1000
        assert "3 photos selected" in tab.inspector.overview.text()
        assert tab.selection_tools.isVisibleTo(tab)
    finally:
        window.close()


def test_selection_can_leave_out_and_restore_exports(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2)
        tab.render(index, start_pass=False)
        window.show()
        tab.select_ids([1, 2])
        tab._set_export_exclusion(True)
        assert submitted[-1].kind == JobKind.EXPORT_EXCLUSION
        assert submitted[-1].file_ids == (1, 2) and submitted[-1].value == "exclude"
        tab._set_export_exclusion(False)
        assert submitted[-1].value == "include" and submitted[-1].file_ids == (1, 2)
    finally:
        window.close()


def test_missing_without_local_copy_offers_icloud(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 1)
        item = replace(index.items[0], verify_class="missing")
        tab.open_queue("missing")
        tab.render(BrowserIndex((item,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        button = next(b for b in tab.review_host.findChildren(QPushButton) if b.text() == "Repair from iCloud")
        button.click()
        assert submitted[-1].kind == JobKind.VERIFY and submitted[-1].repair
    finally:
        window.close()


def test_queue_counts_shown_on_launch_without_opening_queues(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6)
        index_with_counts = replace(index, queue_counts={"dates": 5, "variants": 3, "duplicates": 2, "missing": 1})
        tab.render(index_with_counts, start_pass=False)
        todo = next(tab.tree.topLevelItem(i).text(0) for i in range(tab.tree.topLevelItemCount()) if tab.tree.topLevelItem(i).text(0).startswith("To do"))
        assert todo == "To do (6)"
        assert any(tab.tree.topLevelItem(i).text(0) == "Duplicates (5)" for i in range(tab.tree.topLevelItemCount()))
        tab.open_queue("dates")
        tab.render(replace(index_with_counts, filter=tab.filter), start_pass=False)
        switch = [b.text() for b in tab.review_host.findChildren(QPushButton)]
        assert "Needs a date (5)" in switch
        assert "Changed or removed (1)" in switch
        assert "Look-alikes (3)" not in switch and "Exact copies (2)" not in switch
        tab.open_duplicates()
        tab.render(replace(index_with_counts, filter=tab.filter), start_pass=False)
        switch = [b.text() for b in tab.review_host.findChildren(QPushButton)]
        assert tab._queue_mode == "duplicates"
        assert "Exact copies (2)" in switch and "Look-alikes (3)" in switch
    finally:
        window.close()


def test_local_repair_result_tells_the_user_what_happened(qapp, tmp_path):
    from test_qt_layer import _finished

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        from photoflow.gui.engine import Job

        job = Job(JobKind.LOCAL_REPAIR, "personal", file_id=1, value="2")
        tab._on_job_finished(_finished(job, ok=False, message="repair failed: The local copy no longer matches the recorded photo"))
        assert "Could not restore" in tab.notice.text()
        assert "ValueError" not in tab.notice.text() and "no longer matches" not in tab.notice.text()
        tab._on_job_finished(_finished(job))
        assert tab.notice.text() == "The photo was restored from your local copy."
    finally:
        window.close()


def test_missing_card_remembers_bad_copy_and_offers_icloud(qapp, tmp_path):
    from photoflow.gui.engine import Job, JobResult
    from photoflow.exit_codes import ExitCode, RunStatus

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        missing = replace(index.items[0], verify_class="missing")
        copy = replace(index.items[1], sha256=missing.sha256)
        group = replace(missing, members=(copy,))
        tab.open_queue("missing")
        tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        labels = [label.text() for label in tab.review_host.findChildren(QLabel)]
        assert any("the waiting folder" in text and "stays where it is" in text for text in labels)
        assert not any(str(tmp_path) in text for text in labels)
        job = Job(JobKind.LOCAL_REPAIR, missing.account, file_id=missing.file_id, value=str(copy.file_id))
        tab._on_job_finished(JobResult(job, RunStatus.INCOMPLETE, ExitCode.INCOMPLETE, payload="local-copy-mismatch"))
        tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        labels = [label.text() for label in tab.review_host.findChildren(QLabel) if label.isVisibleTo(tab.review_host)]
        buttons = [button for button in tab.review_host.findChildren(QPushButton) if button.isVisibleTo(tab.review_host)]
        assert any("has changed since it was recorded" in text for text in labels)
        assert not any(button.text() == "Repair from this copy" for button in buttons)
        next(button for button in buttons if button.text() == "Repair from iCloud").click()
        job = submitted[-1]
        tab._on_job_finished(JobResult(job, RunStatus.INCOMPLETE, ExitCode.INCOMPLETE))
        tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        labels = [label.text() for label in tab.review_host.findChildren(QLabel) if label.isVisibleTo(tab.review_host)]
        assert any("Could not restore from iCloud" in text for text in labels)
    finally:
        window.close()


def test_modified_card_shows_other_copy_without_local_repair(qapp, tmp_path):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2, with_pictures=2)
        modified = replace(index.items[0], verify_class="modified")
        copy = replace(index.items[1], sha256=modified.sha256)
        group = replace(modified, members=(copy,))
        tab.open_queue("missing")
        tab.render(BrowserIndex((group,), "UTC", index.thumbnails_root, filter=tab.filter), start_pass=False)
        labels = [label.text() for label in tab.review_host.findChildren(QLabel)]
        buttons = [button.text() for button in tab.review_host.findChildren(QPushButton)]
        assert "Another copy in your collection" in labels
        assert "PhotoFlow has no other copy of this photo." not in labels
        assert "Repair from this copy" not in buttons
        assert "Repair from iCloud" in buttons
    finally:
        window.close()


def test_exclusion_state_in_panel_grid_and_menu(qapp, tmp_path):
    from photoflow.inspector import InspectorFacts

    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2)
        excluded_item = replace(index.items[0], export_excluded=True)
        tab.render(BrowserIndex((excluded_item, index.items[1]), "UTC", index.thumbnails_root), start_pass=False)
        window.resize(1000, 800)
        window.show()

        facts_excluded = InspectorFacts(
            file_id=excluded_item.file_id, account="personal", asset_id="A1", role="original",
            name="photo1.jpg", path="/library/photo1.jpg", placed=True, staging_path=None,
            library_path="/library/photo1.jpg", byte_size=1024, sha256="1" * 64, media="photo",
            export_excluded=True,
        )
        tab.inspector.show_facts(facts_excluded)
        qapp.processEvents()
        assert tab.inspector.include_button.isVisibleTo(tab.inspector)
        assert not tab.inspector.exclude_button.isVisibleTo(tab.inspector)
        assert "Left out of photo books" in tab.inspector.overview.text()

        facts_included = replace(facts_excluded, file_id=2, export_excluded=False)
        tab.inspector.show_facts(facts_included)
        qapp.processEvents()
        assert tab.inspector.exclude_button.isVisibleTo(tab.inspector)
        assert not tab.inspector.include_button.isVisibleTo(tab.inspector)
        assert "Left out of photo books" not in tab.inspector.overview.text()
    finally:
        window.close()


def test_queue_counts_do_not_change_when_a_queue_is_opened(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 6)
        tab.render(replace(index, queue_counts={"dates": 5, "variants": 3, "duplicates": 2, "missing": 1}), start_pass=False)

        def todo_label():
            return next(tab.tree.topLevelItem(i).text(0) for i in range(tab.tree.topLevelItemCount())
                        if tab.tree.topLevelItem(i).text(0).startswith("To do"))

        before = todo_label()
        for mode in ("dates", "variants", "duplicates", "missing"):
            tab.open_queue(mode)
            qapp.processEvents()
            assert todo_label() == before
    finally:
        window.close()


def test_inspector_icloud_line_reflects_verify_result_and_source_kind(qapp, tmp_path):
    from photoflow.inspector import InspectorFacts

    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        inspector = window.tab_widgets["browser"].inspector
        facts = InspectorFacts(
            file_id=1, account="Studio", asset_id="A1", role="original",
            name="photo1.jpg", path="/library/photo1.jpg", placed=True, staging_path=None,
            library_path="/library/photo1.jpg", byte_size=1024, sha256="1" * 64, media="photo",
        )

        def shown(value):
            inspector.show_facts(value, timezone="UTC")
            return ("" if inspector.fact_icloud.isHidden() else inspector.fact_icloud.text()), inspector.fact_from.text()

        # No "verified in iCloud" wording at all: the line appears only for a photo that lives only here.
        assert shown(facts)[0] == ""
        verified = replace(facts, cloud_status="present", cloud_date="2026-10-05T10:00:00+00:00")
        assert shown(verified)[0] == ""
        missing = replace(facts, cloud_status="absent", cloud_date="2026-10-05T10:00:00+00:00")
        assert "Only on this computer" in shown(missing)[0]
        unavailable = replace(facts, cloud_status="unavailable")
        assert shown(unavailable)[0] == ""
        local_verified = replace(facts, verify_class="ok", verify_checked_at="2026-10-05T10:00:00+00:00")
        assert shown(local_verified)[0] == "" and inspector.fact_local.isHidden()

        def local_line(value):
            inspector.show_facts(value, timezone="UTC")
            return None if inspector.fact_local.isHidden() else inspector.fact_local.text()

        lost = replace(facts, verify_class="missing", verify_checked_at="2026-10-05T10:00:00+00:00", repair_from_icloud=True)
        assert "missing (checked Oct 5)" in local_line(lost)
        assert shown(lost)[0] == ""
        assert "Repair source: Studio in iCloud" in inspector.body.text()
        assert "changed on disk" in local_line(replace(lost, verify_class="modified"))
        inspector.show_facts(replace(lost, repair_from_icloud=False), timezone="UTC")
        assert "Repair source" not in inspector.body.text()
        assert local_line(replace(lost, verify_stale=True)) is None

        placed = replace(facts, placement_finished_at="2026-10-06T10:00:00+00:00", decided_at="2026-10-01T10:00:00+00:00")
        assert "placed Oct 6" in shown(placed)[1]
        assert "added Oct 1" in shown(replace(placed, placement_finished_at=None))[1]
        assert "downloaded" not in shown(placed)[1]

        folder = replace(facts, local_source=True, cloud_status="absent")
        folder_icloud, folder_from = shown(folder)
        assert "(iCloud)" not in folder_from and "downloaded" not in folder_from
        assert "Only on this computer" in folder_icloud
        assert "(iCloud)" in shown(facts)[1]
    finally:
        window.close()


def test_inspector_kind_line_ignores_a_judgement_of_other_bytes(qapp, tmp_path):
    from photoflow.inspector import InspectorFacts

    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        inspector = window.tab_widgets["browser"].inspector
        facts = InspectorFacts(
            file_id=1, account="Studio", asset_id="A1", role="original",
            name="photo1.jpg", path="/library/photo1.jpg", placed=True, staging_path=None,
            library_path="/library/photo1.jpg", byte_size=1024, sha256="1" * 64, media="photo",
            judged_kind="screenshot", kind_stale=True,
        )

        def kind_line(value):
            inspector.show_facts(value, timezone="UTC")
            return inspector.fact_kind.text()

        assert "Screenshot" not in kind_line(facts) and "Photo" in kind_line(facts)
        assert "Screenshot" in kind_line(replace(facts, kind_stale=False))
        assert "Receipt" in kind_line(replace(facts, owner_kind="receipt"))
    finally:
        window.close()


def test_queue_counts_include_set_aside_items_like_the_queues_list_them(qapp, tmp_path):
    from photoflow.browser import queue_counts_from_items

    index, _ = _browser_index(tmp_path, 3)
    first, second, third = index.items
    items = [replace(first, needs_review=True, set_aside=True),
             replace(second, needs_review=False, verify_class="missing", set_aside=True),
             replace(third, needs_review=True)]
    counts = queue_counts_from_items(items)
    assert counts["dates"] == 2 and counts["missing"] == 1


def test_inspector_details_expanded_state_preserved_after_read(qapp):
    from photoflow.gui.tabs.inspector import InspectorPane
    from photoflow.inspector import InspectorFacts

    inspector = InspectorPane(lambda job: False)
    inspector.show()
    facts = InspectorFacts(
        file_id=1, account="Studio", asset_id="A1", role="original",
        name="photo1.jpg", path="/library/photo1.jpg", placed=True, staging_path=None,
        library_path="/library/photo1.jpg", byte_size=1024, sha256="1" * 64, media="photo",
    )
    inspector.show_facts(facts)
    inspector.details_button.setChecked(True)
    assert not inspector.body.isHidden()

    inspector.show_loading(2)
    assert inspector.body.isHidden()
    assert inspector.details_button.isChecked()

    facts2 = replace(facts, file_id=2, name="photo2.jpg")
    inspector.show_facts(facts2)
    assert not inspector.body.isHidden()
    assert "photo2.jpg" in inspector.body.text()


def test_browser_failed_read_plain_language(qapp):
    from photoflow.gui.engine import Job, JobKind, JobResult
    from photoflow.cli import ExitCode, RunStatus

    window, _ = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        job = Job(JobKind.BROWSER, "Studio")
        result = JobResult(
            job=job,
            status=RunStatus.CONFIG_ERROR,
            exit_code=ExitCode.CONFIG_ERROR,
            message="read browser failed: file is not a database",
        )
        tab._on_job_finished(result)
        assert "file is not a database" not in tab.empty_text.text()
        assert "read browser failed" not in tab.empty_text.text()
        assert "damaged" in tab.empty_text.text() or "accessible" in tab.empty_text.text()
    finally:
        window.close()


def test_ai_toggle_updates_compare_control(qapp):
    window, _ = _window_collecting_jobs(qapp)
    try:
        browser = window.tab_widgets["browser"]
        window._ai_enabled_changed(False)
        assert browser.selection_bar.compare_button.isHidden()

        window._ai_enabled_changed(True)
        assert not browser.selection_bar.compare_button.isHidden()
    finally:
        window.close()


def test_context_menu_keeper_never_queues_an_unchecked_consolidation(qapp, tmp_path):
    from photoflow.gui.engine import JobKind

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 3)
        dup_item = replace(index.items[1], copies=2)
        index = replace(index, items=(index.items[0], dup_item, index.items[2]))
        tab.render(index)
        tab.grid.select_index(1)
        tab._keep_selection()
        assert not any(job.kind == JobKind.CONSOLIDATE for job in submitted)
    finally:
        window.close()


def test_inspector_details_shows_user_friendly_lines_without_internal_ids_or_hashes(qapp):
    from test_qt_layer import _placed_facts

    window, _ = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        facts = replace(
            _placed_facts(5),
            asset_id="a326abcdef123456",
            sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            date_source="exif",
            confidence="high",
        )
        tab.inspector.show_facts(facts)
        body_text = tab.inspector.body.text()
        assert "Date taken from the photo itself" in body_text
        assert "SHA-256" not in body_text
        assert "e3b0c442" not in body_text
        assert "Asset:" not in body_text
        assert "a326abcdef" not in body_text
        assert "exif" not in body_text
        assert "(high)" not in body_text
    finally:
        window.close()


def test_inspector_details_renders_plain_language_audit_error(qapp, monkeypatch):
    from test_qt_layer import _placed_facts

    window, _ = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        error_msg = (
            "Could not read the audit record because its location is occupied or unreadable, "
            "for example a folder is using the same name as the record."
        )
        facts = replace(_placed_facts(5), audit=(), audit_error=error_msg, audit_folder="/var/photoflow/logs")
        tab.inspector.details_button.setChecked(True)
        tab.inspector.show_facts(facts)
        opened = []
        monkeypatch.setattr(
            "photoflow.gui.tabs.inspector.QDesktopServices.openUrl", lambda url: opened.append(url.toLocalFile()) or True
        )
        assert tab.inspector.audit_folder_button.isVisibleTo(tab.inspector)
        tab.inspector.audit_folder_button.click()
        assert opened == ["/var/photoflow/logs"]
        assert "/var/photoflow" not in tab.inspector.audit.text()
        tab.inspector.show_facts(replace(_placed_facts(5), audit=(), audit_error=None))
        assert not tab.inspector.audit_folder_button.isVisibleTo(tab.inspector)
        tab.inspector.show_facts(facts)
        audit_text = tab.inspector.audit.text()
        assert error_msg in audit_text
        assert "The audit log could not be read:" not in audit_text
        assert "IsADirectoryError" not in audit_text
        assert "Errno" not in audit_text
    finally:
        window.close()


def test_word_undo_stays_available_when_the_photo_leaves_search_results(qapp, tmp_path):
    from photoflow.events import EventQuery, EventRequest, EventsView
    from photoflow.exit_codes import RunStatus
    from photoflow.gui.engine import Job, JobResult

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 1)
        tab.set_filter(BrowserFilter(query="dog"), requery=False)
        tab.render(replace(index, filter=tab.filter), start_pass=False)
        result = JobResult(
            Job(JobKind.SUGGEST_ACTION, "*", suggest=EventRequest("word-remove", file_id=1, value="dog")),
            RunStatus.OK, 0,
            payload=EventsView(EventQuery(), message='Took "dog" off this photo.', undo=7),
        )
        tab._on_job_finished(result)
        tab.render(BrowserIndex((), "UTC", index.thumbnails_root, total=1, matched=0, filter=tab.filter), start_pass=False)
        tab.inspector.clear()
        assert not tab.event_undo.isHidden()
        assert tab.event_undo.text() == "Undo word removal"
        tab.event_undo.click()
        assert submitted[-1].suggest == EventRequest("undo", token=7)
    finally:
        window.close()


def test_taking_selected_photos_out_of_an_event_runs_directly(qapp, tmp_path):
    from unittest.mock import patch

    from photoflow.events import EventRequest

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        tab.filter = BrowserFilter(album="#5")
        with patch.object(type(tab), "selected_ids", lambda self: (3, 4)):
            tab._event_remove_clicked()
        assert submitted[-1].suggest == EventRequest("members-remove", token=5, expected=(3, 4))
        from photoflow.gui.people_widgets import ConfirmSheet

        assert not any(sheet.isVisible() for sheet in tab.findChildren(ConfirmSheet))
    finally:
        window.close()


def test_member_removal_keeps_count_and_undo_after_browser_refresh(qapp, tmp_path):
    from photoflow.catalog import AlbumRow
    from photoflow.events import EventQuery, EventRequest, EventsView
    from photoflow.exit_codes import RunStatus
    from photoflow.gui.engine import JobResult

    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        tab = window.tab_widgets["browser"]
        index, _ = _browser_index(tmp_path, 2)
        album = AlbumRow(5, "Picnic", "event", "2026-01-01", count=2)
        tab.set_filter(BrowserFilter(album="#5"), requery=False)
        index = replace(index, albums=(album,), filter=tab.filter)
        tab.render(index, start_pass=False)
        window.show()
        qapp.processEvents()
        tab.select_ids([index.items[0].file_id])
        tab.event_remove.click()
        job = submitted[-1]
        assert job.suggest == EventRequest("members-remove", token=5, expected=(index.items[0].file_id,))
        message = "Took 1 photo out of Picnic. No photo was moved or changed."
        tab._on_job_finished(JobResult(job, RunStatus.OK, 0,
                                       payload=EventsView(EventQuery(), message=message, undo=7)))
        refresh = next(j for j in reversed(submitted) if j.kind == JobKind.BROWSER)
        remaining = replace(index, items=index.items[1:], albums=(replace(album, count=1),))
        tab._on_job_finished(JobResult(refresh, RunStatus.OK, 0, payload=remaining))
        qapp.processEvents()
        assert not tab.selected_ids()
        assert tab.event_note.text() == message
        assert tab.event_undo.isVisible()
        tab.event_undo.click()
        assert submitted[-1].suggest == EventRequest("undo", token=7)
    finally:
        window.close()
