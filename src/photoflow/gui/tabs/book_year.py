"""Settings, "Photo books": when the book year starts, and the helpers Advanced shares for the time zone and the dates rule.

The book year is a run of twelve months that begins on one day (April 1 by
default). One combo offers the first of each month, plus whatever other day
the settings file already holds, so a file that says April 15 keeps saying
it. The line under it says which book year it is right now.
"""

from __future__ import annotations

import zoneinfo
from dataclasses import replace
from datetime import date

from PySide6.QtWidgets import QComboBox, QWidget

from photoflow.albums import parse_book_year_start
from photoflow.gui.cards import Card, Row
from photoflow.gui.export_model import book_year_words
from photoflow.gui.tabs.config import detect_system_timezone
from photoflow.gui.welcome import book_year_start_on_or_before

__all__ = [
    "MAX_AGREEMENT_MINUTES",
    "MONTHS",
    "BookYearCard",
    "available_timezones",
    "current_book_year_words",
    "system_timezone_name",
]

MONTHS: tuple[tuple[str, int], ...] = (
    ("January", 1),
    ("February", 2),
    ("March", 3),
    ("April", 4),
    ("May", 5),
    ("June", 6),
    ("July", 7),
    ("August", 8),
    ("September", 9),
    ("October", 10),
    ("November", 11),
    ("December", 12),
)


MAX_AGREEMENT_MINUTES = 1440


def system_timezone_name() -> str:
    return detect_system_timezone() or "America/Chicago"


def available_timezones() -> list[str]:
    try:
        zones = sorted(zoneinfo.available_timezones())
    except (AttributeError, OSError, ValueError):
        zones = []
    if not zones:
        zones = [
            "America/Chicago",
            "America/Denver",
            "America/Los_Angeles",
            "America/New_York",
            "Europe/London",
            "UTC",
        ]
    return zones


def current_book_year_words(today: date, month: int, day: int) -> str:
    """The book year `today` falls in, in the one wording every screen uses: "April 2026 to March 2027"."""
    return book_year_words(book_year_start_on_or_before(today, month, day).year, month, day)


class BookYearCard(Card):
    """"Book year starts": one combo of start dates and the book year it gives today."""

    def __init__(self, hub, parent: QWidget | None = None, *, today: date | None = None) -> None:
        super().__init__(parent)
        self._hub = hub
        self._today_override = today
        self.combo = QComboBox()
        self.combo.setAccessibleName("Book year starts")
        self.combo.setMinimumWidth(120)
        self.row = Row("Book year starts", "", self.combo)
        self.add(self.row)
        self.combo.activated.connect(self._on_chosen)
        self.reload()

    def set_today(self, today: date | None) -> None:
        self._today_override = today
        self._render_note()

    def _today(self) -> date:
        return self._today_override or date.today()

    def _loaded(self) -> tuple[int, int]:
        config = self._hub.config
        return config.book_year_start if config is not None else (4, 1)

    def reconfigure(self, config) -> None:
        self.reload()

    def request_refresh(self) -> None:
        self.reload()

    def reload(self) -> None:
        month, day = self._loaded()
        self.combo.blockSignals(True)
        self.combo.clear()
        for name, number in MONTHS:
            self.combo.addItem(f"{name} 1", f"{number}-1")
        if day != 1:
            self.combo.addItem(f"{MONTHS[month - 1][0]} {day}", f"{month}-{day}")
        self.combo.setCurrentIndex(self.combo.findData(f"{month}-{day}"))
        self.combo.blockSignals(False)
        self.combo.setEnabled(self._hub.config is not None)
        self._render_note()

    def chosen(self) -> tuple[int, int]:
        month, _, day = (self.combo.currentData() or "4-1").partition("-")
        return int(month), int(day)

    def _render_note(self) -> None:
        month, day = self.chosen()
        self.row.set_sub(f"Now: {current_book_year_words(self._today(), month, day)}")

    def _on_chosen(self, *_args) -> None:
        month, day = self.chosen()
        try:
            parse_book_year_start(f"{month:02d}-{day:02d}")
        except ValueError:
            self._hub.say("That start date can't be used.", bad=True)
            self.reload()
            return
        if (month, day) == self._loaded():
            return
        saved = self._hub.save(
            lambda cfg: replace(
                cfg, period=replace(cfg.period, book_year_start_month=month, book_year_start_day=day)
            )
        )
        if not saved:
            self.reload()
