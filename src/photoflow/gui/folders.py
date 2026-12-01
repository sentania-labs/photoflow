"""Folder helpers shared by Settings and the first run: the path rules, the picker row and the move preview.

The Settings page itself lives in `photoflow.gui.settings`. What stays here is
what two screens use: `validate_path` (the one rule set for a chosen folder),
`PickerRow` (the first run's folder row) and the preview shown before new
photos are sent to a different folder.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

__all__ = ["MoveLibraryDialog", "PickerRow", "validate_path"]


def _real_form(path: Path) -> str:
    text = path.as_posix()
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(text))
    return resolved.as_posix().casefold()


def _is_nested(one: Path, other: Path) -> bool:
    a = _real_form(one).rstrip("/") + "/"
    b = _real_form(other).rstrip("/") + "/"
    return a == b or a.startswith(b) or b.startswith(a)


def _is_inside(inner: Path, outer: Path) -> bool:
    """`inner` is `outer` or sits somewhere under it."""
    a = _real_form(inner).rstrip("/") + "/"
    b = _real_form(outer).rstrip("/") + "/"
    return a.startswith(b)


def _is_repo(path: Path) -> bool:
    curr = path
    for _ in range(50):
        if (curr / ".git").exists():
            return True
        if curr == curr.parent:
            break
        curr = curr.parent
    return False


def _is_writable(path: Path) -> bool:
    curr = path
    while not curr.exists() and curr != curr.parent:
        curr = curr.parent
    if not curr.exists():
        return False
    return os.access(curr, os.W_OK)


def _free_space_str(path: Path) -> str:
    curr = path
    while not curr.exists() and curr != curr.parent:
        curr = curr.parent
    if not curr.exists():
        return ""
    try:
        usage = shutil.disk_usage(curr)
        free_bytes = usage.free
        if free_bytes >= 1024**4:
            return f"{free_bytes / (1024**4):.1f} TB free"
        if free_bytes >= 1024**3:
            return f"{free_bytes / (1024**3):.1f} GB free"
        return f"{free_bytes / (1024**2):.1f} MB free"
    except OSError:
        return ""


def validate_path(name: str, path_str: str, other_paths: dict[str, str], labels: dict[str, str] | None = None) -> str | None:
    """Validate a folder path against PhotoFlow rules. Returns error string or None.

    `name` and the keys of `other_paths` pick the rule. With `labels` (a noun
    phrase for each, such as "your photos folder") the sentence is written for
    the settings page; without them it keeps the first run's wording, which
    says "Library" and "Downloads".
    """
    def shown(key: str) -> str:
        return (labels or {}).get(key, key)

    def cap(text: str) -> str:
        return text[:1].upper() + text[1:]

    cleaned = path_str.strip()
    if not cleaned:
        return f"{cap(shown(name))} can't be empty." if labels else f"{name} folder cannot be empty."

    path = Path(cleaned)

    if _is_repo(path):
        return f"{cap(shown(name))} can't be inside a code repository." if labels else f"{name} can't be inside a code repository."

    if not _is_writable(path):
        return f"{cap(shown(name))} isn't writable." if labels else f"{name} folder is not writable."

    for other_name, other_str in other_paths.items():
        if not other_str.strip():
            continue
        other = Path(other_str.strip())
        if _is_nested(path, other):
            # Say what is true for this row: this folder inside the other, or the other inside it.
            if _is_inside(path, other) and _is_inside(other, path):
                if labels:
                    return f"{cap(shown(name))} and {shown(other_name)} can't be the same folder."
                return f"{name} and {other_name} can't be the same folder."
            if _is_inside(path, other):
                if labels:
                    return f"{cap(shown(name))} can't be inside {shown(other_name)}."
                if name == "Downloads" and other_name == "Library":
                    default_downloads = (other.parent / "Downloads").as_posix()
                    return f"Downloads can't be inside the Library folder. Default: {default_downloads}"
                return f"{name} can't be inside the {other_name} folder."
            if labels:
                return (
                    f"{cap(shown(other_name))} can't be inside {shown(name)}; "
                    f"move it out, or choose another folder for {shown(name)}."
                )
            return f"{other_name} can't be inside the {name} folder; move {other_name} out, or choose another {name} folder."

    return None


class PickerRow(QWidget):
    """A row with label, subtitle, line edit, browse and action buttons, and hint."""

    text_changed = Signal(str)

    def __init__(
        self,
        title: str,
        subtitle: str,
        initial_value: str,
        action_button_text: str = "Open",
        action_callback: Callable[[], None] | None = None,
        parent: QWidget | None = None,
        *,
        file_picker: bool = False,
    ) -> None:
        super().__init__(parent)
        self._file_picker = file_picker
        self.title = title
        self.initial_value = initial_value
        self._action_callback = action_callback

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 4, 0, 4)
        outer.setSpacing(4)

        row = QHBoxLayout()
        row.setSpacing(8)

        # Label column
        label_col = QWidget()
        label_col.setMinimumWidth(110)
        label_col.setMaximumWidth(160)
        label_layout = QVBoxLayout(label_col)
        label_layout.setContentsMargins(0, 0, 0, 0)
        label_layout.setSpacing(1)

        title_lbl = QLabel(title)
        title_lbl.setProperty("lattice", "label")
        title_lbl.setStyleSheet("font-weight: 600; font-size: 13px;")
        label_layout.addWidget(title_lbl)

        sub_lbl = QLabel(subtitle)
        sub_lbl.setProperty("lattice", "muted")
        sub_lbl.setStyleSheet("font-size: 11.5px;")
        sub_lbl.setWordWrap(True)
        label_layout.addWidget(sub_lbl)
        row.addWidget(label_col)

        # Line edit
        self.input = QLineEdit(initial_value)
        self.input.setProperty("lattice", "code")
        self.input.setFont(QFont("Consolas", 10))
        self.input.textChanged.connect(self._on_text_changed)
        row.addWidget(self.input, stretch=1)

        # Browse button
        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self._on_browse)
        row.addWidget(self.browse_btn)

        # Secondary action button (Open or Default)
        self.action_btn = QPushButton(action_button_text)
        self.action_btn.setProperty("variant", "ghost")
        if action_callback:
            self.action_btn.clicked.connect(action_callback)
        row.addWidget(self.action_btn)

        outer.addLayout(row)

        # Inline hint row
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        self.hint = QLabel("")
        self.hint.setProperty("lattice", "hint")
        self.hint.setWordWrap(True)
        hint_row.addWidget(self.hint)
        outer.addLayout(hint_row)

    def _on_text_changed(self, text: str) -> None:
        self.text_changed.emit(text)

    def _on_browse(self) -> None:
        current = self.input.text().strip() or str(Path.home())
        if self._file_picker:
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "Choose catalog",
                current,
                "SQLite databases (*.sqlite *.db);;All files (*)",
                options=QFileDialog.Option.DontConfirmOverwrite,
            )
        else:
            chosen = QFileDialog.getExistingDirectory(self, f"Choose {self.title} folder", current)
        if chosen:
            self.input.setText(chosen)

    def set_error(self, message: str) -> None:
        self.input.setProperty("status", "bad")
        self.hint.setProperty("status", "bad")
        self.hint.setText(message)
        self._repolish()

    def set_hint(self, message: str) -> None:
        self.input.setProperty("status", None)
        self.hint.setProperty("status", None)
        self.hint.setText(message)
        self._repolish()

    def _repolish(self) -> None:
        self.input.style().unpolish(self.input)
        self.input.style().polish(self.input)
        self.hint.style().unpolish(self.hint)
        self.hint.style().polish(self.hint)


class MoveLibraryDialog(QDialog):
    """Confirmation when moving an established library folder."""

    def __init__(self, old_path: str, new_path: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Use a different folder for new photos")
        self.setFixedWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)

        title = QLabel("Use a different folder for new photos")
        title.setProperty("lattice", "subhead")
        title.setStyleSheet("font-weight: 600; font-size: 15px;")
        layout.addWidget(title)

        body = QLabel(
            f"New photos will go to:\n\n"
            f"  {new_path}\n\n"
            f"Photos already in your photos folder stay where they are:\n\n"
            f"  {old_path}\n\n"
            f"PhotoFlow still knows about every photo it already has, and nothing is moved."
        )
        body.setProperty("lattice", "body")
        body.setWordWrap(True)
        layout.addWidget(body)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setProperty("variant", "ghost")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        continue_btn = QPushButton("Use this folder")
        continue_btn.setProperty("variant", "primary")
        continue_btn.clicked.connect(self.accept)
        btn_row.addWidget(continue_btn)

        layout.addLayout(btn_row)
