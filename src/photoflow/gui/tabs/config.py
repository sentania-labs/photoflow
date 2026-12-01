"""The setup banner at the top of Settings, shown only while no settings are loaded.

With no settings file, or one that cannot be read, the folder choices on the
page are the starting point and this banner turns them into a settings file:
"Set up PhotoFlow", or "Back up settings and set up fresh" when a broken file
is in the way. Once settings load the banner goes away.
"""

from __future__ import annotations

import datetime
import os
import tempfile
import zoneinfo
from pathlib import Path

from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from photoflow.cli import Config, ConfigError, PeriodConfig
from photoflow.period import SCHEDULED_DEFAULT
from photoflow.gui.config_writer import write_config_file
from photoflow.runtime import describe_config_path

__all__ = ["SetupBanner", "detect_system_timezone"]


def detect_system_timezone() -> str | None:
    tz_env = os.environ.get("TZ")
    if tz_env:
        try:
            zoneinfo.ZoneInfo(tz_env)
            return tz_env
        except (KeyError, ValueError):
            pass

    # 1. Try tzlocal (supports POSIX, Windows, macOS, and TZ env)
    try:
        import tzlocal

        name = tzlocal.get_localzone_name()
        if name:
            try:
                zoneinfo.ZoneInfo(name)
                return name
            except (KeyError, ValueError):
                pass
    except (ImportError, AttributeError, OSError, ValueError):
        pass

    # 3. Try /etc/localtime symlink on Linux/Unix
    try:
        localtime_target = Path("/etc/localtime").resolve()
        parts = localtime_target.parts
        if "zoneinfo" in parts:
            idx = parts.index("zoneinfo")
            candidate = "/".join(parts[idx + 1 :])
            try:
                zoneinfo.ZoneInfo(candidate)
                return candidate
            except (KeyError, ValueError):
                pass
    except (OSError, ValueError):
        pass

    # 4. Try datetime astimezone key if available
    try:
        tz = datetime.datetime.now().astimezone().tzinfo
        tz_name = getattr(tz, "key", None)
        if tz_name:
            try:
                zoneinfo.ZoneInfo(tz_name)
                return tz_name
            except (KeyError, ValueError):
                pass
    except (AttributeError, OSError, ValueError):
        pass

    return None


def _system_timezone(parent=None) -> str | None:
    detected = detect_system_timezone()
    if detected is not None:
        return detected

    try:
        zones = sorted(zoneinfo.available_timezones())
        if not zones:
            zones = ["UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "Europe/London"]
        default_idx = zones.index("America/Chicago") if "America/Chicago" in zones else 0
        item, ok = QInputDialog.getItem(
            parent,
            "Select Time Zone",
            "Could not detect your local time zone automatically.\nPlease choose your time zone:",
            zones,
            default_idx,
            False,
        )
        if ok and item:
            return item
    except (RuntimeError, ValueError):
        pass

    return None


def _plain_reason(error: str | None) -> str | None:
    if not error:
        return None
    err_lower = error.lower()
    if "differ only in capital letters" in err_lower:
        return "two account or folder names differ only in capital letters"
    if "must not be only dots" in err_lower or "only dots" in err_lower:
        return "a name cannot be made only of dots"
    if "config is missing the [paths] table" in err_lower:
        return "a required folder setting is missing"
    if err_lower.startswith("could not read config") and ("(at line " in err_lower or "(at end of document)" in err_lower):
        return "the file contains invalid TOML"
    return None


class SetupBanner(QFrame):
    """Offers to write the first settings file from the folders chosen on the page."""

    def __init__(self, hub, parent=None) -> None:
        super().__init__(parent)
        self._hub = hub
        self.setProperty("lattice", "card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setStyleSheet("font-size: 13px; font-weight: 500;")
        layout.addWidget(self._status)

        details_row = QHBoxLayout()
        self._toggle_details_btn = QPushButton("Show technical details")
        self._toggle_details_btn.setProperty("variant", "ghost")
        self._toggle_details_btn.clicked.connect(self._on_toggle_details)
        details_row.addWidget(self._toggle_details_btn)
        details_row.addStretch(1)
        layout.addLayout(details_row)

        self._details_container = QFrame()
        details_layout = QVBoxLayout(self._details_container)
        details_layout.setContentsMargins(0, 4, 0, 4)
        details_layout.setSpacing(6)

        self._path_label = QLabel()
        self._path_label.setProperty("lattice", "muted")
        self._path_label.setWordWrap(True)
        details_layout.addWidget(self._path_label)

        self._detail = QPlainTextEdit()
        self._detail.setReadOnly(True)
        self._detail.setMaximumHeight(90)
        details_layout.addWidget(self._detail)
        self._details_container.hide()
        layout.addWidget(self._details_container)

        self._create = QPushButton("Set up PhotoFlow")
        self._create.setProperty("variant", "primary")
        self._create.clicked.connect(self._on_create)
        layout.addWidget(self._create)
        self.refresh()

    @property
    def _path(self) -> Path:
        context = self._hub.context
        return Path(context.config_path) if context and hasattr(context, "config_path") else Path("config/config.toml")

    @property
    def _error(self) -> str | None:
        return getattr(self._hub.context, "error", None) if self._hub.context else None

    def _on_toggle_details(self) -> None:
        visible = not self._details_container.isVisible()
        self._details_container.setVisible(visible)
        self._toggle_details_btn.setText("Hide technical details" if visible else "Show technical details")

    def refresh(self) -> None:
        resolved = describe_config_path(self._path)
        self._path_label.setText(f"Settings file location: {resolved}")

        if self._hub.config is not None:
            self.hide()
            self._create.setEnabled(False)
            return

        self.show()
        self._detail.setPlainText(self._error or "")
        if self._path.exists():
            reason = _plain_reason(self._error)
            if reason:
                self._status.setText(
                    f"PhotoFlow could not read its settings file because {reason}. "
                    "You can back it up and start fresh with the folder choices below, "
                    "or inspect technical details."
                )
            else:
                self._status.setText(
                    "PhotoFlow could not read its settings file. You can back it up and start fresh "
                    "with the folder choices below, or look at the technical details."
                )
            self._create.setText("Back up settings and set up fresh")
            self._create.show()
            self._create.setEnabled(True)
            self._toggle_details_btn.show()
            return

        self._status.setText("PhotoFlow is ready to be set up. Choose your folders below, then click Set up PhotoFlow.")
        self._create.setText("Set up PhotoFlow")
        self._create.show()
        self._create.setEnabled(True)
        self._toggle_details_btn.setVisible(bool(self._error))

    def _on_create(self) -> None:
        problem = self._hub.pending_problem()
        if problem:
            self._status.setText(f"Please fix this before setting up PhotoFlow: {problem}")
            return

        folders = self._hub.pending_folders()
        tz_name = _system_timezone(self)
        if tz_name is None:
            self._status.setText("Choose a time zone to finish setting up PhotoFlow.")
            return

        starter_config = Config(
            accounts=(),
            local_sources=(),
            period=PeriodConfig(
                timezone=tz_name,
                book_year_start_month=4,
                book_year_start_day=1,
                default=SCHEDULED_DEFAULT,
            ),
            staging_root=Path(folders["stg"]),
            catalog_path=Path(folders["cat"]),
            audit_log_dir=Path(folders["log"]),
            library_root=Path(folders["lib"]),
            thumbnails_root=Path(folders["thm"]) if folders["thm"] else None,
            export_root=Path(folders["exp"]) if folders["exp"] else None,
        )

        backup_path: Path | None = None
        if self._path.exists():
            try:
                with self._path.open("rb") as original:
                    with tempfile.NamedTemporaryFile(
                        mode="wb", prefix=f"{self._path.stem}.backup-", suffix=self._path.suffix,
                        dir=self._path.parent, delete=False,
                    ) as backup:
                        backup_path = Path(backup.name)
                        backup.write(original.read())
            except OSError as exc:
                self._status.setText(f"Could not back up existing settings: {exc}")
                return

        try:
            saved = write_config_file(self._path, starter_config, replace_unreadable=backup_path is not None)
        except ConfigError as exc:
            self._hub.context_error(str(exc))
            self._status.setText("Could not save the settings. Check folder permissions.")
            self.refresh()
            return
        except OSError as exc:
            self._status.setText(f"Could not write the settings: {exc}")
            return

        self._hub.context_error(None)
        if backup_path is not None:
            self._hub.say(
                f"PhotoFlow is set up. Previous settings backed up to {backup_path.name}. "
                "The people and folders from before are not in the new settings (they stay only in the backup copies). "
                "Use Add someone's photos to add them again.",
                sticky=True,
            )
        else:
            self._hub.say("PhotoFlow is set up. Use Add someone's photos to add the first person.", sticky=True)
        self._hub.adopt(saved)
