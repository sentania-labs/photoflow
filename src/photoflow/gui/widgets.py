"""Small reusable widgets: the log tail view and the per-account row.

Nothing here talks to the engine. Widgets render state and emit intent; the
tab wires them to the controller. That split is what keeps the widgets
constructible in a test with no engine and no config behind them.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from photoflow.gui.sinks import LogTail

__all__ = ["LogView", "AccountRow", "SessionState", "busy_note", "offer", "show_note"]


class SessionState:
    """What the launch health check found, as something displayable.

    "Not checked" and "checking" are separate from "checked and unhealthy" on
    purpose. Collapsing them would show a red mark against a perfectly good
    account for the second or two before its check comes back, and the
    self-test screenshot would claim a check was running when none was.
    """

    UNKNOWN = "unknown"
    CHECKING = "checking"
    OK = "ok"
    NEEDS_SIGN_IN = "needs-sign-in"
    ERROR = "error"

    _LABELS = {
        UNKNOWN: ("Not checked", "#666666"),
        CHECKING: ("Checking...", "#666666"),
        OK: ("Session OK", "#1a7f37"),
        NEEDS_SIGN_IN: ("Sign-in needed", "#9a6700"),
        ERROR: ("Not usable", "#b3261e"),
    }

    @classmethod
    def describe(cls, state: str) -> tuple[str, str]:
        return cls._LABELS.get(state, cls._LABELS[cls.UNKNOWN])


class LogView(QWidget):
    """A bounded, read-only view of recent run output.

    Backed by `LogTail`, so the widget cannot grow without limit no matter
    how long photoflow runs or how chatty a full-inventory enumeration is.
    The whole history lives in the audit trail on disk; this is a tail of it
    and says so when it has dropped lines.
    """

    def __init__(self, capacity: int = 500, parent=None) -> None:
        super().__init__(parent)
        self._tail = LogTail(capacity=capacity)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        header.addWidget(QLabel("<b>Recent activity</b>"))
        header.addStretch(1)
        self._note = QLabel("")
        self._note.setStyleSheet("color: #666666;")
        header.addWidget(self._note)
        layout.addLayout(header)

        self._view = QPlainTextEdit()
        self._view.setReadOnly(True)
        self._view.setMaximumBlockCount(capacity)
        self._view.setFont(QFont("Consolas" if _is_windows() else "monospace"))
        self._view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout.addWidget(self._view)

    def append(self, line: str) -> None:
        self._tail.append(line)
        self._view.appendPlainText(line)
        dropped = self._tail.dropped
        if dropped:
            self._note.setText(
                f"showing the last {self._tail.capacity} lines "
                f"({dropped} older lines are in the audit log)"
            )

    def lines(self) -> tuple[str, ...]:
        return self._tail.lines()

    def clear(self) -> None:
        self._tail.clear()
        self._view.clear()
        self._note.setText("")


class AccountRow(QFrame):
    """One configured account: its session health and its two buttons."""

    sign_in_requested = Signal(str)
    run_requested = Signal(str)

    def __init__(self, account_name: str, apple_id: str, parent=None) -> None:
        super().__init__(parent)
        self.account_name = account_name
        self.setFrameShape(QFrame.Shape.StyledPanel)

        layout = QHBoxLayout(self)

        identity = QVBoxLayout()
        name = QLabel(f"<b>{account_name}</b>")
        identity.addWidget(name)
        identity.addWidget(QLabel(apple_id))
        layout.addLayout(identity)

        layout.addStretch(1)

        self._status = QLabel()
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._status)

        self._sign_in = QPushButton("Sign in")
        self._sign_in.clicked.connect(lambda: self.sign_in_requested.emit(account_name))
        layout.addWidget(self._sign_in)

        self._run = QPushButton("Run")
        self._run.clicked.connect(lambda: self.run_requested.emit(account_name))
        layout.addWidget(self._run)

        self.set_state(SessionState.UNKNOWN)

    def set_state(self, state: str) -> None:
        self.state = state
        text, color = SessionState.describe(state)
        self._status.setText(text)
        self._status.setStyleSheet(f"color: {color};")

    def set_enabled(self, enabled: bool) -> None:
        'Disabled while any run is going, because runs are serialized.'
        self._sign_in.setEnabled(enabled)
        self._run.setEnabled(enabled)


def _is_windows() -> bool:
    import sys

    return sys.platform.startswith("win")


def offer(control, allowed: bool, why: str = "") -> None:
    """Enable `control` when `allowed`; otherwise grey it and say `why` where its tip was.

    A greyed button always says why the documented contract: the reason, in plain
    words, replaces the button's usual tip for as long as it is grey, and
    the usual tip comes back with the button. With no `why` the usual tip
    stays. `control` is anything with `setEnabled` and a tool tip.
    """
    usual = control.property("usual_tip")
    if usual is None:
        usual = control.toolTip()
        control.setProperty("usual_tip", usual)
    control.setEnabled(bool(allowed))
    control.setToolTip(usual if allowed or not why else why)


def busy_note() -> QLabel:
    """The one muted line a page keeps for "what is going on", shown only while one of its buttons is grey because of it."""
    note = QLabel("")
    note.setStyleSheet("color: #666666;")
    note.setWordWrap(True)
    note.setVisible(False)
    return note


def show_note(note: QLabel, text: str) -> None:
    note.setText(text)
    note.setVisible(bool(text))
