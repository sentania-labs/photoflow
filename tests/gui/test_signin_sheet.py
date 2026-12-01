"""Tests for the sign-in and two-factor sheet (board frames T1 and T2).

Uses invented sample data only, never real names, Apple IDs, hostnames, or photos.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip(
    "PySide6.QtWidgets",
    reason="the Qt runtime is unavailable",
    exc_type=ImportError,
)

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QLineEdit

from photoflow.gui.dialogs import (
    DigitBox,
    PasswordDialog,
    SignInSheet,
    SignInState,
    SixDigitInput,
    TwoFactorDialog,
    mask_apple_id,
)
from photoflow.gui.prompts import PromptKind, PromptRequest


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


def test_mask_apple_id():
    assert mask_apple_id("homer@icloud.example") == "ho•••••@icloud.example"
    assert mask_apple_id("marge@example.com") == "ma•••••@example.com"
    assert mask_apple_id("plain") == "plain"


def test_six_digit_input_digit_entry_and_auto_advance(qapp):
    widget = SixDigitInput()
    submitted = []
    widget.submitted.connect(submitted.append)

    assert len(widget.boxes) == 6
    assert widget.text() == ""

    # Simulate keying digits
    for i, char in enumerate("123456"):
        event = QKeyEvent(QKeyEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, char)
        widget.boxes[i].keyPressEvent(event)

    assert widget.text() == "123456"
    assert submitted == ["123456"]


def test_six_digit_input_backspace_navigation(qapp):
    widget = SixDigitInput()
    widget.setText("123")

    # Box 2 currently has '3'
    # Press backspace on box 2: clears box 2
    event_bs = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Backspace, Qt.KeyboardModifier.NoModifier)
    widget.boxes[2].keyPressEvent(event_bs)
    assert widget.text() == "12"

    # Box 2 is now empty, pressing backspace again moves to and clears box 1
    widget.boxes[2].keyPressEvent(event_bs)
    assert widget.text() == "1"


def test_six_digit_input_paste_handling(qapp):
    widget = SixDigitInput()
    submitted = []
    widget.submitted.connect(submitted.append)

    # Paste text containing non-digits and spaces
    widget.paste_text(" 849-201 ")
    assert widget.text() == "849201"
    assert submitted == ["849201"]


def test_six_digit_input_arrow_navigation(qapp):
    from PySide6.QtWidgets import QWidget
    window = QWidget()
    widget = SixDigitInput(window)
    window.show()
    window.activateWindow()
    widget.boxes[2].setFocus()
    qapp.processEvents()

    event_right = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier)
    widget.boxes[2].keyPressEvent(event_right)
    qapp.processEvents()
    assert qapp.focusWidget() is widget.boxes[3]

    event_left = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.NoModifier)
    widget.boxes[3].keyPressEvent(event_left)
    qapp.processEvents()
    assert qapp.focusWidget() is widget.boxes[2]


def test_six_digit_input_return_key(qapp):
    widget = SixDigitInput()
    submitted = []
    widget.submitted.connect(submitted.append)

    widget.setText("123456")
    event_ret = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    widget.boxes[5].keyPressEvent(event_ret)
    assert submitted == ["123456"]


def test_signin_sheet_manual_digit_typing_and_verify_click(qapp):
    from PySide6.QtWidgets import QWidget
    parent = QWidget()
    req = PromptRequest(PromptKind.CODE, "Homer")
    sheet = SignInSheet(req, parent=parent)
    parent.show()
    sheet.show()

    # Enter 5 digits
    sheet._digit_input.setText("12345")
    assert not sheet._action_button.isEnabled()

    # Enter 6th digit via event
    event = QKeyEvent(QKeyEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, "6")
    sheet._digit_input.boxes[5].keyPressEvent(event)

    # Auto-submits on 6th digit
    assert req.resolved is True
    assert req.wait(0) == "123456"
    assert sheet._state == SignInState.CHECKING
    assert sheet._digit_input.text() == ""


def test_signin_sheet_code_state(qapp):
    req = PromptRequest(PromptKind.CODE, "Homer")
    sheet = SignInSheet(req)
    sheet.show()

    assert sheet._state == SignInState.CODE
    assert sheet._acct_name.text() == "Homer"
    assert "ho•••••@" in sheet._acct_id.text()
    assert sheet._code_prompt_title.isVisible()
    assert sheet._digits_row.isVisible()
    assert sheet._action_button.text() == "Continue"
    assert not sheet._action_button.isEnabled()

    # Enter code
    sheet._digit_input.setText("654321")
    assert sheet._action_button.isEnabled()


def test_signin_sheet_checking_and_wrong_code_recovery(qapp):
    from PySide6.QtWidgets import QWidget
    parent = QWidget()
    req = PromptRequest(PromptKind.CODE, "Homer")
    sheet = SignInSheet(req, parent=parent)
    parent.show()
    sheet.show()

    # Submit code -> enters checking state in-window
    sheet._digit_input.setText("111222")
    sheet._submit_code()
    assert req.resolved is True
    assert req.wait(0) == "111222"
    assert sheet._state == SignInState.CHECKING
    assert sheet._checking_banner.isVisible()

    # Engine signals rejection via retry request
    retry_req = PromptRequest(PromptKind.CODE, "Homer", rejected=True)
    sheet.set_request(retry_req)

    assert sheet._state == SignInState.WRONG_CODE
    assert sheet._bad_hint.isVisible()
    assert sheet._digit_input.text() == ""
    assert not sheet._action_button.isEnabled()

    # User pastes a fresh code inline without restarting sign-in
    # 6-digit paste auto-submits
    sheet._digit_input.paste_text("999888")
    assert retry_req.resolved is True
    assert retry_req.wait(0) == "999888"
    assert sheet._state == SignInState.CHECKING


def test_signin_sheet_names_the_account_of_a_reused_request(qapp):
    sheet = SignInSheet(PromptRequest(PromptKind.CODE, "Homer"))
    sheet.show()
    sheet.show_failed("auth", "nope")

    sheet.set_request(PromptRequest(PromptKind.CODE, "Marge"))

    assert sheet.account == "Marge"
    assert sheet._avatar.text() == "M"
    assert sheet._acct_name.text() == "Marge"
    assert "ma•••••@" in sheet._acct_id.text()


def test_signin_sheet_password_state_and_toggle(qapp):
    req = PromptRequest(PromptKind.PASSWORD, "Marge")
    sheet = SignInSheet(req)
    sheet.show()

    assert sheet._state == SignInState.PASSWORD
    assert sheet._pwd_prompt_title.isVisible()
    assert sheet._pwd_field.echoMode() == QLineEdit.EchoMode.Password
    assert sheet._action_button.text() == "Continue"
    assert not sheet._action_button.isEnabled()

    # Type password
    sheet._pwd_field.setText("SecretPass123")
    assert sheet._action_button.isEnabled()

    # Toggle show/hide
    sheet._show_button.click()
    assert sheet._pwd_field.echoMode() == QLineEdit.EchoMode.Normal
    assert sheet._show_button.text() == "Hide"
    sheet._show_button.click()
    assert sheet._pwd_field.echoMode() == QLineEdit.EchoMode.Password
    assert sheet._show_button.text() == "Show"

    # Submit password
    sheet._submit_password()
    assert req.resolved is True
    assert req.wait(0) == "SecretPass123"


def test_signin_sheet_signed_in_state(qapp):
    req = PromptRequest(PromptKind.CODE, "Homer")
    sheet = SignInSheet(req)
    sheet.show()
    sheet.show_signed_in()

    assert sheet._state == SignInState.SIGNED_IN
    assert sheet._signed_in_banner.isVisible()
    assert "Signed in." in sheet._signed_in_banner.text()
    assert sheet._action_button.text() == "Done"
    assert not sheet._cancel_button.isVisible()


def test_signin_sheet_cancel_leaves_state_as_was(qapp):
    req = PromptRequest(PromptKind.CODE, "Homer")
    sheet = SignInSheet(req)
    sheet.reject()

    assert req.resolved is True
    assert req.wait(0) is None


def _drive_auth_through_parented_sheet(
    qapp,
    auth_result_event,
    monkeypatch,
    *,
    on_failed=None,
    failure_reason="auth_mfa_rejected",
):
    import functools
    import time

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QWidget

    from photoflow.exit_codes import RunStatus
    from photoflow.gui import app as gui_app
    from photoflow.gui import qt_bridge
    from photoflow.gui.dialogs import dialog_for
    from photoflow.gui.engine import Job, JobKind, RunEngine
    from photoflow.gui.qt_bridge import PromptBridge, RunController

    def fake_auth(config, **kwargs):
        code = kwargs["code_prompt"]()
        kwargs["sink"].emit(auth_result_event, {"account": "Homer", "reason": failure_reason})
        return RunStatus.OK if code else RunStatus.AUTH_REQUIRED

    monkeypatch.setattr(
        qt_bridge,
        "RunEngine",
        functools.partial(RunEngine, run_auth=fake_auth, run_download=lambda *a, **k: None),
    )

    parent = QWidget()
    parent.resize(800, 600)
    parent.show()
    bridge = PromptBridge(parent)
    sheets = []

    def factory(request):
        sheet = dialog_for(request, parent)
        sheets.append(sheet)
        return sheet

    bridge.set_dialog_factory(factory)
    controller = RunController(gui_app.build_offline_config(), bridge, parent)
    parent.controller = controller
    seen_states = []
    done = []

    def poll():
        sheet = sheets[0] if sheets else None
        if sheet is None:
            QTimer.singleShot(5, poll)
            return
        if not seen_states:
            sheet._digit_input.setText("123456")
            sheet._submit_code()
            seen_states.append(sheet._state)
        if not sheet.isVisible():
            done.append(sheet)
            return
        if sheet._state == SignInState.SIGNED_IN:
            seen_states.append(sheet._state)
            sheet._on_action_clicked()
        elif sheet._state == SignInState.FAILED:
            seen_states.append(sheet._state)
            if on_failed is not None:
                on_failed(sheet)
            else:
                sheet._cancel_button.click()
            done.append(sheet)
            return
        elif time.monotonic() >= deadline:
            seen_states.append("timed out")
            sheet.reject()
        else:
            QTimer.singleShot(5, poll)

    deadline = time.monotonic() + 5.0
    QTimer.singleShot(0, poll)
    controller.submit(Job(JobKind.AUTH, "Homer"))
    try:
        end = time.monotonic() + 6.0
        while time.monotonic() < end and not done:
            qapp.processEvents()
            time.sleep(0.005)
        assert controller.close(5.0) is True
    finally:
        parent.close()
        parent.deleteLater()
        qapp.processEvents()
    return seen_states, sheets


def test_a_parented_sheet_shows_signed_in_and_closes_when_auth_succeeds(qapp, monkeypatch):
    states, sheets = _drive_auth_through_parented_sheet(qapp, "auth.ok", monkeypatch)

    assert states == [SignInState.CHECKING, SignInState.SIGNED_IN]
    assert not sheets[0].isVisible()


def test_a_parented_sheet_stays_open_and_shows_failed_when_auth_fails(qapp, monkeypatch):
    observed = {}

    def inspect_failed(sheet):
        observed["visible"] = sheet.isVisible()
        observed["banner"] = sheet._failed_banner.text()
        observed["action"] = sheet._action_button.text()
        observed["cancel"] = sheet._cancel_button.text()
        observed["digits"] = sheet._digit_input.text()
        sheet._cancel_button.click()

    states, sheets = _drive_auth_through_parented_sheet(
        qapp, "auth.failed", monkeypatch, on_failed=inspect_failed
    )

    assert states == [SignInState.CHECKING, SignInState.FAILED]
    assert observed["visible"] is True
    assert "Apple stopped accepting codes for now" in observed["banner"]
    assert observed["action"] == "Try again"
    assert observed["cancel"] == "Cancel sign-in"
    assert observed["digits"] == ""
    assert not sheets[0].isVisible()


def test_signin_sheet_failure_messages_for_password_and_mfa(qapp):
    req = PromptRequest(PromptKind.CODE, "Studio")
    sheet = SignInSheet(req)
    sheet.show()

    # Exhausted 2FA attempts
    sheet.show_failed("auth_mfa_rejected", "iCloud rejected the two-factor code.")
    assert sheet._state == SignInState.FAILED
    assert "Apple stopped accepting codes for now" in sheet._failed_banner.text()
    assert sheet._action_button.text() == "Try again"
    assert sheet._cancel_button.isVisible()

    # Bad password
    sheet.show_failed("auth_failed", "Bad password")
    assert "That password didn't work" in sheet._failed_banner.text()

    # Generic failure
    sheet.show_failed("internal_error", "Something went wrong")
    assert "Sign-in was not successful" in sheet._failed_banner.text()


def test_signin_sheet_retry_triggers_new_auth_job(qapp):
    from PySide6.QtWidgets import QWidget
    from photoflow.gui import app as gui_app
    from photoflow.gui.dialogs import dialog_for
    from photoflow.gui.engine import Job, JobKind
    from photoflow.gui.qt_bridge import PromptBridge, RunController

    parent = QWidget()
    bridge = PromptBridge(parent)
    controller = RunController(gui_app.build_offline_config(), bridge, parent)
    parent.controller = controller

    submitted = []
    orig_submit = controller.submit
    controller.submit = lambda j: (submitted.append(j), orig_submit(j))[1]

    req = PromptRequest(PromptKind.PASSWORD, "Studio")
    sheet = dialog_for(req, parent=parent)
    parent.show()
    sheet.show()
    sheet.show_failed("auth_failed", "Bad password")

    # Click Try again
    sheet._action_button.click()
    assert sheet._state == SignInState.CHECKING

    # Verify a new AUTH job was submitted to the controller
    assert any(j.kind == JobKind.AUTH and j.account == "Studio" for j in submitted)

    controller.close(2.0)
    sheet.reject()
    parent.close()


def test_signin_sheet_code_cleared_on_submit_and_inputs_empty_during_checking(qapp):
    from PySide6.QtWidgets import QWidget

    parent = QWidget()
    parent.show()
    req = PromptRequest(PromptKind.CODE, "Studio")
    sheet = SignInSheet(req, parent=parent)
    sheet.show()

    sheet._digit_input.setText("123456")
    sheet._submit_code()

    # The code is cleared immediately on submit and inputs remain empty and dimmed during checking
    assert req.resolved is True
    assert req.wait(0) == "123456"
    assert sheet._state == SignInState.CHECKING
    assert sheet._digit_input.text() == ""
    assert sheet._checking_banner.isVisible()

    sheet.reject()
    parent.close()


def test_signin_sheet_close_button_properties(qapp):
    req = PromptRequest(PromptKind.CODE, "Studio")
    sheet = SignInSheet(req)
    sheet.show()

    close_btn = sheet._close_button
    assert close_btn.accessibleName() == "Close sign-in sheet"
    assert close_btn.size().width() == 28
    assert close_btn.size().height() == 28
    assert close_btn.text() == "×"


def test_signin_sheet_translucent_parented_scrim(qapp):
    from PySide6.QtWidgets import QMainWindow
    from photoflow.gui.theme import apply_theme

    apply_theme(qapp, "light")
    win = QMainWindow()
    win.resize(800, 600)
    win.show()

    req = PromptRequest(PromptKind.CODE, "Studio")
    sheet = SignInSheet(req, parent=win)
    sheet.show()
    qapp.processEvents()

    assert sheet.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert sheet.property("has_scrim") == "true"
    assert sheet.geometry() == win.rect()
    sheet.reject()
    win.close()
