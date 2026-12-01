"""The first run: one folder question, whose photos, which photos first, and where it lands. Synthetic data only."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QWidget

from photoflow.cli import AccountRef, Config, LocalSourceRef, PeriodConfig, load_config
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui import welcome
from photoflow.gui.config_writer import write_config_file
from photoflow.gui.engine import Job, JobKind, JobResult
from photoflow.gui.main_window import MainWindow
from photoflow.gui.qt_bridge import RunController
from photoflow.gui.state import UiState, state_path_for
from photoflow.gui.tabs import LaunchContext
from photoflow.gui.theme import apply_theme
from photoflow.gui.welcome import (
    FIRST_RUN_KEY,
    STEP_FOLDERS,
    STEP_IMPORT,
    STEP_SIGN_IN,
    default_photos_folder,
    derived_folders,
    first_run_stage,
    folder_problem,
    period_choices,
    plain_entry_error,
    sign_in_words,
)
from photoflow.sync import StepResult, SyncReport

TODAY = date(2026, 11, 14)


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _tidy(qapp, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(welcome, "_system_timezone", lambda parent=None: "America/Chicago")
    monkeypatch.setattr(RunController, "submit_all", lambda self, jobs: len(jobs))
    yield
    for widget in QApplication.topLevelWidgets():
        widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _collecting_window(config, config_file: Path, **kwargs):
    window = MainWindow(config, context=LaunchContext(config_path=config_file), check_sessions_on_launch=False)
    submitted: list[Job] = []
    window.controller.submit = lambda job: submitted.append(job) or True
    window.controller.submit_all = lambda jobs: len([submitted.append(job) for job in jobs])
    window.first_run.set_today(TODAY)
    return window, submitted


def _acted(submitted):
    """The jobs that act; catalog reads the screens queue on reconfigure are not the flow's doing."""
    return [job for job in submitted if job.kind not in JobKind.QUIET]


def _fill_folders(flow, root: Path) -> None:
    """The one answer: where the photos go. Everything else follows from it."""
    flow.set_photos_folder(root / "PhotoFlow")


def _config(tmp_path: Path, accounts=(), local_sources=()) -> Config:
    base = tmp_path / "PhotoFlow"
    for name in ("Library", "Downloads", "logs"):
        (base / name).mkdir(parents=True, exist_ok=True)
    return Config(
        accounts=tuple(accounts), local_sources=tuple(local_sources),
        period=PeriodConfig("America/Chicago", 4, 1, "last-month"),
        staging_root=base / "Downloads", catalog_path=base / "photoflow.sqlite", audit_log_dir=base / "logs",
        library_root=base / "Library", thumbnails_root=base / "Thumbnails", export_root=base / "Shutterfly export",
    )


def _report(placed=129, held=2, sign_in=(), failed=(), stopped=False) -> SyncReport:
    report = SyncReport(stopped=stopped)
    for name in ("Home", "Studio"):
        outcome = "needs_sign_in" if name in sign_in else "ok"
        report.steps.append(StepResult(name, "download", outcome, counts={"downloaded": placed // 2}))
    report.steps.append(StepResult("Home", "place", "ok", counts={"placed": placed - 1, "held": held}))
    report.steps.append(StepResult("Studio", "place", "ok", counts={"placed": 1, "held": 0}))
    for name in failed:
        report.steps.append(StepResult(name, "verify", "failed", exit_code=1))
    return report


# -- launch states ----------------------------------------------------------


def test_no_settings_file_launches_into_step_one_in_homes_slot_with_no_sidebar(qapp, tmp_path: Path) -> None:
    window, _ = _collecting_window(None, tmp_path / "cfg" / "config.toml")
    window.show()
    try:
        assert window.first_run_active
        assert window.tabs.currentWidget() is window.first_run
        assert window.first_run.step == STEP_FOLDERS
        # Setup is the whole window: no sidebar, no status strip.
        assert not window.sidebar.isVisible()
        assert window.first_run.folders_continue.isEnabled()
        # Home brings the steps back, never the app behind them.
        window._select_tab("home")
        assert window.tabs.currentWidget() is window.first_run
        assert not window.sidebar.isVisible()
    finally:
        window.close()


def test_the_sidebar_stays_hidden_through_setup_and_returns_when_start_runs(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, _, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    try:
        for step in (STEP_FOLDERS, STEP_SIGN_IN, STEP_IMPORT):
            flow.show_step(step)
            qapp.processEvents()
            assert window.first_run_active and not window.sidebar.isVisible()
        flow.import_now.click()
        qapp.processEvents()
        assert not window.first_run_active
        assert window.sidebar.isVisible() and window.tabs.currentWidget() is window.home
    finally:
        window.close()


def test_a_settings_file_that_did_not_load_keeps_its_sidebar(qapp, tmp_path: Path) -> None:
    broken = tmp_path / "config.toml"
    broken.write_text("not toml [[[", encoding="utf-8")
    window = MainWindow(None, context=LaunchContext(config_path=broken, error="could not read config"), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.show()
    try:
        assert not window.first_run_active and window.sidebar.isVisible()
    finally:
        window.close()


def test_an_unreadable_settings_file_keeps_its_own_recovery_screen(qapp, tmp_path: Path) -> None:
    broken = tmp_path / "config.toml"
    broken.write_text("not toml [[[", encoding="utf-8")
    window = MainWindow(None, context=LaunchContext(config_path=broken, error="could not read config"), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.show()
    try:
        assert not window.first_run_active
        assert window.tabs.currentWidget() is not window.first_run
        assert window.navigation["Settings"].isChecked()
        assert window.settings_page.banner.isVisibleTo(window.settings_page)
        assert "could not read its settings file" in window.settings_page.banner._status.text()
    finally:
        window.close()


def test_saving_a_config_from_the_recovery_screen_leaves_no_first_run_marker(qapp, tmp_path: Path) -> None:
    broken = tmp_path / "config.toml"
    broken.write_text("not toml [[[", encoding="utf-8")
    window = MainWindow(None, context=LaunchContext(config_path=broken, error="could not read config"), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.controller.submit_all = lambda jobs: len(jobs)
    config = _config(tmp_path)
    try:
        assert not window.first_run_active
        window.reconfigure(config)
        assert window.first_run.step == STEP_FOLDERS
        assert UiState(state_path_for(config)).get(FIRST_RUN_KEY) is None
        assert first_run_stage(config, broken) is None
    finally:
        window.close()


def test_a_loaded_config_lands_on_home_unless_a_first_run_is_remembered(qapp, tmp_path: Path) -> None:
    config = _config(tmp_path, accounts=(AccountRef("Home", "home@example.invalid", tmp_path / "sessions" / "Home"),))
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    assert first_run_stage(config, config_file) is None
    UiState(state_path_for(config)).set(FIRST_RUN_KEY, "sign-in")
    assert first_run_stage(config, config_file) == STEP_SIGN_IN
    window, _ = _collecting_window(config, config_file)
    window.show()
    try:
        assert window.first_run_active
        assert window.first_run.step == STEP_SIGN_IN
        assert window.tabs.currentWidget() is window.first_run
    finally:
        window.close()


# -- step 1: folders --------------------------------------------------------


def test_step_one_asks_one_folder_and_writes_the_whole_config_from_it(qapp, tmp_path: Path) -> None:
    config_file = tmp_path / "cfg" / "config.toml"
    window, submitted = _collecting_window(None, config_file)
    flow = window.first_run
    window.show()
    try:
        # One folder, with a sensible default, and nothing else to type or choose.
        assert flow.photos_folder() == default_photos_folder()
        assert flow.folder_name.text() == f"{default_photos_folder().parent.name} › PhotoFlow"
        assert flow.change_folder.text() == "Change..."
        assert flow.folders_continue.isEnabled()
        assert not hasattr(flow, "downloads_row") and not hasattr(flow, "export_row")

        _fill_folders(flow, tmp_path)
        assert flow.folder_detail.text().startswith(str(tmp_path / "PhotoFlow"))
        flow.folders_continue.click()

        assert flow.step == STEP_SIGN_IN
        saved = load_config(config_file)
        assert saved.accounts == () and saved.local_sources == ()
        # The one answer is the photos folder; the rest is derived and never asked.
        assert saved.library_root == tmp_path / "PhotoFlow"
        assert saved.export_root == tmp_path / "PhotoFlow photo books"
        assert saved.staging_root == tmp_path / "appdata" / "PhotoFlow" / "Downloads"
        assert saved.catalog_path == tmp_path / "appdata" / "PhotoFlow" / "photoflow.sqlite"
        assert saved.thumbnails_root == tmp_path / "appdata" / "PhotoFlow" / "Thumbnails"
        assert saved.audit_log_dir == tmp_path / "appdata" / "PhotoFlow" / "logs"
        assert saved.period.timezone == "America/Chicago" and saved.period.default == "since-last-sync"
        assert (saved.period.book_year_start_month, saved.period.book_year_start_day) == (4, 1)
        assert window.config is not None and window.controller.engine._config is window.config
        assert UiState(state_path_for(saved)).get(FIRST_RUN_KEY) == "sign-in"
        assert window.first_run_active and window.tabs.currentWidget() is flow
        assert _acted(submitted) == []
    finally:
        window.close()


def test_the_change_button_opens_the_folder_dialog_and_a_choice_replaces_the_answer(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _ = _collecting_window(None, tmp_path / "cfg" / "config.toml")
    flow = window.first_run
    monkeypatch.setattr(welcome.QFileDialog, "getExistingDirectory", lambda *args, **kwargs: str(tmp_path / "Family photos"))
    try:
        flow.change_folder.click()
        assert flow.photos_folder() == tmp_path / "Family photos"
        assert flow.folder_name.text() == f"{tmp_path.name} › Family photos"
        # A cancelled dialog changes nothing.
        monkeypatch.setattr(welcome.QFileDialog, "getExistingDirectory", lambda *args, **kwargs: "")
        flow.change_folder.click()
        assert flow.photos_folder() == tmp_path / "Family photos"
    finally:
        window.close()


def test_the_picture_of_the_folders_shows_the_months_the_photos_will_land_in(qapp, tmp_path: Path) -> None:
    window, _ = _collecting_window(None, tmp_path / "cfg" / "config.toml")
    flow = window.first_run
    try:
        _fill_folders(flow, tmp_path)
        shown = [w.text() for w in flow.findChildren(QLabel)]
        assert "PhotoFlow" in shown and "2026" in shown and "10  (October)" in shown and "11  (November)" in shown
        # Across New Year the picture shows both years.
        flow.set_today(date(2027, 1, 9))
        shown = [w.text() for w in flow.findChildren(QLabel)]
        assert "2026" in shown and "2027" in shown and "12  (December)" in shown and "01  (January)" in shown
    finally:
        window.close()


def test_derived_folders_sit_beside_the_photos_and_in_app_data(qapp, tmp_path: Path) -> None:
    derived = derived_folders(tmp_path / "Pictures" / "PhotoFlow")
    assert derived["books"] == tmp_path / "Pictures" / "PhotoFlow photo books"
    assert derived["waiting"] == tmp_path / "appdata" / "PhotoFlow" / "Downloads"
    # Neither is inside the photos folder, which the sort refuses.
    for path in derived.values():
        assert tmp_path / "Pictures" / "PhotoFlow" not in path.parents
    # A drive's top folder has nothing beside it, so the photo book folder goes to app data instead.
    root = Path(tmp_path.anchor)
    assert derived_folders(root)["books"] == tmp_path / "appdata" / "PhotoFlow" / "Photo books"


def test_a_folder_that_cannot_work_says_so_in_plain_words_and_blocks_continue(qapp, tmp_path: Path) -> None:
    config_file = tmp_path / "cfg" / "config.toml"
    window, _ = _collecting_window(None, config_file)
    flow = window.first_run
    window.show()
    try:
        assert folder_problem("") == "Choose a folder for your photos."
        flow.set_photos_folder(tmp_path / "appdata" / "PhotoFlow" / "Downloads" / "photos")
        assert flow.folder_error.isVisibleTo(flow)
        assert flow.folder_error.text() == "That folder overlaps one PhotoFlow keeps for itself. Choose another one."
        assert not flow.folders_continue.isEnabled()
        flow._continue_folders()
        assert not config_file.exists() and flow.step == STEP_FOLDERS
        # One error at a time, and it goes when the folder is fine again.
        _fill_folders(flow, tmp_path)
        assert not flow.folder_error.isVisibleTo(flow) and flow.folders_continue.isEnabled()
    finally:
        window.close()


def test_step_one_accepts_the_default_folder_inside_onedrive(qapp, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "OneDrive" / "me"))
    window, _ = _collecting_window(None, tmp_path / "cfg" / "config.toml")
    try:
        flow = window.first_run
        flow._library = default_photos_folder()
        flow._render_folder()
        assert "OneDrive" not in flow.folder_detail.text().replace(str(default_photos_folder()), "")
        assert not flow.folder_error.isVisibleTo(flow)
        assert flow.folders_continue.isEnabled()
    finally:
        window.close()


def test_back_from_step_two_keeps_the_folder_and_continue_rewrites_it(qapp, tmp_path: Path) -> None:
    config_file = tmp_path / "cfg" / "config.toml"
    window, _ = _collecting_window(None, config_file)
    flow = window.first_run
    try:
        _fill_folders(flow, tmp_path)
        flow.folders_continue.click()
        flow.sign_in_back.click()
        assert flow.step == STEP_FOLDERS
        assert flow.photos_folder() == tmp_path / "PhotoFlow"
        flow.set_photos_folder(tmp_path / "Elsewhere" / "Pictures")
        flow.folders_continue.click()
        assert flow.step == STEP_SIGN_IN
        saved = load_config(config_file)
        # The photo book folder follows the photos folder while it is still the derived one.
        assert saved.library_root == tmp_path / "Elsewhere" / "Pictures"
        assert saved.export_root == tmp_path / "Elsewhere" / "Pictures photo books"
        assert saved.staging_root == tmp_path / "appdata" / "PhotoFlow" / "Downloads"
    finally:
        window.close()


# -- step 2: sign in --------------------------------------------------------


def _at_step_two(qapp, tmp_path: Path):
    config_file = tmp_path / "cfg" / "config.toml"
    window, submitted = _collecting_window(None, config_file)
    _fill_folders(window.first_run, tmp_path)
    window.first_run.folders_continue.click()
    assert window.first_run.step == STEP_SIGN_IN
    return window, submitted, config_file


def test_step_two_adds_a_person_by_name_through_sources_and_starts_their_sign_in(qapp, tmp_path: Path) -> None:
    window, submitted, config_file = _at_step_two(qapp, tmp_path)
    flow = window.first_run
    try:
        assert not flow.sign_in_continue.isEnabled()
        assert flow.sign_in_note.text() == "Add a person or a folder to continue."
        # The first person is "You"; nobody is asked for an account nickname.
        assert flow.name_input.text() == "You" and flow.name_input.placeholderText() == "Your name"
        flow.name_input.clear()
        flow.add_account.click()
        assert flow.account_error.text() == "Type a name, like Nora."
        flow.name_input.setText("Home")
        flow.apple_id_input.setText("not-an-id")
        flow.add_account.click()
        assert flow.account_error.text() == "Type the Apple ID email address, like name@icloud.com."
        assert load_config(config_file).accounts == ()
        flow.name_input.setText("Nora Ann")
        flow.apple_id_input.setText("nora@example.invalid")
        flow.add_account.click()
        assert flow.account_error.text() == "Use letters and numbers for the name, like Nora."

        flow.name_input.setText("Home")
        flow.apple_id_input.setText("home.user@example.invalid")
        flow.add_account.click()
        saved = load_config(config_file)
        assert [account.name for account in saved.accounts] == ["Home"]
        assert saved.accounts[0].session_dir == tmp_path / "appdata" / "PhotoFlow" / "sessions" / "Home"
        assert (saved.accounts[0].session_dir / ".photoflow_session_created").is_file()
        assert [job.kind for job in _acted(submitted)] == [JobKind.AUTH] and _acted(submitted)[0].account == "Home"
        assert flow.name_input.text() == "" and flow.apple_id_input.text() == ""
        assert flow.name_input.placeholderText() == "Name, like Nora"
        assert not flow.account_error.isVisibleTo(flow)
        assert flow.sign_in_continue.isEnabled()
        assert flow.sign_in_note.text() == "Home can sign in later from Home."
        texts = [label.text() for label in flow.findChildren(type(flow.sign_in_note))]
        assert "ho•••••@example.invalid" in texts
        assert "home.user@example.invalid" not in texts

        # A taken name, in any capitalisation, is refused before anything is written.
        flow.name_input.setText("HOME")
        flow.apple_id_input.setText("other@example.invalid")
        flow.add_account.click()
        assert flow.account_error.text() == "Someone is already called HOME. Use a different name."
        assert len(load_config(config_file).accounts) == 1

        window.first_run._on_job_finished(JobResult(_acted(submitted)[0], RunStatus.OK, ExitCode.OK))
        texts = [label.text() for label in flow.findChildren(type(flow.sign_in_note))]
        assert "✓ Signed in" in texts
        assert flow.sign_in_note.text() == ""
    finally:
        window.close()


def test_names_round_trip_through_the_settings_file_and_back_onto_the_screen(qapp, tmp_path: Path) -> None:
    window, _, config_file = _at_step_two(qapp, tmp_path)
    flow = window.first_run
    try:
        for name, apple_id in (("You", "me@example.invalid"), ("Nora", "nora@example.invalid")):
            flow.name_input.setText(name)
            flow.apple_id_input.setText(apple_id)
            flow.add_account.click()
        assert [account.name for account in load_config(config_file).accounts] == ["You", "Nora"]
        words = [label.text() for label in flow.findChildren(QLabel)]
        assert "You" in words and "Nora" in words and "primary" not in words
    finally:
        window.close()
    # A fresh window on the same settings shows the same names; an existing install keeps what it was called.
    config = load_config(config_file)
    config = replace(config, accounts=(*config.accounts, AccountRef("Dad", "old@example.invalid", tmp_path / "s" / "dad")))
    write_config_file(config_file, config)
    UiState(state_path_for(config)).set(FIRST_RUN_KEY, "sign-in")
    again, _ = _collecting_window(config, config_file)
    try:
        assert again.first_run.step == STEP_SIGN_IN
        words = [label.text() for label in again.first_run.findChildren(QLabel)]
        assert {"You", "Nora", "Dad"} <= set(words)
        # Step 3 speaks of the people by name, "you" for You.
        recent, _ = period_choices(config, TODAY)
        assert recent.detail == "October 1 to today, from you, Nora and Dad"
    finally:
        again.close()


def test_a_failed_sign_in_says_why_in_plain_words_under_that_person(qapp, tmp_path: Path) -> None:
    from photoflow.icloud.reasons import Reason, message_for

    window, _, _ = _at_step_two(qapp, tmp_path)
    flow = window.first_run
    try:
        for name, apple_id in (("You", "me@example.invalid"), ("Nora", "nora@example.invalid")):
            flow.name_input.setText(name)
            flow.apple_id_input.setText(apple_id)
            flow.add_account.click()
        flow.signed_in.update({"You": "needs", "Nora": "needs"})

        def fail(name: str, reason: Reason):
            job = Job(JobKind.AUTH, name)
            flow._on_line(f"{name}: {message_for(reason)}")
            flow._on_job_finished(JobResult(job, RunStatus.AUTH_REQUIRED, ExitCode.AUTH_REQUIRED))

        def problems():
            return [label.text() for label in flow.findChildren(QLabel) if label.property("status") == "bad" and label.text() and label.isVisibleTo(flow)]

        fail("Nora", Reason.AUTH_MFA_REJECTED)
        assert flow.sign_in_problem == ("Nora", "iCloud didn't accept the code. A fresh one is needed.")
        assert problems() == ["iCloud didn't accept the code. A fresh one is needed."]
        # The error sits in Nora's row, not in a status line at the bottom.
        holder = next(w for w in flow.findChildren(QWidget) if getattr(w, "sign_in_problem", None) is not None and w.isVisibleTo(flow))
        assert "Nora" in [label.text() for label in holder.findChildren(QLabel)]
        # One at a time: another person's failure replaces the first.
        fail("You", Reason.PROVIDER_THROTTLED)
        assert problems() == ["iCloud asked PhotoFlow to slow down. Try again in a little while."]
        # The quiet check at launch says nothing about a person who has simply not signed in yet.
        flow.sign_in_problem = None
        flow._on_job_finished(JobResult(Job(JobKind.AUTH_STATUS, "Nora"), RunStatus.AUTH_REQUIRED, ExitCode.AUTH_REQUIRED))
        assert problems() == []
        # A good sign-in clears it.
        fail("Nora", Reason.AUTH_FAILED)
        flow._on_job_finished(JobResult(Job(JobKind.AUTH, "Nora"), RunStatus.OK, ExitCode.OK))
        assert problems() == [] and flow.signed_in["Nora"] == "ok"
        # Adding someone with a bad entry clears a sign-in problem and shows the entry's own.
        fail("You", Reason.AUTH_FAILED)
        flow.name_input.setText("Pat")
        flow.apple_id_input.setText("nope")
        flow.add_account.click()
        assert flow.sign_in_problem is None and flow.account_error.text().startswith("Type the Apple ID")
    finally:
        window.close()


def test_every_stored_sign_in_text_becomes_plain_words_and_nothing_raw_gets_through() -> None:
    from photoflow.icloud.reasons import Reason, message_for

    for reason in Reason:
        text = sign_in_words(message_for(reason), "Nora")
        assert text and "{" not in text
        assert message_for(reason) not in text
        for raw in ("throttled", "terminal", "photoflow auth", "indexing", "two-factor", "Session", "response"):
            assert raw not in text, (reason, text)
    assert sign_in_words(message_for(Reason.AUTH_MFA_REQUIRED), "You") == "iCloud needs you to sign in again."
    assert sign_in_words(message_for(Reason.AUTH_MFA_REQUIRED), "Nora") == "iCloud needs Nora to sign in again."
    for reason in Reason:
        line = sign_in_words(message_for(reason), "You")
        assert "{" not in line and " You " not in line, (reason, line)
    assert sign_in_words(message_for(Reason.PROVIDER_CONNECTION_ERROR), "Nora") == "PhotoFlow couldn't reach iCloud."
    # Text that is not one of the fixed messages (an older version, a crash, a provider's own words) is never shown.
    for odd in ("Traceback (most recent call last): boom", "HTTP 503 at https://p01-setup.icloud.com/x?token=abc", "", None):
        assert sign_in_words(odd, "Nora") == "PhotoFlow couldn't sign in. Try again in a little while."
    assert plain_entry_error("Nora", "nora@example.invalid", {"nora"}) == "Someone is already called Nora. Use a different name."
    assert plain_entry_error("Nora", "nora@example.invalid", set()) is None


def test_step_two_adds_a_folder_through_sources_own_dialog(qapp, tmp_path: Path, monkeypatch) -> None:
    window, submitted, config_file = _at_step_two(qapp, tmp_path)
    flow = window.first_run
    camera = tmp_path / "DCIM"
    camera.mkdir()

    def fake_exec(dialog):
        dialog.name_input.setText("Camera-card")
        dialog.path_input.setText(str(camera))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr("photoflow.gui.sources.AddFolderDialog.exec", fake_exec)
    try:
        assert flow.add_folder.text() == "Add a folder instead" and flow.add_folder.property("variant") == "ghost"
        flow.add_folder.click()
        saved = load_config(config_file)
        assert [source.name for source in saved.local_sources] == ["Camera-card"]
        assert flow.sign_in_continue.isEnabled()
        texts = [label.text() for label in flow.findChildren(type(flow.sign_in_note))]
        assert "A folder on this computer" in texts and str(camera) in texts
        assert _acted(submitted) == []
        flow.sign_in_continue.click()
        assert flow.step == STEP_IMPORT
        assert UiState(state_path_for(saved)).get(FIRST_RUN_KEY) == "import"
    finally:
        window.close()


def test_resuming_at_step_two_checks_the_sessions_without_prompting(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path, accounts=(AccountRef("Home", "home@example.invalid", tmp_path / "sessions" / "Home"),))
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    UiState(state_path_for(config)).set(FIRST_RUN_KEY, "sign-in")
    submitted: list[Job] = []
    monkeypatch.setattr(RunController, "submit_all", lambda self, jobs: len([submitted.append(job) for job in jobs]))
    window, _ = _collecting_window(config, config_file)
    try:
        assert window.first_run.step == STEP_SIGN_IN
        assert {job.kind for job in _acted(submitted)} == {JobKind.AUTH_STATUS}
        assert _acted(submitted)[-1].account == "Home"
    finally:
        window.close()


@pytest.mark.parametrize("answer", ["No", "Yes"])
def test_removing_an_account_drops_its_signed_in_mark_only_when_it_is_really_removed(qapp, tmp_path: Path, monkeypatch, answer: str) -> None:
    config = _config(tmp_path, accounts=(AccountRef("Home", "home@example.invalid", tmp_path / "sessions" / "Home"),))
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    UiState(state_path_for(config)).set(FIRST_RUN_KEY, "sign-in")
    window, _ = _collecting_window(config, config_file)
    flow = window.first_run
    monkeypatch.setattr("photoflow.gui.sources._confirm", lambda *args, **kwargs: answer == "Yes")
    try:
        flow.signed_in["Home"] = "ok"
        flow._render_accounts()
        flow._remove_account("Home")
        if answer == "No":
            assert [account.name for account in load_config(config_file).accounts] == ["Home"]
            assert flow.signed_in == {"Home": "ok"}
            texts = [label.text() for label in flow.findChildren(type(flow.sign_in_note))]
            assert "✓ Signed in" in texts
        else:
            assert load_config(config_file).accounts == ()
            assert flow.signed_in == {}
    finally:
        window.close()


# -- step 3: first import ---------------------------------------------------


def test_period_choices_come_from_today_and_the_book_year_start() -> None:
    config = _config(Path("/tmp/never-used"), accounts=(AccountRef("You", "h@example.invalid", Path("s")), AccountRef("Nora", "s@example.invalid", Path("t"))))
    recent, year = period_choices(config, TODAY)
    # Recent photos reach today: last month plus this month so far.
    assert recent.title == "Recent photos"
    assert recent.spec == "2026-10..2026-11" and recent.detail == "October 1 to today, from you and Nora"
    assert year.title == "This photo book year so far"
    assert year.spec == "2026-04..2026-11" and year.detail == "April 1 to today"
    # Before the book year's first day the span starts the year before.
    _, early = period_choices(config, date(2026, 2, 10))
    assert early.spec == "2025-04..2026-02"
    # The first month of a book year is one month, not a range.
    _, first = period_choices(config, date(2026, 4, 3))
    assert first.spec == "2026-04"
    # A folder on this computer is not mentioned; it brings in whatever is new, whatever the choice says.
    with_folder = replace(config, local_sources=(LocalSourceRef("Camera", Path("c")),))
    assert period_choices(with_folder, TODAY)[0].detail == "October 1 to today, from you and Nora"
    only_folder = replace(config, accounts=(), local_sources=(LocalSourceRef("Camera", Path("c")),))
    assert period_choices(only_folder, TODAY)[0].detail == "October 1 to today"
    # In January, "last month" is December of the year before.
    assert period_choices(config, date(2027, 1, 9))[0].spec == "2026-12..2027-01"


def _at_step_three(qapp, tmp_path: Path, monkeypatch, **sources):
    config = _config(tmp_path, **sources)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    UiState(state_path_for(config)).set(FIRST_RUN_KEY, "import")
    installs = []
    monkeypatch.setattr(welcome, "install_task", lambda definition, stream: installs.append(definition) or 0)
    window, submitted = _collecting_window(config, config_file)
    window.show()
    assert window.first_run.step == STEP_IMPORT
    return window, submitted, installs


def _pump(qapp, predicate, seconds: float = 5.0) -> bool:
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_step_three_defaults_to_recent_photos_and_start_runs_one_job_installs_the_schedule_once_and_lands_on_home(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("You", "home@example.invalid", tmp_path / "s" / "You"),)
    window, submitted, installs = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    try:
        assert flow.recent_card.radio.isChecked()
        assert flow.recent_card.detail.text() == "October 1 to today, from you"
        # The nightly check box is in plain sight and ticked.
        assert flow.nightly.isVisibleTo(flow) and flow.nightly.isChecked()
        assert flow.nightly.text() == "Check for new photos every night at 2:00 AM"
        assert "Your computer needs to be on." in [label.text() for label in flow.findChildren(QLabel)]
        assert flow.book_year_card.detail.text() == "April 1 to today"
        assert flow.custom_card.radio.text() == "Another time..."
        assert not flow.custom_row.isVisibleTo(flow)
        assert flow.import_now.text() == "Start" and flow.import_now.isEnabled()
        flow.import_back.click()
        assert flow.step == STEP_SIGN_IN
        flow.sign_in_continue.click()
        assert flow.step == STEP_IMPORT and flow.recent_card.radio.isChecked()

        flow.import_now.click()
        syncs = [job for job in submitted if job.kind == JobKind.SYNC]
        assert len(syncs) == 1 and syncs[0].period == "2026-10..2026-11" and syncs[0].account == "*"
        assert not window.first_run_active
        assert window.tabs.currentWidget() is window.home and window.sidebar.isVisible()
        assert UiState(state_path_for(window.config)).get(FIRST_RUN_KEY) is None
        assert _pump(qapp, lambda: flow.schedule_ok is not None)
        assert flow.schedule_ok is True and len(installs) == 1
        assert installs[0].start_time == "02:00" and installs[0].log_dir == str(window.config.audit_log_dir.resolve())
        flow.import_now.click()
        assert len([job for job in submitted if job.kind == JobKind.SYNC]) == 1 and len(installs) == 1

        # Home's own message is the one progress surface while the chain runs, with Stop its one button.
        window.home.on_started(syncs[0])
        assert window.home.work.isVisibleTo(window.home) and window.home.import_more.isHidden()
        assert window.home.status_button.text() == "Stop"

        # It lands on Home and stays there: no jump to Photos, no banner in the app's own words about steps.
        result = JobResult(syncs[0], RunStatus.OK, ExitCode.OK, payload=_report())
        window.home.on_finished(result)
        flow._on_job_finished(result)
        assert window.tabs.currentWidget() is window.home and window.navigation["Home"].isChecked()
        assert not window.tab_widgets["browser"].banner.isVisibleTo(window.tab_widgets["browser"])
    finally:
        window.close()


def test_unticking_the_nightly_box_starts_the_photos_and_installs_no_task(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, submitted, installs = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    try:
        flow.nightly.setChecked(False)
        flow.import_now.click()
        syncs = [job for job in submitted if job.kind == JobKind.SYNC]
        assert len(syncs) == 1
        qapp.processEvents()
        assert installs == [] and flow.schedule_installs == 0 and flow.schedule_wanted is False
        assert window.tabs.currentWidget() is window.home
    finally:
        window.close()


def test_step_three_book_year_custom_days_and_everything_set_the_period(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, submitted, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    try:
        flow.book_year_card.radio.setChecked(True)
        assert flow.chosen_spec() == "2026-04..2026-11"
        flow.custom_card.radio.setChecked(True)
        picker = flow.picker
        assert picker.isVisibleTo(flow)
        # The same sheet Home has: this book year first, every earlier one after it, opening on last year's book.
        assert picker.choice.itemText(0) == "April 2026 to March 2027" and picker.choice.itemText(1) == "April 2025 to March 2026"
        assert flow.chosen_spec() == "book-year:2025" and picker.year_note.text() == "Last year's book"
        picker.choice.setCurrentIndex(0)
        assert flow.chosen_spec() == "book-year:2026" and picker.year_note.text() == "This year's book so far"
        picker.choose_book_year(2025)
        assert flow.chosen_spec() == "book-year:2025"
        picker.choose_custom(date(2026, 6, 1), date(2026, 8, 31))
        assert flow.chosen_spec() == "range:2026-06-01..2026-08-31"
        picker.choose_custom(date(2026, 8, 31), date(2026, 6, 1))
        assert flow.chosen_spec() is None
        flow.import_now.click()
        assert flow.import_status.text() == "The end date is before the start date."
        assert not [job for job in submitted if job.kind == JobKind.SYNC]
        picker.choose_custom(date(2026, 6, 1), date(2026, 8, 31))
        flow.import_now.click()
        syncs = [job for job in submitted if job.kind == JobKind.SYNC]
        assert len(syncs) == 1 and syncs[0].period == "range:2026-06-01..2026-08-31"
    finally:
        window.close()


def test_step_three_everything_is_one_choice_away(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, submitted, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    try:
        flow.custom_card.radio.setChecked(True)
        flow.picker.choose_everything()
        assert flow.chosen_spec() == "all" and "can take a day or more" in flow.picker.all_note.text()
        flow.import_now.click()
        assert [job.period for job in submitted if job.kind == JobKind.SYNC] == ["all"]
    finally:
        window.close()


def test_a_nightly_check_that_could_not_be_set_up_is_logged_and_home_offers_to_turn_it_on(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, _, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    monkeypatch.setattr(welcome, "_ScheduleInstall", lambda *args: type("Idle", (), {"start": lambda self: None})())
    try:
        flow.import_now.click()
        flow._on_schedule_result(False, "schtasks said no")
        assert flow.schedule_ok is False
        assert any("The nightly check could not be set up: schtasks said no" in line for line in window.home.log_lines)
        assert window.tabs.currentWidget() is window.home
    finally:
        window.close()


def test_home_reads_again_when_the_nightly_task_finishes_installing(qapp, tmp_path: Path, monkeypatch) -> None:
    from test_qt_layer import _dashboard

    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, submitted, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    monkeypatch.setattr(welcome, "_ScheduleInstall", lambda *args: type("Idle", (), {"start": lambda self: None})())
    reads = lambda: [job for job in submitted if job.kind == JobKind.DASHBOARD]
    try:
        flow.import_now.click()
        # Let every read the window queued while setting up land, so Home is idle.
        window.controller.job_finished.emit(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        assert not window.home.pending
        before = len(reads())
        # A task that could not be installed changes nothing Home says.
        flow._on_schedule_result(False, "schtasks said no")
        assert len(reads()) == before
        # Once it is installed Home reads again, so its next-check line stops offering to turn the check on.
        flow._on_schedule_result(True, "")
        assert len(reads()) == before + 1
    finally:
        window.close()


def test_a_read_already_in_flight_when_the_task_installs_is_followed_by_another(qapp, tmp_path: Path, monkeypatch) -> None:
    from test_qt_layer import _dashboard

    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, submitted, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    monkeypatch.setattr(welcome, "_ScheduleInstall", lambda *args: type("Idle", (), {"start": lambda self: None})())
    reads = lambda: [job for job in submitted if job.kind == JobKind.DASHBOARD]
    try:
        flow.import_now.click()
        window.controller.job_finished.emit(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        window.home.pending = True  # a read that began before the task existed
        before = len(reads())
        flow._on_schedule_result(True, "")
        assert len(reads()) == before  # not piled on top of the one in flight
        # When that read lands, Home (which hears first) has cleared its pending flag; the first run asks again.
        finished = JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard())
        window.controller.job_finished.emit(finished)
        assert len(reads()) == before + 1
        # Only once: the next read finishing does not ask again.
        window.controller.job_finished.emit(finished)
        assert len(reads()) == before + 1
    finally:
        window.close()


def test_step_three_without_sources_cannot_import(qapp, tmp_path: Path, monkeypatch) -> None:
    window, submitted, _ = _at_step_three(qapp, tmp_path, monkeypatch)
    flow = window.first_run
    try:
        assert not flow.import_now.isEnabled()
        assert flow.import_note.text() == "Add a person or a folder first."
        flow._import_now()
        assert _acted(submitted) == []
    finally:
        window.close()


# -- Home afterwards ----------------------------------------------------------


def test_home_imports_a_chosen_book_year_leaving_the_standing_period_alone(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui import home as home_module

    config = _config(tmp_path, accounts=(AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),))
    window, submitted = _collecting_window(config, tmp_path / "config.toml")
    try:
        assert not window.first_run_active and window.tabs.currentWidget() is window.home
        def answer(dialog):
            picker = dialog.picker
            picker.set_today(TODAY)
            assert picker.choice.itemText(1) == "April 2025 to March 2026"
            picker.choice.setCurrentIndex(1)
            assert picker.spec() == "book-year:2025"
            return QDialog.DialogCode.Accepted

        # "Get earlier photos..." is the only way to the picker; it is not a card on Home.
        assert window.home.import_more.text() == "Get earlier photos..."
        monkeypatch.setattr(home_module.EarlierPhotos, "exec", answer)
        window.home.import_more.click()
        assert [job.kind for job in _acted(submitted)] == [JobKind.SYNC] and _acted(submitted)[0].period == "book-year:2025"
        assert window.home.period == "last-month"
    finally:
        window.close()


# -- both themes, both widths -------------------------------------------------


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1000, 1280])
def test_every_step_renders_in_both_themes_and_widths(qapp, tmp_path: Path, theme: str, width: int, monkeypatch) -> None:
    light_greys = {0xD9DEE5, 0xEDF0F4, 0xFFFFFF}
    config_file = tmp_path / "cfg" / "config.toml"
    window, _ = _collecting_window(None, config_file)
    apply_theme(qapp, theme)
    flow = window.first_run
    try:
        window.resize(width, 800)
        window.show()
        for step in (STEP_FOLDERS, STEP_SIGN_IN, STEP_IMPORT):
            if step == STEP_SIGN_IN:
                _fill_folders(flow, tmp_path)
                flow.folders_continue.click()
                flow.name_input.setText("You")
                flow.apple_id_input.setText("home@example.invalid")
                flow.add_account.click()
            elif step == STEP_IMPORT:
                flow.sign_in_continue.click()
            assert flow.step == step
            qapp.processEvents()
            assert window.width() == width
            assert not window.sidebar.isVisible()
            assert flow.pages.currentWidget().sizeHint().width() <= width
            if theme == "dark":
                image = flow.pages.currentWidget().grab().toImage()
                seen = {image.pixel(x, y) & 0xFFFFFF for x in range(0, image.width(), 4) for y in range(0, image.height(), 4)}
                assert not (seen & light_greys), step
    finally:
        apply_theme(qapp, "light")
        window.close()


# -- the real chain -------------------------------------------------------------


def test_start_runs_the_real_chain_and_lands_on_home(qapp, tmp_path: Path, monkeypatch) -> None:
    from synthetic_media import jpeg_bytes, tiff_bytes

    camera = tmp_path / "DCIM"
    camera.mkdir()
    (camera / "IMG_0001.jpg").write_bytes(jpeg_bytes(tiff_bytes(datetime_original="2026:10:12 09:00:00", offset_original="-05:00")))
    config = _config(tmp_path, local_sources=(LocalSourceRef("Camera", camera),))
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    UiState(state_path_for(config)).set(FIRST_RUN_KEY, "import")
    installs = []
    monkeypatch.setattr(welcome, "install_task", lambda definition, stream: installs.append(definition) or 0)
    window = MainWindow(config, context=LaunchContext(config_path=config_file), check_sessions_on_launch=False)
    window.first_run.set_today(TODAY)
    results = []
    window.controller.job_finished.connect(results.append)
    try:
        assert window.first_run.step == STEP_IMPORT
        window.first_run.import_now.click()
        assert window.tabs.currentWidget() is window.home and not window.sidebar.isHidden()
        assert _pump(qapp, lambda: any(r.job.kind == JobKind.SYNC for r in results), 60)
        result = next(r for r in results if r.job.kind == JobKind.SYNC)
        assert result.ok
        assert [step.step for step in result.payload.steps][:3] == ["import-local", "dates", "place"]
        assert list(config.library_root.rglob("*.jpg"))
        # The new Home is where it lands; it does not jump to Photos.
        assert window.navigation["Home"].isChecked() and window.tabs.currentWidget() is window.home
        assert _pump(qapp, lambda: window.first_run.schedule_ok is not None, 10)
        assert len(installs) == 1
        assert UiState(state_path_for(config)).get(FIRST_RUN_KEY) is None
    finally:
        assert _pump(qapp, lambda: not window.controller.busy, 60)
        window.close()


# -- the UX review round (pf-ux-rev7a) --------------------------------------------


def test_settings_applied_during_setup_shows_no_strip_and_home_has_its_words_back_after_start(qapp, tmp_path: Path) -> None:
    from test_qt_layer import _dashboard

    window, _ = _collecting_window(None, tmp_path / "cfg" / "config.toml")
    window.show()
    flow = window.first_run
    try:
        _fill_folders(flow, tmp_path)
        flow.folders_continue.click()
        # The library read and a finished sign-in leave the setup screen alone.
        window.home.on_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        window.home.on_finished(JobResult(Job(JobKind.AUTH, "Home"), RunStatus.OK, ExitCode.OK))
        assert window.tabs.currentWidget() is flow
        # Settings applied during setup (from the page behind it) does not bring the strip or the sidebar out either.
        assert window.settings_page.set_folder("exp", str(tmp_path / "Elsewhere"))
        assert not window.sidebar.isVisible()
        window._end_first_run()
        assert window.sidebar.isVisible() and window.tabs.currentWidget() is window.home
    finally:
        window.close()


def test_back_keeps_a_photo_book_folder_settings_changed_meanwhile(qapp, tmp_path: Path) -> None:
    config_file = tmp_path / "cfg" / "config.toml"
    window, _ = _collecting_window(None, config_file)
    flow = window.first_run
    try:
        _fill_folders(flow, tmp_path)
        flow.folders_continue.click()
        page = window.settings_page
        assert page.set_folder("exp", str(tmp_path / "Elsewhere" / "Export"))
        assert page.set_folder("log", str(tmp_path / "Elsewhere" / "Logs"))
        assert load_config(config_file).export_root == tmp_path / "Elsewhere" / "Export"
        flow.sign_in_back.click()
        assert flow.photos_folder() == tmp_path / "PhotoFlow"
        flow.folders_continue.click()
        # The one answer did not change, so the folders Settings chose are left as they were.
        assert load_config(config_file).export_root == tmp_path / "Elsewhere" / "Export"
        assert load_config(config_file).audit_log_dir == tmp_path / "Elsewhere" / "Logs"
        # A new answer moves the photos folder and still leaves a photo book folder Settings chose alone.
        flow.sign_in_back.click()
        flow.set_photos_folder(tmp_path / "Moved")
        flow.folders_continue.click()
        assert load_config(config_file).library_root == tmp_path / "Moved"
        assert load_config(config_file).export_root == tmp_path / "Elsewhere" / "Export"
    finally:
        window.close()


def test_the_cleared_first_run_marker_survives_the_photos_screens_own_state_writes(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, _, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    browser = window.tab_widgets["browser"]
    try:
        assert browser.state.get(FIRST_RUN_KEY) == "import"
        window.first_run.import_now.click()
        assert UiState(state_path_for(window.config)).get(FIRST_RUN_KEY) is None
        # The Photos screen's store was loaded before the marker went; its next write must not bring it back.
        browser.show_inspector(False)
        browser.state.set("browser.inspector_width", 320)
        fresh = UiState(state_path_for(window.config))
        assert fresh.get(FIRST_RUN_KEY) is None
        assert fresh.get("browser.inspector_width") == 320
        assert first_run_stage(window.config, tmp_path / "config.toml") is None
    finally:
        window.close()


def test_choice_cards_show_which_one_is_chosen(qapp, tmp_path: Path, monkeypatch) -> None:
    accounts = (AccountRef("Home", "home@example.invalid", tmp_path / "s" / "Home"),)
    window, _, _ = _at_step_three(qapp, tmp_path, monkeypatch, accounts=accounts)
    flow = window.first_run
    try:
        assert flow.recent_card.property("selected") is True
        assert flow.book_year_card.property("selected") is False
        flow.book_year_card.radio.setChecked(True)
        assert flow.recent_card.property("selected") is False
        assert flow.book_year_card.property("selected") is True
        # The outline and the filled ring come from the lattice theme, so every radio in the app matches.
        assert "QRadioButton::indicator" in qapp.styleSheet() and "QCheckBox::indicator" in qapp.styleSheet()
    finally:
        window.close()


# -- the words ------------------------------------------------------------------

#: Section 6 of the redesign report: words a person at home does not use.
BANNED = re.compile(
    r"\b(source|sources|sync|syncing|staging|downloads folder|period|session|sessions|nickname|catalog|shutterfly export|not set up yet)\b",
    re.IGNORECASE,
)


def _banned_in(words: list[str]) -> list[str]:
    return [text for text in words if BANNED.search(text)]


def test_no_banned_term_is_visible_on_any_step(qapp, tmp_path: Path, monkeypatch) -> None:
    config_file = tmp_path / "cfg" / "config.toml"
    window, _ = _collecting_window(None, config_file)
    flow = window.first_run
    window.show()
    try:
        seen = {}
        seen[STEP_FOLDERS] = flow.visible_words()
        assert "Where should your photos go?" in seen[STEP_FOLDERS] and "Continue" in seen[STEP_FOLDERS]
        _fill_folders(flow, tmp_path)
        flow.folders_continue.click()
        flow.name_input.setText("You")
        flow.apple_id_input.setText("me@example.invalid")
        flow.add_account.click()
        flow.name_input.setText("Nora")
        flow.apple_id_input.setText("nope")
        flow.add_account.click()
        qapp.processEvents()
        seen["entry"] = flow.visible_words()
        assert "Type the Apple ID email address, like name@icloud.com." in seen["entry"]
        flow.signed_in["You"] = "bad"
        flow._on_line("You: iCloud rejected the sign-in.")
        flow._on_job_finished(JobResult(Job(JobKind.AUTH, "You"), RunStatus.AUTH_REQUIRED, ExitCode.AUTH_REQUIRED))
        qapp.processEvents()  # rows added to a shown window are shown on the next turn
        seen[STEP_SIGN_IN] = flow.visible_words()
        assert "Whose photos are they?" in seen[STEP_SIGN_IN] and "Add a folder instead" in seen[STEP_SIGN_IN]
        assert "iCloud didn't accept the sign-in." in seen[STEP_SIGN_IN]
        flow.sign_in_continue.click()
        seen[STEP_IMPORT] = flow.visible_words()
        flow.custom_card.radio.setChecked(True)
        seen["custom"] = flow.visible_words()
        assert "Which photos should PhotoFlow get first?" in seen[STEP_IMPORT] and "Start" in seen[STEP_IMPORT]
        for step, words in seen.items():
            assert _banned_in(words) == [], (step, _banned_in(words))
        # Also the header and the step names, which every step shows.
        assert all(not BANNED.search(title) for title in welcome.STEP_TITLES)
    finally:
        window.close()


def test_no_banned_term_in_any_message_the_first_run_can_write(qapp) -> None:
    from photoflow.icloud.reasons import Reason, message_for

    messages = [sign_in_words(message_for(reason), name) for reason in Reason for name in ("You", "Nora")]
    messages += [sign_in_words(None, "Nora"), welcome.GENERIC_SIGN_IN_ERROR, welcome.nightly_words(), welcome.NIGHTLY_NOTE]
    for name, apple_id, taken in (("", "", set()), ("a b", "x@y.z", set()), ("Nora", "x@y.z", {"nora"}), ("Nora", "x", set())):
        messages.append(plain_entry_error(name, apple_id, taken))
    for problem in ("", "/proc/x/y"):
        messages.append(folder_problem(problem))
    messages = [m for m in messages if m]
    assert messages and _banned_in(messages) == []
