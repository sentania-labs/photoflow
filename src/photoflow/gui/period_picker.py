"""The one control for choosing which photos to get: a book year, two dates, or everything.

Home's "Get earlier photos..." sheet and the first run's "Another time..." both
use it, so the three choices, the wording and the validation are the same in
both places. It builds only the period specs `photoflow.period.resolve_period`
already understands (`book-year:YYYY`, `range:YYYY-MM-DD..YYYY-MM-DD`, `all`)
and asks that module for the days a spec covers, so what the person reads is
what the run logs. A book year is always worded "April 2026 to March 2027".
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from PySide6.QtCore import QDate, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDateEdit,
    QFrame,
    QHBoxLayout,
    QLabel,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from photoflow.albums import book_year_span
from photoflow.gui.export_model import book_year_words
from photoflow.period import ALL_SPEC, PeriodSpecError, plain_span, range_spec, resolve_period

__all__ = ["PeriodPicker", "BOOK_YEARS_SHOWN"]

#: How many book years the list reaches back. Every year an iCloud library could hold.
BOOK_YEARS_SHOWN = 30

KIND_BOOK_YEAR = "book-year"
KIND_CUSTOM = "custom"
KIND_ALL = "all"

EVERYTHING_LINE = "The first time can take a day or more. You can keep using your computer."
CARD_STYLE = '_OptionCard[selected="true"] { border: 2px solid palette(highlight); }'
RADIO_STYLE = "QRadioButton { font-weight: 600; spacing: 10px; }"


def label(text: str, role: str = "body") -> QLabel:
    """Home's label, restated here because Home imports this module."""
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("lattice", role)
    return widget


class _OptionCard(QFrame):
    """One of the three choices: a radio with its title, outlined when chosen, and room for its controls."""

    def __init__(self, title: str, group: QButtonGroup) -> None:
        super().__init__()
        self.setProperty("lattice", "card")
        self.setProperty("selected", False)
        self.setStyleSheet(CARD_STYLE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(14, 10, 14, 10)
        self.body.setSpacing(6)
        self.radio = QRadioButton(title)
        self.radio.setStyleSheet(RADIO_STYLE)
        self.radio.toggled.connect(self._show_selected)
        group.addButton(self.radio)
        self.body.addWidget(self.radio)

    def _show_selected(self, checked: bool) -> None:
        self.setProperty("selected", bool(checked))
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event) -> None:
        self.radio.setChecked(True)
        super().mousePressEvent(event)


class PeriodPicker(QWidget):
    """Three choice cards (a book year, two dates, everything) with the days chosen stated plainly."""

    changed = Signal()

    def __init__(self, config, *, today: date | None = None) -> None:
        super().__init__()
        self.config = config
        self._today = today
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)
        self.group = QButtonGroup(self)

        self.year_card = _OptionCard("A photo book year", self.group)
        year_row = QHBoxLayout()
        year_row.setContentsMargins(26, 0, 0, 0)
        year_row.setSpacing(10)
        self.choice = QComboBox()
        self.choice.setMinimumWidth(210)
        year_row.addWidget(self.choice)
        self.year_note = label("", "muted")
        year_row.addWidget(self.year_note, 1)
        self.year_card.body.addLayout(year_row)

        self.dates_card = _OptionCard("Between two dates", self.group)
        dates_row = QHBoxLayout()
        dates_row.setContentsMargins(26, 0, 0, 0)
        dates_row.setSpacing(10)
        self.date_from = QDateEdit()
        self.date_to = QDateEdit()
        self.to_label = label("to", "muted")
        self.to_label.setWordWrap(False)
        for picker in (self.date_from, self.date_to):
            picker.setDisplayFormat("MMM d, yyyy")
            picker.setCalendarPopup(True)
        dates_row.addWidget(self.date_from)
        dates_row.addWidget(self.to_label)
        dates_row.addWidget(self.date_to)
        dates_row.addStretch(1)
        self.dates_card.body.addLayout(dates_row)

        self.all_card = _OptionCard("Everything in iCloud", self.group)
        self.all_note = label(EVERYTHING_LINE, "muted")
        self.all_note.setContentsMargins(26, 0, 0, 0)
        self.all_card.body.addWidget(self.all_note)

        for card in (self.year_card, self.dates_card, self.all_card):
            outer.addWidget(card)
        self.year_card.radio.setChecked(True)
        # Touching a card's own controls chooses that card.
        self.choice.activated.connect(lambda _index: self.year_card.radio.setChecked(True))
        for picker in (self.date_from, self.date_to):
            picker.dateChanged.connect(lambda _date: self.dates_card.radio.setChecked(True))
        self.summary = label("", "muted")
        outer.addWidget(self.summary)
        self.group.buttonToggled.connect(self._refresh)
        self.choice.currentIndexChanged.connect(self._refresh)
        self.date_from.dateChanged.connect(self._refresh)
        self.date_to.dateChanged.connect(self._refresh)
        self.rebuild()

    # -- clock and choices ----------------------------------------------------

    def today(self) -> date:
        if self._today is not None:
            return self._today
        zone = ZoneInfo(self.config.period.timezone) if self.config else ZoneInfo("UTC")
        return datetime.now(zone).date()

    def set_today(self, today: date) -> None:
        """Pin the clock (tests and screenshots), then rebuild the list from it."""
        self._today = today
        self.rebuild()

    def book_year_start(self) -> tuple[int, int]:
        return self.config.book_year_start if self.config else (4, 1)

    def current_book_year(self) -> int:
        today, (month, day) = self.today(), self.book_year_start()
        return today.year if (today.month, today.day) >= (month, day) else today.year - 1

    def rebuild(self) -> None:
        """Fill the list (the current book year, then every earlier one) and start on last year's book."""
        month, day = self.book_year_start()
        newest = self.current_book_year()
        self.choice.blockSignals(True)
        self.choice.clear()
        for year in range(newest, newest - BOOK_YEARS_SHOWN, -1):
            self.choice.addItem(book_year_words(year, month, day), f"book-year:{year}")
        self.choice.setCurrentIndex(1)
        self.choice.blockSignals(False)
        # The two dates start on that same book year, so switching cards shows something sensible.
        first, last = book_year_span(newest - 1, month, day)
        for picker, value in ((self.date_from, first), (self.date_to, last)):
            picker.blockSignals(True)
            picker.setDate(QDate(value.year, value.month, value.day))
            picker.blockSignals(False)
        self.year_card.radio.setChecked(True)
        self._refresh()

    # -- what is chosen ---------------------------------------------------------

    @property
    def kind(self) -> str:
        if self.dates_card.radio.isChecked():
            return KIND_CUSTOM
        if self.all_card.radio.isChecked():
            return KIND_ALL
        return KIND_BOOK_YEAR

    def choose_book_year(self, year: int) -> None:
        index = self.choice.findData(f"book-year:{year}")
        if index >= 0:
            self.choice.setCurrentIndex(index)
            self.year_card.radio.setChecked(True)

    def choose_custom(self, first: date, last: date) -> None:
        self.dates_card.radio.setChecked(True)
        self.date_from.setDate(QDate(first.year, first.month, first.day))
        self.date_to.setDate(QDate(last.year, last.month, last.day))

    def choose_everything(self) -> None:
        self.all_card.radio.setChecked(True)

    def _custom_days(self) -> tuple[date, date]:
        return self.date_from.date().toPython(), self.date_to.date().toPython()

    def problem(self) -> str:
        """Why the chosen dates cannot be imported, in one short line; empty when they can."""
        if self.kind != KIND_CUSTOM:
            return ""
        first, last = self._custom_days()
        if last < first:
            return "The end date is before the start date."
        if first > self.today():
            return "Those dates have not happened yet."
        return ""

    def spec(self) -> str | None:
        """The period spec for the choice, or None while the choice has a problem."""
        if self.problem():
            return None
        if self.kind == KIND_BOOK_YEAR:
            return self.choice.currentData()
        if self.kind == KIND_ALL:
            return ALL_SPEC
        return range_spec(*self._custom_days())

    def words(self) -> str:
        """What the choice will get, plainly: the days, or the problem."""
        problem = self.problem()
        if problem:
            return problem
        if self.kind == KIND_ALL:
            return EVERYTHING_LINE
        try:
            period = resolve_period(
                self.spec(), timezone=self.config.period.timezone if self.config else "UTC",
                book_year_start=self.book_year_start(), today=self.today(),
            )
        except PeriodSpecError as exc:
            return str(exc)
        return plain_span(period)

    def _year_note(self) -> str:
        newest = self.current_book_year()
        year = int(str(self.choice.currentData()).split(":")[1])
        return {newest: "This year's book so far", newest - 1: "Last year's book"}.get(year, "")

    def _refresh(self, *_args) -> None:
        self.year_note.setText(self._year_note())
        # Only a problem is worth a line of its own; the cards already say what each choice means.
        problem = self.problem()
        self.summary.setText(problem)
        self.summary.setVisible(bool(problem))
        self.summary.setProperty("status", "bad" if problem else "")
        self.summary.style().unpolish(self.summary)
        self.summary.style().polish(self.summary)
        self.changed.emit()
