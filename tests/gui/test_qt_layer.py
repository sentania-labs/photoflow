'The Qt layer: the bridge, the dialogs, the widgets, and the self-test.'

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Guard the submodule, not the top package. `import PySide6` succeeds on any box
# where pip installed the wheel, but the Qt runtime lives in native libraries
# (libEGL, libGL, xkbcommon) that a bare headless image may not carry, and those
# only fail when a Qt binding module is actually loaded. Importing the package
# answers "is PySide6 installed"; importing QtWidgets answers "can Qt load", which
# is the question this file needs. Getting that wrong aborts collection for the
# whole suite rather than skipping one module.
pytest.importorskip(
    "PySide6.QtWidgets",
    reason="the Qt runtime is unavailable (PySide6 missing, or its native libraries are)",
    exc_type=ImportError,
)

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtGui import QCloseEvent, QDesktopServices  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from photoflow import cli  # noqa: E402
from photoflow.exit_codes import ExitCode, RunStatus  # noqa: E402
from photoflow.gui import app as gui_app  # noqa: E402
from photoflow.gui.dialogs import PasswordDialog, TwoFactorDialog, dialog_for  # noqa: E402
from photoflow.gui.engine import Job, JobKind  # noqa: E402
from photoflow.gui.main_window import MainWindow  # noqa: E402
from photoflow.gui.prompts import PromptKind, PromptRequest  # noqa: E402
from photoflow.gui.qt_bridge import PromptBridge  # noqa: E402
from photoflow.gui.tabs import TAB_REGISTRY  # noqa: E402
from photoflow.gui.widgets import AccountRow, LogView, SessionState  # noqa: E402

FAKE_CODE = "424242"
TIMEOUT = 5.0


@pytest.fixture(scope="session")
def qapp():
    """One QApplication for the session. Qt does not allow two."""
    application = QApplication.instance() or QApplication([])
    yield application


def pump_until(application, predicate, timeout: float = TIMEOUT) -> bool:
    """Run the event loop until `predicate` holds. The pytest-qt we do not have."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    application.processEvents()
    return predicate()


# ----------------------------------------------------------------------
# The bridge, which is the only piece with real cross-thread work in it
# ----------------------------------------------------------------------


def test_a_worker_thread_prompt_opens_a_dialog_and_the_code_comes_back(qapp) -> None:
    """The whole handshake, through Qt, on two real threads.

    `test_prompt_bridge.py` proves the broker's semantics with a fake UI.
    This proves the marshalling: a request raised on a worker thread reaches
    a dialog on the UI thread, and the typed code gets back to the worker.
    """
    bridge = PromptBridge()
    opened: list = []

    def factory(request):
        dialog = TwoFactorDialog(request)
        opened.append(dialog)
        # Type and submit once the modal's own event loop is running.
        QTimer.singleShot(0, lambda: (dialog._field.setText(FAKE_CODE), dialog._submit()))
        return dialog

    bridge.set_dialog_factory(factory)

    answer: list = []
    worker = threading.Thread(
        target=lambda: answer.append(bridge.broker.code_prompt_for("personal")()),
        daemon=True,
    )
    worker.start()

    assert pump_until(qapp, lambda: bool(answer)), "the code never reached the worker"
    worker.join(TIMEOUT)

    assert answer == [FAKE_CODE]
    assert len(opened) == 1


def test_cancelling_the_dialog_returns_none_to_the_worker(qapp) -> None:
    bridge = PromptBridge()

    def factory(request):
        dialog = TwoFactorDialog(request)
        QTimer.singleShot(0, dialog.reject)
        return dialog

    bridge.set_dialog_factory(factory)

    answer: list = []
    worker = threading.Thread(
        target=lambda: answer.append(bridge.broker.code_prompt_for("personal")()),
        daemon=True,
    )
    worker.start()

    assert pump_until(qapp, lambda: bool(answer))
    worker.join(TIMEOUT)
    assert answer == [None]


def test_closing_the_dialog_without_answering_is_a_cancel_not_a_hang(qapp) -> None:
    """A dialog that closes without resolving must not strand the worker.

    This is what the unconditional `request.cancel()` after `exec()` in the
    bridge is for. The factory here returns a dialog that resolves nothing,
    standing in for a close path that forgot to, and the worker still comes
    back.
    """
    bridge = PromptBridge()

    def factory(request):
        dialog = TwoFactorDialog(request)
        QTimer.singleShot(0, dialog.close)
        return dialog

    bridge.set_dialog_factory(factory)

    answer: list = []
    worker = threading.Thread(
        target=lambda: answer.append(bridge.broker.code_prompt_for("personal")()),
        daemon=True,
    )
    worker.start()

    assert pump_until(qapp, lambda: bool(answer)), "the worker was stranded"
    assert answer == [None]


def test_bridge_shutdown_closes_an_open_dialog_and_cancels_the_worker(qapp) -> None:
    """Case 4 at the Qt level: shutdown while the modal is actually on screen.

    Two things are asserted, and the second is why this case needs a Qt test
    of its own rather than the broker test alone. Resolving the request wakes
    the worker, but the dialog is sitting in its own nested event loop and
    will not notice; the bridge has to reject it too or it stays on screen
    over a closing application.

    The shutdown is scheduled with a timer rather than called directly, and
    that is not a testing trick, it is the only way it can happen. `exec()`
    blocks the UI thread inside a nested event loop, so *any* caller wanting
    to shut down while a modal is up is itself somewhere in that loop. The
    call has to arrive as an event to run at all. Calling `bridge.shutdown()`
    from this test's own thread instead deadlocks the test, because that
    thread is inside `processEvents` inside `exec()`. It is worth knowing
    that the real close path has the same shape.
    """
    bridge = PromptBridge()
    dialogs: list = []
    cancelled: list = []

    def factory(request):
        dialog = TwoFactorDialog(request)
        dialogs.append(dialog)
        # Delivered into the dialog's own nested event loop. See the docstring.
        QTimer.singleShot(0, lambda: cancelled.append(bridge.shutdown()))
        return dialog

    bridge.set_dialog_factory(factory)

    answer: list = []
    worker = threading.Thread(
        target=lambda: answer.append(bridge.broker.code_prompt_for("personal")()),
        daemon=True,
    )
    worker.start()

    assert pump_until(qapp, lambda: bool(answer)), "shutdown did not unblock the worker"
    worker.join(TIMEOUT)

    assert answer == [None], "the interrupted prompt must resolve as cancel"
    assert cancelled == [1], "shutdown should report the one prompt it interrupted"
    assert not dialogs[0].isVisible(), "the modal outlived the shutdown that cancelled it"


def test_a_prompt_arriving_after_shutdown_opens_no_dialog(qapp) -> None:
    """Case 5 at the Qt level. No modal during application exit."""
    bridge = PromptBridge()
    opened: list = []
    bridge.set_dialog_factory(lambda request: opened.append(request) or TwoFactorDialog(request))

    bridge.shutdown()
    assert bridge.broker.code_prompt_for("personal")() is None

    # And a request that was already resolved before its delivery landed.
    resolved = PromptRequest(PromptKind.CODE, "personal")
    resolved.cancel()
    bridge._show_prompt(resolved)

    qapp.processEvents()
    assert opened == []


def test_a_bridge_with_no_dialog_factory_cancels_rather_than_hangs(qapp) -> None:
    bridge = PromptBridge()
    assert bridge.broker.code_prompt_for("personal")() is None


def test_closing_with_a_modal_open_shuts_down_without_deadlocking(qapp, tmp_path) -> None:
    """The whole slice composed: real bridge, real dialog, real engine, close.

    This is the scenario the shutdown work exists for, and it is the one that
    shows why *both* halves of the deadlock fix are needed rather than either
    alone.

    `RunEngine.close` runs on the UI thread and joins the worker. If the
    worker asks for another prompt while unwinding, it must not wait for the
    UI thread, because the UI thread is inside that join and cannot answer.
    The post-shutdown refusal is what makes the second `code_prompt()` below
    return `None` immediately instead of deadlocking the two threads against
    each other. The `asks` assertion is what proves the second call really
    happened rather than the test getting lucky.
    """
    from photoflow.gui.engine import EngineCallbacks, RunEngine
    from photoflow.gui.tabs import TAB_REGISTRY  # noqa: F401  (import sanity)

    bridge = PromptBridge()

    def factory(request):
        dialog = dialog_for(request)
        # Scheduled into the dialog's nested event loop, because that loop
        # owns the UI thread for as long as the modal is up. See
        # `test_bridge_shutdown_closes_an_open_dialog_and_cancels_the_worker`.
        QTimer.singleShot(0, bridge.shutdown)
        return dialog

    bridge.set_dialog_factory(factory)

    asks: list = []
    prompted = threading.Event()

    def auth_that_retries(config, **kwargs):
        prompt = kwargs["code_prompt"]
        prompted.set()
        asks.append(prompt())
        # A real retry loop asks again after a rejected code. During
        # shutdown this second call must come straight back.
        asks.append(prompt())
        return RunStatus.AUTH_REQUIRED

    engine = RunEngine(
        gui_app.build_offline_config(),
        bridge.broker,
        EngineCallbacks(),
        run_auth=auth_that_retries,
        run_download=lambda *a, **k: None,
    )
    engine.submit(Job(JobKind.AUTH, "personal"))

    # Pump until the worker has been through both prompts. The modal opens,
    # the scheduled shutdown cancels it from inside its own event loop, and
    # the worker unwinds.
    assert pump_until(qapp, lambda: len(asks) == 2), (
        f"the worker did not finish unwinding, asks={asks}"
    )
    assert engine.close(TIMEOUT) is True, "close deadlocked against the open modal"

    assert asks == [None, None]


# ----------------------------------------------------------------------
# The dialogs, where the constitution's 2FA rules are kept
# ----------------------------------------------------------------------


def test_the_code_dialog_keeps_no_copy_of_the_code(qapp) -> None:
    """Nothing stores, logs, caches, retries, or pre-fills it."""
    request = PromptRequest(PromptKind.CODE, "personal")
    dialog = TwoFactorDialog(request)
    dialog._field.setText(FAKE_CODE)
    dialog._submit()

    assert request.wait(0) == FAKE_CODE
    assert dialog._field.text() == "", "the field must be cleared on submit"

    # A second dialog for a second challenge starts empty. If anything cached
    # the code, this is where a pre-filled field would show up.
    fresh = TwoFactorDialog(PromptRequest(PromptKind.CODE, "personal"))
    assert fresh._field.text() == ""


def test_the_code_dialog_is_not_masked_and_the_password_dialog_is(qapp) -> None:
    """Deliberate asymmetry, reasoned in `dialogs.py`."""
    from PySide6.QtWidgets import QLineEdit

    code = TwoFactorDialog(PromptRequest(PromptKind.CODE, "personal"))
    assert code._field.echoMode() == QLineEdit.EchoMode.Normal

    password = PasswordDialog(PromptRequest(PromptKind.PASSWORD, "personal"))
    assert password._field.echoMode() == QLineEdit.EchoMode.Password


def test_an_empty_submit_does_not_cancel_the_run(qapp) -> None:
    """Hitting Enter early is a mis-click, not a decision to cancel."""
    request = PromptRequest(PromptKind.CODE, "personal")
    dialog = TwoFactorDialog(request)
    dialog._submit()

    assert request.resolved is False
    assert dialog.isVisible() is False  # never shown, but importantly not accepted


def test_the_code_dialog_requires_exactly_six_digits(qapp) -> None:
    """Finding 8. A 1-to-5-digit code is doomed at Apple and must not resolve.

    A too-short (or too-long, or non-numeric) entry is treated like the empty
    mis-click above: the dialog stays open with the entry in place so Scott can
    correct it, rather than sending a code that will fail auth and cancelling
    nothing. Only exactly six digits resolves. This is validation, not a 2FA
    bypass: the human still reads the code off the device and types it.
    """
    for wrong in ("1234", "12345"):
        request = PromptRequest(PromptKind.CODE, "personal")
        dialog = TwoFactorDialog(request)
        dialog._field.setText(wrong)
        dialog._submit()

        assert request.resolved is False, f"{wrong!r} should not have resolved"
        assert dialog._field.text() == wrong, "a wrong-length code stays for correction"

    # Seven digits. The field's own maxLength stops a user typing this, so the
    # guard is the belt to that suspenders: raise the cap to inject a too-long
    # code and prove `_submit` rejects it on its own.
    request = PromptRequest(PromptKind.CODE, "personal")
    dialog = TwoFactorDialog(request)
    dialog._field.setMaxLength(7)
    dialog._field.setText("1234567")
    dialog._submit()
    assert request.resolved is False, "a 7-digit code should not have resolved"
    assert dialog._field.text() == "1234567"

    # Exactly six digits is the one entry that goes through.
    request = PromptRequest(PromptKind.CODE, "personal")
    dialog = TwoFactorDialog(request)
    dialog._field.setText("123456")
    dialog._submit()
    assert request.wait(0) == "123456"
    assert dialog._field.text() == "", "a resolved code is cleared, keeping no copy"


def test_the_dialog_factory_matches_the_prompt_kind(qapp) -> None:
    assert isinstance(dialog_for(PromptRequest(PromptKind.CODE, "a")), TwoFactorDialog)
    assert isinstance(dialog_for(PromptRequest(PromptKind.PASSWORD, "a")), PasswordDialog)
    with pytest.raises(ValueError):
        dialog_for(PromptRequest("nonsense", "a"))


# ----------------------------------------------------------------------
# Widgets
# ----------------------------------------------------------------------


def test_log_view_is_bounded_and_says_so(qapp) -> None:
    view = LogView(capacity=5)
    for n in range(20):
        view.append(f"line {n}")

    assert view.lines() == tuple(f"line {n}" for n in range(15, 20))
    assert "audit log" in view._note.text()


def test_account_row_emits_intent_rather_than_running_anything(qapp) -> None:
    row = AccountRow("personal", "personal@example.invalid")
    signals: list = []
    row.run_requested.connect(signals.append)
    row.sign_in_requested.connect(signals.append)

    row._run.click()
    row._sign_in.click()
    assert signals == ["personal", "personal"]


def test_account_row_states_are_all_describable(qapp) -> None:
    row = AccountRow("personal", "personal@example.invalid")
    for state in (
        SessionState.UNKNOWN,
        SessionState.CHECKING,
        SessionState.OK,
        SessionState.NEEDS_SIGN_IN,
        SessionState.ERROR,
    ):
        row.set_state(state)
        assert row._status.text()


# ----------------------------------------------------------------------
# The window and the tab registry
# ----------------------------------------------------------------------


def test_the_window_ships_exactly_the_registered_tabs(qapp) -> None:
    """The sidebar retains every legacy workspace plus Home and Export."""
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    try:
        assert window.tabs.count() == len(TAB_REGISTRY) + 4  # plus Home, Export, the wrong-folder screens and the first run's Welcome
        assert [spec.key for spec in TAB_REGISTRY] == ["dashboard", "browser", "suggestions", "compare", "settings", "people"]
        assert [window.tabs.tabText(i) for i in range(window.tabs.count())] == [
            "Dashboard",
            "Browser",
            "Events",
            "Compare",
            "Settings",
            "People",
            "Home",
            "Wrong folder",
            "Photo books",
            "Welcome",
        ]
        # Slice 18: the People tab is constructed and hidden while AI is off.
        assert not window.tabs.isTabVisible(window._tab_order.index("people")) and not window.people_visible
        assert window.tabs.tabText(window.tabs.currentIndex()) == "Home", (
            "with a config, the library's first screen is Home"
        )
    finally:
        window.close()


def test_the_window_has_cooperative_stop_controls_hidden_when_idle(qapp) -> None:
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    try:
        assert window.home.status_button.text() != "Stop"
        assert window.home.work.isHidden()
        assert not hasattr(window, "activity")
        assert not window.controller.engine.request_stop()
    finally:
        window.close()


def test_closing_the_window_joins_the_worker(qapp) -> None:
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    window.close()
    assert window.controller.engine._thread.is_alive() is False


# Round-3 external review, finding 3. `closeEvent` called `controller.close()`
# and threw the result away, so a join that timed out still accepted the close.
# The last window closing ends the Qt event loop, and interpreter shutdown is
# then free to interrupt the daemon worker between installing a destination,
# recording the catalog row, and writing the audit event, which is exactly the
# mid-run interruption copy-verify-delete exists to make impossible. The dialog
# had already promised the run would be allowed to finish.


def test_a_close_that_cannot_join_the_worker_keeps_the_window_open(
    qapp, monkeypatch
) -> None:
    """The promise `confirm_close` makes is kept, or the window does not close."""
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    reported: list = []
    try:
        # A close that times out. Returning False is `RunController.close`'s
        # documented way of saying "the worker is still running".
        monkeypatch.setattr(window.controller, "close", lambda timeout: False)
        monkeypatch.setattr(
            "photoflow.gui.main_window.report_close_timeout",
            lambda parent, doing: reported.append(doing),
        )

        event = QCloseEvent()
        window.closeEvent(event)

        assert not event.isAccepted(), (
            "the window accepted a close while the worker was still running"
        )
        assert reported, "the user was not told why the window stayed open"
        # And a later close, once the worker really is done, still works
        # rather than hitting the already-closing short circuit.
        monkeypatch.setattr(window.controller, "close", lambda timeout: True)
        second = QCloseEvent()
        window.closeEvent(second)
        assert second.isAccepted()
    finally:
        window.controller.engine.close(TIMEOUT)
        window.deleteLater()


def test_a_close_that_joins_cleanly_still_closes(qapp) -> None:
    """The fix must not turn every close into a refusal."""
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    event = QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted()
    assert window.controller.engine._thread.is_alive() is False


# Round-3 external review, finding 1 (the GUI half). `_run_gui` exited with
# CONFIG_ERROR when `config/config.toml` was absent, which is the state every
# clean extraction starts in, so the documented download-and-double-click flow
# ended at an error dialog with no window, no template, and no way forward.


def test_the_window_opens_with_no_config_and_lands_on_the_first_run(qapp, tmp_path) -> None:
    """First launch is survivable. This is the finding, as a test.

    No settings file at all opens the first run's steps in Home's slot
    the documented contract. A settings file that exists but did not load lands on
    Settings > Folders, which shows why and offers to start fresh.
    """
    from photoflow.gui.tabs import LaunchContext

    window = MainWindow(
        None,
        context=LaunchContext(config_path=tmp_path / "config" / "config.toml"),
        check_sessions_on_launch=False,
    )
    try:
        assert window.tabs.count() == len(TAB_REGISTRY) + 4  # plus Home, Export, the wrong-folder screens and the first run's Welcome
        assert window.tabs.tabText(window.tabs.currentIndex()) == "Welcome"
    finally:
        window.close()
    broken = tmp_path / "broken.toml"
    broken.write_text("not toml [[[", encoding="utf-8")
    window = MainWindow(
        None,
        context=LaunchContext(config_path=broken, error="could not read config"),
        check_sessions_on_launch=False,
    )
    try:
        assert window.tabs.tabText(window.tabs.currentIndex()) == "Settings"
    finally:
        window.close()


def test_a_missing_config_never_starts_a_run(qapp) -> None:
    """No config means nothing to run against, and nothing may be queued.

    Opening the window instead of exiting must not buy survivability by
    letting a job reach the engine with no config behind it.
    """
    from photoflow.gui.tabs import LaunchContext

    submitted: list = []
    window = MainWindow(
        None,
        context=LaunchContext(config_path=Path("config/config.toml")),
        check_sessions_on_launch=True,
    )
    try:
        window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
        qapp.processEvents()
        window.check_sessions_on_launch()
        window.tab_widgets["accounts"]._on_run_all()
        assert submitted == []
    finally:
        window.close()


def test_the_config_tab_writes_a_starter_config_a_first_run_can_use(
    qapp, tmp_path
) -> None:
    """The button is the whole point: it is the step a new user cannot take.

    Asserting the written file loads through `cli.load_config` is what makes
    this a fix rather than a gesture. A template that photoflow itself cannot
    parse would leave the user exactly as stuck, one step later.
    """
    from photoflow.gui.settings import SettingsPage
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config" / "config.toml"
    page = SettingsPage(None, None, LaunchContext(config_path=target))
    banner = page.banner
    assert banner._create.isEnabled(), "with no config there must be something to click"
    folders = page.pending_folders()

    banner._on_create()

    assert target.exists()
    config = cli.load_config(target)
    assert config.accounts == (), "people are added from Whose photos, not the starter"
    assert config.library_root == Path(folders["lib"])
    assert config.catalog_path == Path(folders["cat"])
    assert not banner._create.isEnabled(), "the button must not offer to write twice"


def test_the_config_tab_offers_recovery_for_unreadable_settings(qapp, tmp_path) -> None:
    """Unreadable settings stay intact until the user chooses recovery."""
    from photoflow.gui.settings import SettingsPage
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config.toml"
    target.write_text("this is not valid toml [[[", encoding="utf-8")

    page = SettingsPage(None, None, LaunchContext(config_path=target, error="broken"))
    assert page.banner._create.isEnabled()
    assert target.read_text(encoding="utf-8") == "this is not valid toml [[["


def test_run_all_queues_one_job_per_account_and_never_two_workers(qapp) -> None:
    """"Run All" is N queued jobs, not N threads."""
    submitted: list[Job] = []
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    try:
        window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
        window.tab_widgets["accounts"]._on_run_all()

        assert [job.account for job in submitted] == ["personal", "family"]
        assert all(job.kind == JobKind.DOWNLOAD for job in submitted)
    finally:
        window.close()


def test_the_launch_check_queues_the_non_prompting_kind(qapp) -> None:
    """Launch health uses `auth --status`, which cannot ask Apple for a code."""
    submitted: list[Job] = []
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    try:
        window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
        window.check_sessions_on_launch()

        assert submitted, "the launch check queued nothing"
        # The session checks, then the dashboard's first read (slice 8),
        # which is a query and cannot prompt either.
        assert all(job.kind in (JobKind.AUTH_STATUS, JobKind.DASHBOARD, JobKind.BROWSER, JobKind.AI_STATUS) for job in submitted)
        assert [job.kind for job in submitted].count(JobKind.AUTH_STATUS) == 2
        assert JobKind.AUTH_STATUS not in JobKind.PROMPTING
        assert JobKind.DASHBOARD not in JobKind.PROMPTING
        assert JobKind.BROWSER not in JobKind.PROMPTING
        assert JobKind.AI_STATUS not in JobKind.PROMPTING, "the providers read (slice 17) is a query and cannot prompt"
    finally:
        window.close()


# ----------------------------------------------------------------------
# The self-test, which is the contract review's CI asserts on
# ----------------------------------------------------------------------


def test_self_test_passes_and_writes_the_published_schema(qapp, tmp_path) -> None:
    report_path = tmp_path / "nested" / "report.json"
    screenshot = tmp_path / "window.png"

    exit_code = gui_app.main(
        ["--self-test", str(report_path), "--screenshot", str(screenshot)]
    )

    assert exit_code == 0
    payload = json.loads(report_path.read_text())

    # Schema 2: the onefile checks and the two new info keys are additive,
    # and the version is bumped anyway so a report predating them is
    # distinguishable from a build that dropped them.
    assert payload["schema"] == 2
    assert payload["ok"] is True
    assert payload["failed"] == []
    assert payload["photoflow_version"]
    assert payload["qt_version"]
    assert payload["platform_name"]
    assert payload["screenshot_path"] == str(screenshot)
    assert isinstance(payload["duration_ms"], int)
    assert payload["config_path"]
    assert payload["meipass"] is None  # not frozen under pytest

    names = [check["name"] for check in payload["checks"]]
    assert names == [
        # The packaging checks run first, and the order is asserted because
        # it is load-bearing: `qt_import` returns on failure, so anything
        # after it is absent from `checks[]` on a broken artifact, and these
        # are the names review's workflow name-asserts.
        "vendored_closure",
        "vendor_root_contained",
        "onefile_layout",
        "licenses_present",
        "gps_timezone",
        "config_path_resolved",
        "qt_import",
        "core_imports",
        "qapplication",
        "platform_plugin",
        "window_construct",
        "dashboard_render",
        "needs_review_view",
        "dashboard_variants",
        "dashboard_classify",
        "browser_render",
        "browser_preview",
        "browser_filter",
        "browser_inspector",
        "browser_correction",
        "browser_batch",
        "browser_consolidate",
        "browser_albums",
        "browser_search",
        "providers_page",
        "background_preparation",
        "people_page",
        "face_runtime",
        "suggestions_page",
        "compare_page",
        "window_render",
        "screenshot",
    ]
    for check in payload["checks"]:
        assert set(check) == {"name", "ok", "detail"}

    assert screenshot.exists() and screenshot.stat().st_size > 0


def test_self_test_ok_agrees_with_the_exit_code(qapp, tmp_path) -> None:
    """`ok: true` exactly when the exit code is 0, as published."""
    report_path = tmp_path / "report.json"
    exit_code = gui_app.main(["--self-test", str(report_path)])
    payload = json.loads(report_path.read_text())
    assert payload["ok"] is (exit_code == 0)
    assert payload["screenshot_path"] is None


def test_self_test_writes_a_report_even_when_a_check_explodes(qapp, tmp_path, monkeypatch) -> None:
    """The evidence must survive the failure it is evidence of."""
    from photoflow.gui import selftest

    def explode(*args, **kwargs):
        raise RuntimeError("simulated packaging failure")

    monkeypatch.setattr(selftest, "_run_checks", explode)

    report_path = tmp_path / "report.json"
    exit_code = selftest.run_self_test(report_path)

    assert exit_code == 1
    payload = json.loads(report_path.read_text())
    assert payload["ok"] is False
    assert payload["failed"] == ["unexpected_error"]
    assert "simulated packaging failure" in payload["checks"][0]["detail"]


def test_screenshot_without_self_test_is_a_usage_error(qapp, tmp_path) -> None:
    assert gui_app.main(["--screenshot", str(tmp_path / "x.png")]) == 2


def test_the_self_test_never_reaches_a_run_or_a_modal(qapp, tmp_path, monkeypatch) -> None:
    """The guarantee review's smoke test depends on most.

    A missing DLL raising an OS-level modal would hang CI rather than fail
    it, so this path must never call `exec()` and must never start a job. If
    it did, this test would hang instead of failing, which is exactly why the
    tripwires below raise instead of recording.
    """
    from photoflow import cli
    from photoflow.gui import qt_bridge

    def forbidden(*args, **kwargs):
        raise AssertionError("the self-test path reached a run or a modal")

    monkeypatch.setattr(cli, "run_auth", forbidden)
    monkeypatch.setattr(cli, "run_download", forbidden)
    monkeypatch.setattr(qt_bridge.PromptBridge, "_show_prompt", forbidden)

    assert gui_app.main(["--self-test", str(tmp_path / "report.json")]) == 0


# ----------------------------------------------------------------------
# The licence surface, the license-access contract.
#
# Bundling `NOTICE.md` into the exe discharges "it shipped" and nothing more.
# The failure the documented contract rated most serious was a resource nobody could
# reach, and an embedded file inside a onefile archive is less reachable than
# a loose one, not more. So the tab is tested by constructing it and reading
# what it actually put on screen, rather than by asserting the helper it
# calls returns a string.
# ----------------------------------------------------------------------


def test_the_licences_tab_shows_the_real_notice(qapp) -> None:
    from photoflow.gui.tabs.licenses import LicensesTab

    tab = LicensesTab()
    try:
        shown = tab._text.toPlainText()
        assert "LGPL" in shown
        assert "PySide6" in shown
        # The status line is the missing-notice alarm. Empty means the notice
        # loaded, which is the case this asserts.
        assert tab._status.text() == ""
    finally:
        tab.deleteLater()


def test_the_licences_tab_is_reachable_from_the_real_window(qapp) -> None:
    """The point of the license-access contract: a surface a person can actually open.

    Constructing the tab in isolation proves the widget works. This proves it
    is in the window, has a label, and renders once selected, which is the
    property "reachable" actually means.
    """
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    try:
        window._select_tab("licenses")
        qapp.processEvents()
        assert window.tabs.tabText(window.tabs.currentIndex()) == "Settings"
        assert window.settings_page.current_page() == "about"
        assert window.tab_widgets["licenses"].isVisibleTo(window.settings_page)
        assert "LGPL" in window.tab_widgets["licenses"]._text.toPlainText()
    finally:
        window.close()


def test_the_licences_tab_says_so_loudly_when_the_notice_is_missing(
    qapp, monkeypatch
) -> None:
    """An empty licence tab looks exactly like a working one.

    That is the whole reason this path is loud rather than blank, so it is
    worth a test of its own.
    """
    from photoflow.gui.tabs import licenses as licenses_module
    from photoflow.runtime import LicenseResourceMissing

    def missing() -> str:
        raise LicenseResourceMissing("the licence notice did not ship with this build")

    monkeypatch.setattr(licenses_module, "read_license_notice", missing)

    tab = licenses_module.LicensesTab()
    try:
        assert "did not ship" in tab._text.toPlainText()
        assert "missing" in tab._status.text()
    finally:
        tab.deleteLater()


def test_licenses_flag_writes_a_file_and_exits_zero(qapp, tmp_path) -> None:
    """`--licenses PATH`, the documented contract settled item 6.

    A path rather than stdout, because the windowed bootloader sets
    `sys.stdout` to `None` and a naive `print()` raises against it.
    """
    target = tmp_path / "exported" / "NOTICE.txt"

    assert gui_app.main(["--licenses", str(target)]) == 0
    written = target.read_text(encoding="utf-8")
    assert "LGPL" in written
    assert written.strip()


def test_licenses_flag_survives_a_none_stdout(qapp, tmp_path, monkeypatch) -> None:
    """The failure mode the flag exists to avoid, reproduced directly.

    PyInstaller's windowed bootloader sets all three standard streams to
    `None`. Anything on this path that reaches for one without checking
    raises `AttributeError` from inside the code that was trying to report a
    different problem.

    All three, `sys.stdin` included. The previous fixture set only two of the
    three streams, and the stream it omitted is the one `cli.main` called
    `isatty()` on. A simulation that omits a third of the windowed runtime is
    how a suite runs the defect line and passes.
    """
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    target = tmp_path / "NOTICE.txt"
    assert gui_app.main(["--licenses", str(target)]) == 0
    assert target.read_text(encoding="utf-8").strip()

    # And the error path, which is the one that actually wants to print.
    from photoflow.runtime import LicenseResourceMissing

    def missing() -> str:
        raise LicenseResourceMissing("gone")

    monkeypatch.setattr(gui_app, "read_license_notice", missing, raising=False)
    import photoflow.runtime as runtime_module

    monkeypatch.setattr(runtime_module, "read_license_notice", missing)
    assert gui_app.main(["--licenses", str(tmp_path / "other.txt")]) == 1


def test_licenses_present_fails_the_self_test_when_the_lgpl_text_is_absent(
    qapp, tmp_path, monkeypatch
) -> None:
    """Finding 6: a build missing the full LGPL v3 text must fail the self-test.

    The check leans on `read_license_notice()` now treating the LGPL text as
    required, so a missing file raises and `licenses_present` goes red. This
    asserts the two ends actually connect: the raise turns into a `false`
    check, the aggregation folds it into `failed`, and `run_self_test` returns
    a nonzero exit code, which is the value release.yml asserts on.
    """
    from photoflow.gui import selftest as selftest_module
    from photoflow.runtime import LicenseResourceMissing

    def missing() -> str:
        raise LicenseResourceMissing("the full LGPL v3 licence text did not ship")

    # `_check_packaging` reads `from photoflow import runtime`, so patch the
    # attribute on the module, not a local import.
    monkeypatch.setattr("photoflow.runtime.read_license_notice", missing)

    report_path = tmp_path / "no-lgpl.json"
    exit_code = gui_app.main(["--self-test", str(report_path)])

    assert exit_code == 1, "a build without the full LGPL text must fail the self-test"
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert "licenses_present" in payload["failed"]
    licenses_check = [c for c in payload["checks"] if c["name"] == "licenses_present"][0]
    assert licenses_check["ok"] is False
    assert "did not ship" in licenses_check["detail"]


def test_licenses_present_passes_when_the_full_lgpl_text_is_there(qapp, tmp_path) -> None:
    """The other side: the real repo ships the text, so the check is green.

    Run against the source checkout, where `read_license_notice()` resolves
    `licenses/LGPL-3.0.txt` from the repo. A pass here proves the required
    resource is genuinely present rather than the check being lenient.
    """
    report_path = tmp_path / "with-lgpl.json"
    assert gui_app.main(["--self-test", str(report_path)]) == 0

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    licenses_check = [c for c in payload["checks"] if c["name"] == "licenses_present"][0]
    assert licenses_check["ok"] is True


def test_the_licences_surface_carries_the_full_lgpl_text(qapp) -> None:
    """Finding 6, end to end: the tab shows the actual licence body, not a stub.

    The short notice mentions LGPL by name; the compliance obligation is the
    full text. This asserts a verbatim line from the FSF LGPL v3 reaches the
    rendered tab, so the surface a person opens carries the real thing.
    """
    from photoflow.gui.tabs.licenses import LicensesTab

    tab = LicensesTab()
    try:
        shown = tab._text.toPlainText()
        assert "GNU LESSER GENERAL PUBLIC LICENSE" in shown
        assert "Version 3, 29 June 2007" in shown
    finally:
        tab.deleteLater()


def test_the_self_test_records_every_contracted_check(qapp, tmp_path) -> None:
    """C1, as a test: `ok` does not prove a check ran.

    `ok` is `not failed`, and `failed` derives only from checks actually
    recorded, so a check never reached or quietly deleted is invisible to it.
    This test is the local guard that the contracted check list does not
    drift.
    """
    report_path = tmp_path / "report.json"
    assert gui_app.main(["--self-test", str(report_path)]) == 0

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["schema"] == 2
    assert payload["ok"] is True

    names = {check["name"] for check in payload["checks"]}
    assert {
        "qt_import",
        "core_imports",
        "qapplication",
        "platform_plugin",
        "window_construct",
        "window_render",
        "vendored_closure",
        "vendor_root_contained",
        "onefile_layout",
        "licenses_present",
        "config_path_resolved",
        "dashboard_variants",
        "dashboard_classify",
        "browser_correction",
        "browser_batch",
        "browser_consolidate",
        "browser_albums",
        "browser_search",
        "providers_page",
        "background_preparation",
        "suggestions_page",
        "compare_page",
    } <= names
    # `screenshot` is conditional on the flag, and the handoff says so.
    assert "screenshot" not in names
    assert "unexpected_error" not in names

    assert "config_path" in payload
    assert Path(payload["config_path"]).is_absolute()
    assert payload["meipass"] is None  # not frozen under pytest


def test_the_packaging_checks_still_record_when_qt_dies(qapp, tmp_path, monkeypatch) -> None:
    """The ordering inside `_run_checks` is load-bearing, so it is asserted.

    `qt_import` returns on failure. If the packaging checks ran after it, a
    build with broken Qt would produce a report missing the very names the
    workflow name-asserts, and the name-assert would fail for a reason that
    has nothing to do with whether the bundle contained its vendored tree.
    """
    from photoflow.gui import selftest as selftest_module

    def explode(report, screenshot_path) -> None:
        selftest_module._check_packaging(report)
        raise RuntimeError("Qt is broken in an interesting way")

    monkeypatch.setattr(selftest_module, "_run_checks", explode)

    report_path = tmp_path / "broken.json"
    assert gui_app.main(["--self-test", str(report_path)]) == 1

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    names = {check["name"] for check in payload["checks"]}
    assert "unexpected_error" in names
    assert {"vendored_closure", "onefile_layout", "licenses_present"} <= names


def test_the_vendored_closure_check_fails_when_the_tree_is_gone(tmp_path) -> None:
    """The check the documented contract was written to fix.

    Today's `core_imports` would pass on a build with no `third_party` tree
    at all, because importing `photoflow.icloud.adapter` never calls
    `_import_upstream()`. This asserts the new check does not share that
    blindness: break the import, and it goes red.
    """
    from photoflow.gui import selftest as selftest_module
    from photoflow.icloud import adapter

    report = selftest_module._Report()
    original = adapter._import_upstream

    def missing() -> object:
        raise adapter.VendoredTreeMissing("the vendored tree is absent")

    adapter._import_upstream = missing
    try:
        selftest_module._check_packaging(report)
    finally:
        adapter._import_upstream = original

    closure = [c for c in report.checks if c.name == "vendored_closure"]
    assert closure and closure[0].ok is False
    assert "absent" in closure[0].detail


# ----------------------------------------------------------------------
# The Accounts tab's last successful run line (slice 2)
# ----------------------------------------------------------------------


def test_the_accounts_tab_shows_the_last_successful_run_from_the_catalog(qapp, tmp_path) -> None:
    from photoflow.catalog import Catalog
    from photoflow.status import account_status, format_last_run

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[paths]",
                f'staging_root = "{(tmp_path / "staging").as_posix()}"',
                f'catalog = "{(tmp_path / "catalog.sqlite").as_posix()}"',
                f'audit_log_dir = "{(tmp_path / "logs").as_posix()}"',
                "[period]",
                'timezone = "America/Chicago"',
                "[[accounts]]",
                'name = "primary"',
                'apple_id = "someone@example.invalid"',
                f'session_dir = "{(tmp_path / "sessions").as_posix()}"',
            ]
        ),
        encoding="utf-8",
    )
    config = cli.load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        run_id = catalog.start_run(account="primary", period="2025-04 (2025-04-01..2025-05-01)")
        catalog.finish_run(run_id, status="complete", counts={"observed": 7, "downloaded": 3})
        expected = format_last_run(account_status(catalog, "primary", timezone="America/Chicago"))

    window = MainWindow(config, check_sessions_on_launch=False)
    try:
        tab = window.tab_widgets["accounts"]
        assert tab._last_run.text() == expected
        assert "last successful run" in expected and "downloaded 3" in expected
    finally:
        window.close()


def test_the_accounts_tab_survives_a_catalog_it_cannot_read(qapp, tmp_path) -> None:
    config = gui_app.build_offline_config()
    # Point the catalog at a path whose parent is a file, so opening it fails.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    broken = cli.Config(
        accounts=config.accounts,
        period=config.period,
        staging_root=config.staging_root,
        catalog_path=blocker / "catalog.sqlite",
        audit_log_dir=config.audit_log_dir,
    )
    window = MainWindow(broken, check_sessions_on_launch=False)
    try:
        assert window.tab_widgets["accounts"]._last_run.text().startswith("Last run: unavailable")
    finally:
        window.close()


# ----------------------------------------------------------------------
# The Dashboard tab (slice 8)
# ----------------------------------------------------------------------


def _run(run_id: int, account: str, kind: str, status: str = "complete", done: bool = True, **counts):
    from photoflow.catalog import RunRecord

    return RunRecord(
        id=run_id,
        account=account,
        period="2026-09",
        started_at="2026-10-24T06:00:00+00:00",
        finished_at="2026-10-24T06:05:00+00:00" if done else None,
        status=status,
        counts=dict(counts),
        kind=kind,
    )


def _dashboard(**overrides):
    """A `Dashboard` value with nothing wrong, built by hand so no catalog is involved."""
    from photoflow.catalog import StorageTotals
    from photoflow.dashboard import Dashboard, SourceHealth, StorageCard, VerifyCard

    fields = dict(
        timezone="UTC",
        sources=(
            SourceHealth("personal", "icloud", _run(1, "personal", "download", downloaded=3), _run(1, "personal", "download", downloaded=3), 0, False),
            SourceHealth("family", "icloud", None, None, 0, False),
        ),
        last_sync=_run(5, "*", "sync", finished=12, failed_steps=[], log="C:/logs/sync-1.log"),
        next_run="10/25/2026 2:00:00 AM",
        recent={7: 3, 30: 10},
        incomplete_runs=0,
        held_by_reason={},
        review_items=(),
        duplicate_groups=(),
        verify=(VerifyCard("personal", _run(3, "personal", "verify", checked=3, ok=3, missing=0, modified=0)), VerifyCard("family", None)),
        storage=StorageCard(StorageTotals(2, 2048, 3, 3_000_000), (("2024", 1), ("2025", 2))),
        empty=False,
    )
    fields.update(overrides)
    return Dashboard(**fields)


def _problem_dashboard():
    from photoflow.dashboard import DuplicateGroup, ReviewItem, SourceHealth, VerifyCard

    return _dashboard(
        sources=(
            SourceHealth("personal", "icloud", _run(2, "personal", "download", status="needs_sign_in"), None, 1, True),
            SourceHealth("exports", "local", _run(4, "exports", "local", seen=5, staged=5), _run(4, "exports", "local", seen=5, staged=5), 0, False, local_only=2),
        ),
        incomplete_runs=1,
        held_by_reason={"conflict": 1, "low": 1},
        review_items=(
            ReviewItem(7, "personal", "/staging/personal/a.heic", "conflict", "sources disagree",
                       (("exif", "DateTimeOriginal", "2025-04-12T14:03:00"), ("icloud_asset_date", "asset_date", "2025-05-01T00:00:00+00:00"))),
            ReviewItem(9, "exports", "/staging/exports/b.jpg", "low", "only a filename", ()),
        ),
        duplicate_groups=(DuplicateGroup("abc", (("personal", "/staging/personal/a.heic"), ("exports", "/staging/exports/a.heic"))),),
        verify=(
            VerifyCard("personal", _run(3, "personal", "verify", status="incomplete", checked=3, ok=1, missing=2, modified=0)),
            VerifyCard("exports", _run(6, "exports", "verify", checked=5, ok=5, missing=0, modified=0)),
        ),
    )


def _window_collecting_jobs(qapp):
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    submitted: list = []
    engine = window.controller.engine

    def collect(job):
        submitted.append(job)
        # Keep the engine's own record of whole-library passes, as the real submit does.
        kind = engine._pass_kind(job)
        if kind is not None:
            engine._passes[kind] = engine._passes.get(kind, 0) + 1
        return True

    engine.submit = collect
    return window, submitted


def test_the_dashboard_queues_nothing_until_asked_and_one_refresh_when_it_is(qapp) -> None:
    """The self-test constructs the window and must touch no catalog; launch does one read."""
    window, submitted = _window_collecting_jobs(qapp)
    try:
        qapp.processEvents()
        assert submitted == [], "constructing the window queued a job"
        tab = window.tab_widgets["dashboard"]
        assert "not_refreshed" in tab.cards

        window.check_sessions_on_launch()
        kinds = [job.kind for job in submitted]
        assert kinds.count(JobKind.DASHBOARD) == 1
        assert kinds[-3:] == [JobKind.DASHBOARD, JobKind.BROWSER, JobKind.AI_STATUS], "the reads run after the session checks"

        tab.refresh_button.click()
        assert [job.kind for job in submitted].count(JobKind.DASHBOARD) == 1, "coalesced while one is in flight"
        assert tab.refreshed.text() == "Refreshing..."
    finally:
        window.close()


def test_a_finished_run_refreshes_the_dashboard_and_a_finished_refresh_renders_it(qapp) -> None:
    from photoflow.gui.engine import JobResult

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        download = JobResult(Job(JobKind.DOWNLOAD, "personal"), RunStatus.OK, ExitCode.OK)
        window.controller.job_finished.emit(download)
        qapp.processEvents()
        assert [job.kind for job in submitted] == [JobKind.DASHBOARD, JobKind.BROWSER]

        refresh = JobResult(submitted[0], RunStatus.OK, ExitCode.OK, payload=_dashboard())
        window.controller.job_finished.emit(refresh)
        qapp.processEvents()
        assert len(submitted) == 2, "a finished read does not queue another read"
        assert tab.refreshed.text().startswith("Refreshed ")

        # A read that failed says why here, because the Accounts tab's log
        # does not carry query jobs.
        failed = JobResult(
            submitted[0], RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR,
            message="refresh dashboard failed: catalog is locked",
        )
        window.controller.job_finished.emit(failed)
        qapp.processEvents()
        assert tab.refreshed.text() == "Refresh failed: refresh dashboard failed: catalog is locked"
        assert len(submitted) == 2
        assert tab.dashboard is not None
        assert "source:personal" in tab.cards and "storage" in tab.cards

        # The Accounts tab's activity log did not get a line for the read.
        assert all("dashboard" not in line for line in window.tab_widgets["accounts"].log.lines())
    finally:
        window.close()


def test_a_healthy_dashboard_is_all_plain_text_and_needs_review_has_no_button(qapp) -> None:
    window, _ = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        tab.render(_dashboard())
        assert all(card.button is None for card in tab.cards.values()), [
            key for key, card in tab.cards.items() if card.button is not None
        ]
        assert tab.review_section.isVisibleTo(tab)
        assert not tab.review_section.button.isVisibleTo(tab.review_section)
        assert tab.review_section.text() == "Nothing is held for review."
        assert "Last sync 2026-10-24 06:05 UTC: complete (12 step(s) finished)." in tab.cards["sync"].text()
        assert "Next scheduled run: 10/25/2026 2:00:00 AM." in tab.cards["sync"].text()
        assert "Last 7 days: 3 assets" in tab.cards["recent"].text()
        assert "Library: 3.0 MB in 3 file(s)." in tab.cards["storage"].text()
        assert "By year: 2024 1, 2025 2." in tab.cards["storage"].text()
        assert "downloaded 3" in tab.cards["source:personal"].text()
        assert "No download recorded yet." in tab.cards["source:family"].text()
        assert "nothing missing or modified" in tab.cards["missing"].text()
    finally:
        window.close()


def test_every_problem_card_is_a_button_to_its_workflow(qapp) -> None:
    from photoflow.gui.tabs.dashboard import PAGE_CARDS, PAGE_DUPLICATES, PAGE_REVIEW, PAGE_VERIFY

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        tab.render(_problem_dashboard())

        # Needs Review: its own section, its own colour, a button with the count.
        section = tab.review_section
        assert section.isVisibleTo(tab) and section.button.isVisibleTo(section)
        assert section.button.text() == "Open Needs Review (2)"
        assert "conflict 1, low 1" in section.text()
        assert "#9a6700" in section.heading.styleSheet()
        section.button.click()
        assert tab.pages.currentIndex() == PAGE_REVIEW
        assert tab.review_view.table.rowCount() == 2
        tab.review_view.back.click()
        assert tab.pages.currentIndex() == PAGE_CARDS

        # Duplicates.
        assert tab.cards["duplicates"].button is not None
        tab.cards["duplicates"].button.click()
        assert tab.pages.currentIndex() == PAGE_DUPLICATES
        assert tab.duplicates_view.tree.topLevelItemCount() == 1
        assert tab.duplicates_view.tree.topLevelItem(0).childCount() == 2
        tab.duplicates_view.back.click()

        # Missing files: the verify report, with Repair only where something is outstanding.
        assert tab.cards["missing"].button is not None
        assert "personal: 2 missing, 0 modified" in tab.cards["missing"].text()
        tab.cards["missing"].button.click()
        assert tab.pages.currentIndex() == PAGE_VERIFY
        assert list(tab.verify_view.repair_buttons) == ["personal"]
        tab.verify_view.repair_buttons["personal"].click()
        assert submitted[-1] == Job(JobKind.VERIFY, "personal", repair=True)
        tab.verify_view.back.click()

        # A source that needs a sign-in: the Accounts tab's own sign-in job.
        card = tab.cards["source:personal"]
        assert card.button is not None and card.button.text() == "Sign in"
        card.button.click()
        assert submitted[-1] == Job(JobKind.AUTH, "personal")

        # Information stays plain: local-only is a number, interrupted runs a sentence.
        assert tab.cards["source:exports"].button is None
        assert "Local only (no iCloud account holds the bytes): 2." in tab.cards["source:exports"].text()
        assert "1 run(s) incomplete, interrupted, or still running" in tab.cards["incomplete"].text()
        assert tab.cards["incomplete"].button is None
        assert "1 download(s) incomplete or interrupted" in tab.cards["source:personal"].text()
    finally:
        window.close()


def test_the_source_card_shows_the_latest_import_counts_and_the_last_complete_ones_apart(qapp) -> None:
    from photoflow.dashboard import SourceHealth

    window, _submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        good = _run(1, "personal", "download", downloaded=10, failed=0)
        bad = _run(2, "personal", "download", status="incomplete", downloaded=2, failed=3)
        tab.render(_dashboard(sources=(
            SourceHealth("personal", "icloud", bad, good, 1, False),
            SourceHealth("family", "icloud", bad, None, 1, False),
        )))
        text = tab.cards["source:personal"].text()
        assert "Last download 2026-10-24 06:05 UTC: incomplete." in text
        assert "Counts: downloaded 2, failed 3." in text, "the latest run's own counts"
        assert "Last complete download 2026-10-24 06:05 UTC: downloaded 10, failed 0." in text
        # A first run that came up incomplete still shows its counts.
        text = tab.cards["source:family"].text()
        assert "Counts: downloaded 2, failed 3." in text
        assert "Last complete" not in text
    finally:
        window.close()


def test_an_unfinished_verify_keeps_the_known_damage_and_the_repair_button(qapp) -> None:
    from photoflow.dashboard import VerifyCard
    from photoflow.gui.tabs.dashboard import PAGE_VERIFY

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        known = _run(3, "personal", "verify", status="incomplete", checked=3, ok=2, missing=1, modified=0, outstanding=1)
        # Ctrl-C: the row is finished, carrying only the marker (what `verify.run_verify` writes).
        cut_short = _run(4, "personal", "verify", status="incomplete", interrupted=True)
        first = _run(5, "family", "verify", status="incomplete", done=False)
        tab.render(_dashboard(verify=(
            VerifyCard("personal", cut_short, known),
            VerifyCard("family", first),
        )))
        card = tab.cards["missing"]
        assert "personal: 1 missing, 0 modified (verify 2026-10-24 06:05 UTC, a newer verify was cut short)." in card.text()
        assert "family: unknown, the verify started 2026-10-24 06:00 UTC was cut short." in card.text()
        assert "nothing missing or modified" not in card.text()
        assert card.button is not None and card.button.text() == "Open verify report (1)"
        card.button.click()
        assert tab.pages.currentIndex() == PAGE_VERIFY
        assert list(tab.verify_view.repair_buttons) == ["personal"]
        tab.verify_view.repair_buttons["personal"].click()
        assert submitted[-1] == Job(JobKind.VERIFY, "personal", repair=True)
    finally:
        window.close()


def test_the_needs_review_view_acts_through_the_engine_and_refuses_bad_input(qapp) -> None:
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        tab.render(_problem_dashboard())
        tab.open_needs_review()
        view = tab.review_view

        assert view.selected_file_id() is None
        assert not view.accept_button.isEnabled() and not view.set_button.isEnabled()

        view.table.selectRow(0)
        assert view.selected_file_id() == 7
        assert [view.candidates.itemText(i) for i in range(view.candidates.count())] == [
            "exif:DateTimeOriginal",
            "icloud_asset_date:asset_date",
        ]
        assert "sources disagree" in view.detail.text()
        view.candidates.setCurrentIndex(1)
        view.accept_button.click()
        assert submitted[-1] == Job(JobKind.REVIEW_ACCEPT, "personal", file_id=7, value="icloud_asset_date:asset_date")
        assert view.status.text().startswith("Queued: review accept 7")

        view.date.setText("not a date")
        view.set_button.click()
        assert len(submitted) == 1, "a bad date queued nothing"
        assert "could not read" in view.status.text()

        view.date.setText("2025-04-12")
        view.set_button.click()
        assert submitted[-1] == Job(JobKind.REVIEW_SET, "personal", file_id=7, value="2025-04-12T00:00:00")
        assert view.date.text() == ""

        view.table.selectRow(1)
        assert not view.accept_button.isEnabled(), "no candidates to accept"
        assert view.set_button.isEnabled()

        # The worker's answer lands on this page: a refusal with its reason,
        # a success with what happens next.
        from photoflow.gui.engine import JobResult

        review_job = submitted[-1]
        refused = JobResult(
            review_job, RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR,
            message="review set 7 2025-04-12T00:00:00 failed: file 7 already has a date set",
        )
        window.controller.job_finished.emit(refused)
        qapp.processEvents()
        assert "already has a date set" in view.status.text()
        assert "#b3261e" in view.status.styleSheet()
        assert JobKind.DASHBOARD in [job.kind for job in submitted[-2:]], "a finished action refreshes the cards"
        done = JobResult(review_job, RunStatus.OK, ExitCode.OK)
        window.controller.job_finished.emit(done)
        qapp.processEvents()
        assert view.status.text().startswith("Done: review set 7")

        # After the action's run the dashboard re-renders without the answered file,
        # and the view follows the model.
        rest = _problem_dashboard()
        tab.render(rest.__class__(**{**rest.__dict__, "review_items": rest.review_items[1:], "held_by_reason": {"low": 1}}))
        assert view.table.rowCount() == 1
        assert tab.review_section.button.text() == "Open Needs Review (1)"
    finally:
        window.close()


def test_an_empty_catalog_shows_the_first_run_card_and_no_config_points_at_the_config_tab(qapp) -> None:
    from photoflow.gui.tabs import LaunchContext

    window, _ = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        tab.render(_dashboard(empty=True, sources=(), last_sync=None, recent={7: 0, 30: 0}, verify=()))
        assert list(tab.cards) == ["first_run"]
        card = tab.cards["first_run"]
        assert card.title == "Nothing in the catalog yet"
        assert "Where photos go" in card.text() and "Whose photos" in card.text()
        assert "Sync now" in card.text()
        assert not tab.review_section.isVisibleTo(tab)
    finally:
        window.close()

    window = MainWindow(
        None, context=LaunchContext(config_path=Path("config/config.toml")), check_sessions_on_launch=False
    )
    submitted: list = []
    window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
    try:
        tab = window.tab_widgets["dashboard"]
        assert list(tab.cards) == ["first_run"]
        assert "config/config.toml" in tab.cards["first_run"].text()
        tab.request_refresh()
        tab.refresh_button.click()
        assert submitted == [], "no config means no catalog to read"
    finally:
        window.close()


# ----------------------------------------------------------------------
# The Browser tab (slice 9)
# ----------------------------------------------------------------------


def _browser_index(tmp_path, count: int = 60, *, with_pictures: int = 0):
    """A `BrowserIndex` of synthetic items over three months, newest first.

    The first `with_pictures` items get a real JPEG in `tmp_path` and a
    generated cache entry, so the grid has something to paint.
    """
    import hashlib

    from PIL import Image

    from photoflow.browser import BrowserIndex, BrowserItem
    from photoflow.thumbnails import ThumbnailCache

    cache = ThumbnailCache(tmp_path / "Thumbnails")
    items = []
    for n in range(count):
        month = ("10", "09", "08")[(n * 3) // count]
        sha256 = f"{n:064x}"
        path = tmp_path / f"IMG_{n:04d}.JPG"
        if n < with_pictures:
            Image.new("RGB", (320, 240), (n * 4 % 255, 90, 90)).save(path, format="JPEG")
            sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
            assert cache.generate(n + 1, sha256, path).outcome == "generated"
        items.append(
            BrowserItem(
                file_id=n + 1, account="personal", path=str(path), name=path.name, sha256=sha256,
                chosen=f"2026-{month}-15T12:00:00", year="2026", month=month, placed=False,
                needs_review=n == 1, duplicate=n == 2, video=n == 3,
            )
        )
    return BrowserIndex(tuple(items), "UTC", tmp_path / "Thumbnails"), cache


def _tree_child(tab, root: str, row: int):
    for i in range(tab.tree.topLevelItemCount()):
        top = tab.tree.topLevelItem(i)
        if top.text(0) == root:
            return top.child(row)
    raise AssertionError(f"no {root} node in the tree")


def test_the_browser_queues_nothing_until_launch_then_one_read_after_the_dashboard(qapp) -> None:
    window, submitted = _window_collecting_jobs(qapp)
    try:
        qapp.processEvents()
        assert submitted == []
        tab = window.tab_widgets["browser"]
        assert tab.summary.text() == "Not refreshed yet."

        window.check_sessions_on_launch()
        kinds = [job.kind for job in submitted]
        assert kinds[-3:] == [JobKind.DASHBOARD, JobKind.BROWSER, JobKind.AI_STATUS], "the first screen fills first"
        assert kinds.count(JobKind.BROWSER) == 1
        tab.request_refresh()
        assert [job.kind for job in submitted].count(JobKind.BROWSER) == 1, "coalesced while one is in flight"
        assert "Loading your photos" in tab.empty_text.text()
    finally:
        window.close()


def test_the_grid_paints_placeholders_asks_once_for_the_cells_in_view_and_starts_the_background_pass(
    qapp, tmp_path
) -> None:
    from photoflow.gui.engine import PRIORITY_BACKGROUND, PRIORITY_ON_DEMAND, JobResult
    from photoflow.thumbnails import BatchReport

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, cache = _browser_index(tmp_path, 60, with_pictures=0)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.show()
        tab.render(index)
        qapp.processEvents()
        assert tab.summary.text() == "60 photos in 3 months"
        year_node = tab.tree.topLevelItem(0).child(0)
        assert year_node.text(0) == "2026"
        assert [year_node.child(i).text(0) for i in range(year_node.childCount())] == [
            "October (20)", "September (20)", "August (20)",
        ]
        # The background pass: one job at the lowest priority, queued once.
        background = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids is None]
        assert len(background) == 1 and background[0].priority == PRIORITY_BACKGROUND

        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert tab.grid.painted_placeholder > 0 and tab.grid.painted_ready == 0
        in_view = [cell.item.file_id for cell in tab.grid.visible_cells()]
        assert 0 < len(in_view) < 60, "only the cells that fit were materialised"

        assert pump_until(qapp, lambda: any(job.file_ids for job in submitted if job.kind == JobKind.THUMBNAILS))
        demand = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids is not None]
        assert len(demand) == 1 and demand[0].priority == PRIORITY_ON_DEMAND
        assert list(demand[0].file_ids) == in_view, "the cells in view, in paint order"
        assert demand[0].limit == len(in_view)
        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert pump_until(qapp, lambda: True, timeout=0.3)
        assert len([job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids]) == 1, (
            "a repaint while the batch is in flight does not ask again"
        )

        # The batch comes back with entries for two of them; those cells now
        # paint from the cache, the rest are placeholders and are not asked
        # for again until the next read of the catalog.
        made = []
        for file_id in in_view[:2]:
            item = index.items[file_id - 1]
            from PIL import Image

            Image.new("RGB", (320, 240), (200, 30, 30)).save(item.path, format="JPEG")
            import hashlib

            real = hashlib.sha256(Path(item.path).read_bytes()).hexdigest()
            assert cache.generate(file_id, item.sha256, item.path).outcome == "missing", "the bytes are not the row's"
            made.append(file_id)
        # Give two items real entries under their own hash by writing the
        # entry the way the batch would for matching bytes.
        for file_id in made:
            item = index.items[file_id - 1]
            cache.write_placeholder(file_id, item.sha256, "unreadable")
        report = BatchReport(placeholder=2, missing=len(in_view) - 2, file_ids=tuple(in_view))
        window.controller.job_finished.emit(JobResult(demand[0], RunStatus.OK, ExitCode.OK, payload=report))
        qapp.processEvents()
        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert tab.grid.requests_pending() == 0
        assert pump_until(qapp, lambda: True, timeout=0.3)
        assert len([job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids]) == 1, (
            "ids that came back without an entry are not asked for again this session"
        )
        assert len([job for job in submitted if job.kind == JobKind.BROWSER]) == 0, "a batch triggers no read"

        # A new read clears that memory.
        tab.render(index)
        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert pump_until(qapp, lambda: len([j for j in submitted if j.kind == JobKind.THUMBNAILS and j.file_ids]) == 2)
    finally:
        window.close()


def test_cells_with_entries_paint_from_the_cache_with_their_marks(qapp, tmp_path) -> None:
    from photoflow.gui.tabs.browser import MARK_COLORS

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 12, with_pictures=12)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        tab.render(index)
        qapp.processEvents()
        tab.grid.viewport().repaint()
        qapp.processEvents()
        in_view = tab.grid.visible_cells()
        assert 0 < len(in_view) < 12, "the viewport holds some of the twelve"
        assert tab.grid.painted_ready == len(in_view) and tab.grid.painted_placeholder == 0
        assert pump_until(qapp, lambda: True, timeout=0.3)
        assert [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids] == [], "nothing to ask for"

        image = tab.grid.viewport().grab().toImage()
        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        scroll = tab.grid.verticalScrollBar().value()
        review = cells[2]
        amber = image.pixelColor(review.x + 4 + 2, review.y - scroll + 4 + 2)
        assert amber.name() == MARK_COLORS["review"].name(), "the Needs Review mark, top left"
        duplicate = cells[3]
        blue = image.pixelColor(duplicate.x + duplicate.size - 20 - 3 + 2, duplicate.y - scroll + 4 + 2)
        assert blue.name() == MARK_COLORS["duplicate"].name(), "the duplicate mark, top right"
        video = cells[4]
        dark = image.pixelColor(video.x + video.size - 10 - 3 - 8, video.y - scroll + video.size - 10 - 3)
        assert dark.name() == MARK_COLORS["video"].name(), "the video disc, bottom right"
        plain = cells[1]
        centre = image.pixelColor(plain.x + plain.size // 2, plain.y - scroll + plain.size // 2)
        assert centre.name() != "#e8e8e8", "the picture, not the placeholder background"
    finally:
        window.close()


def test_a_double_click_opens_the_preview_with_previous_and_next_and_back_returns_to_the_cell(qapp, tmp_path) -> None:
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    from photoflow.gui.engine import JobResult
    from photoflow.gui.tabs.browser import PAGE_GRID, PAGE_PREVIEW
    from photoflow.thumbnails import BatchReport

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, cache = _browser_index(tmp_path, 40, with_pictures=2)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(900, 640)
        window.show()
        tab.render(index)
        qapp.processEvents()

        second = next(cell for cell in tab.grid.visible_cells() if cell.index == 1)
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(second.x + 5, second.y + 5))
        qapp.processEvents()
        assert tab.pages.currentIndex() == PAGE_GRID, "a single click selects; the preview is a double-click (slice 10)"
        assert tab.grid.selected_file_id == 2
        QTest.mouseDClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(second.x + 5, second.y + 5))
        qapp.processEvents()
        assert tab.pages.currentIndex() == PAGE_PREVIEW
        assert tab.preview.index == 1 and tab.preview.has_image
        assert tab.preview.caption.text() == "2 of 40: IMG_0001.JPG"
        assert "needs a date" in tab.preview.detail.text()
        assert tab.preview.previous_button.isEnabled() and tab.preview.next_button.isEnabled()

        tab.preview.show_previous()
        assert tab.preview.index == 0 and tab.preview.has_image and not tab.preview.previous_button.isEnabled()

        # The third item has no entry: the page asks for it and shows the
        # picture when the batch comes back.
        tab.preview.show_next()
        tab.preview.show_next()
        qapp.processEvents()
        assert tab.preview.index == 2 and not tab.preview.has_image
        assert tab.preview.image.text() == "Making the preview..."
        asked = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids == (3,)]
        assert len(asked) == 1
        item = index.items[2]
        from PIL import Image

        Image.new("RGB", (300, 200), (1, 2, 3)).save(item.path, format="JPEG")
        import hashlib

        real = hashlib.sha256(Path(item.path).read_bytes()).hexdigest()
        # Entries are keyed by the row's hash; write them as the batch would
        # for a row whose bytes match.
        from photoflow.thumbnails import render_thumbnails

        preview_bytes, grid_bytes = render_thumbnails(Path(item.path).read_bytes())
        cache._install(cache.path_for(3, item.sha256, "preview"), preview_bytes)
        cache._install(cache.path_for(3, item.sha256, "grid"), grid_bytes)
        window.controller.job_finished.emit(
            JobResult(asked[0], RunStatus.OK, ExitCode.OK, payload=BatchReport(generated=1, file_ids=(3,)))
        )
        qapp.processEvents()
        assert tab.preview.has_image and real

        # A video is a placeholder with words, not a request.
        tab.preview.show_next()
        qapp.processEvents()
        assert tab.preview.index == 3 and "video" in tab.preview.detail.text()

        tab.preview.back.click()
        qapp.processEvents()
        assert tab.pages.currentIndex() == PAGE_GRID
        assert any(cell.index == 3 for cell in tab.grid.visible_cells()), "the grid shows the cell the preview was on"

        tab.pages.setCurrentIndex(1)
        month_node = tab.tree.topLevelItem(0).child(0).child(1)
        tab._tree_clicked(month_node, 0)
        qapp.processEvents()
        assert tab.pages.currentWidget() is not tab.preview and tab.filter.year == "2026" and tab.filter.month == "09"
    finally:
        window.close()


def test_a_preview_the_batch_could_not_make_settles_instead_of_asking_again(qapp, tmp_path) -> None:
    """The review's reproduction: an absent original must cost one request, not one per completion."""
    from photoflow.gui.engine import JobResult
    from photoflow.gui.tabs.browser import PAGE_GRID, PREVIEW_UNAVAILABLE
    from photoflow.thumbnails import BatchReport

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 12, with_pictures=1)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(900, 640)
        window.show()
        tab.render(index, start_pass=False)
        qapp.processEvents()

        tab.open_preview(5)
        qapp.processEvents()
        asked = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids == (6,)]
        assert len(asked) == 1 and tab.preview.image.text() == "Making the preview..."

        # A hundred completions without the entry (the file is missing): no new request.
        for _ in range(50):
            window.controller.job_finished.emit(
                JobResult(asked[0], RunStatus.OK, ExitCode.OK, payload=BatchReport(missing=1, file_ids=(6,)))
            )
            window.controller.job_finished.emit(
                JobResult(asked[0], RunStatus.INCOMPLETE, ExitCode.INCOMPLETE, message="cache folder read-only")
            )
        qapp.processEvents()
        asked = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids == (6,)]
        assert len(asked) == 1, "an unsuccessful completion does not ask again"
        assert tab.preview.image.text() == PREVIEW_UNAVAILABLE and not tab.preview.has_image

        # Moving on and coming back is the explicit retry: one more request.
        tab.preview.show_next()
        tab.preview.show_previous()
        qapp.processEvents()
        asked = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids == (6,)]
        assert len(asked) == 2 and tab.preview.image.text() == "Making the preview..."

        # Back to the grid clears the wait: a late completion paints nothing and asks for nothing.
        tab.preview.back.click()
        qapp.processEvents()
        assert tab.pages.currentIndex() == PAGE_GRID
        window.controller.job_finished.emit(
            JobResult(asked[1], RunStatus.OK, ExitCode.OK, payload=BatchReport(missing=1, file_ids=(6,)))
        )
        qapp.processEvents()
        assert tab.preview.image.text() == "Making the preview...", "untouched: the page is not waiting"
        asked = [job for job in submitted if job.kind == JobKind.THUMBNAILS and job.file_ids == (6,)]
        assert len(asked) == 2
    finally:
        window.close()


def Qt_LeftButton():
    from PySide6.QtCore import Qt

    return Qt.MouseButton.LeftButton


def test_a_finished_run_refreshes_the_browser_and_quiet_jobs_do_not(qapp) -> None:
    from photoflow.gui.engine import JobResult
    from photoflow.thumbnails import BatchReport

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        window.controller.job_finished.emit(JobResult(Job(JobKind.DOWNLOAD, "personal"), RunStatus.OK, ExitCode.OK))
        qapp.processEvents()
        assert [job.kind for job in submitted] == [JobKind.DASHBOARD, JobKind.BROWSER]

        read = submitted[1]
        window.controller.job_finished.emit(
            JobResult(read, RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR, message="read browser failed: locked")
        )
        qapp.processEvents()
        assert tab.summary.text() == "Could not read your photos."
        assert len(submitted) == 2

        for quiet in (
            JobResult(Job(JobKind.DASHBOARD, "*"), RunStatus.OK, ExitCode.OK),
            JobResult(Job(JobKind.THUMBNAILS, "*"), RunStatus.OK, ExitCode.OK, payload=BatchReport()),
            JobResult(Job(JobKind.THUMBNAILS, "*", file_ids=(1,)), RunStatus.OK, ExitCode.OK, payload=BatchReport()),
        ):
            window.controller.job_finished.emit(quiet)
        qapp.processEvents()
        assert len(submitted) == 2, "queries and batches trigger no read"
        assert all("thumbnails" not in line and "browser" not in line for line in window.tab_widgets["accounts"].log.lines())

        # A background batch that ends the chain lets the next read start another.
        from photoflow.browser import BrowserIndex

        window.controller.job_finished.emit(
            JobResult(Job(JobKind.BROWSER, "*"), RunStatus.OK, ExitCode.OK, payload=BrowserIndex((), "UTC", Path(".")))
        )
        qapp.processEvents()
        assert "No photos yet" in tab.empty_text.text()
        assert [job.kind for job in submitted].count(JobKind.THUMBNAILS) == 0, "an empty index starts no pass"
    finally:
        window.close()


def test_the_browser_with_no_config_points_at_the_config_tab_and_queues_nothing(qapp) -> None:
    window = MainWindow(None, check_sessions_on_launch=False)
    submitted: list = []
    window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
    try:
        tab = window.tab_widgets["browser"]
        assert tab.summary.text() == "Set up your folders in Settings."
        tab.request_refresh()
        assert submitted == []
    finally:
        window.close()


def test_rendering_without_the_pass_queues_nothing_and_a_background_result_shows_progress(qapp, tmp_path) -> None:
    """The self-test's path, and the summary's note while the chain runs."""
    from photoflow.gui.engine import JobResult
    from photoflow.thumbnails import BatchReport

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 5)
        tab.render(index, start_pass=False)
        qapp.processEvents()
        assert submitted == [], "the self-test renders and queues no job"

        tab.render(index)
        assert [job.kind for job in submitted] == [JobKind.THUMBNAILS]
        background = submitted[0]
        window.controller.job_finished.emit(
            JobResult(background, RunStatus.OK, ExitCode.OK, payload=BatchReport(generated=24, remaining=1200, cursor=24))
        )
        qapp.processEvents()
        assert tab.progress_note.text() == "Making thumbnails, 1,200 left. You can keep browsing."
        window.controller.job_finished.emit(
            JobResult(background, RunStatus.OK, ExitCode.OK, payload=BatchReport(generated=3, remaining=0, cursor=1224))
        )
        qapp.processEvents()
        assert tab.summary.text() == "5 photos in 3 months" and tab.progress_note.text() == ""
        # Slice 19: the thumbnails are done, so one index batch is queued at the same priority; the engine chains the rest.
        assert [job.kind for job in submitted] == [JobKind.THUMBNAILS, JobKind.INDEX]
        from photoflow.semantic import IndexBatchReport

        window.controller.job_finished.emit(
            JobResult(submitted[1], RunStatus.OK, ExitCode.OK, payload=IndexBatchReport(files=24, captioned=24, embedded=24, remaining=40, more=True))
        )
        qapp.processEvents()
        assert tab.summary.text().endswith("; indexing, 40 left")
        window.controller.job_finished.emit(
            JobResult(submitted[1], RunStatus.OK, ExitCode.OK, payload=IndexBatchReport(files=40, captioned=40, embedded=40, remaining=0, more=False))
        )
        qapp.processEvents()
        assert "indexing" not in tab.summary.text() and "index:" not in tab.summary.text()
        window.controller.engine._passes.clear()  # the worker releases a pass when its chain ends
        tab.render(index)
        assert len(submitted) == 3, "both chains ended, so the next read starts the thumbnail chain again"
        assert window.statusBar().currentMessage() in ("", "Ready."), "a batch never shows as running"
    finally:
        window.close()


# ----------------------------------------------------------------------
# Browser filters, grouping and the inspector pane (slice 10)
# ----------------------------------------------------------------------


def _finished(job, payload=None, *, ok: bool = True, message: str = ""):
    from photoflow.gui.engine import JobResult

    if ok:
        return JobResult(job, RunStatus.OK, ExitCode.OK, payload=payload)
    return JobResult(job, RunStatus.CONFIG_ERROR, ExitCode.CONFIG_ERROR, message=message)


def _held_facts(file_id: int = 2, name: str = "IMG_0001.JPG"):
    from photoflow.inspector import AuditLine, InspectorFacts

    return InspectorFacts(
        file_id=file_id, account="personal", asset_id="A1", role="original", name=name,
        path=f"/staging/personal/{name}", placed=False, staging_path=f"/staging/personal/{name}", library_path=None,
        byte_size=2048, sha256="c" * 64, media="photo", confidence="conflict", chosen=None, date_source=None,
        held=True, review_reason="conflict", review_message="the sources disagree about this date",
        review_candidates=(("exif", "DateTimeOriginal", "2025-04-12T14:03:00"), ("icloud_asset_date", "asset_date", "2025-05-01T00:00:00+00:00")),
        audit=(AuditLine("2026-10-02T10:00:00.000Z", "place.item", {"outcome": "held"}), AuditLine("2026-10-01T10:00:00.000Z", "asset.downloaded", {})),
    )


def test_the_filter_bar_requeries_through_the_engine_and_the_chips_remove_filters(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.browser import BrowserFilter

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 60)
        tab.render(index, start_pass=False)
        qapp.processEvents()
        assert [tab.filters.year.itemText(i) for i in range(tab.filters.year.count())] == ["Any year", "2026"]
        assert [tab.filters.source.itemText(i) for i in range(tab.filters.source.count())] == ["Everyone's", "personal", "family"]
        assert tab.chips.labels() == [] and tab.chips.count.text() == ""
        assert submitted == []

        tab.filters.source.setCurrentIndex(1)
        assert submitted[-1] == Job(JobKind.BROWSER, "*", filter=BrowserFilter(source="personal"))
        assert tab.summary.text() == "Updating photos…" and tab.chips.labels() == ["Whose: personal"]
        first = submitted[-1]

        # A change while the read is out does not queue a second read; it is run when the first lands.
        tab.filters.state.setCurrentIndex(3)
        assert len(submitted) == 1 and tab.filter == BrowserFilter(source="personal", state="needs_review")
        window.controller.job_finished.emit(_finished(first, replace(index, matched=40, filter=BrowserFilter(source="personal"))))
        qapp.processEvents()
        assert submitted[-1] == Job(JobKind.BROWSER, "*", filter=BrowserFilter(source="personal", state="needs_review"))
        reads = lambda: [job for job in submitted if job.kind == JobKind.BROWSER]  # noqa: E731
        assert len(reads()) == 2 and [job.kind for job in submitted if job.kind != JobKind.BROWSER] == [JobKind.THUMBNAILS], "a rendered read starts the thumbnail pass, as before"
        narrowed = replace(index, items=index.items[1:2], matched=1, filter=tab.filter)
        window.controller.job_finished.emit(_finished(submitted[-1], narrowed))
        qapp.processEvents()
        assert tab.summary.text() == "1 of 60 photos match in 1 month"
        assert tab.chips.count.text() == "" and tab.chips.labels() == ["Whose: personal", "Needs a date"]
        assert len(tab.grid.model.sections) == 1 and len(tab.grid.model) == 1

        tab.chips.chips[0].click()
        assert submitted[-1] == Job(JobKind.BROWSER, "*", filter=BrowserFilter(state="needs_review"))
        assert tab.filters.source.currentIndex() == 0 and tab.filters.state.currentData() == "needs_review"
        window.controller.job_finished.emit(_finished(submitted[-1], replace(index, filter=BrowserFilter(state="needs_review"))))
        qapp.processEvents()

        # The name box waits for the typing to stop, then one read.
        tab.filters.name.setText("IMG_00")
        tab.filters.name.textEdited.emit("IMG_00")
        assert len(reads()) == 3, "nothing yet"
        assert pump_until(qapp, lambda: len(reads()) == 4, timeout=2.0)
        assert submitted[-1].filter == BrowserFilter(state="needs_review", name="IMG_00")
        assert tab.chips.labels() == ["Needs a date", "Name contains 'IMG_00'"]
        window.controller.job_finished.emit(_finished(submitted[-1], replace(index, filter=submitted[-1].filter)))
        qapp.processEvents()

        tab.filters.clear_button.click()
        assert submitted[-1] == Job(JobKind.BROWSER, "*"), "no filter rides on an unfiltered read"
        assert tab.chips.labels() == [] and tab.filters.name.text() == ""
        window.controller.job_finished.emit(_finished(submitted[-1], index))
        qapp.processEvents()
        assert tab.summary.text() == "60 photos in 3 months"

        # Clicking a month in the library tree filters to it.
        tab._tree_clicked(tab.tree.topLevelItem(0).child(0).child(1), 0)
        assert submitted[-1].filter == BrowserFilter(year="2026", month="09")
        assert tab.chips.labels() == ["September 2026"]
        assert tab.filters.year.currentData() == "2026" and tab.filters.month.currentData() == "09"
        window.controller.job_finished.emit(_finished(submitted[-1], replace(index, items=index.items[20:40], matched=20, filter=submitted[-1].filter)))
        qapp.processEvents()
        tab.chips.chips[0].click()
        assert submitted[-1] == Job(JobKind.BROWSER, "*"), "removing the month chip clears year and month"
    finally:
        window.close()


def test_group_cells_carry_a_count_badge_and_a_live_mark_and_the_badge_expands_the_group(qapp, tmp_path) -> None:
    from dataclasses import replace

    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    from photoflow.browser import BrowserIndex
    from photoflow.gui.tabs.browser import BADGE_WIDTH, MARK_COLORS

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        # Every cell paints from the cache, so no thumbnail request can race
        # the `submitted == []` below (see the variant test for the why).
        index, cache = _browser_index(tmp_path, 8, with_pictures=8)
        items = list(index.items)
        copies = (replace(items[5], sha256=items[0].sha256, copies=3), replace(items[6], sha256=items[0].sha256, copies=3))
        for member in copies:
            assert cache.generate(member.file_id, member.sha256, items[0].path).outcome == "generated"
        lead = replace(items[0], copies=3, members=copies, needs_review=False, duplicate=False)
        half = replace(items[7], video=True, media="live", role="complement", name="IMG_0001.MOV")
        live = replace(items[1], media="live", pair=half, needs_review=False)
        grouped = BrowserIndex((lead, live, items[2], items[3], items[4]), "UTC", index.thumbnails_root, total=8, matched=8)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        tab.use_state_path(tmp_path / "state.json")
        tab.show_inspector(False)
        tab.render(grouped, start_pass=False)
        qapp.processEvents()
        tab.grid.viewport().repaint()
        qapp.processEvents()
        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        assert len(cells) == 5 and tab.summary.text().startswith("8 photos in ")
        assert tab.grid.painted_placeholder == 0 and tab.grid.requests_pending() == 0, "nothing in view wants a thumbnail"
        image = tab.grid.viewport().grab().toImage()
        scroll = tab.grid.verticalScrollBar().value()
        badge = tab.grid.badge_rect(cells[lead.file_id])
        blue = image.pixelColor(badge.left() + 4, badge.top() - scroll + badge.height() // 2)
        assert blue.name() == MARK_COLORS["duplicate"].name(), "the count badge, top right"
        live_cell = cells[live.file_id]
        green = image.pixelColor(live_cell.x + 4 + 4, live_cell.y - scroll + live_cell.size - 3 - 10)
        assert green.name() == MARK_COLORS["live"].name(), "the LIVE mark, bottom left"
        plain = cells[items[3].file_id]
        corner = image.pixelColor(plain.x + plain.size - BADGE_WIDTH + 2, plain.y - scroll + 14)
        assert corner.name() not in (MARK_COLORS["duplicate"].name(), MARK_COLORS["live"].name())

        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(badge.left() + 6, badge.top() - scroll + 6))
        qapp.processEvents()
        assert tab.grid.model.expanded == frozenset({lead.file_id}) and tab.grid.selected_file_id is None, "the badge expands, it does not select"
        assert [item.file_id for item in tab.grid.model.items[:3]] == [lead.file_id, copies[0].file_id, copies[1].file_id]
        assert [item.member_of for item in tab.grid.model.items[1:3]] == [lead.file_id, lead.file_id]
        assert [(section.label, section.count) for section in tab.grid.model.sections][0] == ("October 2026", 5), "the members sit in the group's month"
        tab.grid.viewport().repaint()
        assert tab.grid.painted_placeholder == 0, "the members paint from the cache too"
        assert len(tab.grid.visible_cells()) == 7 and submitted == []

        member = next(cell for cell in tab.grid.visible_cells() if cell.item.file_id == copies[0].file_id)
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(member.x + 60, member.y - scroll + 60))
        assert tab.grid.selected_file_id == copies[0].file_id, "a member selects like any cell"
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(badge.left() + 6, badge.top() - scroll + 6))
        qapp.processEvents()
        assert tab.grid.model.expanded == frozenset() and len(tab.grid.model) == 5
        assert tab.grid.selected_file_id is None, "the collapsed member is no longer a cell"

        tab.open_preview(1)
        assert "Live Photo" in tab.preview.detail.text()
        tab.preview.show_previous()
        assert "3 copies" in tab.preview.detail.text()
    finally:
        window.close()


def test_selecting_a_cell_reads_the_inspector_and_the_pane_acts_on_a_held_file(qapp, tmp_path) -> None:
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    from photoflow.browser import BrowserIndex

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        # Every cell cached: the grid's deferred thumbnail request (120 ms
        # after a paint of an uncached cell) would otherwise land in the
        # job list on a slow event-loop turn and break the exact counts below.
        index, _cache = _browser_index(tmp_path, 12, with_pictures=12)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        tab.render(index, start_pass=False)
        qapp.processEvents()
        assert tab.inspector.isVisibleTo(tab) and tab.inspector_button.isChecked(), "shown by default"
        assert "Select a photo" in tab.inspector.text()

        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        scroll = tab.grid.verticalScrollBar().value()
        held = cells[2]
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(held.x + 60, held.y - scroll + 60))
        qapp.processEvents()
        assert tab.grid.selected_file_id == 2
        assert submitted[-1] == Job(JobKind.INSPECT, "*", file_id=2) and len(submitted) == 1
        assert "Loading" in tab.inspector.overview.text()

        # Another selection while the read is out waits for it, then reads once.
        other = cells[3]
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(other.x + 60, other.y - scroll + 60))
        assert len(submitted) == 1 and tab.grid.selected_file_id == 3
        window.controller.job_finished.emit(_finished(submitted[0], _held_facts(2)))
        qapp.processEvents()
        assert submitted[-1] == Job(JobKind.INSPECT, "*", file_id=3) and len(submitted) == 2
        window.controller.job_finished.emit(_finished(submitted[-1], _held_facts(3, "IMG_0002.JPG")))
        qapp.processEvents()
        text = tab.inspector.text()
        assert text.startswith("File: IMG_0002.JPG\nState: Needs Review (conflict)\n") and "SHA-256: " + "c" * 64 in text
        assert "Candidate: exif:DateTimeOriginal 2025-04-12T14:03:00" not in text, "the candidates shown are the decision's; the hold's feed the actions"
        tab.inspector.date_toggle.setChecked(True)
        assert tab.inspector.actions.isVisibleTo(tab.inspector) and tab.inspector.accept_button.isEnabled()
        assert [tab.inspector.candidates.itemText(i) for i in range(tab.inspector.candidates.count())] == [
            "Camera: 2025-04-12", "iCloud: 2025-05-01",
        ]
        assert "Organized" in tab.inspector.audit.text() and "Downloaded" in tab.inspector.audit.text()

        # The actions queue the Dashboard's jobs, refuse bad input first, and show the worker's answer.
        tab.inspector.candidates.setCurrentIndex(1)
        tab.inspector.accept_button.click()
        assert submitted[-1] == Job(JobKind.REVIEW_ACCEPT, "personal", file_id=3, value="icloud_asset_date:asset_date")
        assert tab.inspector.status.text().startswith("Saving the date")
        tab.inspector.date.setText("not a date")
        tab.inspector.set_button.click()
        assert submitted[-1].kind == JobKind.REVIEW_ACCEPT and "could not read" in tab.inspector.status.text()
        tab.inspector.date.setText("2025-04-12")
        tab.inspector.set_button.click()
        review_job = submitted[-1]
        assert review_job == Job(JobKind.REVIEW_SET, "personal", file_id=3, value="2025-04-12T00:00:00")
        window.controller.job_finished.emit(_finished(review_job, ok=False, message="review set 3 failed: file 3 already has a date set"))
        qapp.processEvents()
        assert "Could not complete" in tab.inspector.status.text()
        assert submitted[-1] == Job(JobKind.BROWSER, "*"), "a finished action refreshes the grid"
        read = submitted[-1]
        window.controller.job_finished.emit(_finished(review_job))
        qapp.processEvents()
        assert tab.inspector.status.text().startswith("The date was saved")

        # The refreshed read re-inspects the selected file (and, two runs having
        # finished while it was out, reads once more); a read without the file says so.
        before = len(submitted)
        window.controller.job_finished.emit(_finished(read, index))
        qapp.processEvents()
        inspect_job = Job(JobKind.INSPECT, "*", file_id=3)
        assert inspect_job in submitted[before:] and submitted[before:].count(inspect_job) == 1
        assert [job.kind for job in submitted[before:] if job.kind == JobKind.BROWSER] == [JobKind.BROWSER]
        window.controller.job_finished.emit(_finished(inspect_job, None))
        qapp.processEvents()
        assert "no longer in the catalog" in tab.inspector.text()
        window.controller.job_finished.emit(_finished(submitted[-1], index))
        qapp.processEvents()
        assert submitted[-1] == inspect_job, "the replayed read re-inspects the selection too"
        window.controller.job_finished.emit(_finished(inspect_job, _held_facts(3, "IMG_0002.JPG")))
        qapp.processEvents()
        before = len(submitted)
        gone = BrowserIndex(index.items[:2], "UTC", index.thumbnails_root)
        tab.render(gone, start_pass=False)
        qapp.processEvents()
        assert tab.grid.selected_file_id is None and len(submitted) == before, "the selected file is gone: no read"
        assert "outside these results" in tab.inspector.overview.text()

        # Hidden, the pane reads nothing; shown again with a selection, it reads once. The choice is remembered.
        tab.inspector_button.setChecked(False)
        qapp.processEvents()
        assert not tab.inspector.isVisibleTo(tab)
        assert json.loads((tmp_path / "state.json").read_text())["browser.inspector_visible"] is False
        tab.select_file(1)
        assert len(submitted) == before, "hidden: no read"
        tab.inspector_button.setChecked(True)
        assert submitted[-1] == Job(JobKind.INSPECT, "*", file_id=1) and len(submitted) == before + 1
        assert json.loads((tmp_path / "state.json").read_text())["browser.inspector_visible"] is True

        # The preview's navigation moves the selection and the inspector follows.
        window.controller.job_finished.emit(_finished(submitted[-1], _held_facts(1, "IMG_0000.JPG")))
        qapp.processEvents()
        tab.open_preview(0)
        assert len(submitted) == before + 1, "the shown file is already inspected"
        tab.preview.show_next()
        assert tab.grid.selected_file_id == 2 and submitted[-1] == Job(JobKind.INSPECT, "*", file_id=2)
        window.controller.job_finished.emit(_finished(submitted[-1], _held_facts(2)))
        qapp.processEvents()
        assert tab.inspector.text().startswith("File: IMG_0001.JPG")
        tab.show_grid()
        assert tab.grid.selected_file_id == 2
    finally:
        window.close()


def _placed_facts(file_id: int = 5, *, corrected: bool = False):
    from photoflow.inspector import DecisionLink, InspectorFacts

    history = (DecisionLink("2025-04-12T14:03:00", "high", "exif", "t0", "t1", "correction", 3),) if corrected else ()
    return InspectorFacts(
        file_id=file_id, account="personal", asset_id="A5", role="original", name="IMG_0005.HEIC",
        path="/library/2025/04/IMG_0005-eeeeeeee.heic", placed=True, staging_path="/staging/personal/IMG_0005.HEIC",
        library_path="/library/2025/04/IMG_0005-eeeeeeee.heic", byte_size=2048, sha256="e" * 64, media="photo",
        confidence="high", chosen="2023-01-05T10:00:00" if corrected else "2025-04-12T14:03:00",
        date_source="owner" if corrected else "exif",
        candidates=(("exif", "DateTimeOriginal", "2025-04-12T14:03:00"), ("icloud_asset_date", "asset_date", "2025-05-01T00:00:00+00:00")),
        placement_state="done", placement_reason="corrected" if corrected else "high", placement_dest="/library/2025/04/IMG_0005-eeeeeeee.heic",
        corrected=corrected, correction_id=3 if corrected else None, history=history,
    )


def test_the_pane_offers_correct_date_on_a_placed_file_and_undo_once_corrected(qapp, tmp_path) -> None:
    """Slice 12: the correction block, its refusals, the jobs it queues and the worker's answer."""
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        pane = tab.inspector

        # A held file: the Needs Review block, no correction block.
        pane.show_facts(_held_facts(2))
        pane.date_toggle.setChecked(True)
        qapp.processEvents()
        assert pane.actions.isVisibleTo(pane) and not pane.correction.isVisibleTo(pane)

        # A placed file: the correction block, Undo hidden until a correction exists.
        pane.show_facts(_placed_facts(5))
        qapp.processEvents()
        assert not pane.actions.isVisibleTo(pane) and pane.correction.isVisibleTo(pane)
        assert pane.correct_button.isEnabled() and pane.correct_accept_button.isEnabled()
        assert not pane.undo_button.isVisibleTo(pane.correction)
        assert [pane.correction_candidates.itemText(i) for i in range(pane.correction_candidates.count())] == [
            "Camera: 2025-04-12", "iCloud: 2025-05-01",
        ]
        assert "Date: 2025-04-12T14:03:00 (high, from exif)" in pane.text() and "Corrected:" not in pane.text()

        # Refused before anything is queued; then the jobs, through the engine.
        pane.correction_date.setText("not a date")
        pane.correct_button.click()
        assert submitted == [] and "could not read" in pane.status.text()
        pane.correction_date.setText("2023-01-05T10:00")
        pane.correct_button.click()
        assert submitted[-1] == Job(JobKind.REVIEW_SET, "personal", file_id=5, value="2023-01-05T10:00:00")
        assert pane.status.text().startswith("Updating the date") and pane.correction_date.text() == ""
        pane.correction_candidates.setCurrentIndex(1)
        pane.correct_accept_button.click()
        assert submitted[-1] == Job(JobKind.REVIEW_ACCEPT, "personal", file_id=5, value="icloud_asset_date:asset_date")
        window.controller.job_finished.emit(_finished(submitted[-1]))
        qapp.processEvents()
        assert pane.status.text().startswith("The photo has been moved") and "new folder" in pane.status.text()
        assert submitted[-1] == Job(JobKind.BROWSER, "*"), "a finished correction refreshes the grid"

        # Corrected: the chain is shown and Undo is offered; it queues the undo job.
        pane.show_facts(_placed_facts(5, corrected=True))
        qapp.processEvents()
        text = pane.text()
        assert "Date: 2023-01-05T10:00:00 (high, from you)" in text
        assert "Corrected: by you (correction 3)" in text and "Previously: 2025-04-12T14:03:00 (high, from exif), corrected by you t1" in text
        assert pane.undo_button.isVisibleTo(pane.correction) and "corrected by you" in pane.correction_heading.text()
        pane.undo_button.click()
        assert submitted[-1] == Job(JobKind.REVIEW_UNDO, "personal", file_id=5)
        assert pane.status.text().startswith("Restoring the previous date")
        window.controller.job_finished.emit(_finished(submitted[-1], ok=False, message="review undo 5 failed: file 5 has no correction to undo"))
        qapp.processEvents()
        assert "Could not complete" in pane.status.text()

        # Clearing hides the block; another file's facts never show under it.
        pane.clear()
        assert not pane.correction.isVisibleTo(pane) and pane.corrections.item is None
    finally:
        window.close()


def test_reselecting_while_a_read_is_out_never_leaves_another_files_facts_in_the_pane(qapp, tmp_path) -> None:
    """Select 1 and finish its read; select 2, then 3 before 2's read lands; land 2.

    The pane must end up reading 3 (one new job), not holding 1's facts and
    1's review actions under a "file 3, reading..." title.
    """
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        # Every cell paints from the cache: a placeholder cell in view asks for its thumbnail after
        # REQUEST_DELAY_MS, and that job would race the `submitted` assertions below on a slow machine.
        index, _cache = _browser_index(tmp_path, 12, with_pictures=12)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        tab.render(index, start_pass=False)
        qapp.processEvents()

        tab.select_file(1)
        assert submitted == [Job(JobKind.INSPECT, "*", file_id=1)]
        window.controller.job_finished.emit(_finished(submitted[-1], _held_facts(1, "IMG_0000.JPG")))
        qapp.processEvents()
        tab.inspector.date_toggle.setChecked(True)
        assert tab.inspector.loaded_file_id == 1 and tab.inspector.actions.isVisibleTo(tab.inspector)

        tab.select_file(2)
        assert submitted[-1] == Job(JobKind.INSPECT, "*", file_id=2) and len(submitted) == 2
        # Asked for 2: file 1's facts and actions are no longer on show.
        assert tab.inspector.file_id == 2 and tab.inspector.loaded_file_id is None
        assert not tab.inspector.actions.isVisibleTo(tab.inspector) and len(tab.inspector.model) == 0
        tab.select_file(3)
        assert len(submitted) == 2, "coalesced behind the read of 2"
        assert tab.inspector.file_id == 3 and tab.inspector.loaded_file_id is None

        window.controller.job_finished.emit(_finished(submitted[1], _held_facts(2, "IMG_0001.JPG")))
        qapp.processEvents()
        assert submitted[-1] == Job(JobKind.INSPECT, "*", file_id=3) and len(submitted) == 3, "3's read is submitted"
        assert tab.inspector.loaded_file_id is None, "2's facts were for a file no longer selected"
        assert "Loading photo details" in tab.inspector.overview.text()
        window.controller.job_finished.emit(_finished(submitted[-1], _held_facts(3, "IMG_0002.JPG")))
        qapp.processEvents()
        assert tab.inspector.loaded_file_id == 3 and tab.inspector.text().startswith("File: IMG_0002.JPG")
        assert tab.inspector.actions.isVisibleTo(tab.inspector) and tab.inspector.model.item(3) is not None

        # A re-read of the same file (an action changed the catalog) keeps the facts on screen meanwhile.
        tab.inspector.show_loading(3)
        assert tab.inspector.loaded_file_id == 3 and tab.inspector.actions.isVisibleTo(tab.inspector)
    finally:
        window.close()


def test_the_inspector_toggle_is_remembered_across_windows(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.gui.state import GUI_STATE_NAME, UiState
    from photoflow.gui.tabs.browser import STATE_KEY_INSPECTOR, BrowserTab

    config = replace(gui_app.build_offline_config(), catalog_path=tmp_path / "data" / "catalog.sqlite")
    state_file = tmp_path / "data" / GUI_STATE_NAME
    window = MainWindow(config, check_sessions_on_launch=False)
    try:
        tab = window.tab_widgets["browser"]
        assert tab.state.path == state_file and not state_file.exists()
        tab.inspector_button.setChecked(False)
        assert json.loads(state_file.read_text()) == {STATE_KEY_INSPECTOR: False}
    finally:
        window.close()

    second = BrowserTab(None, config, None)
    assert not second.inspector_button.isChecked() and not second.inspector.isVisibleTo(second)
    second.inspector_button.setChecked(True)
    assert json.loads(state_file.read_text()) == {STATE_KEY_INSPECTOR: True}

    state_file.write_text("not json", encoding="utf-8")
    broken = UiState(state_file)
    assert broken.get(STATE_KEY_INSPECTOR, True) is True and broken.read_error
    none = UiState(None)
    none.set("x", 1)
    assert none.get("x") == 1 and none.path is None
    read_only = UiState(tmp_path / "missing" / "deep" / "state.json")
    read_only.set("k", "v")
    assert read_only.get("k") == "v" and (tmp_path / "missing" / "deep" / "state.json").exists()
    no_config = BrowserTab(None, None, None)
    assert no_config.state.path is None and no_config.inspector_button.isChecked()


# ----------------------------------------------------------------------
# Variant groups (slice 11)
# ----------------------------------------------------------------------


def test_variant_cells_carry_a_distinct_badge_that_expands_the_group_and_a_member_alone_a_mark(qapp, tmp_path) -> None:
    from dataclasses import replace

    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    from photoflow.browser import BrowserIndex
    from photoflow.gui.tabs.browser import MARK_COLORS

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        # Every cell paints from the cache. A placeholder cell asks for its
        # thumbnail after REQUEST_DELAY_MS, and that request would race the
        # `submitted == []` at the end on a slow machine.
        index, cache = _browser_index(tmp_path, 8, with_pictures=8)
        items = list(index.items)
        copy = replace(items[6], sha256=items[5].sha256, copies=2)
        assert cache.generate(copy.file_id, copy.sha256, items[5].path).outcome == "generated", "the copy's entry, under its row's hash"
        export = replace(items[5], copies=2, members=(copy,), variant_group=3, needs_review=False, duplicate=False)
        keeper = replace(items[0], variant_group=3, variant_keeper=True, variants=(export,), needs_review=False, duplicate=False)
        alone = replace(items[2], variant_group=9, needs_review=False, duplicate=False)
        grouped = BrowserIndex((keeper, items[1], alone, items[3], items[4]), "UTC", index.thumbnails_root, total=8, matched=8)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        tab.use_state_path(tmp_path / "state.json")
        tab.show_inspector(False)
        tab.render(grouped, start_pass=False)
        qapp.processEvents()
        tab.grid.viewport().repaint()
        qapp.processEvents()
        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        assert len(cells) == 5
        assert tab.grid.painted_placeholder == 0 and tab.grid.requests_pending() == 0, "nothing in view wants a thumbnail"
        image = tab.grid.viewport().grab().toImage()
        scroll = tab.grid.verticalScrollBar().value()
        badge = tab.grid.variant_badge_rect(cells[keeper.file_id])
        purple = image.pixelColor(badge.left() + 4, badge.top() - scroll + badge.height() // 2)
        assert purple.name() == MARK_COLORS["variant"].name(), "the variant badge, under the copy badge's place"
        copy_badge = tab.grid.badge_rect(cells[keeper.file_id])
        top = image.pixelColor(copy_badge.left() + 4, copy_badge.top() - scroll + copy_badge.height() // 2)
        assert top.name() != MARK_COLORS["duplicate"].name(), "the keeper has no exact copies, so no count badge"
        mark = tab.grid.variant_badge_rect(cells[alone.file_id])
        corner = image.pixelColor(mark.right() - 6, mark.top() - scroll + mark.height() // 2)
        assert corner.name() == MARK_COLORS["variant"].name(), "a group member shown alone gets the purple corner mark"
        plain = tab.grid.variant_badge_rect(cells[items[3].file_id])
        assert image.pixelColor(plain.left() + 4, plain.top() - scroll + 6).name() != MARK_COLORS["variant"].name()

        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(badge.left() + 6, badge.top() - scroll + 6))
        qapp.processEvents()
        assert tab.grid.model.expanded == frozenset({keeper.file_id}) and tab.grid.selected_file_id is None
        assert [item.file_id for item in tab.grid.model.items[:2]] == [keeper.file_id, export.file_id]
        assert tab.grid.model.items[1].member_of == keeper.file_id and tab.grid.model.items[1].members == (copy,)
        assert (tab.grid.model.sections[0].label, tab.grid.model.sections[0].count) == ("October 2026", 4) and len(tab.grid.visible_cells()) == 6
        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert tab.grid.painted_placeholder == 0, "the export paints from the cache too"
        image = tab.grid.viewport().grab().toImage()
        shown = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        inner = tab.grid.badge_rect(shown[export.file_id])
        blue = image.pixelColor(inner.left() + 4, inner.top() - scroll + inner.height() // 2)
        assert blue.name() == MARK_COLORS["duplicate"].name(), "the export keeps its own count badge under the group"
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(inner.left() + 6, inner.top() - scroll + 6))
        qapp.processEvents()
        assert tab.grid.model.expanded == frozenset({keeper.file_id, export.file_id})
        assert [item.file_id for item in tab.grid.model.items[:3]] == [keeper.file_id, export.file_id, copy.file_id]
        tab.grid.viewport().repaint()
        assert tab.grid.painted_placeholder == 0, "the copy paints from the cache too"
        QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), pos=QPoint(badge.left() + 6, badge.top() - scroll + 6))
        qapp.processEvents()
        assert tab.grid.model.expanded == frozenset({export.file_id}) and len(tab.grid.model) == 5, "collapsing the group hides the export and its copies"
        assert submitted == [], "expanding and collapsing groups is local; no job"

        tab.open_preview(0)
        assert "2 similar photos" in tab.preview.detail.text()
        tab.preview.show_next()
        tab.preview.show_next()
        assert "one of several similar photos" in tab.preview.detail.text()
        assert tab.filters.state.findData("variant") >= 0, "the filter bar offers the variant state"
    finally:
        window.close()


def test_the_variants_card_is_a_button_to_the_groups_page_with_the_evidence(qapp) -> None:
    from photoflow.dashboard import VariantGroup, VariantMember
    from photoflow.gui.tabs.dashboard import PAGE_CARDS, PAGE_VARIANTS

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["dashboard"]
        tab.render(_dashboard())
        assert tab.cards["variants"].button is None
        assert "No variant groups" in tab.cards["variants"].text()

        group = VariantGroup(
            group_id=4,
            keeper_file_id=10,
            max_distance=6,
            members=(
                VariantMember(10, "a" * 64, 0, 4032, 3024, "HEIC", 2_500_000, True, (("personal", "/library/2025/04/IMG_0010.HEIC"),)),
                VariantMember(11, "b" * 64, 2, 1024, 768, "JPEG", 180_000, False,
                              (("exports", "/staging/exports/IMG_0010.jpg"), ("exports", "/staging/exports/copy.jpg"))),
            ),
        )
        dashboard = _dashboard(variant_groups=(group,))
        assert dashboard.problems == 1
        tab.render(dashboard)
        card = tab.cards["variants"]
        assert card.button is not None and card.button.text() == "Open variant groups (1)"
        assert "1 group(s), 2 pictures" in card.text() and "suggestion" in card.text()
        card.button.click()
        assert tab.pages.currentIndex() == PAGE_VARIANTS
        tree = tab.variants_view.tree
        assert tree.topLevelItemCount() == 1
        top = tree.topLevelItem(0)
        assert top.text(0) == "group 4 (2 pictures)" and top.text(3) == "suggested keeper: file 10"
        assert top.childCount() == 2
        assert top.child(0).text(0) == "file 10 (suggested keeper)" and top.child(0).text(1) == "4032x3024 HEIC, 2.5 MB, distance 0"
        assert top.child(1).text(0) == "file 11" and top.child(1).text(1) == "1024x768 JPEG, 180.0 KB, distance 2"
        assert top.child(1).childCount() == 1 and top.child(1).child(0).text(3) == "/staging/exports/copy.jpg"
        assert "nothing moves" in tab.variants_view.note.text()
        tab.variants_view.back.click()
        assert tab.pages.currentIndex() == PAGE_CARDS and submitted == []
    finally:
        window.close()


# ----------------------------------------------------------------------
# Screenshot and document classification (slice 13)
# ----------------------------------------------------------------------


def _judged_facts(file_id: int = 5, *, owner_kind: str | None = None, media: str = "photo"):
    from dataclasses import replace

    return replace(
        _placed_facts(file_id), media=media, judged_kind="screenshot", kind_confidence="medium", owner_kind=owner_kind,
        kind_evidence=("1170x2532 is the screen of iPhone 12, 13, 14 (+3 screenshot, rule device_screen)",),
    )


def test_the_pane_shows_the_kind_with_its_evidence_and_sets_the_owners_word_through_the_engine(qapp, tmp_path) -> None:
    from photoflow.browser import BrowserFilter

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        pane = tab.inspector
        index, _cache = _browser_index(tmp_path, 8)
        tab.render(index, start_pass=False)
        qapp.processEvents()

        # The pass's judgement: the block, the evidence line, four choices, the judged kind preselected.
        pane.show_facts(_judged_facts(5))
        pane.kind_toggle.setChecked(True)
        qapp.processEvents()
        assert pane.kind.isVisibleTo(pane) and "Screenshot" in pane.kind_heading.text()
        assert "Kind: screenshot (medium)" in pane.text() and "Kind evidence: 1170x2532 is the screen" in pane.text()
        assert [pane.kind_choices.itemData(i) for i in range(pane.kind_choices.count())] == ["photo", "screenshot", "document", "unknown"]
        assert pane.kind_choices.currentData() == "screenshot"

        # The judged kind is not yet the owner's word, so confirming it is a real action; then another kind.
        pane.kind_button.click()
        assert submitted[-1] == Job(JobKind.CLASSIFY_SET, "personal", file_id=5, value="screenshot")
        pane.kind_choices.setCurrentIndex(2)
        pane.kind_button.click()
        assert submitted[-1] == Job(JobKind.CLASSIFY_SET, "personal", file_id=5, value="document")
        assert pane.status.text().startswith("Saving your choice")
        tab.select_file(5, inspect=False)
        window.controller.job_finished.emit(_finished(submitted[-1]))
        qapp.processEvents()
        assert pane.status.text() == "Your choice was saved."
        assert submitted[-2] == Job(JobKind.INSPECT, "*", file_id=5), "the pane re-reads the file for the new word"
        assert submitted[-1] == Job(JobKind.BROWSER, "*"), "and the grid refreshes for the mark"

        # The owner's word: the heading says so, `auto` is offered, and setting the same word again is refused.
        pane.show_facts(_judged_facts(5, owner_kind="document"))
        qapp.processEvents()
        assert "Document" in pane.kind_heading.text() and "your choice" in pane.kind_heading.text()
        assert "Kind: document, your word (the pass says screenshot (medium))" in pane.text()
        assert pane.kind_choices.count() == 5 and pane.kind_choices.itemData(4) == "auto" and pane.kind_choices.currentData() == "document"
        before = len(submitted)
        pane.kind_button.click()
        assert len(submitted) == before and "already document" in pane.status.text()
        pane.kind_choices.setCurrentIndex(4)
        pane.kind_button.click()
        assert submitted[-1] == Job(JobKind.CLASSIFY_SET, "personal", file_id=5, value="auto")
        window.controller.job_finished.emit(_finished(submitted[-1], ok=False, message="classify set 5 auto failed: no file 5 in the catalog"))
        qapp.processEvents()
        assert "Could not complete" in pane.status.text()

        # A video has no kind block; clearing hides it.
        pane.show_facts(_judged_facts(6, media="video"))
        qapp.processEvents()
        assert not pane.kind.isVisibleTo(pane) and pane.kinds.item is None
        pane.show_facts(_judged_facts(5))
        pane.clear()
        assert not pane.kind.isVisibleTo(pane)

        # The two refreshes the finished actions asked for land (the second was coalesced behind the first).
        for _ in range(2):
            pending = next(job for job in reversed(submitted) if job.kind == JobKind.BROWSER)
            window.controller.job_finished.emit(_finished(pending, index))
            qapp.processEvents()
        reads = len([job for job in submitted if job.kind == JobKind.BROWSER])
        # The filter bar's kind choice re-queries through the engine and makes a chip.
        tab.filters.kind.setCurrentIndex(5)
        assert submitted[-1] == Job(JobKind.BROWSER, "*", filter=BrowserFilter(kind="not_photo"))
        assert len([job for job in submitted if job.kind == JobKind.BROWSER]) == reads + 1
        assert tab.chips.labels() == ["Screenshots and documents"]
        assert [tab.filters.kind.itemText(i) for i in range(tab.filters.kind.count())] == [
            "Anything", "Photos", "Screenshots", "Documents", "Not sorted yet", "Screenshots and documents",
        ]
    finally:
        window.close()


def test_screenshot_and_document_cells_carry_a_teal_pill_and_the_card_opens_the_filtered_browser(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.browser import BrowserFilter, BrowserIndex
    from photoflow.gui.tabs.browser import BADGE_WIDTH, MARK_SIZE, MARK_COLORS

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 6, with_pictures=6)
        items = list(index.items)
        shot = replace(items[0], kind="screenshot", needs_review=False, duplicate=False)
        scan = replace(items[1], kind="document", needs_review=False, duplicate=False)
        live_shot = replace(items[2], kind="screenshot", needs_review=False, duplicate=False, pair=items[4])
        plain = replace(items[3], kind="photo", video=False)
        marked = BrowserIndex((shot, scan, live_shot, plain, items[4]), "UTC", index.thumbnails_root, total=6, matched=5)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        tab.use_state_path(tmp_path / "state.json")
        tab.show_inspector(False)
        tab.render(marked, start_pass=False)
        qapp.processEvents()
        tab.grid.viewport().repaint()
        qapp.processEvents()
        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        image = tab.grid.viewport().grab().toImage()
        scroll = tab.grid.verticalScrollBar().value()

        def pill(cell, *, above_live: bool = False):
            top = cell.y + cell.size - MARK_SIZE - 3 - (MARK_SIZE + 3 if above_live else 0)
            return image.pixelColor(cell.x + 4 + 3, top - scroll + MARK_SIZE // 2)

        assert pill(cells[shot.file_id]).name() == MARK_COLORS["kind"].name(), "the SCR pill, bottom left"
        assert pill(cells[scan.file_id]).name() == MARK_COLORS["kind"].name(), "the DOC pill, bottom left"
        assert live_shot.live, "the third cell is a Live Photo still"
        assert pill(cells[live_shot.file_id]).name() == MARK_COLORS["live"].name(), "LIVE keeps its place"
        assert pill(cells[live_shot.file_id], above_live=True).name() == MARK_COLORS["kind"].name(), "the pill sits above LIVE"
        assert pill(cells[plain.file_id]).name() != MARK_COLORS["kind"].name(), "a photo carries no pill"
        assert BADGE_WIDTH > MARK_SIZE
        tab.preview.show_item(0)
        assert "screenshot" in tab.preview.detail.text()

        # The Dashboard card: a count, a button, and the Browser opened on the filter.
        dashboard_tab = window.tab_widgets["dashboard"]
        dashboard_tab.render(_dashboard())
        assert dashboard_tab.cards["classify"].button is None and "No files judged yet" in dashboard_tab.cards["classify"].text()
        dashboard = _dashboard(kinds={"photo": 40, "screenshot": 3, "document": 2, "unknown": 5})
        assert dashboard.not_photos == 5 and dashboard.problems == 0
        dashboard_tab.render(dashboard)
        card = dashboard_tab.cards["classify"]
        assert card.button is not None and card.button.text() == "Open in Browser (5)"
        assert "3 screenshot(s) and 2 document(s) among 50 judged file(s) (40 photos, 5 unknown)" in card.text()
        assert "Nothing moves" in card.text()
        window.tabs.setCurrentIndex(window._tab_order.index("dashboard"))
        card.button.click()
        qapp.processEvents()
        assert window.tabs.currentIndex() == window._tab_order.index("browser")
        assert tab.filter == BrowserFilter(kind="not_photo") and tab.filters.kind.currentData() == "not_photo"
        assert submitted[-1] == Job(JobKind.BROWSER, "*", filter=BrowserFilter(kind="not_photo"))
        assert tab.chips.labels() == ["Screenshots and documents"]
    finally:
        window.close()


# ----------------------------------------------------------------------
# Slice 14: the multi-selection, the selection bar, the batch job, the Dashboard shortcut
# ----------------------------------------------------------------------


def test_the_grid_selects_many_cells_and_the_selection_bar_runs_one_batch_job_and_reselects_the_refused(qapp, tmp_path) -> None:
    from dataclasses import replace

    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from photoflow.batch import ACTION_ACCEPT, BatchItem, BatchReport, BatchRequest
    from photoflow.browser import BrowserIndex

    exif = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]'
    fs_only = '[{"source": "filesystem", "key": "mtime", "value": "2025-05-01T00:00:00"}]'
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        # Every cell paints from the cache: a placeholder cell in view asks for its thumbnail after
        # REQUEST_DELAY_MS, and that job would race the `submitted` assertions below on a slow machine.
        index, _cache = _browser_index(tmp_path, 12, with_pictures=12)
        items = [replace(item, needs_review=False, duplicate=False, video=False) for item in index.items]
        for position in range(4):
            items[position] = replace(items[position], needs_review=True, review_reason="low", candidates_json=exif if position < 3 else fs_only)
        items[5] = replace(items[5], placed=True, corrected=True, candidates_json=exif)
        index = BrowserIndex(tuple(items), "UTC", index.thumbnails_root)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 700)
        window.show()
        tab.show_inspector(False)
        tab.render(index, start_pass=False)
        qapp.processEvents()
        assert not tab.selection_bar.isVisibleTo(tab.selection_dialog), "hidden until something is selected"
        assert [tab.filters.reason.itemText(i) for i in range(tab.filters.reason.count())][:2] == ["Any reason", "Date is a guess"]

        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        scroll = tab.grid.verticalScrollBar().value()

        def click(file_id: int, modifiers=Qt.KeyboardModifier.NoModifier) -> None:
            cell = cells[file_id]
            QTest.mouseClick(tab.grid.viewport(), Qt_LeftButton(), modifiers, QPoint(cell.x + 60, cell.y - scroll + 60))
            qapp.processEvents()

        click(1)
        assert tab.selected_ids() == (1,) and tab.actions_button.isEnabled()
        tab.actions_button.click()
        qapp.processEvents()
        assert tab.selection_bar.count.text() == "1 selected (1 waiting for a date)"
        click(3, Qt.KeyboardModifier.ShiftModifier)
        assert tab.selected_ids() == (1, 2, 3) and tab.grid.selected_file_id == 3
        assert tab.selection_bar.count.text() == "3 selected (3 waiting for a date)"
        assert [tab.selection_bar.sources.itemText(i) for i in range(tab.selection_bar.sources.count())] == ["Camera"]
        assert tab.selection_bar.accept_button.isEnabled() and tab.selection_bar.set_button.isEnabled()
        assert not tab.selection_bar.correct_button.isEnabled() and not tab.selection_bar.undo_button.isEnabled()
        click(4, Qt.KeyboardModifier.ControlModifier)
        assert tab.selected_ids() == (1, 2, 3, 4)
        assert tab.selection_bar.sources.count() == 0 and not tab.selection_bar.accept_button.isEnabled(), "no source runs through all four"
        click(4, Qt.KeyboardModifier.ControlModifier)
        assert tab.selected_ids() == (1, 2, 3) and tab.selection_bar.accept_button.isEnabled()
        click(6, Qt.KeyboardModifier.ControlModifier)
        assert tab.selection_bar.count.text() == "4 selected (3 waiting for a date, 1 in your folders, 1 with changed dates)"
        assert tab.selection_bar.correct_button.isEnabled() and tab.selection_bar.undo_button.isEnabled()
        assert not tab.selection_bar.accept_button.isEnabled(), "a placed file takes correct, not accept"
        click(6, Qt.KeyboardModifier.ControlModifier)

        # The selected cells carry the selection frame; an unselected one does not.
        tab.grid.viewport().repaint()
        qapp.processEvents()
        image = tab.grid.viewport().grab().toImage()
        from photoflow.gui.tabs.browser import MARK_COLORS
        frame = MARK_COLORS["selection"].name()
        assert image.pixelColor(cells[2].x + 2, cells[2].y - scroll + 60).name() == frame
        assert image.pixelColor(cells[2].x + cells[2].size // 2, cells[2].y - scroll + 5).name() == frame, "the many-selected corner"
        assert image.pixelColor(cells[7].x + 2, cells[7].y - scroll + 60).name() != frame

        # Accept for all: one BATCH job over the three, never one job per file.
        tab.selection_bar.accept_button.click()
        assert submitted[-1] == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_ACCEPT, (1, 2, 3), "exif"))
        assert len(submitted) == 1
        assert tab.selection_bar.status.text().startswith("Working on")
        tab.selection_bar.date.setText("not a date")
        tab.selection_bar.set_button.click()
        assert len(submitted) == 1 and "could not read" in tab.selection_bar.status.text()

        # The worker's report: the counts, the refused file with its reason, and re-select takes just it.
        request = submitted[-1].batch
        report = BatchReport(request, [
            BatchItem(1, "applied", ""), BatchItem(2, "refused", "no exif candidate"), BatchItem(3, "applied", ""),
        ])
        from photoflow.gui.engine import JobResult
        window.controller.job_finished.emit(JobResult(submitted[-1], RunStatus.INCOMPLETE, ExitCode.INCOMPLETE, message=report.summary_line(), payload=report))
        qapp.processEvents()
        assert "Updated 2 photos. 1 need attention" in tab.selection_bar.status.text()
        assert tab.selection_bar.refusals.isVisibleTo(tab.selection_bar)
        assert "could not complete" in tab.selection_bar.refusals.toPlainText()
        assert tab.selection_bar.reselect_button.isVisibleTo(tab.selection_bar) and tab.selection_bar.reselect_button.text() == "Select photos needing attention (1)"
        assert submitted[-1].kind == JobKind.BROWSER, "a finished batch refreshes the grid"
        tab.selection_bar.reselect_button.click()
        assert tab.selected_ids() == (2,) and tab.selection_bar.count.text() == "1 selected (1 waiting for a date)"

        # Ctrl+A selects every cell the filter shows; Escape clears and hides the bar.
        tab.grid.setFocus()
        QTest.keyClick(tab.grid, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        qapp.processEvents()
        assert len(tab.selected_ids()) == 12 and tab.selection_bar.count.text().startswith("12 selected")
        tab.selection_bar.select_all_button.click()
        assert len(tab.selected_ids()) == 12
        QTest.keyClick(tab.grid, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert tab.selected_ids() == () and not tab.selection_bar.isVisibleTo(tab.selection_dialog)

        # A new read keeps the files still shown and drops the rest.
        tab.select_ids([1, 2, 11])
        tab.render(BrowserIndex(tuple(items[:6]), "UTC", index.thumbnails_root), start_pass=False)
        assert tab.selected_ids() == (1, 2)
    finally:
        window.close()


def test_the_needs_review_page_opens_the_browser_on_the_reason_with_every_such_file_selected(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.browser import BrowserFilter, BrowserIndex

    window, submitted = _window_collecting_jobs(qapp)
    try:
        dashboard_tab = window.tab_widgets["dashboard"]
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        dashboard_tab.render(_problem_dashboard())
        dashboard_tab.open_needs_review()
        view = dashboard_tab.review_view
        assert not view.select_reason_button.isEnabled()
        view.table.selectRow(0)
        assert view.select_reason_button.isEnabled()
        assert view.select_reason_button.text() == "Select all 1 held conflict in the Browser"
        window.tabs.setCurrentIndex(window._tab_order.index("dashboard"))
        view.select_reason_button.click()
        qapp.processEvents()
        assert window.tabs.currentIndex() == window._tab_order.index("browser")
        wanted = BrowserFilter(state="needs_review", reason="conflict")
        assert tab.filter == wanted and tab.filters.reason.currentData() == "conflict" and tab.filters.state.currentData() == "needs_review"
        assert submitted[-1] == Job(JobKind.BROWSER, "*", filter=wanted)
        assert tab.chips.labels() == ["Needs a date", "Dates disagree"]
        assert "1 file(s) held conflict" in view.status.text()

        # The read lands: the file with that reason is selected and the bar is up.
        index, _cache = _browser_index(tmp_path, 3)
        held = replace(index.items[0], file_id=7, needs_review=True, review_reason="conflict", candidates_json='[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]')
        window.controller.job_finished.emit(_finished(submitted[-1], BrowserIndex((held,), "UTC", index.thumbnails_root, total=3, matched=1, filter=wanted)))
        qapp.processEvents()
        assert tab.selected_ids() == (7,) and tab.actions_button.isEnabled()
        assert [tab.selection_bar.sources.itemText(i) for i in range(tab.selection_bar.sources.count())] == ["Camera"]
        # Removing the reason chip leaves the state chip.
        tab.chips.chips[1].click()
        assert tab.filter == BrowserFilter(state="needs_review")
    finally:
        window.close()


def test_select_all_and_a_selection_by_id_reach_files_folded_into_collapsed_groups_and_the_bar_follows_a_new_read(qapp, tmp_path) -> None:
    """Peer review of the second commit: two byte-identical held files fold into one cell; select all and the
    Dashboard's ids select both, the bar re-reads the selected files' facts on every read, and a shortcut's
    selection waits for the read with its own filter, not an older one still in flight."""
    from dataclasses import replace

    from photoflow.browser import BrowserFilter, BrowserIndex, group_items
    from photoflow.gui.tabs.browser import MARK_COLORS

    exif = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]'
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        index, _cache = _browser_index(tmp_path, 8, with_pictures=2)
        items = [replace(item, needs_review=False, duplicate=False, video=False) for item in index.items]
        for position in (1, 2):
            items[position] = replace(
                items[position], sha256="d" * 64, copies=2, duplicate=True, needs_review=True, review_reason="low", candidates_json=exif
            )
        items[4] = replace(items[4], placed=True)
        items[5] = replace(items[5], placed=True)
        grouped = group_items(items)
        assert len(grouped) == 7 and grouped[1].file_id == 2 and [m.file_id for m in grouped[1].members] == [3]
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 700)
        window.show()
        tab.show_inspector(False)
        tab.render(BrowserIndex(tuple(grouped), "UTC", index.thumbnails_root), start_pass=False)
        qapp.processEvents()
        assert len(tab.grid.model) == 7 and [item.file_id for item in tab.grid.model.all_items] == [1, 2, 3, 4, 5, 6, 7, 8]

        # Select all is the filter's result, the folded copy included; the ids the Dashboard sends select both too.
        assert tab.select_all() == 8
        assert tab.selected_ids() == (1, 2, 3, 4, 5, 6, 7, 8) and tab.selection_bar.count.text() == "8 selected (2 waiting for a date, 2 in your folders)"
        assert tab.select_ids([2, 3]) == 2
        assert tab.selected_ids() == (2, 3) and tab.grid.selected_file_id == 2
        assert tab.selection_bar.count.text() == "2 selected (2 waiting for a date)"
        assert [tab.selection_bar.sources.itemText(i) for i in range(tab.selection_bar.sources.count())] == ["Camera"]
        assert tab.select_ids([3]) == 1 and tab.selected_ids() == (3,) and tab.grid.selected_file_id is None, "a folded file alone: selected, no cell to inspect"
        tab.grid.viewport().repaint()
        qapp.processEvents()
        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        scroll = tab.grid.verticalScrollBar().value()
        image = tab.grid.viewport().grab().toImage()
        assert image.pixelColor(cells[2].x + 2, cells[2].y - scroll + 60).name() == MARK_COLORS["selection"].name(), "the group's cell carries the frame for its folded copy"
        assert image.pixelColor(cells[1].x + 2, cells[1].y - scroll + 60).name() != MARK_COLORS["selection"].name()

        # The same two placed files, read again after a correction: the bar offers undo without a new click.
        tab.select_ids([5, 6])
        assert tab.selection_bar.count.text() == "2 selected (2 in your folders)" and not tab.selection_bar.undo_button.isEnabled()
        corrected = [replace(item, corrected=True) if item.file_id in (5, 6) else item for item in grouped]
        tab.render(BrowserIndex(tuple(corrected), "UTC", index.thumbnails_root), start_pass=False)
        assert tab.selected_ids() == (5, 6)
        assert tab.selection_bar.count.text() == "2 selected (2 in your folders, 2 with changed dates)" and tab.selection_bar.undo_button.isEnabled()

        # A shortcut's selection waits for its own filter's read.
        tab.set_filter(BrowserFilter(state="placed"))
        older = submitted[-1]
        assert older.kind == JobKind.BROWSER and older.filter == BrowserFilter(state="placed")
        wanted = BrowserFilter(state="needs_review", reason="low")
        tab.set_filter(wanted, select_ids=[7])
        assert submitted[-1] is older, "the second read waits for the first to land"
        window.controller.job_finished.emit(
            _finished(older, BrowserIndex((), "UTC", index.thumbnails_root, total=8, matched=0, filter=BrowserFilter(state="placed")))
        )
        qapp.processEvents()
        assert tab.selected_ids() == () and submitted[-1].filter == wanted, "the older result landed empty; the read for the shortcut's filter is out"
        held = replace(grouped[5], needs_review=True, review_reason="low", candidates_json=exif)
        assert held.file_id == 7
        window.controller.job_finished.emit(_finished(submitted[-1], BrowserIndex((held,), "UTC", index.thumbnails_root, total=8, matched=1, filter=wanted)))
        qapp.processEvents()
        assert tab.selected_ids() == (7,) and tab.selection_bar.isVisibleTo(tab.selection_dialog) and tab.filter == wanted
    finally:
        window.close()


# ----------------------------------------------------------------------
# Slice 15: the inspector's consolidation block, the bar's consolidate, the set-aside mark and card
# ----------------------------------------------------------------------


def test_the_pane_offers_keep_this_file_on_a_grouped_file_and_undo_once_consolidated(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.inspector import ConsolidationFacts

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 640)
        window.show()
        pane = tab.inspector

        # A placed file in no group: no block.
        pane.show_facts(_placed_facts(5))
        qapp.processEvents()
        assert not pane.consolidation.isVisibleTo(pane)

        # In a duplicate group of two library copies: keep this file is live, undo hidden.
        grouped = replace(_placed_facts(5), group_id="deeeeeeeeeeee", group_kind="duplicate", group_member_ids=(5, 9), suggested_keeper=5)
        pane.show_facts(grouped)
        qapp.processEvents()
        assert pane.consolidation.isVisibleTo(pane)
        assert pane.consolidate_button.isVisibleTo(pane.consolidation) and pane.consolidate_button.isEnabled()
        assert not pane.undo_consolidation_button.isVisibleTo(pane.consolidation)
        assert "1 other copy" in pane.consolidation_heading.text()
        assert "Consolidate: duplicate group deeeeeeeeeeee, suggested keeper this file; keep this file and set the other 1 aside" in pane.text()
        pane.consolidate_button.click()
        assert submitted[-1] == Job(JobKind.CONSOLIDATE, "personal", file_id=5, value="deeeeeeeeeeee")
        assert pane.status.text().startswith("Setting the other copies aside")
        window.controller.job_finished.emit(_finished(submitted[-1]))
        qapp.processEvents()
        assert pane.status.text().startswith("The other copies are set aside")
        assert submitted[-1] == Job(JobKind.BROWSER, "*"), "a consolidation re-reads the grid"

        # A copy still in staging: the button is disabled and the reason shown; a click refuses before queuing.
        refused = replace(grouped, consolidate_refusal="duplicate group deeeeeeeeeeee is refused: copy file 9 is still in staging, not in the library")
        pane.show_facts(refused)
        qapp.processEvents()
        assert not pane.consolidate_button.isEnabled() and "waiting to be organized" in pane.consolidation_heading.text()
        count = len(submitted)
        pane.consolidate_button.setEnabled(True)
        pane.consolidate_button.click()
        assert len(submitted) == count and "cannot be set aside" in pane.status.text()

        # Consolidated: the block names the keeper and the set-aside copies, and Undo is live.
        facts = ConsolidationFacts(
            consolidation_id=2, group_id="deeeeeeeeeeee", group_kind="duplicate", keeper_file_id=5,
            keeper_path="/library/2025/04/IMG_0005-eeeeeeee.heic", who="scott", via="inspector", created_at="2026-10-24T15:00:00+00:00",
            note="", members=((9, "/library/set-aside/2026-10-24/2025/04/IMG_0009-eeeeeeee.heic", "set_aside"),), undoable=True,
        )
        pane.show_facts(replace(grouped, consolidation=facts))
        qapp.processEvents()
        assert not pane.consolidate_button.isVisibleTo(pane.consolidation)
        assert pane.undo_consolidation_button.isVisibleTo(pane.consolidation) and pane.undo_consolidation_button.isEnabled()
        text = pane.text()
        assert "Consolidation: 2: kept this file (/library/2025/04/IMG_0005-eeeeeeee.heic), 1 set aside, by scott from the inspector" in text
        assert "Set-aside copy: file 9 set_aside: /library/set-aside/2026-10-24/2025/04/IMG_0009-eeeeeeee.heic" in text
        pane.undo_consolidation_button.click()
        assert submitted[-1] == Job(JobKind.CONSOLIDATE_UNDO, "personal", file_id=5, value="c2")
        window.controller.job_finished.emit(_finished(submitted[-1], ok=False, message="set-aside copy gone"))
        qapp.processEvents()
        assert "Could not complete" in pane.status.text()

        # The set-aside copy itself: its state, and Undo offered (nothing to keep).
        aside = replace(
            _placed_facts(9), placed=False, set_aside=True, path=facts.members[0][1], library_path=None,
            group_id="deeeeeeeeeeee", group_kind="duplicate", group_member_ids=(5, 9), suggested_keeper=5, consolidation=facts,
        )
        pane.show_facts(aside)
        qapp.processEvents()
        assert "State: set aside by consolidation 2; Undo consolidation puts it back" in pane.text()
        assert pane.undo_consolidation_button.isVisibleTo(pane.consolidation) and not pane.correction.isVisibleTo(pane)
        # Gone: the undo is offered no more.
        pane.show_facts(replace(aside, consolidation=replace(facts, undoable=False, note="set-aside copy gone for file 9")))
        qapp.processEvents()
        assert not pane.undo_consolidation_button.isEnabled() and "Consolidation note: set-aside copy gone for file 9" in pane.text()
    finally:
        window.close()


def test_the_bar_consolidates_the_grouped_files_the_grid_marks_set_aside_cells_and_the_dashboard_has_the_card(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.batch import ACTION_CONSOLIDATE, BatchRequest
    from photoflow.browser import STATE_LABELS, STATE_SET_ASIDE, BrowserFilter, BrowserIndex
    from photoflow.dashboard import SetAsideCard
    from photoflow.gui.tabs.browser import MARK_COLORS, MARK_SIZE

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        index, _cache = _browser_index(tmp_path, 12, with_pictures=2)
        items = [replace(item, needs_review=False, duplicate=False, video=False, placed=True) for item in index.items]
        items[0] = replace(items[0], copies=2)
        items[1] = replace(items[1], variant_group=4)
        items[2] = replace(items[2], placed=False, set_aside=True)
        index = BrowserIndex(tuple(items), "UTC", index.thumbnails_root)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 700)
        window.show()
        tab.show_inspector(False)
        tab.render(index, start_pass=False)
        qapp.processEvents()
        assert STATE_LABELS[STATE_SET_ASIDE] == "Set aside"
        assert "Set aside" in [tab.filters.state.itemText(i) for i in range(tab.filters.state.count())]

        # The set-aside cell carries the grey S corner mark where R would be; a placed cell does not.
        tab.grid.viewport().repaint()
        qapp.processEvents()
        cells = {cell.item.file_id: cell for cell in tab.grid.visible_cells()}
        scroll = tab.grid.verticalScrollBar().value()
        image = tab.grid.viewport().grab().toImage()
        aside = cells[items[2].file_id]
        assert image.pixelColor(aside.x + 4 + 3, aside.y - scroll + 4 + MARK_SIZE // 2).name() == MARK_COLORS["set_aside"].name()
        plain = cells[items[3].file_id]
        assert image.pixelColor(plain.x + 4 + 3, plain.y - scroll + 4 + MARK_SIZE // 2).name() != MARK_COLORS["set_aside"].name()

        # The bar: three selected, two in groups, one BATCH job for consolidate.
        tab.select_ids([items[0].file_id, items[1].file_id, items[3].file_id])
        qapp.processEvents()
        assert tab.selection_bar.count.text() == "3 selected (3 in your folders, 2 with copies or look-alikes)"
        assert tab.selection_bar.consolidate_button.isEnabled()
        tab.selection_bar.consolidate_button.click()
        assert submitted[-1] == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_CONSOLIDATE, tab.selected_ids(), None))
        assert tab.selection_bar.status.text().startswith("Working on")
        tab.select_ids([items[3].file_id])
        qapp.processEvents()
        assert not tab.selection_bar.consolidate_button.isEnabled()

        # The Dashboard card: plain text with the count, the size and the folder path; never a button.
        dashboard_tab = window.tab_widgets["dashboard"]
        dashboard_tab.render(_dashboard())
        card = dashboard_tab.cards["set_aside"]
        assert card.button is None and "Nothing set aside" in card.text()
        dashboard_tab.render(_dashboard(set_aside=SetAsideCard(3, 4_500_000, "C:/Pictures/library/set-aside", consolidations=2)))
        card = dashboard_tab.cards["set_aside"]
        assert card.button is None
        assert "3 file(s), 4.5 MB, moved aside by 2 consolidation(s) you approved. Folder: C:/Pictures/library/set-aside." in card.text()
        assert "PhotoFlow never empties the folder" in card.text()
        assert BrowserFilter(state=STATE_SET_ASIDE).chips() == (("state", "Set aside"),)
    finally:
        window.close()


# ----------------------------------------------------------------------
# Slice 16: the Albums list in the side panel, the bar's album actions, the inspector's albums
# ----------------------------------------------------------------------


def test_the_albums_list_filters_the_grid_and_the_bar_adds_to_and_removes_from_an_album_through_one_batch_job(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.batch import ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE, BatchRequest
    from photoflow.browser import BrowserFilter, BrowserIndex
    from photoflow.catalog import ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_USER, AlbumRow

    albums = (
        AlbumRow(1, "2025-2026", ALBUM_KIND_BOOK_YEAR, "2026-10-24T00:00:00Z", "April 1, 2025 to March 31, 2026", 2),
        AlbumRow(2, "2026-2027", ALBUM_KIND_BOOK_YEAR, "2026-10-24T00:00:00Z", "April 1, 2026 to March 31, 2027", 10),
        AlbumRow(3, "Holiday", ALBUM_KIND_USER, "2026-10-24T00:00:00Z", "", 2),
    )
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        index, _cache = _browser_index(tmp_path, 12)
        items = [replace(item, needs_review=False, duplicate=False, video=False, albums=((2, "2026-2027"),)) for item in index.items]
        items[0] = replace(items[0], albums=((2, "2026-2027"), (3, "Holiday")))
        items[1] = replace(items[1], albums=((2, "2026-2027"), (3, "Holiday")))
        index = BrowserIndex(tuple(items), "UTC", index.thumbnails_root, albums=albums)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 700)
        window.show()
        tab.show_inspector(False)
        tab.render(index, start_pass=False)
        qapp.processEvents()

        # The tree: the book years first, then the owner's album, each with its count.
        assert tab.album_labels() == ["Book year 2025-2026 (2)", "Book year 2026-2027 (10)", "Holiday (2)"]
        assert _tree_child(tab, "Albums", 0).toolTip(0) == "April 1, 2025 to March 31, 2026"

        # Clicking an album is one filtered read through the engine, never a query on the UI thread.
        # The filter carries the album's id, not its name: a book year and
        # an album of the owner's may share a name.
        tab._tree_clicked(_tree_child(tab, "Albums", 2), 0)
        assert tab.filter == BrowserFilter(album="#3")
        assert submitted[-1].kind == JobKind.BROWSER and submitted[-1].filter == BrowserFilter(album="#3")
        assert tab.chips.labels() == ["Album Holiday"], "the chip names the album, not its id"
        narrowed = BrowserIndex(tuple(items[:2]), "UTC", index.thumbnails_root, matched=2, total=12, filter=BrowserFilter(album="#3"), albums=albums)
        tab.render(narrowed, start_pass=False)
        qapp.processEvents()
        assert len(tab.grid.model) == 2

        # Select all under the album: the bar offers Remove from 'Holiday' and Add to album.
        tab.select_all()
        qapp.processEvents()
        assert tab.actions_button.isEnabled() and tab.selection_bar.count.text().startswith("2 selected")
        assert [tab.selection_bar.album.itemText(i) for i in range(tab.selection_bar.album.count())] == ["Holiday"], "the owner's albums only"
        assert tab.selection_bar.remove_album_button.isEnabled() and tab.selection_bar.remove_album_button.text() == "Remove from 'Holiday'"
        assert tab.selection_bar.add_album_button.isEnabled()
        before = len(submitted)
        tab.selection_bar.remove_album_button.click()
        assert submitted[-1] == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_ALBUM_REMOVE, (1, 2), "Holiday"))
        assert len(submitted) == before + 1
        assert tab.selection_bar.status.text().startswith("Working on")
        tab.selection_bar.album.setEditText("Beach day")
        tab.selection_bar.add_album_button.click()
        assert submitted[-1] == Job(JobKind.BATCH, "*", batch=BatchRequest(ACTION_ALBUM_ADD, (1, 2), "Beach day"))
        tab.selection_bar.album.setEditText("2026-2027")
        tab.selection_bar.add_album_button.click()
        assert len(submitted) == before + 2 and "is a book year" in tab.selection_bar.status.text()

        # Under a book year the remove button is off: its members follow the files' dates.
        tab.set_filter(BrowserFilter(album="#2"), requery=False)
        qapp.processEvents()
        assert tab.chips.labels() == ["Album Book year 2026-2027"]
        assert not tab.selection_bar.remove_album_button.isEnabled()
        assert tab.selection_bar.remove_album_button.text() == "Remove from album"
        # A name from the console (the self-test's form) reaches the owner's album of that name.
        tab.set_filter(BrowserFilter(album="Holiday"), requery=False)
        assert tab.chips.labels() == ["Album Holiday"]
        tab.set_filter(BrowserFilter(album="Nobody"), requery=False)
        assert tab.chips.labels() == ["Album Nobody"]

        # The chip's x clears the album filter.
        tab._on_chip_removed("album")
        assert tab.filter == BrowserFilter()
        tab.render(index, start_pass=False)
        qapp.processEvents()

        # The inspector shows the file's albums.
        from photoflow.inspector import InspectorFacts

        facts = InspectorFacts(
            file_id=1, account="personal", asset_id="a", role="original", name="IMG_0000.JPG", path=str(tmp_path / "IMG_0000.JPG"),
            placed=True, staging_path=None, library_path=str(tmp_path / "IMG_0000.JPG"), byte_size=10, sha256="0" * 64, media="photo",
            albums=(("book_year", "2026-2027"), ("user", "Holiday")),
        )
        tab.show_inspector(True)
        tab.inspector.show_facts(facts)
        qapp.processEvents()
        assert "Book year: 2026-2027" in tab.inspector.text() and "Albums: Holiday" in tab.inspector.text()
    finally:
        window.close()



def test_a_book_year_and_an_album_of_the_owners_with_one_name_stay_apart_in_the_list_the_chip_and_the_bar(qapp, tmp_path) -> None:
    """The review's case: user album "2025" beside book year "2025" (the default boundary)."""
    from dataclasses import replace

    from photoflow.batch import ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE, BatchRequest
    from photoflow.browser import BrowserFilter, BrowserIndex
    from photoflow.catalog import ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_USER, AlbumRow

    albums = (
        AlbumRow(1, "2024", ALBUM_KIND_BOOK_YEAR, "2026-10-24T00:00:00Z", "January 1, 2024 to December 31, 2024", 1),
        AlbumRow(2, "2025", ALBUM_KIND_BOOK_YEAR, "2026-10-24T00:00:00Z", "January 1, 2025 to December 31, 2025", 1),
        AlbumRow(3, "2025", ALBUM_KIND_USER, "2026-10-24T00:00:00Z", "", 1),
    )
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        tab.use_state_path(tmp_path / "state.json")
        index, _cache = _browser_index(tmp_path, 2)
        items = [replace(item, needs_review=False, duplicate=False, video=False) for item in index.items]
        items[0] = replace(items[0], albums=((2, "2025"),))
        items[1] = replace(items[1], albums=((1, "2024"), (3, "2025")))
        index = BrowserIndex(tuple(items), "UTC", index.thumbnails_root, albums=albums)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.resize(1300, 700)
        window.show()
        tab.show_inspector(False)
        tab.render(index, start_pass=False)
        qapp.processEvents()
        assert tab.album_labels() == ["Book year 2024 (1)", "Book year 2025 (1)", "2025 (1)"]

        # The owner's album: its own row lit, its own members, Remove offered, Add to it allowed.
        tab._tree_clicked(_tree_child(tab, "Albums", 2), 0)
        assert tab.filter == BrowserFilter(album="#3") and submitted[-1].filter == BrowserFilter(album="#3")
        assert [item.file_id for item in index.items if tab.filter.matches(item)] == [items[1].file_id]
        mine = BrowserIndex((items[1],), "UTC", index.thumbnails_root, matched=1, total=2, filter=tab.filter, albums=albums)
        tab.render(mine, start_pass=False)
        qapp.processEvents()
        assert tab.chips.labels() == ["Album 2025"]
        tab.select_all()
        qapp.processEvents()
        assert tab.selection_bar.remove_album_button.isEnabled() and tab.selection_bar.remove_album_button.text() == "Remove from '2025'"
        tab.selection_bar.remove_album_button.click()
        assert submitted[-1].batch == BatchRequest(ACTION_ALBUM_REMOVE, (items[1].file_id,), "2025")
        tab.selection_bar.album.setEditText("2025")
        tab.selection_bar.add_album_button.click()
        assert submitted[-1].batch == BatchRequest(ACTION_ALBUM_ADD, (items[1].file_id,), "2025"), "the owner's existing album, not refused"

        # The book year of the same name: its own row, its own member, no Remove.
        tab._tree_clicked(_tree_child(tab, "Albums", 1), 0)
        assert tab.filter == BrowserFilter(album="#2")
        assert [item.file_id for item in index.items if tab.filter.matches(item)] == [items[0].file_id]
        year = BrowserIndex((items[0],), "UTC", index.thumbnails_root, matched=1, total=2, filter=tab.filter, albums=albums)
        tab.render(year, start_pass=False)
        qapp.processEvents()
        assert tab.chips.labels() == ["Album Book year 2025"]
        tab.select_all()
        qapp.processEvents()
        assert not tab.selection_bar.remove_album_button.isEnabled()
        before = len(submitted)
        tab.selection_bar.remove_album_button.setEnabled(True)
        tab.selection_bar.remove_album_button.click()
        assert len(submitted) == before and "book year" in tab.selection_bar.status.text()
    finally:
        window.close()


# ----------------------------------------------------------------------
# Slice 17: the Providers page and the Dashboard's AI line
# ----------------------------------------------------------------------


def test_the_providers_page_renders_a_status_offers_the_actions_as_one_job_each_and_the_dashboard_shows_the_ai_line(qapp, tmp_path) -> None:
    from photoflow.catalog import Catalog
    from photoflow.gui.engine import JobResult
    from photoflow.gui.providers_model import AiRequest
    from photoflow.providers import (
        AiConfig,
        NoCredentialStore,
        ProfileSpec,
        add_profile,
        build_ai_status,
        grant_authorization,
    )

    class Quiet:
        def emit(self, event, fields):
            return None

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        add_profile(ProfileSpec("spark", "openai_compatible", "llama", "http://10.0.0.5:8000/v1", ("text", "vision")), catalog=catalog, sink=Quiet())
        cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("text", "vision", "embeddings")), catalog=catalog, sink=Quiet())
        grant_authorization(cloud, "metadata", via="test", catalog=catalog, sink=Quiet())
        status = build_ai_status(ai=AiConfig(enabled=True, preferred={"caption": "spark"}), catalog=catalog, credentials=NoCredentialStore())
        status_off = build_ai_status(ai=AiConfig(), catalog=catalog, credentials=NoCredentialStore())

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["providers"]
        window._select_tab("providers")
        window.show()
        qapp.processEvents()
        assert submitted == [], "constructing the window queued nothing"

        # Refresh is one AI_STATUS read, coalesced while one is in flight.
        tab.request_refresh()
        tab.request_refresh()
        assert [job.kind for job in submitted] == [JobKind.AI_STATUS]

        # The worker's answer renders the credential line and the routing choice per job.
        tab._on_job_finished(JobResult(job=submitted[0], status=RunStatus.OK, exit_code=ExitCode.OK, payload=status))
        qapp.processEvents()
        assert tab.store_line.text().startswith("Credentials: not consulted.")
        assert tab.routing_boxes["vision"].currentData() == "spark"
        assert {tab.routing_boxes["vision"].itemData(i) for i in range(tab.routing_boxes["vision"].count())} == {"", "spark", "oai"}
        assert {tab.routing_boxes["embeddings"].itemData(i) for i in range(tab.routing_boxes["embeddings"].count())} == {"", "oai"}

        # A routing choice is one settings job; a refusal shows its reason and the page re-reads, so the choice snaps back.
        tab.routing_boxes["vision"].setCurrentIndex(tab.routing_boxes["vision"].findData("oai"))
        settings = submitted[-1]
        assert settings == Job(JobKind.AI_ACTION, "*", ai=AiRequest("settings", "", routes=(("caption", "oai"),)))
        reason = "Save AI settings failed: The selected model is no longer available for this job"
        tab._on_job_finished(JobResult(job=settings, status=RunStatus.CONFIG_ERROR, exit_code=ExitCode.CONFIG_ERROR, message=reason))
        assert tab.page_message.text() == reason
        assert submitted[-1].kind == JobKind.AI_STATUS
        tab._on_job_finished(JobResult(job=submitted[-1], status=RunStatus.OK, exit_code=ExitCode.OK, payload=status))
        assert tab.routing_boxes["vision"].currentData() == "spark"

        # A successful action re-renders from its payload.
        done = JobResult(job=settings, status=RunStatus.OK, exit_code=ExitCode.OK, payload=status_off)
        tab._on_job_finished(done)
        assert tab.page_message.text() == "Saved." and not tab.enabled_toggle.isChecked()

        # The Dashboard's one line.
        from photoflow.dashboard import Dashboard, StorageCard
        from photoflow.catalog import StorageTotals

        dashboard_tab = window.tab_widgets["dashboard"]
        dashboard_tab.render(
            Dashboard(
                timezone="UTC", sources=(), last_sync=None, next_run=None, recent={7: 0, 30: 0}, incomplete_runs=0,
                held_by_reason={}, review_items=(), duplicate_groups=(), verify=(),
                storage=StorageCard(StorageTotals(0, 0, 0, 0), ()), empty=False, ai_line="AI: cloud authorized: oai (metadata)",
            )
        )
        assert dashboard_tab.ai_line.text() == "AI: cloud authorized: oai (metadata)"
    finally:
        window.close()


def test_the_providers_page_with_no_config_points_at_the_config_tab_and_queues_nothing(qapp) -> None:
    from photoflow.gui.tabs import LaunchContext

    window = MainWindow(None, context=LaunchContext(config_path=Path("nowhere.toml"), error="no file"), check_sessions_on_launch=False)
    submitted: list = []
    window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
    try:
        tab = window.tab_widgets["providers"]
        tab.request_refresh()
        assert submitted == []
        assert "Set up your folders in Settings" in tab.page_message.text() and not tab.add_connection_button.isEnabled()
    finally:
        window.close()


# ----------------------------------------------------------------------
# Slice 18: the People page, the Dashboard's People card, the Browser's People list
# ----------------------------------------------------------------------


def _ai_on_config():
    from dataclasses import replace

    from photoflow.providers import AiConfig

    return replace(gui_app.build_offline_config(), ai=AiConfig(enabled=True))


def test_the_people_page_is_hidden_with_ai_off_shown_with_it_on_renders_a_view_and_queues_one_job_per_action(qapp, tmp_path) -> None:
    from PySide6.QtWidgets import QLabel, QPushButton

    from photoflow.catalog import Catalog, NewFace
    from photoflow.faces import PeopleQuery, build_people_view, match_faces, name_face, pack_embedding
    from photoflow.exit_codes import exit_code_for
    from photoflow.gui.engine import JobResult
    from photoflow.gui.people_model import PeopleRequest

    class Quiet:
        def emit(self, event, fields):
            return None

    # AI off: the tab exists, is hidden, queues nothing on launch and refuses to refresh.
    window, submitted = _window_collecting_jobs(qapp)
    try:
        people_index = window._tab_order.index("people")
        assert not window.tabs.isTabVisible(people_index) and not window.people_visible
        window.check_sessions_on_launch()
        assert JobKind.PEOPLE not in [job.kind for job in submitted]
        tab = window.tab_widgets["people"]
        tab.request_refresh()
        assert JobKind.PEOPLE not in [job.kind for job in submitted]
        assert tab.summary.text().startswith("AI is off")
        dashboard = window.tab_widgets["dashboard"]
        window.open_people()
        assert window.tabs.currentIndex() != people_index, "nothing opens a hidden page"
        window.open_suggestions()
        assert window.tabs.currentIndex() == window._tab_order.index("suggestions"), "Events work with AI off"
    finally:
        window.close()

    # A scratch catalog with faces matched and one person named by the real functions.
    config = _ai_on_config()
    same = pack_embedding([1.0] + [0.0] * 127)
    other = pack_embedding([0.0, 1.0] + [0.0] * 126)
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        for n in (1, 2, 3):
            catalog.record(sha256=f"{n:064x}", path=str(tmp_path / f"IMG_{n:04d}.JPG"), account="personal", asset_id=f"a{n}", byte_size=10, role="original")
        copies = {c.asset_id: c for c in catalog.copies_for_account("personal")}
        catalog.record_file_faces(copies["a1"].id, sha256=copies["a1"].sha256, provider="t", model="m", version="1", faces=[NewFace((0.1, 0.1, 0.3, 0.3), (), 0.9, same, "k1")])
        catalog.record_file_faces(copies["a2"].id, sha256=copies["a2"].sha256, provider="t", model="m", version="1", faces=[NewFace((0.2, 0.2, 0.3, 0.3), (), 0.9, same, "k2"), NewFace((0.6, 0.2, 0.3, 0.3), (), 0.9, other, "k3")])
        catalog.record_file_faces(copies["a3"].id, sha256=copies["a3"].sha256, provider="t", model="m", version="1", faces=[NewFace((0.2, 0.2, 0.3, 0.3), (), 0.9, same, "k4"), NewFace((0.6, 0.2, 0.3, 0.3), (), 0.9, other, "k5")])
        match_faces(catalog, sink=Quiet())
        name_face(catalog.who_leads(1, questions_out=False)[0].face_id, "Alice", catalog=catalog, sink=Quiet())
        alice = catalog.person_by_name("Alice")
        view = build_people_view(config, catalog, models_directory=tmp_path / "no-models")
        person_view = build_people_view(config, catalog, models_directory=tmp_path / "no-models", query=PeopleQuery(person=alice.id))
        from photoflow.dashboard import build_dashboard

        dashboard_value = build_dashboard(config, catalog)

    window = MainWindow(config, check_sessions_on_launch=False)
    submitted = []
    window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
    try:
        people_index = window._tab_order.index("people")
        assert window.tabs.isTabVisible(people_index) and window.people_visible
        tab = window.tab_widgets["people"]
        assert submitted == []
        assert tab.summary.text() == "PhotoFlow is reading the faces."

        # Launch reads it, after the other reads; a read is one PEOPLE job, coalesced.
        window.check_sessions_on_launch()
        assert [job.kind for job in submitted][-1] == JobKind.PEOPLE
        tab.request_refresh()
        assert [job.kind for job in submitted].count(JobKind.PEOPLE) == 1

        def answer(payload, job=None, *, status=RunStatus.OK, message=""):
            tab._on_job_finished(JobResult(job=job or submitted[-1], status=status, exit_code=exit_code_for(status), message=message, payload=payload))
            qapp.processEvents()

        answer(view)
        assert tab.summary.text() == "PhotoFlow found 5 faces in your photos. 3 have a name so far."
        # No list of "Person N": the one person named, and one face to offer with how far a name would reach.
        assert list(tab.person_tiles) == [alice.id]
        assert (tab.person_tiles[alice.id].title.text(), tab.person_tiles[alice.id].caption.text()) == ("Alice", "3 faces")
        (lead,) = tab.who_tiles
        unit = view.who[0]
        assert tab.who_tiles[lead].caption.text() == "1 just like it" and unit.face_ids == tuple(sorted(unit.face_ids)) and len(unit.face_ids) == 2
        assert tab.dismissed_button.text() == "Dismissed (0)" and tab.name_button is None
        spoken = " ".join(widget.text() for kind in (QLabel, QPushButton) for widget in tab.findChildren(kind)).lower()
        for word in ("person 1", "person 2", "suggested", "approved", "unsorted", "cluster", "embedding", "provider", "merge", "reject", "forget"):
            assert word not in spoken, word
        # The questions wait for three names, and the page says so.
        assert "two more names and photoflow starts asking." in spoken

        # Picking the face opens the panel: the count, the other face, and a button that is grey until a name is typed, and says why.
        tab.select_unit(lead)
        assert tab.unit_count.text() == "2 faces" and tab.name_button.text() == "Type a name first"
        assert not tab.name_button.isEnabled() and tab.name_button.toolTip() == "Type a name first."
        assert tab.dismiss_note.text() == "Not someone I want to keep track of. Hides these 2 faces, deletes nothing."
        tab.name_edit.setText("Bob")
        assert tab.name_button.text() == "This is Bob: name 2 faces" and tab.name_button.isEnabled()
        before = len(submitted)
        tab.name_button.click()
        query = PeopleQuery()
        assert submitted[-1] == Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("name", face_id=lead, name="Bob", face_ids=unit.face_ids, expect=2, query=query))
        # A wrong face clicked out is left out, and the number on the button follows.
        wrong = unit.sample[0].face_id
        tab.sample_views[wrong].clicked.emit()
        assert tab.name_button.text() == "This is Bob: name 1 face" and tab.sample_views[wrong].taken_out
        tab.name_button.click()
        assert submitted[-1].people == PeopleRequest("name", face_id=lead, name="Bob", face_ids=(lead,), exclude_ids=(wrong,), expect=1, query=query)
        tab.sample_views[wrong].clicked.emit()
        assert tab.name_button.text() == "This is Bob: name 2 faces"
        # One click on a name already given.
        assert tab.pick_label.text() == "Who is it? One click names these 2 faces."
        tab.pick_buttons[alice.id].click()
        assert submitted[-1].people == PeopleRequest("name", face_id=lead, name="Alice", face_ids=unit.face_ids, expect=2, query=query)
        tab.dismiss_button.click()
        assert submitted[-1].people == PeopleRequest("dismiss", face_id=lead, face_ids=unit.face_ids, expect=2, query=query)

        # Removing all face data asks first, with the number, and the safe button changes nothing.
        tab.remove_all_action.trigger()
        assert tab.sheet.isVisibleTo(tab) and tab.sheet.title.text() == "Remove all face data?"
        assert (tab.sheet.count.text(), tab.sheet.go_button.text(), tab.sheet.keep_button.text()) == ("5 faces", "Remove 5 faces", "Keep everything")
        count = len(submitted)
        tab.sheet.keep_button.click()
        assert len(submitted) == count and not tab.sheet.isVisibleTo(tab)
        tab.remove_all_action.trigger()
        tab.sheet.go_button.click()
        assert submitted[-1].people == PeopleRequest("remove", all_people=True, expect=5, query=query)
        tab.download_button.click()
        assert submitted[-1].people == PeopleRequest("download-models", query=query)
        tab._on_scan(refresh=False)
        assert tab.bar_text.text().startswith(("The face models are not downloaded yet", "PhotoFlow has nothing set up")), "refused before a job"
        assert submitted[-1].people == PeopleRequest("download-models", query=query)
        assert all(job.kind == JobKind.PEOPLE_ACTION for job in submitted[before:])

        # The worker's answer draws the page again. A refusal says why in plain words, with no Undo.
        named = Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("name", face_id=lead, name="Alice", face_ids=unit.face_ids, expect=2, query=query))
        answer(view, named, status=RunStatus.CONFIG_ERROR, message="3 faces would be named, more than the 2 shown. Nothing was changed; look again and repeat it.")
        assert tab.bar_text.text().startswith("3 faces would be named, more than the 2 shown") and not tab.undo_button.isVisibleTo(tab)
        # A change that worked: the number, and Undo.
        answer(view, named)
        assert tab.bar_text.text() == view.undo.summary == "Named 3 faces Alice." and tab.undo_button.isVisibleTo(tab)
        assert tab.bar_hint.text() == "Changed your mind later? Open Alice to rename, take faces out or remove the name."
        tab.undo_button.click()
        # Undo names the change the bar is showing, by its id and its number, so it can put back that one and no other.
        assert view.undo.id > 0 and submitted[-1].people == PeopleRequest("undo", record_id=view.undo.id, expect=3, query=query)

        # A named person's page: their faces, a wrong one taken out, the name changed, and the count box before removing.
        tab.person_tiles[alice.id].clicked.emit()
        assert submitted[-1] == Job(JobKind.PEOPLE, "*", people=PeopleQuery(person=alice.id))
        answer(person_view)
        mine = PeopleQuery(person=alice.id)
        assert tab.stack.currentWidget() is tab.person_page
        tab.faces_toggle.click()
        assert not tab.not_them_button.isEnabled() and tab.not_them_button.toolTip() == "Pick a face first."
        face = person_view.person.faces[0].face_id
        tab.face_views[face].clicked.emit()
        assert tab.not_them_button.isEnabled() and tab.not_them_button.text() == "Not Alice"
        tab.not_them_button.click()
        assert submitted[-1].people == PeopleRequest("take-out", face_id=face, expect=1, query=mine)
        tab.rename_button.click()
        tab.rename_edit.setText("Alicia")
        tab._on_rename()
        assert submitted[-1].people == PeopleRequest("rename", person=f"#{alice.id}", name="Alicia", query=mine)
        tab.remove_person_action.trigger()
        assert tab.sheet.isVisibleTo(tab) and tab.sheet.title.text() == "Remove face data for Alice?"
        assert (tab.sheet.count.text(), tab.sheet.sub.text(), tab.sheet.go_button.text(), tab.sheet.keep_button.text()) == ("3 faces", "in 3 photos", "Remove 3 faces", "Keep Alice")
        tab.sheet.go_button.click()
        assert submitted[-1].people == PeopleRequest("remove", person=f"#{alice.id}", expect=3, query=query)
        tab.unname_action.trigger()
        assert tab.sheet.title.text() == "Remove the name Alice?" and tab.sheet.go_button.text() == "Remove the name from 3 faces"
        tab.sheet.close_sheet()
        tab.back_to_people()
        assert submitted[-1] == Job(JobKind.PEOPLE, "*", people=query)
        answer(view)
        assert tab.stack.currentWidget() is tab.main_page

        # The Dashboard's People card is a button to the page while AI is on.
        dashboard = window.tab_widgets["dashboard"]
        dashboard.render(dashboard_value)
        card = dashboard.cards["people"]
        assert card.button is not None and card.button.text() == "Open People"
        card.button.click()
        qapp.processEvents()
        assert window.tabs.currentIndex() == people_index
        assert [job.kind for job in submitted][-1] == JobKind.PEOPLE, "opening the page reads it"

        # The Browser's People list shows approved people and filters to one; the chip names them.
        from photoflow.browser import BrowserFilter, build_browser

        with Catalog(tmp_path / "catalog.sqlite") as catalog:
            index = build_browser(config, catalog)
            filtered = build_browser(config, catalog, BrowserFilter(person=f"#{alice.id}"))
        browser = window.tab_widgets["browser"]
        browser._refresh_pending = False  # the launch read never came back in this test
        browser.render(index, start_pass=False)
        assert browser.people_labels() == ["Alice (3)"]
        browser._tree_clicked(_tree_child(browser, "People", 0), 0)
        assert submitted[-1].kind == JobKind.BROWSER and submitted[-1].filter == BrowserFilter(person=f"#{alice.id}")
        browser.render(filtered, start_pass=False)
        assert browser.chips.labels() == ["Person Alice"] and filtered.matched == 3
        browser._refresh_pending = False
        browser._tree_clicked(_tree_child(browser, "People", 0), 0)
        assert submitted[-1].filter is None, "clicking the chosen person again clears the filter"
    finally:
        window.close()

    # With AI off the card is text and says the page is hidden.
    window, _ = _window_collecting_jobs(qapp)
    try:
        from dataclasses import replace

        dashboard = window.tab_widgets["dashboard"]
        dashboard.render(replace(dashboard_value, ai_enabled=False))
        card = dashboard.cards["people"]
        assert card.button is None
    finally:
        window.close()


# Search (slice 19)
# ----------------------------------------------------------------------


def test_the_search_box_reads_through_the_engine_shows_the_parse_as_chips_and_ranks_in_one_section(qapp, tmp_path) -> None:
    from dataclasses import replace

    from photoflow.browser import BrowserFilter
    from photoflow.search import parse_query

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 12)
        tab.render(index, start_pass=False)
        qapp.processEvents()
        reads = lambda: [job for job in submitted if job.kind == JobKind.BROWSER]  # noqa: E731

        # Typing waits for the pause, then one read with the words in the filter; Enter reads at once.
        tab.filters.query.setText("family at Christmas 2026")
        tab.filters.query.textEdited.emit("family at Christmas 2026")
        assert reads() == [], "nothing yet"
        assert pump_until(qapp, lambda: len(reads()) == 1, timeout=2.0)
        assert reads()[-1].filter == BrowserFilter(query="family at Christmas 2026")
        assert tab.chips.labels() == ["Search 'family at Christmas 2026'"], "one chip until the read brings the parse"

        # The read lands with the parse: one chip per term, the summary's note, the reasons on the cells.
        parsed = parse_query("family at Christmas 2026")
        hits = tuple(replace(item, reason="name has 'family'") for item in index.items[:3])
        answered = replace(index, items=hits, matched=3, filter=reads()[-1].filter, parsed=parsed, note="AI off, catalog words only")
        window.controller.job_finished.emit(_finished(reads()[-1], answered))
        qapp.processEvents()
        assert tab.chips.labels() == ["Words 'family'", "Christmas (December)", "Year 2026"]
        assert tab.summary.text() == "3 of 12 photos match in 1 month; search: AI off, words only"
        assert [section.label for section in tab.grid.model.sections] == ["October 2026"], "a baseline result keeps its months"
        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert all(cell.item.reason == "name has 'family'" for cell in tab.grid.visible_cells())

        # Removing one term's chip takes its words out of the query and reads again.
        tab.chips.chips[1].click()
        assert reads()[-1].filter == BrowserFilter(query="family at 2026")
        assert tab.filters.query.text() == "family at 2026"
        assert tab.chips.labels() == ["Search 'family at 2026'"], "one chip again until the next parse lands"
        tab.chips.chips[0].click()
        assert tab.filter == BrowserFilter() and tab.filters.query.text() == "", "that chip clears the whole query"
        # The read that was out lands; the filter moved meanwhile, so one more read goes out, unfiltered.
        window.controller.job_finished.emit(_finished(reads()[-1], answered))
        qapp.processEvents()
        assert submitted[-1] == Job(JobKind.BROWSER, "*")
        window.controller.job_finished.emit(_finished(submitted[-1], index))
        qapp.processEvents()
        assert tab.chips.labels() == []

        # A ranked result sits under one section, best match first, with the caption as the reason.
        ranked_items = tuple(
            replace(item, reason=f"caption: a child swimming ({score:.2f})") for item, score in zip((index.items[5], index.items[1], index.items[9]), (0.81, 0.64, 0.33), strict=True)
        )
        ranked_filter = BrowserFilter(query="child swimming")
        tab.set_filter(ranked_filter)
        ranked = replace(
            index, items=ranked_items, matched=3, filter=ranked_filter, parsed=parse_query("child swimming"), ranked=True,
            note="ranked by nomic-embed over 12 indexed file(s)",
        )
        window.controller.job_finished.emit(_finished(reads()[-1], ranked))
        qapp.processEvents()
        assert [section.label for section in tab.grid.model.sections] == ["Search results, best match first"]
        assert [item.file_id for item in tab.grid.model.items] == [6, 2, 10]
        assert tab.summary.text().startswith("3 of 12 photos match, best match first")
        assert "search: ranked by nomic-embed over 12 indexed file(s)" in tab.summary.text()
        assert [(section.label, section.count) for section in tab.grid.model.sections] == [("Search results, best match first", 3)]
        assert tab.chips.labels() == ["Words 'child'", "Words 'swimming'"]
        tab.grid.viewport().repaint()
        qapp.processEvents()
        assert tab.grid.visible_cells()[0].item.reason == "caption: a child swimming (0.81)"

        # Clear filters empties the box too; the next read carries no filter.
        tab.filters.clear_button.click()
        assert submitted[-1] == Job(JobKind.BROWSER, "*") and tab.filters.query.text() == "" and tab.chips.labels() == []
    finally:
        window.close()


def test_the_providers_page_forget_button_is_one_job_and_the_dashboard_has_the_indexed_card(qapp, tmp_path, monkeypatch) -> None:
    from photoflow.catalog import AiIndexCounts, Catalog
    from photoflow.dashboard import IndexCard
    from photoflow.gui.engine import JobResult
    from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile, build_ai_status

    class Quiet:
        def emit(self, event, fields):
            return None

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        add_profile(ProfileSpec("spark", "openai_compatible", "llava", "http://10.0.0.5:8000/v1", ("vision", "embeddings")), catalog=catalog, sink=Quiet())
        status = build_ai_status(ai=AiConfig(enabled=True), catalog=catalog, credentials=NoCredentialStore())

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["providers"]
        tab.render(status)
        qapp.processEvents()
        assert tab.index_summary.text() == "AI index: 0 of 0 photos captioned, 0 ready for search."
        from PySide6.QtWidgets import QMessageBox

        monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
        tab.forget_button.click()
        assert submitted[-1] == Job(JobKind.INDEX_FORGET, "*")
        tab._on_job_finished(JobResult(job=submitted[-1], status=RunStatus.OK, exit_code=ExitCode.OK))
        assert tab.page_message.text().startswith("Forgot the AI index") and submitted[-1].kind == JobKind.AI_STATUS, "the page re-reads itself"

        dashboard_tab = window.tab_widgets["dashboard"]
        card = IndexCard(AiIndexCounts(5, 3, 4, (("spark", "llava"),), (("nomic", "nomic-embed"),)), True, "spark (llava, local)", "nomic (nomic-embed, local)")
        dashboard_tab.render(_dashboard(index=card))
        qapp.processEvents()
        text = dashboard_tab.cards["indexed"].text()
        assert "3 of 5 file(s) captioned, 4 embedded; captions by spark (llava); embeddings by nomic (nomic-embed)." in text
        assert "Caption task: spark (llava, local). Embed task: nomic (nomic-embed, local)." in text
        dashboard_tab.render(_dashboard())
        assert dashboard_tab.cards["indexed"].text().startswith("Indexed") or "AI is off" in dashboard_tab.cards["indexed"].text()
    finally:
        window.close()


def test_events_are_available_without_ai_and_home_opens_them(qapp, tmp_path):
    from photoflow.catalog import AiSuggestionCounts
    from photoflow.dashboard import SuggestionsCard
    window = MainWindow(gui_app.build_offline_config(), check_sessions_on_launch=False)
    try:
        window.open_suggestions()
        assert window.tabs.currentIndex() == window._tab_order.index("suggestions")
        dashboard = window.tab_widgets["dashboard"]
        dashboard.render(_dashboard(suggestions=SuggestionsCard(AiSuggestionCounts(events=14), False, "")))
        shown = dashboard.cards["suggestions"]
        assert "14 occasions to name" in shown.text()
        assert shown.button.text() == "Open Events (14)"
    finally:
        window.close()


def test_the_compare_page_is_hidden_with_ai_off_and_with_ai_on_renders_a_read_and_acts_through_one_job_each(qapp, tmp_path) -> None:
    """Slice 21: hidden with AI off (its entry points disabled); with AI on, the page from a read, Run as one COMPARE_ACTION job,
    Accept and Decline per cell as one job each, Forget as one, the Providers button and the Browser's bar opening it."""
    import io
    import json
    from dataclasses import replace

    from PySide6.QtCore import Qt

    from photoflow.catalog import Catalog
    from photoflow.compare import run_comparison
    from photoflow.gui.compare_model import CompareRequest, build_compare
    from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile

    class Quiet:
        def emit(self, event, fields):
            return None

    on_config = replace(gui_app.build_offline_config(), catalog_path=tmp_path / "catalog.sqlite", thumbnails_root=tmp_path / "Thumbnails", ai=AiConfig(enabled=True))
    with Catalog(on_config.catalog_path) as catalog:
        add_profile(ProfileSpec("spark", "openai_compatible", "llava", "http://10.0.0.5:8000/v1", ("vision", "text")), catalog=catalog, sink=Quiet())
        add_profile(ProfileSpec("ollama", "openai_compatible", "moondream", "http://127.0.0.1:11434/v1", ("vision", "text")), catalog=catalog, sink=Quiet())
        add_profile(ProfileSpec("cloud", "openai", "gpt-4o-mini", "", ("vision", "text")), catalog=catalog, sink=Quiet())
        event = catalog.record_ai_suggestion(kind="event", key="event:a", text="", members=[1, 2, 3], evidence={"start": "2019-07-04T14:00", "end": "2019-07-04T16:10", "count": 3})

        def opener(request, timeout):
            body = json.loads(request.data)
            if body["model"] == "llava":
                answer = {"choices": [{"index": 0, "message": {"role": "assistant", "content": '{"events": [{"index": 0, "name": "Beach day", "confidence": 0.7}]}'},
                                      "logprobs": {"content": [{"token": "x", "logprob": -0.5}]}}], "usage": {"prompt_tokens": 40, "completion_tokens": 12}}
            else:
                answer = {"choices": [{"index": 0, "message": {"role": "assistant", "content": '{"events": [{"index": 0, "name": "Lakeside"}]}'}}]}
            return 200, {}, json.dumps(answer).encode()

        report = run_comparison("suggest", ["spark", "ollama", "cloud"], [event.id], config=on_config, catalog=catalog, sink=Quiet(), stream=io.StringIO(), credentials=NoCredentialStore(), opener=opener)
        assert report.answered == 2 and report.refused == 1
        spark_cell = next(r for r in report.results if r.profile == "spark")
        view = build_compare(on_config, catalog, credentials=NoCredentialStore())

    # AI off: the page is hidden, the Providers button disabled, the bar's button hidden, and opening it does nothing.
    window, submitted = _window_collecting_jobs(qapp)
    try:
        index = window._tab_order.index("compare")
        assert window.tabs.count() == len(TAB_REGISTRY) + 4 and not window.tabs.isTabVisible(index)
        assert not window.tab_widgets["providers"].compare_models_button.isEnabled()
        assert not window.tab_widgets["browser"].selection_bar.compare_button.isVisibleTo(window.tab_widgets["browser"].selection_bar)
        window.open_compare("caption", [1, 2])
        qapp.processEvents()
        assert window.tabs.currentIndex() != index and submitted == []
    finally:
        window.close()

    # AI on.
    window = MainWindow(on_config, check_sessions_on_launch=False)
    submitted = []
    window.controller.engine.submit = lambda job: (submitted.append(job), True)[1]
    try:
        index = window._tab_order.index("compare")
        assert window.tabs.isTabVisible(index) and window.tab_widgets["providers"].compare_models_button.isEnabled()
        tab = window.tab_widgets["compare"]
        assert submitted == [] and tab.summary.text().startswith("Not read yet")

        # The Providers button opens the page, which reads once (coalesced).
        window._select_tab("providers")
        window.show()
        qapp.processEvents()
        window.tab_widgets["providers"].compare_models_button.click()
        qapp.processEvents()
        assert window.tabs.currentIndex() == index
        assert [job.kind for job in submitted] == [JobKind.COMPARE_READ]
        tab.refresh_button.click()
        assert [job.kind for job in submitted] == [JobKind.COMPARE_READ], "coalesced while one is in flight"

        window.controller.job_finished.emit(_finished(submitted[0], view))
        qapp.processEvents()
        assert tab.refreshed.text() == "Refreshed"
        assert tab.summary.text().startswith("Run 1: suggest over 1 target(s) with spark, ollama, cloud on ") and "2 answered, 1 refused by the gate" in tab.summary.text()
        assert [tab.table.horizontalHeaderItem(c).text() for c in range(tab.table.columnCount())] == ["spark", "ollama", "cloud"]
        assert tab.row_headings() == [f"event {event.id}: 3 file(s), 2019-07-04T14:00 to 2019-07-04T16:10"]
        cells = tab.cell_texts()[0]
        assert cells[0].splitlines()[0] == '{"events": [{"index": 0, "name": "Beach day", "confidence": 0.7}]}'
        assert "40 in, 12 out tokens; cost not reported" in cells[0] and "confidence: logprob per token -0.5 (1 token(s), as the provider returned them)" in cells[0] and cells[0].endswith("suggested")
        assert "not reported; cost not reported" in cells[1] and "confidence: not reported" in cells[1]
        assert cells[2].startswith("refused: no authorization recorded for cloud to receive metadata")
        assert tab.runs.count() == 1 and tab.runs.currentData() == 1

        # The profile picker for the caption task: two eligible, the cloud one greyed out with the reason.
        assert tab.current_task() == "caption"
        texts = [tab.profiles.item(i).text() for i in range(tab.profiles.count())]
        assert texts[0] == "spark (llava, local): nothing leaves this machine"
        assert texts[2].startswith("cloud (gpt-4o-mini, cloud): cloud, with no authorization to receive thumbnail")
        assert not bool(tab.profiles.item(2).flags() & Qt.ItemFlag.ItemIsEnabled) and bool(tab.profiles.item(0).flags() & Qt.ItemFlag.ItemIsEnabled)
        assert not tab.run_button.isEnabled(), "nothing ticked, no targets"

        # The Browser's bar asks for the page over its selection: the task and the ids are preset.
        window.tab_widgets["browser"].compare_requested.emit([11, 12])
        qapp.processEvents()
        assert tab.ids.text() == "a photo, a photo" and tab.current_task() == "caption" and tab.typed_ids() == (11, 12)
        assert [job.kind for job in submitted] == [JobKind.COMPARE_READ, JobKind.COMPARE_READ]
        window.controller.job_finished.emit(_finished(submitted[-1], view))
        tab.profiles.item(0).setCheckState(Qt.CheckState.Checked)
        assert not tab.run_button.isEnabled(), "one profile is not a comparison"
        tab.profiles.item(1).setCheckState(Qt.CheckState.Checked)
        assert tab.run_button.isEnabled() and tab.ticked_profiles() == ("spark", "ollama")
        tab.run_button.click()
        assert submitted[-1] == Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("run", task="caption", profiles=("spark", "ollama"), ids=(11, 12)))
        assert tab.message.text() == "Queued: compare caption with spark, ollama over 2 target(s)"

        # The suggest task offers the open event candidates as targets.
        tab.task.setCurrentIndex(1)
        assert tab.current_task() == "suggest" and tab.targets.currentIndex() == 1
        assert tab.events.count() == 1 and tab.events.item(0).text().startswith(f"{event.id}: (unnamed; give a name to accept): 3 file(s)")
        tab.events.item(0).setCheckState(Qt.CheckState.Checked)
        assert tab.current_targets() == (event.id,) and tab.ticked_profiles() == ("spark", "ollama"), "the ticks survive the task change"

        # Accept and Decline per cell are one job each; Forget is one.
        cell_widget = tab.table.cellWidget(0, 0)
        assert cell_widget.accept_button.isVisible() or cell_widget.accept_button.isVisibleTo(tab)
        cell_widget.accept_button.click()
        assert submitted[-1] == Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("accept", ids=(spark_cell.id,), run_id=1))
        tab.table.cellWidget(0, 1).decline_button.click()
        assert submitted[-1].compare.action == "decline" and submitted[-1].compare.run_id == 1
        refused_widget = tab.table.cellWidget(0, 2)
        assert not refused_widget.accept_button.isVisibleTo(tab) and not refused_widget.decline_button.isVisibleTo(tab), "a refused cell has nothing to accept"
        tab.forget_button.click()
        assert submitted[-1] == Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("forget")) and tab.message.text() == "Queued: compare forget"
        window.controller.job_finished.emit(_finished(submitted[-1], build_compare(on_config, Catalog(on_config.catalog_path))))
        qapp.processEvents()
        assert tab.message.text() == "compare forget: done"
    finally:
        window.close()


def test_connection_dialog_states_and_model_selection(qapp):
    from photoflow.gui.connection_dialog import ConnectionDialog
    from photoflow.providers import ModelListing

    dialog = ConnectionDialog()
    dialog.show()
    qapp.processEvents()
    assert dialog.width() == 600
    assert dialog.address.isVisible()
    dialog.provider.setCurrentIndex(dialog.provider.findData("anthropic"))
    assert not dialog.address.isVisible()
    assert dialog.cloud_notice.isVisible()
    dialog.name.setText("Example")
    dialog._next()
    dialog._listing_finished(ModelListing("bad_key"))
    assert "not accepted" in dialog.check_status.text()
    dialog._listing_finished(ModelListing("unreachable"))
    assert "reach" in dialog.check_status.text()
    dialog._listing_finished(ModelListing("connected", ("model-a",), "", {"model-a": ("vision",)}))
    dialog._next()
    assert dialog.width() == 850
    assert dialog.models.rowCount() == 1
    dialog.models.cellWidget(0, 0).setChecked(True)
    dialog.models.cellWidget(0, 2).setText("fast")
    assert dialog._selected_models()[0].capabilities == {"vision": "reported"}
    dialog._next()
    assert dialog.width() == 600
    assert dialog.permissions["thumbnail"].isVisible()
    dialog.permissions["thumbnail"].setChecked(True)
    dialog._next()
    assert dialog.draft.models[0].name == "fast"
    assert dialog.draft.permissions == {"thumbnail"}
    dialog.close()


def test_connection_dialog_drops_stale_models_when_the_connection_changes_or_cannot_list(qapp):
    from photoflow.gui.connection_dialog import ConnectionDialog
    from photoflow.providers import ModelListing

    dialog = ConnectionDialog()
    dialog._listing_finished(ModelListing("connected", ("model-a",), "", {"model-a": ("vision",)}))
    assert dialog.models.rowCount() == 1
    dialog.provider.setCurrentIndex(dialog.provider.findData("anthropic"))
    assert dialog.models.rowCount() == 0 and dialog._origins == {}
    dialog._listing_finished(ModelListing("connected", ("model-a",), "", {"model-a": ("vision",)}))
    dialog._listing_finished(ModelListing("unavailable"))
    assert dialog.models.rowCount() == 0 and dialog._selected_models() == []
    dialog.close()


def test_connection_wizard_offers_the_face_capability_only_for_the_local_face_models(qapp, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QCheckBox
    from photoflow import faces
    from photoflow.gui.connection_dialog import ConnectionDialog
    from photoflow.providers import ModelListing

    outside = ConnectionDialog()
    outside.provider.setCurrentIndex(outside.provider.findData("anthropic"))
    outside.name.setText("Example")
    outside._next()
    outside._listing_finished(ModelListing("connected", ("model-a",), "", {"model-a": ("vision",)}))
    outside._next()
    names = {box.objectName() for box in outside.models.cellWidget(0, 3).findChildren(QCheckBox)}
    assert names == {"text", "vision", "embeddings"}
    outside.models.cellWidget(0, 0).setChecked(True)
    outside.models.cellWidget(0, 2).setText("fast")
    assert outside._selected_models()[0].capabilities == {"vision": "reported"}
    outside.close()

    monkeypatch.setattr(faces, "models_status", lambda *a, **k: SimpleNamespace(ready=True))
    local = ConnectionDialog()
    local.provider.setCurrentIndex(local.provider.findData("local_onnx"))
    local.name.setText("Faces")
    local._next()
    assert {box.objectName() for box in local.models.cellWidget(0, 3).findChildren(QCheckBox)} == {
        "text", "vision", "embeddings", "face"}
    assert local._selected_models()[0].capabilities == {"face": "tested"}
    local.close()


def test_connection_dialog_ignores_the_cloud_box_after_leaving_custom_url(qapp, monkeypatch):
    from types import SimpleNamespace
    from photoflow import faces
    from photoflow.gui.connection_dialog import ConnectionDialog

    monkeypatch.setattr(faces, "models_status", lambda *a, **k: SimpleNamespace(ready=True))
    dialog = ConnectionDialog()
    dialog.show()
    dialog.provider.setCurrentIndex(dialog.provider.findData("openai_compatible"))
    dialog.cloud.setChecked(True)
    dialog.provider.setCurrentIndex(dialog.provider.findData("local_onnx"))
    dialog.name.setText("Faces")
    dialog._next()
    dialog._next()
    assert dialog.draft.provider_type == "local_onnx"
    assert dialog.draft.cloud_override is False
    dialog.close()


def test_a_later_success_does_not_hide_an_earlier_failure_in_the_same_batch(qapp):
    from photoflow.gui.engine import JobResult
    from photoflow.gui.providers_model import AiRequest

    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["providers"]
        tab._submit(AiRequest("edit-models", "Home", connection_id=1))
        tab._submit(AiRequest("permissions", "Home", connection_id=1))
        reason = "The models changed. Reopen this connection and try again"
        tab._on_job_finished(JobResult(job=submitted[0], status=RunStatus.CONFIG_ERROR, exit_code=ExitCode.CONFIG_ERROR, message=reason))
        tab._on_job_finished(JobResult(job=submitted[1], status=RunStatus.OK, exit_code=ExitCode.OK))
        assert tab.page_message.text() == reason
        tab._submit(AiRequest("permissions", "Home", connection_id=1))
        tab._on_job_finished(JobResult(job=submitted[-1], status=RunStatus.OK, exit_code=ExitCode.OK))
        assert tab.page_message.text() == "Saved."

        tab._submit(AiRequest("settings", "", enabled=True))
        tab._submit(AiRequest("check-connection", "", connection_id=1))
        tab._on_job_finished(JobResult(job=submitted[-2], status=RunStatus.CONFIG_ERROR, exit_code=ExitCode.CONFIG_ERROR, message=reason))
        tab._on_job_finished(JobResult(job=submitted[-1], status=RunStatus.OK, exit_code=ExitCode.OK, message="Connected."))
        tab._submit(AiRequest("permissions", "Home", connection_id=1))
        tab._on_job_finished(JobResult(job=submitted[-1], status=RunStatus.OK, exit_code=ExitCode.OK))
        assert tab.page_message.text() == "Saved."
    finally:
        window.close()


def test_connection_dialog_drops_a_listing_that_arrives_after_the_inputs_changed(qapp, monkeypatch):
    import time
    from photoflow.gui import connection_dialog
    from photoflow.providers import ModelListing

    release = threading.Event()
    def slow_listing(provider, address, secret):
        release.wait(3)
        return ModelListing("connected", ("old-model",))
    monkeypatch.setattr(connection_dialog, "list_connection_models", slow_listing)
    dialog = connection_dialog.ConnectionDialog()
    dialog.show()
    dialog.provider.setCurrentIndex(dialog.provider.findData("openai"))
    dialog.key.setText("sk-test")
    dialog._validate()
    dialog.provider.setCurrentIndex(dialog.provider.findData("anthropic"))
    release.set()
    for _ in range(100):
        qapp.processEvents()
        if dialog._thread is None:
            break
        time.sleep(0.01)
    qapp.processEvents()
    assert dialog._thread is None
    assert dialog._listing is None and dialog.models.rowCount() == 0
    assert "Connected" not in dialog.check_status.text()
    dialog.close()


def _wait_for_dialog_thread(qapp, dialog):
    import time

    for _ in range(100):
        qapp.processEvents()
        if dialog._thread is None:
            break
        time.sleep(0.01)
    qapp.processEvents()
    assert dialog._thread is None


def test_connection_dialog_audits_validate_and_detect_transmissions(qapp, monkeypatch):
    from photoflow.gui import connection_dialog
    from photoflow.providers import ModelListing

    monkeypatch.setattr(connection_dialog, "list_connection_models", lambda provider, address, secret: ModelListing("connected", ("model-a",)))
    monkeypatch.setattr(connection_dialog, "detect_model_capabilities", lambda provider, address, model, secret, **kwargs: {"vision": "tested"})
    events = []
    dialog = connection_dialog.ConnectionDialog(audit=lambda event, fields: events.append((event, fields)))
    dialog.provider.setCurrentIndex(dialog.provider.findData("openai"))
    dialog.key.setText("sk-secret-value")
    dialog._validate()
    _wait_for_dialog_thread(qapp, dialog)
    dialog._show_step(2)
    dialog.models.cellWidget(0, 0).setChecked(True)
    dialog._detect()
    _wait_for_dialog_thread(qapp, dialog)
    assert [event for event, _ in events] == ["ai.connection.validated", "ai.connection.detected"]
    validated, detected = (fields for _, fields in events)
    assert validated["host"] == "api.openai.com" and validated["state"] == "connected" and validated["key_sent"] is True
    assert detected["models"] == ["model-a"] and detected["completed"] == ["model-a"]
    assert "sk-secret-value" not in repr(events)
    dialog.close()


def test_connection_dialog_audits_a_validation_that_arrives_after_the_inputs_changed(qapp, monkeypatch):
    from photoflow.gui import connection_dialog
    from photoflow.providers import ModelListing

    release = threading.Event()
    def slow_listing(provider, address, secret):
        release.wait(3)
        return ModelListing("connected", ("old-model",))
    monkeypatch.setattr(connection_dialog, "list_connection_models", slow_listing)
    events = []
    dialog = connection_dialog.ConnectionDialog(audit=lambda event, fields: events.append(event))
    dialog.provider.setCurrentIndex(dialog.provider.findData("openai"))
    dialog._validate()
    dialog.provider.setCurrentIndex(dialog.provider.findData("anthropic"))
    release.set()
    _wait_for_dialog_thread(qapp, dialog)
    assert events == ["ai.connection.validated"] and dialog.models.rowCount() == 0
    dialog.close()


def test_connection_dialog_sends_nothing_until_the_confirmation_is_accepted(qapp, monkeypatch):
    from photoflow.gui import connection_dialog
    from photoflow.providers import ModelListing

    sent = []
    monkeypatch.setattr(connection_dialog, "list_connection_models", lambda provider, address, secret: sent.append("key") or ModelListing("connected", ("model-a",)))
    monkeypatch.setattr(connection_dialog, "detect_model_capabilities", lambda provider, address, model, secret, **kwargs: sent.append("image") or {"vision": "tested"})
    asked, answers, events = [], [False, False, True, True], []
    def confirm(message):
        asked.append(message)
        return answers.pop(0)
    dialog = connection_dialog.ConnectionDialog(audit=lambda event, fields: events.append(event), confirm=confirm)
    dialog.provider.setCurrentIndex(dialog.provider.findData("openai"))
    dialog.key.setText("sk-secret-value")
    dialog._validate()
    assert sent == [] and dialog._thread is None and events == []
    assert "api.openai.com" in asked[0] and "API key" in asked[0] and "sk-secret-value" not in asked[0]
    answers.insert(0, True)
    dialog._validate()
    _wait_for_dialog_thread(qapp, dialog)
    assert sent == ["key"] and events == ["ai.connection.validated"]
    dialog._show_step(2)
    dialog.models.cellWidget(0, 0).setChecked(True)
    dialog._detect()
    assert sent == ["key"] and dialog._thread is None
    assert "built-in test image" in asked[-1] and "api.openai.com" in asked[-1]
    dialog._detect()
    _wait_for_dialog_thread(qapp, dialog)
    assert sent == ["key", "image"] and events == ["ai.connection.validated", "ai.connection.detected"]
    dialog.close()


def test_check_again_asks_before_sending_when_ai_is_off_and_not_when_it_is_on(qapp, tmp_path, monkeypatch):
    from dataclasses import replace
    from PySide6.QtWidgets import QMessageBox
    from photoflow.catalog import Catalog
    from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile, build_ai_status

    class Sink:
        def emit(self, *args): pass
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        add_profile(ProfileSpec("one", "openai_compatible", "one", "http://127.0.0.1:1234/v1", ("text",)), catalog=catalog, sink=Sink())
        status = build_ai_status(ai=AiConfig(enabled=False), catalog=catalog, credentials=NoCredentialStore())
    window, submitted = _window_collecting_jobs(qapp)
    try:
        tab = window.tab_widgets["providers"]
        tab.render(status)
        connection_id = status.connections[0][0]
        questions = []
        answer = [QMessageBox.StandardButton.No]
        monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: questions.append(args[2]) or answer[0])
        tab._check_connection(connection_id)
        assert submitted == [] and "127.0.0.1" in questions[0] and "AI is off" in questions[0]
        answer[0] = QMessageBox.StandardButton.Yes
        tab._check_connection(connection_id)
        assert [job.ai.action for job in submitted] == ["check-connection"]
        tab.render(replace(status, enabled=True))
        tab._check_connection(connection_id)
        assert len(questions) == 2 and len(submitted) == 2
    finally:
        window.close()


def test_enabling_ai_updates_the_people_page_without_a_restart(qapp):
    window, submitted = _window_collecting_jobs(qapp)
    try:
        window._ai_enabled_changed(True)
        assert window.people_visible
        assert window.tab_widgets["people"]._config.ai.enabled
        window.tab_widgets["people"].request_refresh()
        assert JobKind.PEOPLE in [job.kind for job in submitted]
        window._ai_enabled_changed(False)
        assert not window.people_visible
        assert not window.tab_widgets["people"]._config.ai.enabled
    finally:
        window.close()


def test_detect_shows_progress_cancels_and_dialog_closes_while_request_is_running(qapp, monkeypatch):
    import threading
    import time
    from photoflow.gui import connection_dialog
    from photoflow.providers import ModelListing

    started = threading.Event()
    release = threading.Event()
    stopped = []
    def fake_detect(provider, address, model, secret, **kwargs):
        started.set()
        release.wait(3)
        stopped.append(kwargs['cancelled']())
        return {}
    monkeypatch.setattr(connection_dialog, 'detect_model_capabilities', fake_detect)
    dialog = connection_dialog.ConnectionDialog()
    dialog.show()
    dialog._listing_finished(ModelListing('connected', ('model-one', 'model-two')))
    dialog._show_step(2)
    dialog.models.cellWidget(0, 0).setChecked(True)
    dialog.models.cellWidget(1, 0).setChecked(True)
    dialog._detect()
    try:
        assert started.wait(2)
        for _ in range(20):
            qapp.processEvents()
            if 'model-one' in dialog.detect_status.text():
                break
            time.sleep(0.01)
        assert '1 of 2' in dialog.detect_status.text()
        assert dialog.cancel_detect.isVisible()
        dialog._cancel_detection()
        assert 'Stopping' in dialog.detect_status.text()
        dialog.reject()
        assert not dialog.isVisible()
    finally:
        release.set()
        for _ in range(100):
            qapp.processEvents()
            if dialog._thread is None:
                break
            time.sleep(0.01)
    assert stopped == [True]
    assert dialog._thread is None


def test_long_model_names_remain_accessible_without_horizontal_scroll(qapp):
    from photoflow.gui.connection_dialog import ConnectionDialog
    from photoflow.providers import ModelListing

    dialog = ConnectionDialog()
    dialog.show()
    name = "vendor/example-very-long-model-name-2026-instruct"
    dialog._listing_finished(ModelListing("connected", (name,)))
    dialog._show_step(2)
    qapp.processEvents()
    assert dialog.width() == 850
    assert dialog.models.horizontalScrollBar().maximum() == 0
    assert dialog.models.item(0, 1).toolTip() == name
    assert name in dialog.models.cellWidget(0, 2).accessibleName()
    dialog.close()


def test_connection_editor_sends_model_changes_and_individual_removal(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QCheckBox, QDialogButtonBox, QLineEdit, QMessageBox
    from photoflow.catalog import Catalog
    from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile, build_ai_status

    class Sink:
        def emit(self, *args): pass
    with Catalog(tmp_path / 'catalog.sqlite') as catalog:
        for name in ('one', 'two'):
            add_profile(ProfileSpec(name, 'openai_compatible', name, 'http://127.0.0.1/v1', ('text',)), catalog=catalog, sink=Sink())
        status = build_ai_status(ai=AiConfig(), catalog=catalog, credentials=NoCredentialStore())
        # Build one connection explicitly, without guessing credential identity.
        first, second = status.connections
        catalog.conn.execute('UPDATE ai_connection_models SET connection_id=? WHERE connection_id=?', (first[0], second[0]))
        catalog.conn.execute('DELETE FROM ai_connections WHERE id=?', (second[0],))
        status = build_ai_status(ai=AiConfig(), catalog=catalog, credentials=NoCredentialStore())
    window, submitted = _window_collecting_jobs(qapp)
    tab = window.tab_widgets['providers']
    tab.render(status)
    monkeypatch.setattr(QMessageBox, 'question', lambda *args: QMessageBox.StandardButton.Yes)
    def edit():
        dialog = QApplication.activeModalWidget()
        fields = [x for x in dialog.findChildren(QLineEdit) if x.accessibleName().startswith('Short name for')]
        fields[0].setText('renamed')
        caps = [x for x in dialog.findChildren(QCheckBox) if x.text() == 'Vision']
        caps[0].setChecked(True)
        removes = [x for x in dialog.findChildren(QCheckBox) if x.text() == 'Remove this model']
        removes[1].setChecked(True)
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
    try:
        QTimer.singleShot(0, edit)
        tab._edit_connection(status.connections[0][0])
        request = next(job.ai for job in submitted if job.kind == JobKind.AI_ACTION and job.ai.action == 'edit-models')
        assert request.model_edits[0][1] == 'renamed'
        assert request.model_edits[0][2]['vision'] == 'your word'
        assert request.model_edits[1][3]
    finally:
        window.close()


def test_connection_default_short_name_and_tooltip(qapp):
    from photoflow.gui.connection_dialog import ConnectionDialog
    from photoflow.providers import ModelListing

    dialog = ConnectionDialog()
    model = "invented/cedar-12B-instruct-quantized"
    dialog._listing_finished(ModelListing("connected", (model,)))
    field = dialog.models.cellWidget(0, 2)
    assert field.text() == "cedar-12B"
    assert field.toolTip() == model
    dialog.close()


def test_connection_colliding_short_names_keep_full_tail_and_block_duplicates(qapp):
    from photoflow.gui.connection_dialog import ConnectionDialog
    from photoflow.providers import ModelListing

    dialog = ConnectionDialog()
    models = ("llama3.1:8b", "llama3.1:8b-instruct-q4_0")
    dialog._listing_finished(ModelListing("connected", models))
    names = [dialog.models.cellWidget(row, 2).text() for row in range(2)]
    assert len(set(names)) == 2
    for row in range(2):
        dialog.models.cellWidget(row, 0).setChecked(True)
    dialog.models.cellWidget(1, 2).setText(names[0])
    dialog.pages.setCurrentIndex(2)
    dialog._next()
    assert dialog.error.text() == "Each model needs a different short name."
    assert dialog.pages.currentIndex() == 2
    dialog.close()


def test_connection_editor_keeps_invalid_edits_and_confirms_last_removal(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QCheckBox, QDialogButtonBox, QLabel, QLineEdit, QMessageBox
    from photoflow.catalog import Catalog
    from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile, build_ai_status

    class Sink:
        def emit(self, *args): pass
    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        for name in ("one", "two"):
            add_profile(ProfileSpec(name, "openai_compatible", name, "http://127.0.0.1/v1", ("text",)), catalog=catalog, sink=Sink())
        status = build_ai_status(ai=AiConfig(), catalog=catalog, credentials=NoCredentialStore())
        first, second = status.connections
        catalog.conn.execute("UPDATE ai_connection_models SET connection_id=? WHERE connection_id=?", (first[0], second[0]))
        catalog.conn.execute("DELETE FROM ai_connections WHERE id=?", (second[0],))
        status = build_ai_status(ai=AiConfig(), catalog=catalog, credentials=NoCredentialStore())
    window, submitted = _window_collecting_jobs(qapp)
    tab = window.tab_widgets["providers"]
    tab.render(status)
    confirmations = []
    def confirm(*args):
        confirmations.append(args[2])
        return QMessageBox.StandardButton.No
    monkeypatch.setattr(QMessageBox, "question", confirm)
    def edit():
        dialog = QApplication.activeModalWidget()
        fields = [x for x in dialog.findChildren(QLineEdit) if x.accessibleName().startswith("Short name for")]
        save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
        fields[0].setText("")
        save.click()
        assert dialog.isVisible() and fields[0].text() == ""
        assert any("different short name" in label.text() for label in dialog.findChildren(QLabel))
        fields[0].setText(fields[1].text())
        save.click()
        assert dialog.isVisible() and fields[0].text() == fields[1].text()
        for box in dialog.findChildren(QCheckBox):
            if box.text() == "Remove this model":
                box.setChecked(True)
        save.click()
        assert dialog.isVisible()
        assert "connection" in confirmations[0] and "key" in confirmations[0]
        dialog.reject()
    try:
        QTimer.singleShot(0, edit)
        tab._edit_connection(status.connections[0][0])
        assert not any(job.ai and job.ai.action == "edit-models" for job in submitted)
    finally:
        window.close()


def test_first_run_pages_point_to_settings(qapp) -> None:
    window = MainWindow(None, check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.navigation["Settings"].click()
        assert window.settings_page.current_page() == "main"
        for key in ("people", "compare", "suggestions"):
            text = window.tab_widgets[key].summary.text()
            assert "Settings" in text and "Whose photos" in text
            assert "Settings >" not in text
        text = window.tab_widgets["providers"].page_message.text()
        assert "Settings" in text and "Whose photos" in text
    finally:
        window.close()


@pytest.mark.parametrize("result", ["v9.9.9", None])
def test_release_check_updates_about_page(qapp, monkeypatch, result):
    from dataclasses import replace

    from photoflow import __version__, releases

    checked = threading.Event()
    def check(_current):
        checked.set()
        return result

    monkeypatch.setattr(releases, "newer_release", check)
    config = replace(gui_app.build_offline_config(), check_for_updates=True)
    window = MainWindow(config, check_sessions_on_launch=False)
    window.show()
    assert pump_until(qapp, checked.is_set)
    if result:
        label = window.settings_page.about.version_label
        assert pump_until(qapp, lambda: "9.9.9 available" in label.text())
        assert releases.RELEASE_PAGE in label.text()
        assert label.textFormat() == Qt.TextFormat.RichText
        opened = []
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
        label.linkActivated.emit(releases.RELEASE_PAGE)
        assert opened == [releases.RELEASE_PAGE]
    else:
        qapp.processEvents()
        assert window.settings_page.about.version_label.text() == f"PhotoFlow {__version__}"
    window.close()


def test_release_check_opt_out(qapp, monkeypatch):
    from dataclasses import replace
    from photoflow import releases

    calls = []
    monkeypatch.setattr(releases, "newer_release", lambda version: calls.append(version))
    config = replace(gui_app.build_offline_config(), check_for_updates=False)
    window = MainWindow(config, check_sessions_on_launch=False)
    window.show()
    qapp.processEvents()
    assert calls == []
    window.close()
