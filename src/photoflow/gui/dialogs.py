'The sign-in and two-factor sheet: T1 and T2 frames.'

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt, Signal, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QKeySequence, QPainter, QPen
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from photoflow.gui.names import YOU, person_name, possessive
from photoflow.gui.prompts import PromptKind, PromptRequest

__all__ = [
    "SignInState",
    "SignInSheet",
    "TwoFactorDialog",
    "PasswordDialog",
    "dialog_for",
    "confirm_close",
    "report_close_timeout",
    "mask_apple_id",
]


def mask_apple_id(apple_id: str) -> str:
    """Mask an Apple ID for display: ho•••••@icloud.example."""
    name, _, domain = apple_id.partition("@")
    return f"{name[:2]}•••••@{domain}" if domain else apple_id


class SignInState:
    CODE = "code"
    CHECKING = "checking"
    WRONG_CODE = "wrong_code"
    PASSWORD = "password"
    SIGNED_IN = "signed_in"
    FAILED = "failed"


class Spinner(QWidget):
    """Small indeterminate spinner matching lattice .spin."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(14, 14)
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._rotate)

    def _rotate(self) -> None:
        self._angle = (self._angle + 30) % 360
        self.update()

    def start(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect().adjusted(1, 1, -1, -1)
        dark = self.palette().window().color().lightness() < 128
        bg_color = QColor(255, 255, 255, 40) if dark else QColor(0, 0, 0, 40)
        painter.setPen(QPen(bg_color, 2))
        painter.drawEllipse(rect)
        fg_color = QColor(57, 135, 229) if dark else QColor(31, 95, 191)
        painter.setPen(QPen(fg_color, 2))
        painter.drawArc(rect, int((self._angle + 90) * 16), 90 * 16)
        painter.end()


class DigitBox(QLineEdit):
    """One box of the six-digit 2FA entry."""

    def __init__(self, index: int, parent_input: SixDigitInput) -> None:
        super().__init__()
        self.index = index
        self.parent_input = parent_input
        self.setFixedSize(46, 54)
        self.setProperty("lattice", "digit")
        self.setMaxLength(1)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setEchoMode(QLineEdit.EchoMode.Normal)
        font = self.font()
        font.setBold(True)
        font.setPointSize(16)
        self.setFont(font)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Paste):
            clipboard = QGuiApplication.clipboard()
            if clipboard is not None:
                self.parent_input.paste_text(clipboard.text(), self.index)
            return

        text = event.text()
        if text.isdigit():
            self.setText(text)
            self.parent_input.on_digit_entered(self.index)
            return

        if event.key() == Qt.Key.Key_Backspace:
            if not self.text() and self.index > 0:
                prev_box = self.parent_input.boxes[self.index - 1]
                prev_box.clear()
                prev_box.setFocus()
            else:
                self.clear()
            self.parent_input.on_changed()
            return

        if event.key() == Qt.Key.Key_Left and self.index > 0:
            self.parent_input.boxes[self.index - 1].setFocus()
            return

        if event.key() == Qt.Key.Key_Right and self.index < 5:
            self.parent_input.boxes[self.index + 1].setFocus()
            return

        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.parent_input.try_submit()
            return

        super().keyPressEvent(event)


class SixDigitInput(QWidget):
    """Six digit boxes with automatic advance, backspace across boxes, and paste."""

    submitted = Signal(str)
    changed = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.boxes: list[DigitBox] = []
        for i in range(6):
            if i == 3:
                layout.addSpacing(10)
            box = DigitBox(i, self)
            self.boxes.append(box)
            layout.addWidget(box)
        layout.addStretch(1)

        self._override_text: str | None = None
        self._max_length: int = 6

    def text(self) -> str:
        if self._override_text is not None:
            return self._override_text
        return "".join(b.text() for b in self.boxes)

    def setText(self, val: str) -> None:
        digits = [c for c in val if c.isdigit()]
        if len(val) > 6 and not val.isdigit():
            digits = list(val)
        if len(digits) > 6:
            self._override_text = val
            for i, b in enumerate(self.boxes):
                b.setText(digits[i] if i < len(digits) else "")
            self.on_changed()
            return

        self._override_text = None
        for i, b in enumerate(self.boxes):
            b.setText(digits[i] if i < len(digits) else "")
        self.on_changed()

    def clear(self) -> None:
        self._override_text = None
        for b in self.boxes:
            b.clear()
        if self.boxes:
            self.boxes[0].setFocus()
        self.on_changed()

    def echoMode(self) -> QLineEdit.EchoMode:
        return QLineEdit.EchoMode.Normal

    def setMaxLength(self, length: int) -> None:
        self._max_length = length

    def setAlignment(self, _alignment) -> None:
        pass

    def set_status(self, status: str | None) -> None:
        for b in self.boxes:
            b.setProperty("status", status or "")
            b.style().unpolish(b)
            b.style().polish(b)

    def set_dimmed(self, dimmed: bool) -> None:
        self.set_status("dim" if dimmed else None)
        for b in self.boxes:
            b.setReadOnly(dimmed)

    def on_changed(self) -> None:
        self.changed.emit(self.text())

    def on_digit_entered(self, index: int) -> None:
        self.on_changed()
        if index < 5:
            self.boxes[index + 1].setFocus()
            self.boxes[index + 1].selectAll()
        elif len(self.text()) == 6:
            self.submitted.emit(self.text())

    def try_submit(self) -> None:
        if len(self.text()) == 6:
            self.submitted.emit(self.text())

    def paste_text(self, text: str, start_index: int = 0) -> None:
        digits = [c for c in text if c.isdigit()]
        if not digits:
            return
        if len(digits) == 6:
            start_index = 0
        for i in range(min(len(digits), 6 - start_index)):
            self.boxes[start_index + i].setText(digits[i])
        self.on_changed()
        if len(self.text()) == 6:
            self.submitted.emit(self.text())
        else:
            next_idx = min(start_index + len(digits), 5)
            self.boxes[next_idx].setFocus()


class SignInSheet(QDialog):
    """The unified sign-in sheet inside the window."""

    retry_requested = Signal(str)

    def __init__(
        self,
        request: PromptRequest,
        parent=None,
        initial_state: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._request = request
        self._failure_reason = ""
        self._failure_message = ""

        if initial_state:
            self._state = initial_state
        elif request.kind == PromptKind.PASSWORD:
            self._state = SignInState.PASSWORD
        elif getattr(request, "rejected", False):
            self._state = SignInState.WRONG_CODE
        else:
            self._state = SignInState.CODE

        self.setWindowTitle("Sign in to iCloud")
        self.setModal(True)

        if parent is not None:
            self.setWindowFlags(Qt.WindowType.Widget)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAutoFillBackground(False)
            self.setProperty("has_scrim", "true")
            self.setGeometry(0, 0, parent.width(), parent.height())
        else:
            self.setWindowFlags(Qt.WindowType.Dialog)
            self.resize(520, 440)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # The sheet card
        self._sheet = QFrame(self)
        self._sheet.setProperty("lattice", "sheet")
        self._sheet.setFixedWidth(520)
        outer.addWidget(self._sheet)

        card_layout = QVBoxLayout(self._sheet)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)

        # Header
        header = QFrame(self._sheet)
        header.setProperty("lattice", "sheet-header")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(18, 14, 18, 12)
        self._header_title = QLabel("Sign in to iCloud")
        self._header_title.setProperty("lattice", "section-label")
        header_layout.addWidget(self._header_title)
        header_layout.addStretch(1)

        self._close_button = QPushButton("×")
        self._close_button.setProperty("lattice", "sheet-close")
        self._close_button.setAccessibleName("Close sign-in sheet")
        self._close_button.setToolTip("Close sign-in sheet")
        self._close_button.setFixedSize(28, 28)
        self._close_button.clicked.connect(self.reject)
        header_layout.addWidget(self._close_button)
        card_layout.addWidget(header)

        # Body
        body = QWidget(self._sheet)
        self._body_layout = QVBoxLayout(body)
        self._body_layout.setContentsMargins(18, 16, 18, 16)
        self._body_layout.setSpacing(14)

        # Account badge
        self._account_card = QFrame(body)
        self._account_card.setProperty("lattice", "account-row")
        acct_layout = QHBoxLayout(self._account_card)
        acct_layout.setContentsMargins(10, 8, 10, 8)
        acct_layout.setSpacing(10)

        self._avatar = QLabel()
        self._avatar.setProperty("lattice", "account-avatar")
        self._avatar.setFixedSize(30, 30)
        acct_layout.addWidget(self._avatar)

        acct_words = QVBoxLayout()
        acct_words.setContentsMargins(0, 0, 0, 0)
        acct_words.setSpacing(2)
        self._acct_name = QLabel()
        font_b = self._acct_name.font()
        font_b.setBold(True)
        self._acct_name.setFont(font_b)
        acct_words.addWidget(self._acct_name)

        self._acct_id = QLabel()
        self._acct_id.setProperty("lattice", "muted")
        font_mono = self._acct_id.font()
        font_mono.setFamily("monospace")
        font_mono.setPointSize(10)
        self._acct_id.setFont(font_mono)
        acct_words.addWidget(self._acct_id)
        acct_layout.addLayout(acct_words)
        acct_layout.addStretch(1)
        self._show_account(request.account)
        self._body_layout.addWidget(self._account_card)

        # Password elements
        self._pwd_prompt_title = QLabel("Enter the password for this Apple ID.")
        font_p = self._pwd_prompt_title.font()
        font_p.setBold(True)
        self._pwd_prompt_title.setFont(font_p)
        self._body_layout.addWidget(self._pwd_prompt_title)

        self._pwd_prompt_sub = QLabel("PhotoFlow uses it once for this sign-in and does not keep it.")
        self._pwd_prompt_sub.setProperty("lattice", "muted")
        self._pwd_prompt_sub.setWordWrap(True)
        self._body_layout.addWidget(self._pwd_prompt_sub)

        self._pwd_row = QWidget(body)
        pwd_layout = QHBoxLayout(self._pwd_row)
        pwd_layout.setContentsMargins(0, 0, 0, 0)
        pwd_layout.setSpacing(8)
        self._pwd_field = QLineEdit()
        self._pwd_field.setEchoMode(QLineEdit.EchoMode.Password)
        self._pwd_field.textChanged.connect(self._on_password_changed)
        self._pwd_field.returnPressed.connect(self._submit_password)
        pwd_layout.addWidget(self._pwd_field, 1)

        self._show_button = QPushButton("Show")
        self._show_button.setProperty("variant", "ghost")
        self._show_button.clicked.connect(self._toggle_show_password)
        pwd_layout.addWidget(self._show_button)
        self._body_layout.addWidget(self._pwd_row)

        self._pwd_footnote = QLabel("Next: Apple will send a code to your devices.")
        self._pwd_footnote.setProperty("lattice", "muted")
        self._body_layout.addWidget(self._pwd_footnote)

        # Code elements
        self._code_prompt_title = QLabel(self._code_title())
        font_c = self._code_prompt_title.font()
        font_c.setBold(True)
        self._code_prompt_title.setFont(font_c)
        self._body_layout.addWidget(self._code_prompt_title)

        # Digits container
        self._digits_row = QWidget(body)
        digits_layout = QHBoxLayout(self._digits_row)
        digits_layout.setContentsMargins(0, 0, 0, 0)
        digits_layout.setSpacing(10)
        self._digit_input = SixDigitInput(self._digits_row)
        self._digit_input.submitted.connect(self._on_digit_submitted)
        self._digit_input.changed.connect(self._on_digit_changed)
        digits_layout.addWidget(self._digit_input)

        self._paste_hint = QLabel("Paste works too.")
        self._paste_hint.setProperty("lattice", "muted")
        digits_layout.addWidget(self._paste_hint)
        digits_layout.addStretch(1)
        self._body_layout.addWidget(self._digits_row)

        # Checking banner with spinner
        self._checking_banner = QFrame(body)
        self._checking_banner.setProperty("lattice", "banner")
        self._checking_banner.setProperty("status", "info")
        cb_layout = QHBoxLayout(self._checking_banner)
        cb_layout.setContentsMargins(12, 8, 12, 8)
        cb_layout.setSpacing(8)
        self._spinner = Spinner(self._checking_banner)
        cb_layout.addWidget(self._spinner)
        self._checking_label = QLabel("Checking with Apple...", self._checking_banner)
        self._checking_label.setStyleSheet("background: transparent;")
        cb_layout.addWidget(self._checking_label)
        cb_layout.addStretch(1)
        self._body_layout.addWidget(self._checking_banner)

        # Bad code hint
        self._bad_hint = QLabel(
            "<b>That code didn't work.</b> Enter the new code from your device. "
            "Codes expire after a few minutes."
        )
        self._bad_hint.setProperty("lattice", "hint")
        self._bad_hint.setProperty("status", "bad")
        self._bad_hint.setWordWrap(True)
        self._body_layout.addWidget(self._bad_hint)

        # Didn't get code footnote
        self._code_footnote = QLabel(
            "Didn't get a code? Open Settings on any of your Apple devices; "
            "the code is shown there under your Apple ID."
        )
        self._code_footnote.setProperty("lattice", "muted")
        self._code_footnote.setWordWrap(True)
        self._body_layout.addWidget(self._code_footnote)

        # Signed in banner
        self._signed_in_banner = QLabel("")
        self._signed_in_banner.setProperty("lattice", "banner")
        self._signed_in_banner.setProperty("status", "ok")
        self._signed_in_banner.setWordWrap(True)
        self._body_layout.addWidget(self._signed_in_banner)

        # Failure elements
        self._failed_box = QWidget(body)
        failed_layout = QVBoxLayout(self._failed_box)
        failed_layout.setContentsMargins(0, 0, 0, 0)
        failed_layout.setSpacing(8)
        self._failed_banner = QLabel(self._failed_box)
        self._failed_banner.setProperty("lattice", "banner")
        self._failed_banner.setProperty("status", "bad")
        self._failed_banner.setWordWrap(True)
        failed_layout.addWidget(self._failed_banner)

        self._failed_detail = QLabel(self._failed_box)
        self._failed_detail.setProperty("lattice", "muted")
        self._failed_detail.setWordWrap(True)
        failed_layout.addWidget(self._failed_detail)
        self._body_layout.addWidget(self._failed_box)

        card_layout.addWidget(body)

        # Footer
        footer = QFrame(self._sheet)
        footer.setProperty("lattice", "sheet-footer")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(18, 12, 18, 14)

        self._cancel_button = QPushButton("Cancel sign-in")
        self._cancel_button.setProperty("variant", "ghost")
        self._cancel_button.clicked.connect(self.reject)
        footer_layout.addWidget(self._cancel_button)

        footer_layout.addStretch(1)

        self._action_button = QPushButton("Continue")
        self._action_button.setProperty("variant", "primary")
        self._action_button.clicked.connect(self._on_action_clicked)
        footer_layout.addWidget(self._action_button)
        card_layout.addWidget(footer)

        self._apply_state()

    def _show_account(self, account: str) -> None:
        account_name = account or "iCloud"
        shown = person_name(account_name) if account else account_name
        self._avatar.setText(shown[:1].upper())
        self._acct_name.setText(shown)
        self._shown_name = shown
        if hasattr(self, "_code_prompt_title"):
            self._code_prompt_title.setText(self._code_title())
        self._acct_id.setText(self._lookup_apple_id(account_name))

    def _code_title(self) -> str:
        shown = getattr(self, "_shown_name", "iCloud")
        return f"Enter the code Apple sent to {possessive(shown) if shown != 'iCloud' else 'your'} devices."

    def _lookup_apple_id(self, account_name: str) -> str:
        parent = self.parent()
        if parent is not None:
            config = getattr(parent, "config", None)
            if config is not None:
                for acc in getattr(config, "accounts", ()):
                    if acc.name == account_name and getattr(acc, "apple_id", None):
                        return mask_apple_id(acc.apple_id)
        return mask_apple_id(f"{account_name.lower()}@icloud.example")

    def paintEvent(self, event) -> None:
        if self.parent() is not None:
            painter = QPainter(self)
            painter.fillRect(self.rect(), QColor(29, 36, 48, int(255 * 0.38)))
            painter.end()
        else:
            super().paintEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        parent = self.parent()
        if parent is not None:
            self.setGeometry(0, 0, parent.width(), parent.height())
            parent.installEventFilter(self)

    def hideEvent(self, event) -> None:
        parent = self.parent()
        if parent is not None:
            try:
                parent.removeEventFilter(self)
            except (RuntimeError, TypeError):
                pass
        super().hideEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.parent() and event.type() == QEvent.Type.Resize:
            self.setGeometry(0, 0, self.parent().width(), self.parent().height())
        return super().eventFilter(watched, event)

    def reject(self) -> None:
        self._digit_input.clear()
        if self.parent() is not None:
            try:
                self.parent().removeEventFilter(self)
            except (RuntimeError, TypeError):
                pass
        self._request.cancel()
        super().reject()

    def accept(self) -> None:
        self._digit_input.clear()
        if self.parent() is not None:
            try:
                self.parent().removeEventFilter(self)
            except (RuntimeError, TypeError):
                pass
        super().accept()

    @property
    def account(self) -> str:
        return self._request.account

    @property
    def is_active(self) -> bool:
        return self.isVisible() and self._state != SignInState.SIGNED_IN

    def set_request(self, request: PromptRequest) -> None:
        if request.account != self._request.account:
            self._show_account(request.account)
        self._request = request
        if request.kind == PromptKind.CODE:
            if getattr(request, "rejected", False):
                self.set_state(SignInState.WRONG_CODE)
            else:
                self.set_state(SignInState.CODE)
        elif request.kind == PromptKind.PASSWORD:
            self.set_state(SignInState.PASSWORD)

    def set_state(self, state: str) -> None:
        self._state = state
        self._apply_state()

    def show_signed_in(self) -> None:
        self._digit_input.clear()
        self.set_state(SignInState.SIGNED_IN)

    def show_failed(self, reason: str | None = None, message: str | None = None) -> None:
        self._failure_reason = str(reason or "")
        self._failure_message = str(message or "")
        self._digit_input.clear()
        self._pwd_field.clear()
        self.set_state(SignInState.FAILED)

    def _on_retry(self) -> None:
        self.set_state(SignInState.CHECKING)
        self.retry_requested.emit(self.account)

    def _apply_state(self) -> None:
        s = self._state
        is_pwd = s == SignInState.PASSWORD
        is_code = s in (SignInState.CODE, SignInState.CHECKING, SignInState.WRONG_CODE)
        is_checking = s == SignInState.CHECKING
        is_wrong = s == SignInState.WRONG_CODE
        is_signed = s == SignInState.SIGNED_IN
        is_failed = s == SignInState.FAILED

        # Password widgets
        self._pwd_prompt_title.setVisible(is_pwd)
        self._pwd_prompt_sub.setVisible(is_pwd)
        self._pwd_row.setVisible(is_pwd)
        self._pwd_footnote.setVisible(is_pwd)

        # Code widgets
        self._code_prompt_title.setVisible(s == SignInState.CODE)
        self._digits_row.setVisible(is_code)
        self._paste_hint.setVisible(s == SignInState.CODE)
        self._checking_banner.setVisible(is_checking)
        if is_checking:
            self._spinner.start()
        else:
            self._spinner.stop()
        self._bad_hint.setVisible(is_wrong)
        self._code_footnote.setVisible(s in (SignInState.CODE, SignInState.WRONG_CODE))

        # Signed in banner
        self._signed_in_banner.setVisible(is_signed)
        if is_signed:
            shown = person_name(self._request.account) if self._request.account else ""
            who = "you" if shown == YOU else shown or "iCloud"
            self._signed_in_banner.setText(f"<b>Signed in.</b> PhotoFlow can get photos for {who} now.")

        # Failed box
        self._failed_box.setVisible(is_failed)
        if is_failed:
            if "rejected" in self._failure_reason:
                self._failed_banner.setText(
                    "<b>Apple stopped accepting codes for now; try again in a few minutes.</b>"
                )
                self._failed_detail.setText(
                    "Apple rejected the code three times. Wait a few minutes, "
                    "or get a fresh code from Settings on your Apple device."
                )
            elif (
                self._failure_reason in ("auth_failed", "auth_no_password")
                or "password" in self._failure_reason.lower()
                or "password" in self._failure_message.lower()
            ):
                self._failed_banner.setText(
                    "<b>That password didn't work.</b> Check your Apple ID password and try again."
                )
                self._failed_detail.setText(
                    "PhotoFlow does not store the password."
                )
            else:
                self._failed_banner.setText("<b>Sign-in was not successful.</b>")
                self._failed_detail.setText(
                    "Check your Apple ID and password and try again."
                )

        # Digit styling
        if is_checking:
            self._digit_input.set_dimmed(True)
        elif is_wrong:
            self._digit_input.set_dimmed(False)
            self._digit_input.set_status("bad")
            self._digit_input.clear()
        else:
            self._digit_input.set_dimmed(False)
            self._digit_input.set_status(None)

        # Buttons
        self._cancel_button.setVisible(not is_signed)
        self._cancel_button.setEnabled(not is_checking)

        if is_pwd:
            self._action_button.setText("Continue")
            self._action_button.setEnabled(bool(self._pwd_field.text()))
            self._pwd_field.setFocus()
        elif is_checking:
            self._action_button.setText("Continue")
            self._action_button.setEnabled(False)
        elif is_signed:
            self._action_button.setText("Done")
            self._action_button.setEnabled(True)
            self._action_button.setFocus()
        elif is_failed:
            self._action_button.setText("Try again")
            self._action_button.setEnabled(True)
            self._action_button.setFocus()
        else:
            self._action_button.setText("Continue")
            self._action_button.setEnabled(len(self._digit_input.text()) == 6)
            if self._digit_input.boxes:
                self._digit_input.boxes[0].setFocus()

    def _toggle_show_password(self) -> None:
        if self._pwd_field.echoMode() == QLineEdit.EchoMode.Password:
            self._pwd_field.setEchoMode(QLineEdit.EchoMode.Normal)
            self._show_button.setText("Hide")
        else:
            self._pwd_field.setEchoMode(QLineEdit.EchoMode.Password)
            self._show_button.setText("Show")

    def _on_password_changed(self, text: str) -> None:
        if self._state == SignInState.PASSWORD:
            self._action_button.setEnabled(bool(text))

    def _on_digit_changed(self, text: str) -> None:
        if self._state in (SignInState.CODE, SignInState.WRONG_CODE):
            self._action_button.setEnabled(len(text) == 6)

    def _on_digit_submitted(self, _text: str) -> None:
        if self._state in (SignInState.CODE, SignInState.WRONG_CODE):
            self._submit_code()

    def _on_action_clicked(self) -> None:
        if self._state == SignInState.PASSWORD:
            self._submit_password()
        elif self._state in (SignInState.CODE, SignInState.WRONG_CODE):
            self._submit_code()
        elif self._state == SignInState.SIGNED_IN:
            self.accept()
        elif self._state == SignInState.FAILED:
            self._on_retry()

    def _submit_password(self) -> None:
        password = self._pwd_field.text()
        if not password:
            return
        self._pwd_field.clear()
        self._request.resolve(password)
        if not self.isVisible():
            return
        if self.parent() is not None:
            self.set_state(SignInState.CHECKING)
        else:
            self.accept()

    def _submit_code(self) -> None:
        code = self._digit_input.text().strip()
        if len(code) != 6 or not code.isdigit():
            return
        self._digit_input.clear()
        self._request.resolve(code)
        if self.parent() is not None and self.isVisible():
            self.set_state(SignInState.CHECKING)
        else:
            self.accept()


class TwoFactorDialog(SignInSheet):
    "Collects the code Apple just sent to the user's device."

    def __init__(self, request: PromptRequest, parent=None) -> None:
        super().__init__(request, parent=parent, initial_state=SignInState.CODE)

    @property
    def _field(self) -> SixDigitInput:
        return self._digit_input

    def _submit(self) -> None:
        self._submit_code()


class PasswordDialog(SignInSheet):
    """Collects an iCloud password when a stored session is not enough."""

    def __init__(self, request: PromptRequest, parent=None) -> None:
        super().__init__(request, parent=parent, initial_state=SignInState.PASSWORD)

    @property
    def _field(self) -> QLineEdit:
        return self._pwd_field

    def _submit(self) -> None:
        self._submit_password()


def dialog_for(request: PromptRequest, parent=None) -> QDialog:
    """Pick the dialog for a request. The bridge's dialog factory."""
    if request.kind == PromptKind.CODE:
        dlg = TwoFactorDialog(request, parent)
    elif request.kind == PromptKind.PASSWORD:
        dlg = PasswordDialog(request, parent)
    else:
        raise ValueError(f"no dialog for prompt kind {request.kind!r}")
    if parent is not None and hasattr(parent, "controller"):
        from photoflow.gui.engine import Job, JobKind

        dlg.retry_requested.connect(
            lambda acct: parent.controller.submit(Job(JobKind.AUTH, acct))
        )
    return dlg


#: What `main_window.doing_words` says for the jobs that stop after the photo they are on (`JobKind.STOPPABLE`).
STOPS_AFTER_THE_PHOTO = ("getting photos", "making your photo book folder", "reorganizing your folders")


def _what_happens_next(doing: str) -> str:
    """The true next step: a stoppable job finishes its photo and stops; any other finishes what it is doing."""
    return "the photo it is on" if doing in STOPS_AFTER_THE_PHOTO else "what it is doing"


def confirm_close(parent, doing: str) -> bool:
    """Ask whether to close while PhotoFlow is busy. `doing` is the work in a person's words. True to close."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Close PhotoFlow?")
    box.setText(f"PhotoFlow is still {doing}.")
    box.setInformativeText(f"Close anyway? It will finish {_what_happens_next(doing)} first.")
    close = box.addButton("Close", QMessageBox.ButtonRole.AcceptRole)
    keep = box.addButton("Keep working", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(keep)
    box.exec()
    return box.clickedButton() is close


def report_close_timeout(parent, doing: str) -> None:
    """Tell the person PhotoFlow could not close yet and the window is staying open."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle("PhotoFlow is still working")
    box.setText(f"PhotoFlow is still {doing}, so it can't close just yet.")
    box.setInformativeText(f"It is finishing {_what_happens_next(doing)}. Try closing again in a little while.")
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    box.exec()
