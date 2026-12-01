"""Settings, "New photos": the nightly check, a switch and a time.

The first run installs the Task Scheduler task at its default; this card is
where it is turned off, on again, or moved to another time. It reads the task
definition the installer saved beside the logs, so it shows what is in force
rather than a guess, and every change rewrites the task straight away through
the same `photoflow.schedule` functions the installer and the console use.
Rewriting runs `schtasks`, so it happens off the window thread. What the
nightly check covers is a setting in the configuration file; it lives under
Advanced and is written through the shared config writer.
"""

from __future__ import annotations

import calendar
import io
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QLocale, QTime, Signal
from PySide6.QtWidgets import QComboBox, QWidget

from photoflow.gui.cards import Card, Row, Toggle
from photoflow.gui.home import period_words
from photoflow.schedule import (
    DEFAULT_START_TIME,
    TASK_FILE_NAME,
    ScheduleError,
    build_definition,
    install_task,
    remove_task,
)

__all__ = ["COVERAGE", "InstalledTask", "NightCard", "read_installed_task"]

#: What the nightly check may cover, in the words Advanced shows and the spec the chain reads.
COVERAGE = (
    ("Since the last check", "since-last-sync"),
    ("This book year", "this-book-year"),
)


@dataclass(frozen=True)
class InstalledTask:
    """The task as the installer last wrote it: the start time and the repeat interval in hours."""

    start_time: str
    every_hours: int | None
    user: str


def read_installed_task(log_dir: Path) -> InstalledTask | None:
    """The saved task definition beside the logs, or None when no task was installed."""
    task_file = Path(log_dir) / TASK_FILE_NAME
    if not task_file.exists():
        return None
    try:
        root = ET.fromstring(task_file.read_text(encoding="utf-16"))
    except (OSError, ValueError, ET.ParseError):
        return None
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    boundary = root.findtext("t:Triggers/t:CalendarTrigger/t:StartBoundary", default="", namespaces=ns)
    start = boundary.partition("T")[2][:5] if "T" in boundary else DEFAULT_START_TIME
    interval = root.findtext("t:Triggers/t:CalendarTrigger/t:Repetition/t:Interval", default="", namespaces=ns)
    every = None
    if interval.startswith("PT") and interval.endswith("H") and interval[2:-1].isdigit():
        every = int(interval[2:-1])
    user = root.findtext("t:Principals/t:Principal/t:UserId", default="", namespaces=ns)
    return InstalledTask(start_time=start or DEFAULT_START_TIME, every_hours=every, user=user)


def _custom_words(spec: str) -> str:
    """A period spec the page does not offer, in plain words: 'book year 2025', 'April 2025'."""
    month = re.fullmatch(r"(\d{4})-(\d{2})", spec)
    if month and 1 <= int(month.group(2)) <= 12:
        return f"{calendar.month_name[int(month.group(2))]} {month.group(1)}"
    span = re.fullmatch(r"(\d{4}-\d{2})\.\.(\d{4}-\d{2})", spec)
    if span:
        return f"{_custom_words(span.group(1))} to {_custom_words(span.group(2))}"
    return period_words(spec)


class _TaskWork(threading.Thread):
    """Install or remove the task off the window thread; `report(ok, note)` gets the outcome."""

    def __init__(self, action, report) -> None:
        super().__init__(name="photoflow-schedule-apply", daemon=True)
        self.action, self.report = action, report

    def run(self) -> None:
        out = io.StringIO()
        try:
            self.action(out)
            self.report(True, out.getvalue().strip())
        except (ScheduleError, OSError) as exc:
            self.report(False, str(exc))


class NightCard(Card):
    """"Check every night": a switch and the time it happens. Each change is made as soon as it is made."""

    #: The task work thread reports here; the queued connection moves it to the window thread.
    _applied = Signal(bool, str)

    def __init__(self, hub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hub = hub
        self._installed: InstalledTask | None = None
        self._busy = False

        self.enabled = Toggle()
        self.enabled.setAccessibleName("Check every night")
        self.start = QComboBox()
        self.start.setAccessibleName("Time of the nightly check")
        self.start.setMinimumWidth(110)
        self._fill_times("02:00")
        self.row = Row("Check every night", "Computer must be on", self.enabled, self.start)
        self.add(self.row)

        self.enabled.toggled.connect(self._on_changed)
        self.start.activated.connect(self._on_changed)
        self._applied.connect(self._on_applied)
        self.reload()

    # -- state ----------------------------------------------------------------

    def reconfigure(self, config) -> None:
        self.reload()

    def request_refresh(self) -> None:
        self.reload()

    def reload(self) -> None:
        """Read the saved task definition and show it; the controls are the installed state until edited."""
        config = self._hub.config
        self._installed = read_installed_task(config.audit_log_dir) if config is not None else None
        self._show_installed()

    def _show_installed(self) -> None:
        for widget in (self.enabled, self.start):
            widget.blockSignals(True)
        task = self._installed
        self.enabled.setChecked(task is not None)
        hours, minutes = (task.start_time if task else DEFAULT_START_TIME).split(":")
        for widget in (self.enabled, self.start):
            widget.blockSignals(False)
        self._fill_times(f"{int(hours):02d}:{int(minutes):02d}")
        self._sync_enabled()

    def _fill_times(self, current: str) -> None:
        """Offer every half hour in the computer's own clock style, plus `current` when it falls between."""
        self.start.blockSignals(True)
        self.start.clear()
        slots = [f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)]
        if current not in slots:
            slots = sorted([*slots, current])
        locale = QLocale()
        for slot in slots:
            hours, minutes = slot.split(":")
            self.start.addItem(locale.toString(QTime(int(hours), int(minutes)), QLocale.FormatType.ShortFormat), slot)
        self.start.setCurrentIndex(self.start.findData(current))
        self.start.blockSignals(False)

    def _sync_enabled(self) -> None:
        usable = self._hub.config is not None and not self._busy
        self.enabled.setEnabled(usable)
        self.start.setEnabled(usable and self.enabled.isChecked())

    # -- the controls ---------------------------------------------------------

    def chosen(self) -> tuple[bool, str]:
        """What the controls say: on or off, and the time as HH:MM."""
        return self.enabled.isChecked(), self.start.currentData() or DEFAULT_START_TIME

    def _on_changed(self, *_args) -> None:
        config = self._hub.config
        if config is None or self._busy:
            return
        enabled, start = self.chosen()
        task = self._installed
        if enabled == (task is not None) and (not enabled or start == task.start_time):
            self._sync_enabled()
            return
        config_path, log_dir = self._hub.config_path(), Path(config.audit_log_dir)
        every = task.every_hours if task is not None else None
        if enabled:
            def action(out):
                definition = build_definition(config_path=config_path, log_dir=log_dir, at=start, every=every)
                if install_task(definition, stream=out) != 0:
                    raise ScheduleError(out.getvalue().strip() or "the task could not be installed")
        else:
            def action(out):
                remove_task(stream=out)
                (log_dir / TASK_FILE_NAME).unlink(missing_ok=True)
        self._busy = True
        self._sync_enabled()
        self._hub.say("Saving...")
        _TaskWork(action, lambda ok, note: self._applied.emit(ok, note)).start()

    def _on_applied(self, ok: bool, note: str) -> None:
        self._busy = False
        self.reload()
        if ok:
            self._hub.say("Saved.", transient=True)
            return
        self._hub.say("The nightly check could not be changed. Save a report from Help if this keeps happening.", bad=True, detail=note)
        self._hub.log(f"The nightly check could not be changed: {note}")
