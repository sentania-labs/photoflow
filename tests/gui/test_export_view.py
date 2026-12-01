"""Tests for the Export / Shutterfly staging view (board frames E1 to E3).

Synthetic sample data only. Validates E1 normal pick and preview, E2 writing with
progress and Stop, E2 done with Open folder, E3 empty and folder error states,
cooperative stop, and wording rules.
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QWidget,
)

from photoflow.catalog import Catalog
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.export import (
    CONVERSION_COPY,
    CONVERSION_HEIC_TO_JPEG,
    EXPORT_COMPLETE,
    REASON_DUPLICATE,
    REASON_NEEDS_REVIEW,
    REASON_OWNER,
    REASON_SCREENSHOT,
    ExcludedFile,
    ExportOptions,
    ExportPlan,
    ExportReport,
    ExportSelection,
    FileResult,
    PlannedFile,
    plan_export,
)
from photoflow.gui.app import build_offline_config
from photoflow.gui.engine import Job, JobKind, JobResult
from photoflow.gui.export import (
    EXCLUSION_DISPLAY,
    ExportView,
    ExportViewState,
    build_export_state,
    save_export_root_to_config,
)
from photoflow.gui.export_model import format_bytes, format_duration, translate_folder_error
from photoflow.gui.main_window import MainWindow
from photoflow.gui.tabs import LaunchContext
from photoflow.gui.theme import apply_theme

from test_qt_layer import qapp


def _sample_plan(root: Path) -> ExportPlan:
    plan = ExportPlan(
        selection=ExportSelection(book_year=2026),
        options=ExportOptions(root=root),
        library_root=root.parent / "library",
        staging_root=root.parent / "staging",
        zone="America/Chicago",
    )
    plan.folders.append(("Book year 2026-2027", "Book year 2026-2027"))
    plan.items.extend([
        PlannedFile(
            file_id=1,
            source_path=(root.parent / "library/2026-04/IMG_1001.HEIC").as_posix(),
            source_sha256="hash1",
            byte_size=2_000_000,
            dest_path=root / "Book year 2026-2027/2026-04/IMG_1001-h1.jpg",
            relative="Book year 2026-2027/2026-04/IMG_1001-h1.jpg",
            folder="Book year 2026-2027",
            conversion=CONVERSION_HEIC_TO_JPEG,
            capture_date="2026-04-15T10:00:00",
            came_from="Book year 2026-2027",
        ),
        PlannedFile(
            file_id=2,
            source_path=(root.parent / "library/2026-04/IMG_1002.JPG").as_posix(),
            source_sha256="hash2",
            byte_size=3_000_000,
            dest_path=root / "Book year 2026-2027/2026-04/IMG_1002-h2.jpg",
            relative="Book year 2026-2027/2026-04/IMG_1002-h2.jpg",
            folder="Book year 2026-2027",
            conversion=CONVERSION_COPY,
            capture_date="2026-04-16T11:00:00",
            came_from="Book year 2026-2027",
        ),
    ])
    plan.excluded.extend([
        ExcludedFile(
            file_id=10,
            path="library/2026-04/IMG_0010.JPG",
            reason=REASON_NEEDS_REVIEW,
            folder="Book year 2026-2027",
            came_from="Book year 2026-2027",
        ),
        ExcludedFile(
            file_id=11,
            path="library/2026-04/IMG_0011.PNG",
            reason=REASON_SCREENSHOT,
            folder="Book year 2026-2027",
            came_from="Book year 2026-2027",
        ),
        ExcludedFile(
            file_id=12,
            path="library/2026-04/IMG_0012.JPG",
            reason=REASON_DUPLICATE,
            folder="Book year 2026-2027",
            came_from="Book year 2026-2027",
        ),
        ExcludedFile(
            file_id=13,
            path="library/2026-04/IMG_0013.JPG",
            reason=REASON_OWNER,
            folder="Book year 2026-2027",
            came_from="Book year 2026-2027",
        ),
    ])
    return plan


def _sample_state(tmp_path: Path) -> ExportViewState:
    root = tmp_path / "Shutterfly export"
    plan = _sample_plan(root)
    return ExportViewState(
        state="normal",
        root=root,
        book_years=[
            {
                "year": 2026,
                "label": "2026-2027",
                "words": "April 2026 to March 2027",
                "count": 1420,
                "combo_text": "April 2026 to March 2027",
            },
            {
                "year": 2025,
                "label": "2025-2026",
                "words": "April 2025 to March 2026",
                "count": 4208,
                "combo_text": "April 2025 to March 2026",
            },
        ],
        albums=[
            {"id": 1, "name": "Lake weekend", "kind": "user", "count": 42},
            {"id": 2, "name": "Birthday 2026", "kind": "event", "count": 68},
        ],
        selected_mode="book_year",
        selected_book_year=2026,
        selected_album_names=[],
        leave_out_screenshots=True,
        include_live_video=False,
        convert_heic=True,
        plan=plan,
        history=[
            {
                "id": 1,
                "name": "April 2025 to March 2026",
                "date": "October 2, 2026",
                "summary": "4,208 photos",
                "root": root / "Book year 2025-2026",
            },
            {
                "id": 2,
                "name": "Lake weekend",
                "date": "September 15, 2026",
                "summary": "42 photos",
                "root": root / "Lake weekend",
            },
        ],
    )


def test_photo_books_normal_page_is_one_dropdown_and_one_button(qapp, tmp_path):
    """The mockup's page: which book, how many photos, one main button, the rest behind Change."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    view.show()
    view.render(state)
    view.render(state)

    assert view.pages.currentWidget() == view.page_normal
    assert view.title_label.text() == "Photo books"
    assert view.write_folder_btn.text() == "Make the photo book folder"
    assert view.combo_book_year.count() == 2
    assert view.combo_book_year.currentText() == "April 2026 to March 2027"
    assert view.stat_photos_val.text() == "2"
    assert view.stat_photos_note.text() == "photos, in 1 month folder"
    assert view.left_out_note.text().startswith("Screenshots and videos are left out.")
    assert "1 photo needs a date first." in view.left_out_note.text()
    assert not hasattr(view, "check_convert_heic"), "HEIC to JPEG is always on, not a choice"

    # The remaining choices sit behind Change.
    assert view.change_button.text() == "Change"
    assert not view.change_panel.isVisibleTo(view)
    view.change_button.click()
    assert view.change_panel.isVisibleTo(view)
    assert view.check_screenshots.isChecked()
    assert not view.check_live_video.isChecked()
    assert view.check_live_video.text() == "Include the short videos from Live Photos"

    # Left out, and why, with its actions
    left_out_labels = [lbl.text() for lbl in view.left_out_card.findChildren(QLabel)]
    assert any("need a date" in t.lower() for t in left_out_labels)
    assert any("screenshots" in t.lower() for t in left_out_labels)
    assert any("copies of a photo already in the book" in t.lower() for t in left_out_labels)
    assert any("you left out" in t.lower() for t in left_out_labels)
    buttons = {b.text(): b for b in view.left_out_card.findChildren(QPushButton)}
    assert "Choose dates" in buttons
    assert "Show them" in buttons

    nav_emitted = []
    review_emitted = []
    view.navigate.connect(nav_emitted.append)
    view.review_requested.connect(review_emitted.append)
    buttons["Choose dates"].click()
    assert review_emitted == ["dates"]
    buttons["Show them"].click()
    assert nav_emitted == ["browser"]

    # Made before
    assert view.history_title.text() == "Made before"
    history_labels = [lbl.text() for lbl in view.page_normal.findChildren(QLabel)]
    assert any("April 2025 to March 2026" in t for t in history_labels)
    assert any("4,208 photos" in t and "made October 2, 2026" in t for t in history_labels)
    assert any("Lake weekend" in t for t in history_labels)
    qapp.processEvents()
    shown_buttons = [b.text() for b in view.page_normal.findChildren(QPushButton) if b.isVisibleTo(view)]
    assert shown_buttons.count("Open folder") == 2


def test_export_view_e2_writing_and_stop(qapp, tmp_path):
    """Frame E2: writing state with progress counts, status message and cooperative Stop."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    state.state = "writing"
    state.writing_target = "April 2026 to March 2027"
    state.total_files = 1420
    state.done_files = 612
    state.current_file = "IMG_3310.HEIC"
    state.eta_text = "about 50 s left"

    view.render(state)

    assert view.pages.currentWidget() == view.page_writing
    assert view.writing_title.text() == "April 2026 to March 2027"
    assert "612 of 1,420 photos" in view.writing_counts_label.text()
    assert view.writing_eta_label.text() == "about 50 s left"
    assert view.writing_progress.value() == 612
    assert view.writing_progress.maximum() == 1420
    assert view.writing_file_label.text() == "Copying your photos. You can keep using your computer."

    # Stop button
    assert view.stop_btn.isEnabled()
    assert view.stop_btn.text() == "Stop"

    # Click stop
    view.request_stop()
    assert not view.stop_btn.isEnabled()
    assert view.stop_btn.text() == "Stopping"
    assert "Finishing the photo it is on" in view.stop_note_label.text()


def test_export_view_e2_done_state(qapp, tmp_path):
    """The done page: a plain banner, Open folder, Make it again, and the one next step."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    state.state = "done"
    state.done_message = "1,420 photos copied. 3 photos no longer in the book were taken out of the folder."
    state.dest_folder = tmp_path / "Shutterfly export/Book year 2026-2027"

    view.show()
    view.render(state)

    assert view.pages.currentWidget() == view.page_done
    assert "Your photo book folder is ready." in view.done_banner.text()
    assert "1,420 photos copied" in view.done_banner.text()
    assert view.open_folder_btn.isVisible()
    assert view.open_folder_btn.text() == "Open folder"
    assert view.run_again_btn.text() == "Make it again"
    assert not hasattr(view, "show_manifest_btn")
    assert view.next_label.text().startswith("Next: upload the month folders to Shutterfly.")


def test_export_view_e3_empty_state(qapp, tmp_path):
    """Frame E3: nothing to export yet empty state."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    state.state = "empty"

    view.render(state)

    assert view.pages.currentWidget() == view.page_empty
    labels = [lbl.text() for lbl in view.page_empty.findChildren(QLabel)]
    assert "No photo books yet" in labels
    assert "A book year shows up here once photos with a date are in your folders." in labels

    nav_emitted = []
    view.navigate.connect(nav_emitted.append)
    sync_btn = next(b for b in view.page_empty.findChildren(QPushButton) if b.text() == "Go to Home")
    sync_btn.click()
    assert nav_emitted == ["home"]


def test_export_view_e3_folder_unusable_state(qapp, tmp_path):
    """Frame E3: export folder unusable error state."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    state.state = "folder_error"
    state.root_error = (
        "E:\\Shutterfly export is on a drive that is not connected right now. "
        "Plug it in and try again, or choose another folder."
    )

    view.render(state)

    assert view.pages.currentWidget() == view.page_error
    assert "The photo book folder can't be used." in view.error_banner.text()
    assert "drive that is not connected right now" in view.error_banner.text()

    buttons = [b.text() for b in view.page_error.findChildren(QPushButton)]
    assert "Try again" in buttons
    assert "Choose another folder..." in buttons


def test_wording_rules_compliance(qapp, tmp_path):
    """Ensure no CLI commands, config keys, raw states or em-dashes leak into user text."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    view.show()
    view.render(state)

    forbidden_tokens = [
        "photoflow ",
        "library_root",
        "export_root",
        "staging_root",
        "REASON_",
        "owner_excluded",
        "needs_review",
        "live_photo_video",
        "variant_not_keeper",
        "slice",
        "milestone",
        "\u2014",
    ]

    all_labels = [lbl.text() for lbl in view.findChildren(QLabel)]
    all_buttons = [b.text() for b in view.findChildren(QPushButton)]
    all_text = " ".join(all_labels + all_buttons)

    for token in forbidden_tokens:
        assert token not in all_text, f"Forbidden token {token!r} found in UI text"


def test_main_window_mounts_export_view(qapp):
    """MainWindow mounts real ExportView under the Export sidebar entry."""
    config = build_offline_config()
    window = MainWindow(config, check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.show()
        assert "export" in window.tab_widgets
        assert isinstance(window.tab_widgets["export"], ExportView)
        assert window.export == window.tab_widgets["export"]

        # Navigate to Export
        window._select_tab("export")
        assert window.tabs.currentWidget() == window.export
        assert not hasattr(window, "activity")
    finally:
        window.close()


def test_export_options_toggle_triggers_refresh(qapp, tmp_path):
    """Toggling the options behind Change updates state and requests refresh."""
    view = ExportView(None, None)
    refreshes = []
    view.request_refresh = lambda: refreshes.append(1)

    view.check_screenshots.setChecked(False)
    assert view._current_state.leave_out_screenshots is False
    assert len(refreshes) == 1

    view.check_live_video.setChecked(True)
    assert view._current_state.include_live_video is True
    assert len(refreshes) == 2

    assert not hasattr(view, "check_convert_heic")


def test_export_job_submission_and_audit(qapp, tmp_path):
    """Write export submits a Job and on_audit updates live progress."""
    controller = SimpleNamespace(
        engine=SimpleNamespace(request_stop=MagicMock(return_value=True)),
        submit=MagicMock(return_value=True),
        job_started=SimpleNamespace(connect=MagicMock()),
        job_finished=SimpleNamespace(connect=MagicMock()),
        audit_event=SimpleNamespace(connect=MagicMock()),
    )
    view = ExportView(controller, None)
    state = _sample_state(tmp_path)
    view.render(state)

    view.write_export()
    assert controller.submit.called
    submitted_job = controller.submit.call_args[0][0]
    assert submitted_job.kind == JobKind.EXPORT
    assert view._current_state.state == "normal", "the page says writing only once the engine has started the job"
    view._on_job_started(submitted_job)
    assert view._current_state.state == "writing"
    assert view._current_state.total_files == len(submitted_job.export.items)

    # Simulate audit event for file 1
    view._on_audit("export.file", {
        "source_path": "/sample/IMG_1001.HEIC",
        "conversion": "heic_to_jpeg",
        "outcome": "written",
    })
    assert view._current_state.done_files == 1
    assert view.writing_file_label.text() == "Copying your photos. You can keep using your computer."
    assert view.writing_counts_label.text() == f"1 of {len(submitted_job.export.items)} photos"
    assert view.writing_progress.value() == 1
    assert view.writing_progress.maximum() == len(submitted_job.export.items)


def test_export_mode_toggle_shows_albums(qapp, tmp_path):
    """Choosing albums instead, behind Change, reveals the album list and triggers refresh."""
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    view.show()
    view.render(state)
    view.change_button.click()

    refreshes = []
    view.request_refresh = lambda: refreshes.append(1)

    assert not view.albums_list_widget.isVisible()
    view.radio_albums.click()
    assert view.albums_list_widget.isVisible()
    assert view._current_state.selected_mode == "albums"
    assert len(refreshes) == 1


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 1000])
def test_export_view_themes_and_widths(qapp, tmp_path, theme, width):
    """ExportView renders in light and dark at 1280 and 1000 px widths."""
    apply_theme(qapp, theme)
    config = build_offline_config()
    window = MainWindow(config, check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.resize(width, 800)
        window.show()
        window._select_tab("export")
        state = _sample_state(tmp_path)
        window.export.render(state)
        qapp.processEvents()

        assert window.width() == width
        assert window.export.isVisible()
        assert not hasattr(window, "activity")
    finally:
        window.close()



def _finished(view, tmp_path, *, outcome=None, payload_none=False, message=""):
    plan = _sample_plan(tmp_path / "Shutterfly export")
    job = Job(JobKind.EXPORT, "*", export=plan)
    if payload_none:
        result = JobResult(job, RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR, message)
    else:
        report = ExportReport(export_id=1, plan=plan, outcome=outcome)
        report.results.append(FileResult(item=plan.items[0], outcome="written"))
        result = JobResult(job, RunStatus.OK, ExitCode.OK, "", payload=report)
    view._current_state = _sample_state(tmp_path)
    view._current_state.state = "writing"
    view._on_job_finished(result)


def test_a_failed_export_job_shows_the_reason_instead_of_hanging_on_writing(qapp, tmp_path):
    view = ExportView(None, None)
    _finished(view, tmp_path, payload_none=True, message="sign in * failed: [Errno 28] export: the disk is full")

    assert view.pages.currentWidget() == view.page_error
    assert "The photo book folder was not made." in view.error_banner.text()
    assert "Nothing was copied. Try again." in view.error_banner.text()
    assert "export" not in view.error_banner.text().lower()
    assert "disk is full" not in view.error_banner.text()
    assert not view.error_explanation.isVisibleTo(view)


def test_a_stopped_or_incomplete_export_is_not_called_ready(qapp, tmp_path):
    view = ExportView(None, None)
    _finished(view, tmp_path, outcome="stopped")
    assert view.pages.currentWidget() == view.page_done
    assert "Stopped before the end." in view.done_banner.text()
    assert "is ready" not in view.done_banner.text()

    _finished(view, tmp_path, outcome="incomplete")
    assert "Some photos could not be copied." in view.done_banner.text()

    _finished(view, tmp_path, outcome=EXPORT_COMPLETE)
    assert "Your photo book folder is ready." in view.done_banner.text()


def test_refresh_and_write_do_nothing_while_an_export_is_writing(qapp, tmp_path):
    controller = SimpleNamespace(
        engine=SimpleNamespace(request_stop=MagicMock(return_value=True)),
        submit=MagicMock(return_value=True),
        job_started=SimpleNamespace(connect=MagicMock()),
        job_finished=SimpleNamespace(connect=MagicMock()),
        audit_event=SimpleNamespace(connect=MagicMock()),
    )
    view = ExportView(controller, None)
    view.render(_sample_state(tmp_path))
    view.write_export()
    view._on_job_started(controller.submit.call_args[0][0])
    assert controller.submit.call_count == 1

    view.request_refresh()
    view.write_export()

    assert view._current_state.state == "writing"
    assert view.pages.currentWidget() == view.page_writing
    assert controller.submit.call_count == 1


def test_stop_is_not_claimed_when_the_engine_has_nothing_to_stop(qapp, tmp_path):
    controller = SimpleNamespace(
        engine=SimpleNamespace(request_stop=MagicMock(return_value=False)),
        job_started=SimpleNamespace(connect=MagicMock()),
        job_finished=SimpleNamespace(connect=MagicMock()),
        audit_event=SimpleNamespace(connect=MagicMock()),
    )
    view = ExportView(controller, None)
    state = _sample_state(tmp_path)
    state.state = "writing"
    view.render(state)

    view.request_stop()

    assert view.stop_btn.isEnabled()
    assert view.stop_btn.text() == "Stop"


def test_names_from_the_library_are_shown_as_text_not_markup(qapp, tmp_path):
    view = ExportView(None, None)
    state = _sample_state(tmp_path)
    state.history[0]["name"] = "<i>Lake</i>"
    view.render(state)
    shown = [lbl for lbl in view.page_normal.findChildren(QLabel) if "Lake" in lbl.text() and "<i>" in lbl.text()]
    assert shown and all(lbl.textFormat() == Qt.TextFormat.PlainText for lbl in shown)

    state.state = "done"
    state.done_message = "Wrote <i>Lake</i>."
    view.render(state)
    assert "<i>Lake</i>" not in view.done_banner.text()


def test_the_view_reaches_the_empty_page_against_a_real_config_and_catalog(qapp, tmp_path):
    from photoflow import cli
    from photoflow.export import export_root_for
    config = cli.Config(
        accounts=build_offline_config().accounts,
        period=cli.PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
    )
    view = ExportView(None, config)
    view.show()

    assert view._current_state.state == "empty"
    assert view._current_state.root == export_root_for(config)
    assert view.pages.currentWidget() == view.page_empty


def _controller():
    return SimpleNamespace(
        engine=SimpleNamespace(request_stop=MagicMock(return_value=True)),
        submit=MagicMock(return_value=True),
        job_started=SimpleNamespace(connect=MagicMock()),
        job_finished=SimpleNamespace(connect=MagicMock()),
        audit_event=SimpleNamespace(connect=MagicMock()),
        set_config=MagicMock(),
    )


def test_an_export_queued_behind_another_task_does_not_claim_to_be_writing_or_queue_twice(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, None)
    view.render(_sample_state(tmp_path))

    view.write_export()
    view.write_export()

    assert controller.submit.call_count == 1
    assert view._current_state.state == "normal"
    assert not view.write_folder_btn.isEnabled()
    assert "Waiting" in view.est_time_label.text()
    view.request_stop()
    controller.engine.request_stop.assert_not_called()

    view._on_job_started(controller.submit.call_args[0][0])
    assert view.pages.currentWidget() == view.page_writing
    assert view.writing_title.text() == view._current_state.writing_target


def test_the_screen_refreshes_when_shown_and_after_a_sync_but_not_over_a_finished_export(qapp, tmp_path):
    view = ExportView(None, None)
    refreshes = []
    view.request_refresh = lambda: refreshes.append(1)

    view.show()
    assert len(refreshes) == 1

    sync = Job(JobKind.SYNC, "*")
    view._current_state.state = "empty"
    view._on_job_finished(JobResult(sync, RunStatus.OK, ExitCode.OK, ""))
    assert len(refreshes) == 2

    view._current_state.state = "done"
    view._on_job_finished(JobResult(sync, RunStatus.OK, ExitCode.OK, ""))
    assert len(refreshes) == 2


def test_an_export_of_several_albums_points_at_the_root_not_the_first_folder(qapp, tmp_path):
    view = ExportView(None, None)
    plan = _sample_plan(tmp_path / "Shutterfly export")
    plan.folders.append(("Lake weekend", "Lake weekend"))
    report = ExportReport(export_id=1, plan=plan, outcome=EXPORT_COMPLETE)
    view._current_state = _sample_state(tmp_path)
    view._current_state.state = "writing"
    view._on_job_finished(JobResult(Job(JobKind.EXPORT, "*", export=plan), RunStatus.OK, ExitCode.OK, "", payload=report))

    state = view._current_state
    assert state.dest_folder == plan.root
    assert state.folder_count == 2


def _read_result(view, payload, *, ok=True, message=""):
    request = view.controller.submit.call_args[0][0]
    status = RunStatus.OK if ok else RunStatus.CONFIG_ERROR
    view._on_job_finished(JobResult(request, status, ExitCode.OK if ok else ExitCode.CONFIG_ERROR, message, payload=payload))


def _real_config(tmp_path):
    from photoflow import cli
    return cli.Config(
        accounts=build_offline_config().accounts,
        period=cli.PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
    )


def test_the_picker_is_read_through_one_engine_job_at_a_time_and_shows_a_loading_preview(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    assert controller.submit.call_count == 0, "building the window reads nothing; showing the screen does"
    view.show()
    assert controller.submit.call_count == 1
    first = controller.submit.call_args[0][0]
    assert first.kind == JobKind.EXPORT_STATE
    assert not view.write_folder_btn.isEnabled()
    assert "Counting the photos" in view.est_time_label.text()

    view._current_state.leave_out_screenshots = False
    view.request_refresh()
    view._current_state.include_live_video = True
    view.request_refresh()
    assert controller.submit.call_count == 1, "a read in flight is never joined by a second one"

    _read_result(view, _sample_state(tmp_path))
    assert controller.submit.call_count == 2, "the choices made meanwhile get one read, not one each"
    latest = controller.submit.call_args[0][0].export_state
    assert latest.leave_out_screenshots is False and latest.include_live_video is True
    assert "Counting the photos" in view.est_time_label.text(), "the stale answer is not drawn"

    _read_result(view, _sample_state(tmp_path))
    assert controller.submit.call_count == 2
    assert view.stat_photos_val.text() == "2"
    assert view.write_folder_btn.isEnabled()


def test_a_failed_read_is_explained_and_try_again_reads_again(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    view.show()

    _read_result(view, None, ok=False, message="read export failed: the catalog is locked")

    assert view.pages.currentWidget() == view.page_error
    assert "could not load" in view.error_banner.text()
    assert "Your photos could not be read." in view.error_banner.text()
    assert "export" not in view.error_banner.text().lower()
    assert "catalog is locked" not in view.error_banner.text()
    view.request_refresh()
    assert controller.submit.call_count == 2


def test_write_is_refused_while_the_preview_is_still_being_read(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    view.show()
    view._current_state = _sample_state(tmp_path)

    view.write_export()

    assert controller.submit.call_count == 1
    assert controller.submit.call_args[0][0].kind == JobKind.EXPORT_STATE


def test_run_again_after_a_stopped_export_returns_to_the_picker_with_the_same_choices(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    view.show()
    _read_result(view, _sample_state(tmp_path))
    assert not view._refreshing
    _finished(view, tmp_path, outcome="stopped")
    view._current_state.selected_mode = "albums"
    view._current_state.selected_album_names = ["Lake weekend"]
    assert view.run_again_btn.isVisibleTo(view)
    before = controller.submit.call_count

    view.run_again_btn.click()

    assert view.pages.currentWidget() == view.page_normal
    assert controller.submit.call_count == before + 1
    request = controller.submit.call_args[0][0].export_state
    assert request.selected_mode == "albums" and request.selected_album_names == ("Lake weekend",)


def test_returning_to_the_tab_keeps_the_done_page_until_run_again(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    _finished(view, tmp_path, outcome="stopped")
    view.show()
    reads = controller.submit.call_count

    view.hide()
    view.show()

    assert controller.submit.call_count == reads
    assert view.pages.currentWidget() == view.page_done
    assert "Stopped before the end." in view.done_banner.text()
    assert view.run_again_btn.isVisibleTo(view)

    view.run_again_btn.click()
    assert controller.submit.call_count == reads + 1



def test_a_refresh_while_an_export_waits_in_the_queue_cannot_replace_the_done_page(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    view.show()
    _read_result(view, _sample_state(tmp_path))
    view.write_export()
    reads = [c for c in controller.submit.call_args_list if c[0][0].kind == JobKind.EXPORT_STATE]
    assert view._queued and "Waiting" in view.est_time_label.text()

    view._on_job_finished(JobResult(Job(JobKind.SYNC, "*"), RunStatus.OK, ExitCode.OK, ""))
    view.check_screenshots.setChecked(False)
    view.request_refresh()

    assert [c for c in controller.submit.call_args_list if c[0][0].kind == JobKind.EXPORT_STATE] == reads
    assert "Waiting" in view.est_time_label.text()


def test_a_failed_read_keeps_the_pickers_choices(qapp, tmp_path):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    view.show()
    view._current_state.selected_mode = "albums"
    view._current_state.selected_album_names = ["Lake weekend"]
    view._current_state.leave_out_screenshots = False

    _read_result(view, None, ok=False, message="locked")
    view.request_refresh()

    request = controller.submit.call_args[0][0].export_state
    assert request.selected_mode == "albums" and request.selected_album_names == ("Lake weekend",)
    assert request.leave_out_screenshots is False


def test_book_years_are_named_by_their_months_from_the_configured_start():
    from photoflow.gui.export_model import book_year_words

    assert book_year_words(2025, 4, 1) == "April 2025 to March 2026"
    assert book_year_words(2026, 1, 1) == "January 2026 to December 2026"
    assert book_year_words(2025, 4, 15) == "April 15, 2025 to April 14, 2026"


def test_a_catalog_with_only_undated_files_reads_as_nothing_to_export(tmp_path):
    state = build_export_state(_real_config(tmp_path), _UndatedCatalog(), selected_mode="albums", convert_heic=False)

    assert state.state == "empty"
    assert state.selected_mode == "albums" and state.convert_heic is False


class _UndatedCatalog:
    def book_year_dates(self):
        return [(1, None), (2, None)]

    def albums(self):
        return []

    def exports(self):
        return []


def test_translate_folder_error():
    assert (
        translate_folder_error("the export root cannot be inside the library directory")
        == "the photo book folder cannot be inside your photos folder"
    )
    assert (
        translate_folder_error("the export root cannot be inside the staging directory")
        == "the photo book folder cannot be inside the waiting folder"
    )
    assert (
        translate_folder_error("the export root cannot be inside the planner's own export folder")
        == "the photo book folder cannot be inside the photo book folder itself"
    )
    assert "export root" not in translate_folder_error("invalid export root path")


def test_choose_folder_persists_to_config_file(qapp, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[paths]\nlibrary_root = '/lib'\nexport_root = '/old_export'\n")
    config = _real_config(tmp_path)
    controller = _controller()
    context = LaunchContext(config_path=cfg_file)
    view = ExportView(controller, config, context=context)
    view.show()
    _read_result(view, _sample_state(tmp_path))

    new_export_dir = tmp_path / "new_export"
    new_export_dir.mkdir()
    monkeypatch.setattr(
        "PySide6.QtWidgets.QFileDialog.getExistingDirectory",
        lambda *args, **kwargs: str(new_export_dir),
    )

    view.choose_folder()

    assert view.config.export_root == new_export_dir
    controller.set_config.assert_called_once_with(view.config)
    assert tomllib.loads(cfg_file.read_text())["paths"]["export_root"] == new_export_dir.as_posix()
    assert tomllib.loads(cfg_file.read_text())["paths"]["library_root"] == "/lib"
    assert controller.submit.call_args[0][0].export_state.override_root is None


def test_choose_folder_reaches_the_real_engine_config(qapp, tmp_path, monkeypatch):
    from photoflow.gui.engine import RunEngine
    from photoflow.gui.qt_bridge import RunController

    config = _real_config(tmp_path)
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[paths]\nexport_root = '/old_export'\n")
    controller = RunController.__new__(RunController)
    controller.engine = RunEngine.__new__(RunEngine)
    controller.engine._config = config
    controller.submit = MagicMock(return_value=True)
    controller.job_started = SimpleNamespace(connect=MagicMock())
    controller.job_finished = SimpleNamespace(connect=MagicMock())
    controller.audit_event = SimpleNamespace(connect=MagicMock())
    view = ExportView(controller, config, context=LaunchContext(config_path=cfg_file))
    view.show()
    new_dir = tmp_path / "new_export"
    new_dir.mkdir()
    monkeypatch.setattr("PySide6.QtWidgets.QFileDialog.getExistingDirectory", lambda *a, **k: str(new_dir))

    view.choose_folder()

    assert controller.engine._config.export_root == new_dir


def test_choose_folder_that_cannot_be_saved_says_so_and_changes_nothing(qapp, tmp_path, monkeypatch):
    config = _real_config(tmp_path)
    controller = _controller()
    bad_config = tmp_path / "config.toml"
    bad_config.write_text("paths = 3\n")
    view = ExportView(controller, config, context=LaunchContext(config_path=bad_config))
    view.show()
    _read_result(view, _sample_state(tmp_path))
    new_dir = tmp_path / "new_export"
    new_dir.mkdir()
    monkeypatch.setattr("PySide6.QtWidgets.QFileDialog.getExistingDirectory", lambda *a, **k: str(new_dir))

    view.choose_folder()

    assert view.pages.currentWidget() == view.page_error
    assert "could not be saved" in view.error_banner.text()
    assert view.config.export_root == config.export_root
    controller.set_config.assert_not_called()
    assert bad_config.read_text() == "paths = 3\n"


@pytest.mark.parametrize(
    "before",
    [
        "",
        "[paths] # where things live\nlibrary_root = '/lib'\n",
        "[paths]\nlibrary_root = '/lib'\n[other]\nexport_root = 'keep'\n",
        "[other]\nexport_root = 'keep'\n[paths]\nexport_root = '/old'\nlibrary_root = '/lib'\n",
    ],
)
def test_save_export_root_edits_only_the_paths_table_and_stays_valid(tmp_path, before):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(before)
    awkward = tmp_path / 'we"ird\\dir'

    save_export_root_to_config(cfg_file, awkward)

    parsed = tomllib.loads(cfg_file.read_text())
    assert parsed["paths"]["export_root"] == awkward.as_posix()
    assert parsed.get("other", {}).get("export_root", "keep") == "keep"
    assert parsed["paths"].get("library_root", "/lib") == "/lib"


def test_choose_folder_unusable_translates_error(qapp, tmp_path, monkeypatch):
    config = _real_config(tmp_path)
    view = ExportView(_controller(), config)
    view.show()
    _read_result(view, _sample_state(tmp_path))

    bad_dir = config.library_root / "nested"
    bad_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "PySide6.QtWidgets.QFileDialog.getExistingDirectory",
        lambda *args, **kwargs: str(bad_dir),
    )

    view.choose_folder()

    assert view.pages.currentWidget() == view.page_error
    error_desc = view.error_banner.text().lower()
    assert "export" not in error_desc
    assert "photo book folder" in error_desc


def test_write_export_confirms_stale_files_deletion(qapp, tmp_path, monkeypatch):
    controller = _controller()
    view = ExportView(controller, _real_config(tmp_path))
    view.show()
    state = _sample_state(tmp_path)
    state.plan.stale = [tmp_path / "stale1.jpg", tmp_path / "stale2.jpg"]
    _read_result(view, state)

    def answer(text):
        monkeypatch.setattr(QMessageBox, "exec", lambda self: 0)
        monkeypatch.setattr(
            QMessageBox, "clickedButton", lambda self: next(b for b in self.buttons() if b.text() == text)
        )

    answer("Cancel")
    view.write_export()
    submit_calls = [c for c in controller.submit.call_args_list if c[0][0].kind == JobKind.EXPORT]
    assert len(submit_calls) == 0

    answer("Replace")
    view.write_export()
    submit_calls = [c for c in controller.submit.call_args_list if c[0][0].kind == JobKind.EXPORT]
    assert len(submit_calls) == 1


def test_history_names_albums_instead_of_showing_their_stored_refs(tmp_path):
    config = _real_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        lake = catalog.create_album("Lake weekend", "user")
        hike = catalog.create_album("Hike", "user")
        for refs in ([f"#{lake.id}"], [f"#{lake.id}", f"#{hike.id}"]):
            export_id = catalog.start_export(selection={"albums": refs}, options={}, root=str(tmp_path / "out"))
            catalog.finish_export(export_id, outcome="complete", counts={"written": 2})

        state = build_export_state(config, catalog)

    assert [h["name"] for h in state.history] == ["Lake weekend, Hike", "Lake weekend"]


def test_album_picker_disambiguates_by_id_reference(qapp, tmp_path):
    class _DuplicateAlbumCatalog:
        def book_year_dates(self):
            return [(2026, "2026-04-01T00:00:00")]

        def albums(self):
            return [
                SimpleNamespace(id=1, name="Vacation", kind="user", count=5, cover_file_id=None),
                SimpleNamespace(id=2, name="Vacation", kind="event", count=10, cover_file_id=None),
            ]

        def exports(self):
            return []

    state = build_export_state(_real_config(tmp_path), _DuplicateAlbumCatalog(), selected_mode="albums")
    assert len(state.albums) == 2
    assert state.albums[0]["ref"] == "#1"
    assert state.albums[1]["ref"] == "#2"
    assert state.albums[0]["name"] == "Vacation"
    assert state.albums[1]["name"] == "Vacation"
    assert state.albums[0]["row_label"] == "Vacation (Album, 5 photos)"
    assert state.albums[1]["row_label"] == "Vacation (Event, 10 photos)"

    view = ExportView(_controller(), _real_config(tmp_path))
    view.render(state)

    items = [view.albums_list_widget.item(i) for i in range(view.albums_list_widget.count())]
    assert items[0].data(Qt.ItemDataRole.UserRole) == "#1"
    assert items[1].data(Qt.ItemDataRole.UserRole) == "#2"
    assert [items[i].text() for i in range(2)] == [
        "Vacation (Album, 5 photos)",
        "Vacation (Event, 10 photos)",
    ]

    state.selected_album_names = ["#2"]
    view.render(state)
    items = [view.albums_list_widget.item(i) for i in range(view.albums_list_widget.count())]
    assert [i.checkState() for i in items] == [Qt.CheckState.Unchecked, Qt.CheckState.Checked]
    from photoflow.gui.export_model import target_name

    assert target_name(state) == "Vacation"


def test_same_kind_album_name_collision_differentiates_by_date_range(tmp_path):
    class _SameKindDuplicateCatalog:
        def book_year_dates(self):
            return [(10, "2026-04-15T10:00:00"), (20, "2026-08-10T12:00:00")]

        def album_member_ids(self, album_id):
            return [10] if album_id == 1 else [20]

        def albums(self):
            return [
                SimpleNamespace(id=1, name="Vacation", kind="user", count=1, cover_file_id=None),
                SimpleNamespace(id=2, name="Vacation", kind="user", count=1, cover_file_id=None),
            ]

        def exports(self):
            return []

    state = build_export_state(_real_config(tmp_path), _SameKindDuplicateCatalog(), selected_mode="albums")
    assert state.albums[0]["row_label"] == "Vacation (Album, Apr 15, 2026, 1 photo)"
    assert state.albums[1]["row_label"] == "Vacation (Album, Aug 10, 2026, 1 photo)"


def _place_file(catalog, config, name, chosen):
    import hashlib
    from datetime import datetime
    moment = datetime.fromisoformat(chosen)
    dest = config.library_root / f"{moment.year:04d}" / f"{moment.month:02d}" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = f"bytes of {name}".encode()
    dest.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    staging = config.staging_root / "personal" / name
    staging.parent.mkdir(parents=True, exist_ok=True)
    catalog.record(sha256=sha, path=str(staging), account="personal", asset_id=f"asset-{name}", byte_size=len(payload), role="original")
    copy = catalog.copy_for_path(str(staging))
    assert copy is not None and copy.id is not None
    placement_id = catalog.start_placement(file_id=copy.id, sha256=sha, source_path=str(staging), dest_path=dest.as_posix(), reason="high", chosen=chosen)
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest.as_posix())
    catalog.set_placement_state(placement_id, "done")
    return copy.id


def test_chosen_album_row_exports_its_own_members(tmp_path):
    config = _real_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        from photoflow.catalog import ALBUM_KIND_EVENT, ALBUM_KIND_USER

        f1 = _place_file(catalog, config, "vacation_user.jpg", chosen="2026-04-15T10:00:00")
        f2 = _place_file(catalog, config, "vacation_event.jpg", chosen="2026-05-10T10:00:00")

        user_alb = catalog.create_album("Vacation", ALBUM_KIND_USER)
        event_alb = catalog.create_album("Vacation", ALBUM_KIND_EVENT)
        catalog.add_album_member(user_alb.id, f1)
        catalog.add_album_member(event_alb.id, f2)

        state = build_export_state(config, catalog, selected_mode="albums")
        assert len(state.albums) == 2
        assert state.albums[0]["row_label"] == "Vacation (Album, 1 photo)"
        assert state.albums[1]["row_label"] == "Vacation (Event, 1 photo)"

        event_ref = state.albums[1]["ref"]
        assert event_ref == f"#{event_alb.id}"

        plan = plan_export(
            ExportSelection(albums=(event_ref,)),
            ExportOptions(root=tmp_path / "export"),
            config=config,
            catalog=catalog,
        )
        planned_ids = [item.file_id for item in plan.items]
        assert planned_ids == [f2]


def test_error_page_shows_non_planner_messages_as_given(qapp, tmp_path):
    view = ExportView(_controller(), _real_config(tmp_path))
    message = "F:/staging-exports is on a drive that is not connected right now, in the library."
    view.render(ExportViewState(state="folder_error", root=tmp_path, root_error=message))
    assert message in view.error_banner.text()


def test_unsaved_choice_error_keeps_paths_and_os_text_untouched(qapp, tmp_path, monkeypatch):
    config = _real_config(tmp_path)
    bad_config = tmp_path / "staging-config.toml"
    bad_config.write_text("paths = 3\n")
    view = ExportView(_controller(), config, context=LaunchContext(config_path=bad_config))
    view.show()
    new_dir = tmp_path / "new_export"
    new_dir.mkdir()
    monkeypatch.setattr("PySide6.QtWidgets.QFileDialog.getExistingDirectory", lambda *a, **k: str(new_dir))
    monkeypatch.setattr(
        "photoflow.gui.export.save_export_root_to_config",
        lambda path, root: (_ for _ in ()).throw(PermissionError(f"denied: {path}")),
    )

    view.choose_folder()

    assert f"denied: {bad_config}" in view.error_banner.text()


def test_album_date_differentiator_uses_the_configured_timezone(tmp_path):
    import dataclasses

    class _AwareStampCatalog:
        def book_year_dates(self):
            return [(10, "2026-04-16T01:00:00+00:00"), (20, "2026-08-10T12:00:00+00:00")]

        def album_member_ids(self, album_id):
            return [10] if album_id == 1 else [20]

        def albums(self):
            return [
                SimpleNamespace(id=1, name="Vacation", kind="user", count=1, cover_file_id=None),
                SimpleNamespace(id=2, name="Vacation", kind="user", count=1, cover_file_id=None),
            ]

        def exports(self):
            return []

    config = _real_config(tmp_path)
    config = dataclasses.replace(config, period=dataclasses.replace(config.period, timezone="America/Chicago"))
    state = build_export_state(config, _AwareStampCatalog(), selected_mode="albums")
    assert state.albums[0]["row_label"] == "Vacation (Album, Apr 15, 2026, 1 photo)"
