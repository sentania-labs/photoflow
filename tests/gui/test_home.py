"""Exercise the real sidebar shell and Home, using only synthetic data."""
import os
from dataclasses import replace

import pytest
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QLabel, QPushButton
from photoflow.gui.app import build_offline_config
from photoflow.gui.engine import Job, JobKind, JobResult
from photoflow.gui.main_window import MainWindow
from photoflow.gui.theme import apply_theme
from photoflow.exit_codes import RunStatus, ExitCode
from photoflow.cli import LocalSourceRef
from test_qt_layer import qapp, _dashboard, _problem_dashboard, pump_until


def shown(home):
    """Every word on Home a person can see: labels and buttons that are visible."""
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    widgets = [*home.findChildren(QLabel), *home.findChildren(QPushButton)]
    return [item.text() for item in widgets if item.text() and item.isVisibleTo(home)]


def buttons(home):
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    return [item.text() for item in home.findChildren(QPushButton) if item.isVisibleTo(home)]


def click(home, text):
    next(item for item in home.findChildren(QPushButton) if item.text() == text and item.isVisibleTo(home)).click()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1000, 1280])
def test_sidebar_and_home_states(qapp, theme, width):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        apply_theme(qapp, theme)
        window.resize(width, 800)
        window.show()
        window.home.render(_dashboard())
        qapp.processEvents()
        assert window.width() == width
        assert list(window.navigation) == ["Home", "Photos", "Photo books", "Settings"]
        for name in window.navigation:
            window.navigation[name].click()
            assert window.navigation[name].isChecked()
            # No page carries a status strip: each says its own news.
            assert not hasattr(window, "activity")
        window.navigation["Home"].click()
        assert window.tabs.currentWidget() is window.home
        texts = shown(window.home)
        assert "Your photos are up to date" in texts and "Check now" in texts
        window.home.render(_problem_dashboard())
        assert any("need a date" in item for item in shown(window.home))
        job = Job(JobKind.SYNC, "*")
        window.home.on_started(job)
        window.home.on_audit("sync.step_started", {"step": "download", "source": "Studio"})
        window.home.on_audit("sync.step", {"step": "download", "source": "Studio", "outcome": "ok"})
        assert window.home.progress.value() > 0
        window.navigation["Photos"].click()
        assert window.home_working.isVisibleTo(window)
        window.home.on_finished(JobResult(job, RunStatus.STOPPED, ExitCode.INCOMPLETE))
        window.home.on_idle(True)
        assert window.home_working.isHidden()
        window.navigation["Home"].click()
        window.home.on_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR, "database is locked"))
        qapp.processEvents()
        assert "PhotoFlow is open in another window" in shown(window.home)
        assert not window.home.import_more.isEnabled()
        window.home.on_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        assert "Your photos are up to date" in shown(window.home)
        assert window.home.import_more.isEnabled()
    finally:
        window.close()


def test_sidebar_is_home_photos_export_with_settings_at_the_bottom(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    try:
        window.show()
        qapp.processEvents()
        top = [window.navigation[name].geometry().y() for name in ("Home", "Photos", "Photo books")]
        assert top == sorted(top)
        assert window.navigation["Settings"].geometry().y() > top[-1]
        # The version and About button are not in the sidebar; they live in Settings, About.
        assert not hasattr(window, "about_button") and not hasattr(window, "version_label")
        # The one thing beside a name is the small count on Photos, and it is out of sight until some photos may be in the wrong folder.
        assert window.photos_badge.isHidden()
    finally:
        window.close()


def test_sync_now_runs_real_chain_in_order_from_gui(qapp, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    from synthetic_media import jpeg_bytes, tiff_bytes
    (source / "sample.jpg").write_bytes(jpeg_bytes(tiff_bytes(datetime_original="2026:10:12 09:00:00", offset_original="-05:00")))
    config = replace(build_offline_config(), accounts=(),
                     local_sources=(LocalSourceRef("Camera", source),),
                     staging_root=tmp_path / "staging", library_root=tmp_path / "library",
                     catalog_path=tmp_path / "catalog.sqlite", audit_log_dir=tmp_path / "logs")
    window = MainWindow(config, check_sessions_on_launch=False)
    results = []
    window.controller.job_finished.connect(results.append)
    try:
        window.home.sync_now()
        assert pump_until(qapp, lambda: any(r.job.kind == JobKind.SYNC for r in results), timeout=30)
        result = next(r for r in results if r.job.kind == JobKind.SYNC)
        # the documented contract: a check gets photos and files them. Nothing after `place` is a step of it.
        assert [step.step for step in result.payload.steps] == ["import-local", "dates", "place"]
        assert result.ok
        assert list(config.library_root.rglob("*.jpg"))
    finally:
        assert pump_until(qapp, lambda: not window.controller.busy, timeout=30)
        window.close()


def test_check_now_is_the_one_button_when_all_is_well_and_uses_the_standing_period(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    submitted = []
    window.controller.submit = lambda job: submitted.append(job) or True
    try:
        window.home.render(_dashboard())
        assert buttons(window.home).count("Check now") == 1
        window.home.period = "book-year:2026"
        window.home.status_button.click()
        assert submitted[-1].kind == JobKind.SYNC and submitted[-1].period == "book-year:2026"
    finally:
        window.close()


def test_get_earlier_photos_is_a_footer_button_and_the_picker_is_not_a_card(qapp, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from photoflow.gui import home as home_module

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    submitted = []
    window.controller.submit = lambda job: submitted.append(job) or True
    try:
        window.home.render(_dashboard())
        assert "Get earlier photos..." in buttons(window.home)
        assert not any(w.__class__.__name__ == "PeriodPicker" for w in window.home.findChildren(QLabel.__mro__[1]) if w.isVisibleTo(window.home))
        picked = []
        monkeypatch.setattr(home_module.EarlierPhotos, "exec", lambda dialog: (picked.append(dialog.picker.spec()), QDialog.DialogCode.Accepted)[1])
        window.home.import_more.click()
        assert submitted[-1].kind == JobKind.SYNC and submitted[-1].period == picked[0]
        monkeypatch.setattr(home_module.EarlierPhotos, "exec", lambda dialog: QDialog.DialogCode.Rejected)
        count = len(submitted)
        window.home.import_more.click()
        assert len(submitted) == count
    finally:
        window.close()


def test_working_shows_one_message_with_stop_and_a_count_under_home(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.controller.engine.request_stop = lambda: True
    try:
        window.show()
        window.home.render(_dashboard())
        job = Job(JobKind.SYNC, "*")
        window.home.on_started(job)
        window.home.on_audit("sync.step_started", {"step": "download", "source": "personal"})
        for _ in range(3):
            window.home.on_audit("asset.downloaded", {"account": "personal", "filename": "IMG_1.HEIC"})
        texts = shown(window.home)
        assert "Getting new photos from personal..." in texts
        assert any(text.startswith("3 so far.") for text in texts)
        assert "Stop" in texts and "Check now" not in texts and "Get earlier photos..." not in texts
        assert window.home.work.isVisibleTo(window.home)
        assert window.home_working_text.text() == "3 new" and window.home_working.isVisibleTo(window)
        window.home.on_audit("sync.step", {"step": "download", "source": "personal", "outcome": "ok"})
        window.home.on_audit("sync.step_started", {"step": "place", "source": "personal"})
        assert "Putting your photos in folders..." in shown(window.home)
        click(window.home, "Stop")
        assert "Stopping..." in shown(window.home)
        window.home.on_finished(JobResult(job, RunStatus.OK, ExitCode.OK))
        assert not window.home_working.isVisibleTo(window)
    finally:
        window.close()


def test_download_job_shows_an_indeterminate_bar_not_an_invented_total(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.home.render(_dashboard())
        window.home.on_started(Job(JobKind.DOWNLOAD, "personal"))
        assert (window.home.progress.minimum(), window.home.progress.maximum()) == (0, 0)
    finally:
        window.close()


def test_check_now_stays_available_while_a_background_batch_runs(qapp, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from photoflow.gui.qt_bridge import RunController

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.home.render(_dashboard())
        window.home.on_idle(True)
        assert window.home.status_button.isEnabled()
        monkeypatch.setattr(RunController, "busy", property(lambda self: True))
        window.home.recent_index = SimpleNamespace(items=(), thumbnails_root=tmp_path)
        window.home.on_finished(JobResult(Job(JobKind.THUMBNAILS, "*"), RunStatus.OK, ExitCode.OK))
        window.home.on_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        assert window.home.status_button.isEnabled()
        # The engine being busy with something else is not a reason either the documented contract: only work
        # that collides with a check greys Check now.
        window.home.on_idle(False)
        assert window.home.status_button.isEnabled() and window.home.import_more.isEnabled()
        edit = Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2026-01-01")
        window.home.on_started(edit)
        assert not window.home.import_more.isEnabled()
        window.home.on_finished(JobResult(edit, RunStatus.OK, ExitCode.OK))
        window.home.on_idle(True)
        assert window.home.status_button.isEnabled() and window.home.import_more.isEnabled()
    finally:
        window.close()


def test_changed_or_missing_files_are_one_row_and_repair_asks_each_person(qapp):
    from photoflow.dashboard import SourceHealth, VerifyCard
    from test_qt_layer import _run

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    submitted = []
    opened = []
    window.controller.submit = lambda job: submitted.append(job) or True
    window.home.review_requested.connect(opened.append)
    try:
        verify = (VerifyCard("personal", _run(3, "personal", "verify", checked=9, ok=5, missing=3, outstanding=3)),
                  VerifyCard("family", _run(4, "family", "verify", checked=9, ok=8, missing=1, outstanding=1)))
        window.home.render(_dashboard(verify=verify))
        assert "4 photos in your folders were changed or removed" in shown(window.home)
        click(window.home, "Put them back")
        assert {(job.kind, job.account, job.repair) for job in submitted} == {
            (JobKind.VERIFY, "personal", True), (JobKind.VERIFY, "family", True)}

        local = SourceHealth("family", "local", _run(4, "family", "local", status="complete"), None, 0, False)
        card = VerifyCard("family", _run(5, "family", "verify", checked=9, ok=8, missing=1, outstanding=1))
        submitted.clear()
        window.home.render(replace(_dashboard(verify=(card,)), sources=(local,)))
        assert "Put them back" not in buttons(window.home)
        click(window.home, "Take a look")
        assert opened == ["verify"] and not [job for job in submitted if job.kind == JobKind.VERIFY]
        changed = VerifyCard("personal", _run(3, "personal", "verify", checked=9, missing=3, modified=1, outstanding=1))
        window.home.render(_dashboard(verify=(changed,)))
        assert "1 photo in your folders was changed or removed" in shown(window.home)
        assert "Put them back" not in buttons(window.home)
    finally:
        window.close()


def test_photos_that_need_a_date_are_a_second_thing_to_do(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    opened = []
    window.home.review_requested.connect(opened.append)
    try:
        window.home.render(_dashboard(held_by_reason={"unreadable": 1}))
        assert "1 photo needs a date" in shown(window.home)
        click(window.home, "Choose dates")
        assert opened == ["dates"]
        window.home.render(_dashboard(held_by_reason={}))
        assert "Choose dates" not in buttons(window.home)
    finally:
        window.close()


def test_settings_is_one_page_with_no_sub_navigation_and_about_behind_it(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.navigation["Settings"].click()
        assert window.navigation["Settings"].isChecked()
        assert window.tabs.currentWidget() is not window.home
        assert window.subnav.isHidden()
        window.settings_page.more.about.clicked.emit()
        assert window.settings_page.current_page() == "about"
        assert window.navigation["Settings"].isChecked()
    finally:
        window.close()


def test_a_short_job_is_named_while_it_runs_and_home_goes_back_to_normal_after(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.home.render(_dashboard())
        repair = Job(JobKind.VERIFY, "*", repair=True)
        window.home.on_started(repair)
        assert "Putting your photos back..." in shown(window.home)
        assert window.home.work.isHidden() and "Stop" not in buttons(window.home)
        assert window.home_working_text.text() == "Working"
        window.home.render(_dashboard())
        assert "Putting your photos back..." in shown(window.home)
        window.home.on_finished(JobResult(repair, RunStatus.OK, ExitCode.OK))
        assert "Your photos are up to date" in shown(window.home)
        batch = Job(JobKind.BATCH, "*", batch=type("B", (), {"label": "Move 3 photos to Trips/Paris"})())
        window.home.on_started(batch)
        assert "Updating photos..." in shown(window.home)
        assert "Trips" not in " ".join(shown(window.home))
        review = Job(JobKind.REVIEW_SET, "*", file_id=12, value="2024-01-01")
        window.home.on_started(review)
        assert "12" not in " ".join(shown(window.home))
    finally:
        window.close()


def _two_accounts_needing_sign_in():
    from photoflow.dashboard import SourceHealth
    from test_qt_layer import _run

    return replace(_problem_dashboard(), sources=(
        SourceHealth("personal", "icloud", _run(2, "personal", "download", status="needs_sign_in"), None, 1, True),
        SourceHealth("work", "icloud", _run(3, "work", "download", status="needs_sign_in"), None, 1, True),
    ))


def _sign_in_buttons(home):
    return sorted(text for text in buttons(home) if text.startswith("Sign in"))


def test_one_person_needing_sign_in_is_the_message_and_the_other_is_listed_underneath(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    submitted = []
    window.controller.submit = lambda job: submitted.append(job) or True
    try:
        window.home.render(_two_accounts_needing_sign_in())
        texts = shown(window.home)
        assert "personal needs to sign in to iCloud again" in texts
        assert "work needs to sign in to iCloud again" in texts
        assert _sign_in_buttons(window.home) == ["Sign in for personal", "Sign in for work"]
        window.home.status_button.click()
        assert (submitted[-1].kind, submitted[-1].account) == (JobKind.AUTH, "personal")
        click(window.home, "Sign in for work")
        assert (submitted[-1].kind, submitted[-1].account) == (JobKind.AUTH, "work")
    finally:
        window.close()


def test_signing_in_clears_the_person_without_downloading(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    submitted = []
    window.controller.submit = lambda job: submitted.append(job) or True
    try:
        dashboard = _problem_dashboard()
        window.home.render(dashboard)
        names = [s.name for s in dashboard.sources if s.needs_sign_in]
        assert names and f"Sign in for {names[0]}" in buttons(window.home)
        auth = Job(JobKind.AUTH, names[0])
        window.home.on_started(auth)
        window.home.on_finished(JobResult(auth, RunStatus.OK, ExitCode.OK))
        window.home.render(dashboard)
        assert not _sign_in_buttons(window.home)
        assert f"{names[0]} needs to sign in to iCloud again" not in shown(window.home)
        assert not any(job.kind in (JobKind.DOWNLOAD, JobKind.SYNC) for job in submitted)
    finally:
        window.close()


def test_sign_in_survives_jobs_for_other_people_and_ends_when_its_own_download_runs(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        dashboard = _two_accounts_needing_sign_in()
        window.home.render(dashboard)
        window.home.on_finished(JobResult(Job(JobKind.AUTH, "personal"), RunStatus.OK, ExitCode.OK))
        other = Job(JobKind.DOWNLOAD, "work")
        window.home.on_started(other)
        window.home.on_finished(JobResult(other, RunStatus.OK, ExitCode.OK))
        window.home.render(dashboard)
        assert _sign_in_buttons(window.home) == ["Sign in for work"]
        own = Job(JobKind.DOWNLOAD, "personal")
        window.home.on_started(own)
        window.home.on_finished(JobResult(own, RunStatus.AUTH_REQUIRED, ExitCode.AUTH_REQUIRED))
        window.home.render(dashboard)
        assert _sign_in_buttons(window.home) == ["Sign in for personal", "Sign in for work"]
    finally:
        window.close()


def test_a_stopped_sync_only_ends_sign_in_for_people_whose_download_ran(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        dashboard = _two_accounts_needing_sign_in()
        window.home.render(dashboard)
        for name in ("personal", "work"):
            window.home.on_finished(JobResult(Job(JobKind.AUTH, name), RunStatus.OK, ExitCode.OK))
        sync = Job(JobKind.SYNC, "*")
        window.home.on_started(sync)
        window.home.on_audit("sync.step_started", {"step": "download", "source": "personal"})
        window.home.on_audit("sync.step", {"step": "download", "source": "personal", "outcome": "stopped", "message": ""})
        window.home.on_audit("sync.step", {"step": "download", "source": "work", "outcome": "skipped", "message": "Stopped by request"})
        window.home.on_finished(JobResult(sync, RunStatus.STOPPED, ExitCode.OK))
        window.home.render(dashboard)
        assert _sign_in_buttons(window.home) == ["Sign in for personal"]
    finally:
        window.close()


def test_a_newer_needs_sign_in_run_brings_the_message_back_after_signing_in(qapp):
    from photoflow.dashboard import SourceHealth
    from test_qt_layer import _run

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        dashboard = _two_accounts_needing_sign_in()
        window.home.render(dashboard)
        window.home.on_finished(JobResult(Job(JobKind.AUTH, "personal"), RunStatus.OK, ExitCode.OK))
        window.home.render(dashboard)
        assert _sign_in_buttons(window.home) == ["Sign in for work"]
        scheduled = replace(dashboard, sources=(
            SourceHealth("personal", "icloud", _run(9, "personal", "download", status="needs_sign_in"), None, 1, True),
            dashboard.sources[1],
        ))
        window.home.render(scheduled)
        assert _sign_in_buttons(window.home) == ["Sign in for personal", "Sign in for work"]
    finally:
        window.close()


def test_the_nightly_row_offers_turn_on_and_installs_the_task(qapp, monkeypatch):
    from photoflow.gui import home as home_module

    started = []

    class FakeInstall:
        def __init__(self, config_path, log_dir, report):
            self.report = report
            started.append((config_path, log_dir))

        def start(self):
            self.report(True, "")

    monkeypatch.setattr(home_module, "_NightlyInstall", FakeInstall)
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.home.render(_dashboard(next_run=None))
        texts = shown(window.home)
        assert "PhotoFlow only checks when you ask" in texts and "Turn on" in texts
        click(window.home, "Turn on")
        assert len(started) == 1
        window.home.render(_dashboard())
        assert "PhotoFlow only checks when you ask" not in shown(window.home)
        assert any(text.startswith("Checks again") for text in shown(window.home))
    finally:
        window.close()


def test_a_failed_nightly_install_says_so_plainly_and_logs_the_reason(qapp, monkeypatch):
    from photoflow.gui import home as home_module

    class FakeInstall:
        def __init__(self, config_path, log_dir, report):
            self.report = report

        def start(self):
            self.report(False, "schtasks said no")

    monkeypatch.setattr(home_module, "_NightlyInstall", FakeInstall)
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.home.render(_dashboard(next_run=None))
        click(window.home, "Turn on")
        assert any("didn't work" in text for text in shown(window.home))
        assert "Turn on" in buttons(window.home)
        assert any("schtasks said no" in line for line in window.home.log_lines)
    finally:
        window.close()


def test_the_library_count_is_a_plain_number_even_before_photos_reach_folders(qapp):
    from photoflow.catalog import StorageTotals
    from photoflow.dashboard import StorageCard

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        arrived = _dashboard(storage=StorageCard(StorageTotals(3168, 9_000_000, 0, 0), ()))
        window.home.render(arrived)
        footer = window.home.footer_text.text()
        assert footer.startswith("3,168 photos downloaded") and "0 photos" not in footer
        window.home.render(_dashboard(storage=StorageCard(StorageTotals(0, 0, 8412, 1), ())))
        assert window.home.footer_text.text().startswith("8,412 photos in ")
    finally:
        window.close()


def test_newest_photos_are_thumbnails_and_only_redraw_when_a_shown_photo_changes(qapp, tmp_path):
    from types import SimpleNamespace
    from photoflow.thumbnails import BatchReport

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        items = tuple(SimpleNamespace(file_id=i, name=f"{i}.jpg", sha256="x") for i in (1, 2, 3))
        window.home.recent_index = SimpleNamespace(items=items, thumbnails_root=tmp_path)
        window.home.render(_dashboard())
        assert set(window.home.recent_ids) == {1, 2, 3}
        assert "New this week" in shown(window.home) and "See all in Photos  ›" in shown(window.home)
        navigated = []
        window.home.navigate.connect(navigated.append)
        window.home.see_all.click()
        assert navigated == ["browser"]

        renders = []
        original = window.home.refresh_view
        window.home.refresh_view = lambda: (renders.append(1), original())[1]
        batch = lambda ids: JobResult(Job(JobKind.THUMBNAILS, "*"), RunStatus.OK, ExitCode.OK, payload=BatchReport(file_ids=ids))
        window.home.on_finished(batch((50, 51)))
        assert renders == []
        window.home.on_finished(batch((2,)))
        assert renders == [1]
    finally:
        window.close()


def test_what_apple_said_is_the_only_door_to_detail(qapp):
    from test_qt_layer import _run

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        steps = [{"source": "personal", "step": "download", "outcome": "failed", "message": "iCloud is temporarily refusing requests (throttled)."}]
        window.home.render(_dashboard(last_sync=_run(5, "*", "sync", status="incomplete", steps=steps)))
        texts = shown(window.home)
        assert "iCloud didn't send new photos today" in texts and "Try again" in texts
        assert "▸  What Apple said" in texts
        assert not any("slow down" in text for text in texts)
        window.home.apple_toggle.click()
        assert "personal: iCloud asked PhotoFlow to slow down." in shown(window.home)
        assert not any("throttled" in text for text in shown(window.home))
    finally:
        window.close()


def test_a_catalog_that_cannot_be_read_is_said_in_plain_words(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.home.render(_dashboard())
        for raw, headline, button in (
            ("database is locked", "PhotoFlow is open in another window", "Try again"),
            ("unable to open database file", "PhotoFlow can't find your photos folder", "Choose folder"),
            ("disk I/O error", "PhotoFlow can't read its list of your photos", "Try again"),
        ):
            window.home.on_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR, raw))
            texts = shown(window.home)
            assert headline in texts and button in texts, (raw, texts)
            assert str(window.home.config.catalog_path) not in " ".join(texts)
    finally:
        window.close()


def test_photos_subnav_has_events_without_ai_and_no_health_page(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    try:
        window.navigation["Photos"].click()
        # Events uses local metadata and stays available with AI off.
        assert list(window.subnav_buttons) == ["browser", "suggestions"]
        assert window.subnav.isVisibleTo(window)
        window._ai_enabled_changed(True)
        window.navigation["Photos"].click()
        assert list(window.subnav_buttons) == ["browser", "suggestions", "people", "compare"]
        assert window.subnav.isVisibleTo(window)
        for key in ("suggestions", "people"):
            window.subnav_buttons[key].click()
            assert window.tabs.currentWidget().widget() is window.tab_widgets[key]
            assert window.navigation["Photos"].isChecked()
            assert window.subnav_buttons[key].isChecked()
    finally:
        window.close()


def test_a_read_that_began_mid_check_is_followed_by_a_fresh_one(qapp, monkeypatch):
    """A read begun while a check was writing saw it part-way, so Home reads again once it is over."""
    from photoflow.gui.qt_bridge import RunController

    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    submitted = []
    window.controller.submit = lambda job: submitted.append(job) or True
    tab = window.tab_widgets["dashboard"]
    try:
        window.home.render(_dashboard())
        submitted.clear()
        writing = {"now": True}
        monkeypatch.setattr(RunController, "writing", property(lambda self: writing["now"]))
        tab.request_refresh()
        assert [item.kind for item in submitted] == [JobKind.DASHBOARD]
        writing["now"] = False  # the check was stopped and is over
        tab._on_job_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        assert [item.kind for item in submitted] == [JobKind.DASHBOARD, JobKind.DASHBOARD]
        tab._on_job_finished(JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK, payload=_dashboard()))
        assert len(submitted) == 2, "the read after the check ended is not itself read again"
    finally:
        window.close()
