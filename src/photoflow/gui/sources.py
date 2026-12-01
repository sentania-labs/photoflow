"""Settings, "Whose photos": the people whose iCloud photos PhotoFlow gets, and the folders it copies from.

One card on the Settings page: a row per person (signed in or not, Sign in,
Remove), a row per folder, and two quiet links underneath, "Add someone's
photos" and "Add a folder". Each person's sign-in stays on this computer;
folders are copied from, never moved, and remembered so a second look skips
what is already there. Every change saves the moment it is made.
"""

from __future__ import annotations

import re
import shutil
import contextlib
import sqlite3
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from photoflow.catalog import Catalog
from photoflow.cli import AccountRef, Config, ConfigError, LocalSourceRef
from photoflow.exit_codes import RunStatus
from photoflow.gui.cards import Card, ElidedLabel, avatar, link_button, muted, pill, set_pill, title_label
from photoflow.gui.config_writer import plain_config_error, write_config_file
from photoflow.gui.engine import Job, JobKind
from photoflow.gui.home import mask_apple_id
from photoflow.gui import names
from photoflow.gui import collisions
from photoflow.gui.widgets import LogView, SessionState, busy_note, offer, show_note
from photoflow.runtime import working_folder
from photoflow.status import account_status, format_last_run

if TYPE_CHECKING:
    from photoflow.gui.main_window import MainWindow

__all__ = ["AccountSourceRow", "LocalSourceRow", "SourcesTab", "StatusDot", "account_entry_error"]

_SAFE_NAME_RE = re.compile(r"^(?!\.+$)[A-Za-z0-9_.-]+$")


def account_entry_error(name: str, apple_id: str, taken_names: set[str]) -> str | None:
    """Why a nickname and Apple ID pair cannot be added, or None. One rule set for the dialog and the first run."""
    if not name:
        return "Account name cannot be empty."
    if not _SAFE_NAME_RE.match(name):
        return "Name may only contain letters, digits, '.', '_' and '-'."
    if name.casefold() in taken_names:
        return f"The name {name!r} is already in use."
    if not apple_id or "@" not in apple_id:
        return "Please enter a valid Apple ID email address."
    return None


class StatusDot(QWidget):
    """Small 10px circular status dot (green ok, amber warn, red bad, gray unknown)."""

    def __init__(self, status: str = "ok", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(14, 14)
        self._status = status

    def set_status(self, status: str) -> None:
        self._status = status
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        colors = {
            "ok": QColor("#1a7f4b"),
            "warn": QColor("#d97706"),
            "bad": QColor("#dc2626"),
            "checking": QColor("#9ca3af"),
            "unknown": QColor("#9ca3af"),
        }
        color = colors.get(self._status, colors["ok"])
        painter.setBrush(color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(2, 2, 10, 10)


class AddICloudAccountDialog(QDialog):
    """Two-field dialog to add an iCloud account."""

    def __init__(self, taken_names: set[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add someone's photos")
        self.setFixedWidth(440)
        self._taken_names = taken_names

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        title = QLabel("Add someone's photos")
        title.setProperty("lattice", "subhead")
        title.setStyleSheet("font-weight: 600; font-size: 15px;")
        layout.addWidget(title)

        desc = QLabel("Enter their name and the Apple ID their iCloud photos belong to. PhotoFlow asks them to sign in next.")
        desc.setProperty("lattice", "muted")
        desc.setStyleSheet("font-size: 12px;")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        # Name
        layout.addWidget(QLabel("Name"))
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g. Nora")
        layout.addWidget(self.name_input)

        # Apple ID
        layout.addWidget(QLabel("Apple ID email"))
        self.apple_id_input = QLineEdit()
        self.apple_id_input.setPlaceholderText("e.g. name@icloud.com")
        layout.addWidget(self.apple_id_input)

        self.error_label = QLabel("")
        self.error_label.setProperty("lattice", "hint")
        self.error_label.setProperty("status", "bad")
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setProperty("variant", "ghost")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        add_btn = QPushButton("Add and sign in")
        add_btn.setProperty("variant", "primary")
        add_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(add_btn)

        layout.addLayout(btn_row)

    def _on_submit(self) -> None:
        name = self.name_input.text().strip()
        apple_id = self.apple_id_input.text().strip()

        error = account_entry_error(name, apple_id, self._taken_names)
        if error:
            self.error_label.setText(error)
            return

        self.accept()


class AddFolderDialog(QDialog):
    """Dialog to add a local folder source."""

    def __init__(self, taken_names: set[str], other_paths: list[Path], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add a folder")
        self.setFixedWidth(480)
        self._taken_names = taken_names
        self._other_paths = other_paths

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        title = QLabel("Add a folder on this computer")
        title.setProperty("lattice", "subhead")
        title.setStyleSheet("font-weight: 600; font-size: 15px;")
        layout.addWidget(title)

        desc = QLabel("PhotoFlow copies new photos from this folder into your photos folder. The originals stay where they are.")
        desc.setProperty("lattice", "muted")
        desc.setStyleSheet("font-size: 12px;")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        layout.addWidget(QLabel("Name"))
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g. Camera-card")
        layout.addWidget(self.name_input)

        layout.addWidget(QLabel("Folder"))
        path_row = QHBoxLayout()
        self.path_input = QLineEdit()
        path_row.addWidget(self.path_input, stretch=1)

        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self._on_browse)
        path_row.addWidget(browse_btn)
        layout.addLayout(path_row)

        self.error_label = QLabel("")
        self.error_label.setProperty("lattice", "hint")
        self.error_label.setProperty("status", "bad")
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setProperty("variant", "ghost")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        add_btn = QPushButton("Add folder")
        add_btn.setProperty("variant", "primary")
        add_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(add_btn)

        layout.addLayout(btn_row)

    def _on_browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Choose folder", str(Path.home()))
        if chosen:
            self.path_input.setText(chosen)
            if not self.name_input.text().strip():
                suggested = re.sub(r"[^A-Za-z0-9_.-]+", "-", Path(chosen).name).strip("-")
                self.name_input.setText(suggested if suggested.strip(".") else "Camera")

    def _on_submit(self) -> None:
        name = self.name_input.text().strip()
        path_str = self.path_input.text().strip()

        if not name:
            self.error_label.setText("Name cannot be empty.")
            return
        if not _SAFE_NAME_RE.match(name):
            self.error_label.setText("Name may only contain letters, digits, '.', '_' and '-'.")
            return
        if name.casefold() in self._taken_names:
            self.error_label.setText(f"The name {name!r} is already in use.")
            return
        if not path_str:
            self.error_label.setText("Choose a folder.")
            return

        folder = Path(path_str)
        if not folder.exists():
            self.error_label.setText("That folder does not exist.")
            return

        for other in self._other_paths:
            try:
                a = folder.resolve().as_posix().casefold() + "/"
                b = other.resolve().as_posix().casefold() + "/"
                if a == b or a.startswith(b) or b.startswith(a):
                    self.error_label.setText("That folder can't be inside your photos folder or the waiting folder.")
                    return
            except OSError:
                pass

        self.accept()




def _confirm(parent: QWidget | None, title: str, text: str, yes: str, no: str) -> bool:
    """Ask a short question with the two answers named; True when the person picked `yes`."""
    box = QMessageBox(QMessageBox.Icon.Question, title, text, parent=parent)
    accept = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole)
    box.addButton(no, QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(box.buttons()[-1])
    box.exec()
    return box.clickedButton() is accept


class AccountSourceRow(QWidget):
    """One person: a coloured initial, their name and masked Apple ID, whether they are signed in, and the buttons."""

    sign_in_requested = Signal(str)
    run_requested = Signal(str)
    remove_requested = Signal(str)
    rename_requested = Signal(str)

    def __init__(
        self,
        account_name: str,
        apple_id: str,
        status_text: str = "",
        status_kind: str = "ok",
        parent: QWidget | None = None,
        *,
        index: int = 0,
    ) -> None:
        super().__init__(parent)
        self.account_name = account_name
        self.apple_id = apple_id

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)

        shown = names.person_name(account_name)
        self.avatar = avatar(shown, index)
        layout.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignVCenter)

        name_col = QVBoxLayout()
        name_col.setSpacing(2)
        self.name_lbl = title_label(shown)
        name_col.addWidget(self.name_lbl)
        self.id_lbl = ElidedLabel(mask_apple_id(apple_id))
        self.id_lbl.setProperty("lattice", "muted")
        self.id_lbl.setStyleSheet("font-size: 11.5px;")
        name_col.addWidget(self.id_lbl)
        layout.addLayout(name_col, 1)

        self.status_lbl = pill(status_text, status_kind)
        layout.addWidget(self.status_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.sign_in_btn = QPushButton("Sign in")
        self.sign_in_btn.clicked.connect(lambda: self.sign_in_requested.emit(self.account_name))
        layout.addWidget(self.sign_in_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.rename_btn = link_button("Rename")
        self.rename_btn.clicked.connect(lambda: self.rename_requested.emit(self.account_name))
        layout.addWidget(self.rename_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.remove_btn = link_button("Remove")
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self.account_name))
        layout.addWidget(self.remove_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._sign_in = self.sign_in_btn
        self._status = self.status_lbl
        self._show(status_text, status_kind)

    def _show(self, text: str, kind: str) -> None:
        set_pill(self.status_lbl, text, kind)
        self.sign_in_btn.setVisible(kind in ("warn", "bad"))

    def set_state(self, state: str) -> None:
        """Show what the last check found."""
        if state == SessionState.OK:
            self._show("Signed in", "ok")
        elif state == SessionState.NEEDS_SIGN_IN:
            self._show("Needs to sign in", "warn")
        elif state == SessionState.CHECKING:
            self._show("Checking...", "")
        else:
            self._show("Could not check", "bad")

    def set_enabled(self, enabled: bool, why: str = "", *, sign_in_why: str | None = None) -> None:
        """Offer Remove and Sign in, or grey them and say why in the tip. `sign_in_why` is Sign in's own reason when it differs."""
        sign_in = why if sign_in_why is None else sign_in_why
        offer(self.sign_in_btn, enabled if sign_in_why is None else not sign_in, sign_in)
        offer(self.remove_btn, enabled, why)
        # Renaming changes only what the window shows, so it is fine while PhotoFlow is busy.
        self.rename_btn.setEnabled(True)


class LocalSourceRow(QWidget):
    """One folder on this computer that PhotoFlow copies photos from."""

    remove_requested = Signal(str)

    def __init__(self, source_name: str, path: str, status_text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.source_name = source_name
        self.path = path

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)

        icon = QLabel("\U0001F4C1")
        icon.setFixedSize(32, 32)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet("font-size: 16px; border-radius: 16px; background: palette(midlight);")
        layout.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)

        name_col = QVBoxLayout()
        name_col.setSpacing(2)
        name_col.addWidget(title_label(source_name))
        self.path_lbl = ElidedLabel(path)
        self.path_lbl.setProperty("lattice", "muted")
        self.path_lbl.setStyleSheet("font-size: 11.5px;")
        name_col.addWidget(self.path_lbl)
        layout.addLayout(name_col, 1)

        self.status_lbl = muted(status_text, size=12)
        self.status_lbl.setWordWrap(False)
        layout.addWidget(self.status_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.remove_btn = link_button("Remove")
        self.remove_btn.clicked.connect(lambda: self.remove_requested.emit(self.source_name))
        layout.addWidget(self.remove_btn, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_enabled(self, enabled: bool, why: str = "") -> None:
        offer(self.remove_btn, enabled, why)


class SourcesTab(QWidget):
    """"Whose photos": one card of people and folders, with the two ways to add more."""

    navigate = Signal(str)

    def __init__(self, controller: object | None, config: Config | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._config = config
        self._main_window: MainWindow | None = None
        self._rows: dict[str, AccountSourceRow] = {}
        self._local_rows: dict[str, LocalSourceRow] = {}
        self._session_cache: dict[str, tuple[str, str]] = {}

        # Kept so the engine's signals and the older callers still find what they look for.
        self._last_run = QLabel("")
        self._last_run.hide()
        self.log = LogView()
        self.log.hide()
        self._run_all = QPushButton("Run all")
        self._run_all.clicked.connect(self._on_run_all)
        self._recheck = QPushButton("Re-check sessions")
        self._recheck.clicked.connect(self.check_sessions)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.card = Card()
        self.accounts_card = self.card
        self.locals_card = self.card
        outer.addWidget(self.card)

        self.no_config_label = muted("Set up PhotoFlow above first, then add the people whose photos you want.", size=12.5)
        outer.addWidget(self.no_config_label)
        #: What is going on, when the buttons here are grey because of it. Hidden otherwise.
        self.busy_note = busy_note()
        outer.addWidget(self.busy_note)

        # No status read here: SettingsPage calls `reconfigure` right after
        # building this tab, and that one reads it. Reading in both made the
        # window constructor run the catalog queries twice.
        self._render_sources()
        self._sync_buttons()

        if controller is not None:
            if hasattr(controller, "job_started"):
                controller.job_started.connect(self._on_job_started)
            if hasattr(controller, "job_finished"):
                controller.job_finished.connect(self._on_job_finished)
            if hasattr(controller, "idle_changed"):
                controller.idle_changed.connect(self._on_idle_changed)
            if hasattr(controller, "work_changed"):
                controller.work_changed.connect(self._sync_buttons)
            if hasattr(controller, "line_logged"):
                controller.line_logged.connect(self.log.append)

    def set_main_window(self, win: MainWindow) -> None:
        self._main_window = win

    def reconfigure(self, config: Config) -> None:
        self._config = config
        self._render_sources()
        self.refresh_status()
        self._sync_buttons()

    def request_refresh(self) -> None:
        self.refresh_status()

    def _taken_names(self) -> set[str]:
        if not self._config:
            return set()
        names = {a.name.casefold() for a in self._config.accounts}
        names.update(s.name.casefold() for s in self._config.local_sources)
        return names

    def _render_sources(self) -> None:
        self.card.clear()
        self._rows.clear()
        self._local_rows.clear()
        self.footer = QWidget()
        footer = QHBoxLayout(self.footer)
        footer.setContentsMargins(10, 6, 10, 8)
        self.add_account_btn = link_button("+ Add someone's photos")
        self.add_account_btn.clicked.connect(self._on_add_account)
        footer.addWidget(self.add_account_btn)
        footer.addStretch(1)
        self.add_folder_btn = link_button("Add a folder")
        self.add_folder_btn.setToolTip("Copy photos from a camera card or an old Pictures folder")
        self.add_folder_btn.clicked.connect(self._on_add_folder)
        footer.addWidget(self.add_folder_btn)

        if self._config:
            for idx, acc in enumerate(self._config.accounts):
                if acc.name in self._session_cache:
                    status_text, status_kind = self._session_cache[acc.name]
                else:
                    status_text, status_kind = "Checking...", ""
                row = AccountSourceRow(acc.name, acc.apple_id, status_text, status_kind, index=idx)
                row.sign_in_requested.connect(self._on_sign_in)
                row.remove_requested.connect(self._on_remove_account)
                row.rename_requested.connect(self._on_rename_account)
                self.card.add(row)
                self._rows[acc.name] = row

            for src in self._config.local_sources:
                row = LocalSourceRow(src.name, str(src.path), self._folder_status(src.name))
                row.remove_requested.connect(self._on_remove_local)
                self.card.add(row)
                self._local_rows[src.name] = row

            if not self._config.accounts and not self._config.local_sources:
                empty = muted("Nobody yet. Add someone's photos to get started.", size=12.5)
                empty.setContentsMargins(16, 14, 16, 6)
                self.card.add(empty)
        self.card.add(self.footer)

    def _folder_status(self, name: str) -> str:
        """How many photos from this folder PhotoFlow already knows, in words a person would use."""
        assert self._config is not None
        if self._config.catalog_path.exists():
            try:
                with contextlib.closing(
                    sqlite3.connect(f"{self._config.catalog_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
                ) as con:
                    row = con.execute("SELECT COUNT(*) FROM files WHERE account = ?", (name,)).fetchone()
                count = row[0] if row else 0
                if count > 0:
                    return f"{count} photos so far"
            except (sqlite3.Error, OSError):
                pass
        return "Nothing copied yet"

    def _on_add_account(self) -> None:
        if self._config is None:
            return
        busy_before = self._is_busy()
        dlg = AddICloudAccountDialog(self._taken_names(), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        started_during = not busy_before and self._is_busy()
        self.add_account(
            dlg.name_input.text().strip(),
            dlg.apple_id_input.text().strip(),
            started_during_dialog=started_during,
        )

    def add_account(self, name: str, apple_id: str, *, started_during_dialog: bool = False) -> bool:
        """Record a validated person, make their sign-in folder, and start their sign-in.

        The one add path: the dialog above and the first run's inline fields
        both land here, so a person is written and signed in the same way
        wherever they were typed. Returns False when the settings could not be saved.
        `started_during_dialog` says a task began while the add dialog was open,
        which changes only the wording of the "not saved" warning.
        """
        if self._config is None:
            return False
        session_dir = working_folder() / "sessions" / name
        new_acc = AccountRef(name=name, apple_id=apple_id, session_dir=session_dir)
        new_config = replace(self._config, accounts=(*self._config.accounts, new_acc))

        if not self._save_and_apply(new_config, started_during_dialog=started_during_dialog):
            return False

        marker = session_dir / ".photoflow_session_created"
        if not session_dir.exists():
            try:
                session_dir.mkdir(parents=True, exist_ok=True)
                marker.write_text("created by photoflow\n", encoding="utf-8")
            except OSError:
                pass

        # Trigger sign-in
        self._on_sign_in(name)
        return True

    def add_folder(self) -> None:
        """Ask for a folder on this computer and record it: the first run's "Add a folder..." lands here too."""
        self._on_add_folder()

    def _on_remove_account(self, name: str) -> None:
        if self._config is None:
            return
        target_acc = next((a for a in self._config.accounts if a.name == name), None)
        if target_acc is None:
            return
        owned = self._owned_session_dir(target_acc)
        busy_before = self._is_busy()
        if not _confirm(
            self,
            "Remove",
            f"Remove {names.possessive(names.person_name(name))} photos from PhotoFlow?\n\nPhotos already copied stay in your folders.",
            "Remove",
            "Keep",
        ):
            return

        new_accounts = [a for a in self._config.accounts if a.name != name]
        new_config = replace(self._config, accounts=tuple(new_accounts))
        def drop_session() -> None:
            self._session_cache.pop(name, None)
            if owned is not None and owned.exists():
                try:
                    shutil.rmtree(owned)
                except OSError:
                    pass

        started_during = not busy_before and self._is_busy()
        self._save_and_apply(new_config, after_save=drop_session, started_during_dialog=started_during)

    def _on_rename_account(self, key: str) -> None:
        """Ask for a new name for one person and show it everywhere. Only the shown name changes."""
        if self._config is None:
            return
        current = names.person_name(key)
        while True:
            new_name, accepted = QInputDialog.getText(self, "Rename", "What should PhotoFlow call this person?", text=current)
            if not accepted:
                return
            try:
                self.rename_person(key, new_name)
            except names.RenameError as exc:
                QMessageBox.information(self, "Rename", str(exc))
                current = new_name
                continue
            return

    def rename_person(self, key: str, new_name: str) -> str:
        """Show `key` as `new_name` on every screen. The settings and the catalog still know them by `key`."""
        shown = names.rename(self._config, key, new_name)
        if self._main_window is not None and hasattr(self._main_window, "people_renamed"):
            self._main_window.people_renamed()
        else:
            self._render_sources()
        return shown

    def _owned_session_dir(self, account: AccountRef) -> Path | None:
        """The account's sign-in folder, only if created by PhotoFlow with a verified marker file and not shared."""
        if self._config is None:
            return None
        sdir = account.session_dir
        marker = sdir / ".photoflow_session_created"
        if not marker.is_file():
            return None
        try:
            mine = sdir.resolve()
        except OSError:
            return None
        for other in self._config.accounts:
            if other.name == account.name:
                continue
            try:
                theirs = other.session_dir.resolve()
                if theirs == mine or theirs in mine.parents or mine in theirs.parents:
                    return None
            except OSError:
                continue
        return sdir

    def _on_add_folder(self) -> None:
        if self._config is None:
            return
        others = [self._config.library_root, self._config.staging_root]
        busy_before = self._is_busy()
        dlg = AddFolderDialog(self._taken_names(), others, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        name = dlg.name_input.text().strip()
        folder_path = Path(dlg.path_input.text().strip())

        new_src = LocalSourceRef(name=name, path=folder_path)
        new_locals = [*self._config.local_sources, new_src]

        new_config = replace(self._config, local_sources=tuple(new_locals))
        started_during = not busy_before and self._is_busy()
        self._save_and_apply(new_config, started_during_dialog=started_during)

    def _on_remove_local(self, name: str) -> None:
        """Take a folder off the list. Nothing is lost (the photos stay, the folder can be added back), so no question."""
        if self._config is None:
            return
        busy_before = self._is_busy()
        new_locals = [s for s in self._config.local_sources if s.name != name]

        new_config = replace(self._config, local_sources=tuple(new_locals))
        started_during = not busy_before and self._is_busy()
        self._save_and_apply(new_config, started_during_dialog=started_during)

    def _save_and_apply(
        self,
        new_config: Config,
        after_save: Callable[[], None] | None = None,
        *,
        started_during_dialog: bool = False,
    ) -> bool:
        engine = getattr(self._controller, "engine", None)
        lock = getattr(engine, "settings_lock", None)
        if self._is_writing() or (lock is not None and not lock.acquire(blocking=False)):
            doing = collisions.doing(self._controller)
            msg = (
                "PhotoFlow started working while this was open. Wait for it to finish, then try again."
                if started_during_dialog
                else f"{doing} right now. Wait for it to finish, then try again."
                if doing
                else "PhotoFlow is busy right now. Wait for it to finish, then try again."
            )
            QMessageBox.warning(
                self,
                "Not saved",
                msg,
            )
            return False
        try:
            return self._write_and_reconfigure(new_config, after_save)
        finally:
            if lock is not None:
                lock.release()

    def _write_and_reconfigure(self, new_config: Config, after_save: Callable[[], None] | None) -> bool:
        config_path = None
        if self._main_window and hasattr(self._main_window, "context"):
            config_path = getattr(self._main_window.context, "config_path", None)
        if config_path is None:
            from photoflow.runtime import default_config_path
            config_path = default_config_path()

        try:
            saved = write_config_file(Path(config_path), new_config)
        except ConfigError as exc:
            box = QMessageBox(QMessageBox.Icon.Warning, "Not saved", plain_config_error(exc), parent=self)
            box.setInformativeText("Nothing was changed.")
            box.setDetailedText(str(exc))
            box.exec()
            return False
        if self._main_window:
            self._main_window.reconfigure(saved)
        else:
            self.reconfigure(saved)
        if after_save is not None:
            after_save()
        return True

    # Engine callbacks
    def _on_sign_in(self, account_name: str) -> None:
        if self._controller and hasattr(self._controller, "submit"):
            self._controller.submit(Job(JobKind.AUTH, account_name))

    def _on_run(self, account_name: str) -> None:
        if self._controller and hasattr(self._controller, "submit"):
            self._controller.submit(Job(JobKind.DOWNLOAD, account_name))

    def _on_run_all(self) -> None:
        if self._controller and hasattr(self._controller, "submit_all"):
            self._controller.submit_all(
                [Job(JobKind.DOWNLOAD, name) for name in self._rows]
            )

    def check_sessions(self) -> None:
        for row in self._rows.values():
            row.set_state(SessionState.CHECKING)
        if self._controller and hasattr(self._controller, "submit_all"):
            self._controller.submit_all(
                [Job(JobKind.AUTH_STATUS, name) for name in self._rows]
            )

    def refresh_status(self) -> None:
        if self._config is None or not self._rows:
            self._last_run.setText("")
            return
        try:
            with Catalog(self._config.catalog_path) as catalog:
                lines = [
                    format_last_run(
                        account_status(catalog, name, timezone=self._config.period.timezone)
                    )
                    for name in self._rows
                ]
        except Exception as exc:  # noqa: BLE001
            lines = [f"Last run: unavailable (catalog could not be read: {type(exc).__name__})"]
        self._last_run.setText("\n".join(lines))

    def _on_job_started(self, job: Job) -> None:
        self._sync_buttons()

    def _on_job_finished(self, result: object) -> None:
        job = getattr(result, "job", None)
        if job is None:
            return
        if job.kind in JobKind.QUIET:
            return
        row = self._rows.get(job.account)
        if row is not None and job.kind in (JobKind.AUTH_STATUS, JobKind.AUTH):
            status = getattr(result, "status", None)
            if status in (RunStatus.OK, RunStatus.EMPTY_PERIOD):
                row.set_state(SessionState.OK)
                self._session_cache[job.account] = ("Signed in", "ok")
            elif status == RunStatus.AUTH_REQUIRED:
                row.set_state(SessionState.NEEDS_SIGN_IN)
                self._session_cache[job.account] = ("Needs to sign in", "warn")
            else:
                row.set_state(SessionState.ERROR)
                self._session_cache[job.account] = ("Could not check", "bad")
        if job.kind == JobKind.DOWNLOAD:
            self.refresh_status()

    def _on_idle_changed(self, idle: bool) -> None:
        self._sync_buttons()

    def _is_writing(self) -> bool:
        return self._controller is not None and bool(getattr(self._controller, "writing", False))

    def _is_busy(self) -> bool:
        if self._is_writing():
            return True
        engine = getattr(self._controller, "engine", None)
        lock = getattr(engine, "settings_lock", None)
        return bool(lock is not None and lock.locked())

    def _sync_buttons(self) -> None:
        has_config = self._config is not None
        self.no_config_label.setVisible(not has_config)
        self.card.setVisible(has_config)
        # Adding or removing someone changes the settings under every job, so it waits for any work that
        # writes the documented contract keeps this lock and says why). Sign in waits only for work on the same sign-in.
        why = collisions.blocked(self._controller, collisions.SETTINGS) if has_config else ""
        if has_config and not why and self._is_writing():
            why = "PhotoFlow is finishing something. This comes back when it is done."
        sign_in_why = collisions.blocked(self._controller, collisions.SIGN_IN) if has_config else ""
        enabled = has_config and not why
        offer(self.add_account_btn, enabled, why)
        offer(self.add_folder_btn, enabled, why)
        for row in self._rows.values():
            row.set_enabled(enabled, why, sign_in_why=sign_in_why if has_config else None)
        for row in self._local_rows.values():
            row.set_enabled(enabled, why)
        show_note(self.busy_note, why)
