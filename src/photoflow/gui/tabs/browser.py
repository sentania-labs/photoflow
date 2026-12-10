"""The Browser tab: the whole collection as a thumbnail grid by month, filters, a preview, an inspector.

Roadmap slices 9 and 10, steering spec section 6.2. The owner's direction: a
library you look at, like Picasa or the Photos app. This tab is that view:
every file the catalog knows, library and staging alike, in a grid grouped
by year and month, newest first, with a side list to jump to a month, a
corner mark on each cell for Needs Review, duplicate, video and Live Photo,
a count badge on a cell that stands for several copies of one file, a
distinct badge on a cell that stands for a variant group (slice 11), a
double-click that opens the preview-size image in the same tab with
Previous and Next, and a single click that selects a cell for the
inspector pane on the right.

What keeps it responsive with a large library:

* **Nothing is built per file.** `GridView` is a `QAbstractScrollArea`
  whose `paintEvent` asks `photoflow.gui.browser_model.GridModel` which
  headers and cells intersect the viewport and paints exactly those. There
  is no widget per cell, no item per row, and the model's work is bounded
  by the viewport and the number of months.
* **The grid reads the catalog once, through the engine.** A refresh is one
  queued `browser` job on the worker thread; its `BrowserIndex` payload is
  rendered when the finished signal arrives. The tab refreshes after any
  run finishes and on Refresh, coalesced to one read in flight. A filter
  change is the same read with the filter riding along (`Job.filter`), so
  narrowing the grid never queries on the UI thread; a change made while a
  read is in flight is applied by one more read when it lands.
* **A cell paints what the cache holds.** The grid JPEG if there is one, a
  placeholder otherwise. Missing entries are generated on demand: the ids
  of the placeholder cells painted are gathered for a moment and queued as
  one `thumbnails` job for those files, and the cells are repainted when
  it finishes. The background pass over whatever else is missing is one
  more `thumbnails` job at the lowest priority, which the engine re-queues
  batch by batch behind anything more urgent. Neither ever runs on the UI
  thread.
* **The inspector is one more read.** Selecting a cell queues an `inspect`
  job for the file; the pane renders the facts when they arrive, and a
  selection made meanwhile is read after. The pane is a toggle whose state
  is remembered beside the catalog (`photoflow.gui.state`).

Pages rather than dialogs, as the Dashboard does: the preview is a page
of a `QStackedWidget` with a Back button, so the window stays one window
and the self-test opens it without constructing a dialog.

Slice 14, batch review: the grid holds a multi-selection (click,
ctrl-click, shift-click, Ctrl+A over the cells the filter shows;
`photoflow.gui.browser_model.SelectionModel`), and `SelectionBar` offers
the batch actions that fit it, each one `BATCH` job on the engine
(`photoflow.gui.batch_model.BatchModel`), with the worker's report, the
refused files and a button that re-selects them.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import replace as _replace
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QDateTime, QEvent, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPen, QPixmap, QPolygon
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QComboBox,
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QDateTimeEdit,
    QFrame,
    QGridLayout,
    QScrollArea,
    QMenu,
    QSlider,
    QSplitter,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photoflow.batch import BATCH_KINDS, SUGGEST_ACTIONS, BatchError, BatchReport
from photoflow.browser import (
    CONFIDENCES,
    chosen_moment,
    friendly_date,
    CLOUD_FILTER_LABELS,
    CLOUD_FILTERS,
    KIND_FILTER_LABELS,
    KIND_FILTERS,
    MEDIA_LABELS,
    MEDIA_TYPES,
    MONTH_NAMES,
    REASON_LABELS,
    REASONS,
    STATE_LABELS,
    STATE_NEEDS_REVIEW,
    STATE_SET_ASIDE,
    STATE_VARIANT,
    STATE_DUPLICATE,
    STATES,
    BrowserFilter,
    BrowserIndex,
    BrowserItem,
)
from photoflow.classify import KIND_DOCUMENT, KIND_LABELS, KIND_SCREENSHOT
from photoflow.dashboard import ReviewItem, format_bytes
from photoflow.variants import format_label
from photoflow.metadata import DateDecision
from photoflow.review import ReviewError
from photoflow.gui.review_model import NeedsReviewModel
from photoflow.batch import ACTION_CONSOLIDATE, CONSOLIDATE_EXACT, BatchRequest
from photoflow.duplicates import HOW_KEEP_ALL, HOW_NOT_SAME, KIND_EXACT, KIND_LOOKALIKE, build_duplicates
from photoflow.gui import library_model
from photoflow.gui.batch_model import BatchModel
from photoflow.gui.library_model import DISMISS, REMOVE, RESTORE, RemovedRequest, RemovedResult
from photoflow.gui.tabs import removed as removed_ui
from photoflow.gui.browser_model import GridModel, SelectionModel, flatten_items
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.names import person_name
from photoflow.gui.popup import scrollable_panel, show_popup_for
from photoflow.gui.state import UiState, state_path_for
from photoflow.gui.tabs.inspector import InspectorPane
from photoflow.inspector import InspectorFacts
from photoflow.thumbnails import (
    LOOKUP_ABSENT,
    LOOKUP_PLACEHOLDER,
    PLACEHOLDER_UNSUPPORTED,
    PLACEHOLDER_VIDEO,
    SIZE_GRID,
    SIZE_PREVIEW,
    ThumbnailCache,
)

__all__ = [
    "BrowserTab",
    "GridView",
    "PreviewView",
    "SelectionBar",
    "PAGE_GRID",
    "PAGE_PREVIEW",
    "MARK_COLORS",
    "STATE_KEY_INSPECTOR",
    "NAME_FILTER_DELAY_MS",
]

PAGE_GRID = 0
PAGE_PREVIEW = 1
#: The preview page's settled words when a batch came back without the entry.
PREVIEW_UNAVAILABLE = "The preview is not available. Previous, next or Refresh tries again."

#: The corner marks' colours. Needs Review is the Dashboard's amber ("a
#: person is needed here"); duplicate a plain blue, and the count badge of
#: a group the same blue; video is drawn as a white play triangle on a dark
#: disc, the mark every photo app uses; Live Photo is a white "LIVE" pill on
#: a dark green; the selection is a blue frame; an expanded group's members
#: get a thin frame in the duplicate blue. A variant group (slice 11, the
#: same picture at another size, quality or format) is a purple badge
#: with a tilde and the count, distinct from the exact-copy blue, and a
#: file that is in a group but shown on its own gets a purple "V" corner
#: mark. A file `photoflow classify` judged (or the owner named) a
#: screenshot or a document (slice 13) gets a teal "SCR" or "DOC" pill at
#: the bottom left, above the LIVE pill's place.
MARK_COLORS = {
    "review": QColor("#9a6700"),
    "duplicate": QColor("#1f5fbf"),
    "video": QColor("#202020"),
    "live": QColor("#1d6b3a"),
    "selection": QColor("#1f5fbf"),
    "variant": QColor("#6a3d9a"),
    "kind": QColor("#0b7285"),
    #: Slice 15: a file in the set-aside folder gets a grey "S" corner mark.
    "set_aside": QColor("#5c5c5c"),
}
CELL_BACKGROUND = QColor("#e8e8e8")
PLACEHOLDER_TEXT = QColor("#777777")
HEADER_COLOR = QColor("#333333")
MUTED = "#666666"

#: How long the grid waits after a paint before asking for the placeholder
#: cells it painted, so a fast scroll asks once for where it stopped.
REQUEST_DELAY_MS = 120

#: How long the name box waits after the last keystroke before re-querying.
NAME_FILTER_DELAY_MS = 300

#: The words a person sees for each filter choice. The filter values underneath
#: (and the core labels in `photoflow.browser`) are unchanged; only what is shown differs.
MEDIA_WORDS = {"photo": "Photo", "video": "Video", "live": "Live Photo"}
STATE_WORDS = {
    "placed": "In your folders",
    "staging": "Waiting to be put in folders",
    "needs_review": "Needs a date",
    "duplicate": "Exact copies",
    "damaged": "Changed or removed",
    "variant": "Possible duplicates",
    "corrected": "Date changed",
    "set_aside": "Removed",
}
DATE_WORDS = {
    "high": "Date known",
    "medium": "Date probably right",
    "low": "Date guessed",
    "conflict": "Dates disagree",
}
KIND_WORDS = {
    "photo": "Photos",
    "screenshot": "Screenshots",
    "document": "Documents",
    "unknown": "Not sorted yet",
    "not_photo": "Screenshots and documents",
}
CLOUD_WORDS = {
    "not_verified": "Not checked against iCloud",
    "present": "Also in iCloud",
    "absent": "Only on this computer",
    "unknown": "Could not check iCloud",
    "unavailable": "Not checked: iCloud needs a sign-in",
}
REASON_WORDS = {
    "low": "Date is a guess",
    "conflict": "Dates disagree",
    "ambiguous": "Check time zone",
    "unreadable": "Cannot read photo",
    "no_evidence": "No date found",
}
QUEUE_BLURBS = {
    "variants": "These photos look almost the same. Keep the one you like best and remove the rest, or say they are not the same.",
    "duplicates": "The same photo was saved more than once. Keep one and remove the rest.",
    "missing": "These photos in your folders have gone missing or were changed.",
}
QUEUE_ORDER = ("dates", "variants", "duplicates", "missing")
#: The two families a queue belongs to: things waiting for an answer ("To
#: do"), and copies to clean up ("Duplicates", its own entry in the tree).
TODO_QUEUES = ("dates", "missing")
DUPLICATE_QUEUES = ("duplicates", "variants")
QUEUE_TITLES = {
    "dates": "Needs a date",
    "variants": "Look-alikes",
    "duplicates": "Exact copies",
    "missing": "Changed or removed",
}


def _parsed_date(value: str):
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.strip().replace(" ", "T", 1))
    except ValueError:
        return None


def _moment_key(value: str) -> object:
    """What makes two date choices the same moment: the instant when the value
    carries an offset, the wall time when it does not."""
    from datetime import UTC

    parsed = _parsed_date(value)
    if parsed is None:
        return ("raw", value)
    if parsed.tzinfo is None:
        return ("wall", parsed)
    return ("instant", parsed.astimezone(UTC))


def _offset_text(value: str) -> str:
    """`-05:00`, or `no time zone` for a value with no offset."""
    parsed = _parsed_date(value)
    offset = parsed.utcoffset() if parsed is not None else None
    if offset is None:
        return "no time zone"
    minutes = int(offset.total_seconds() // 60)
    sign = "-" if minutes < 0 else "+"
    return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def _day_only(value: str, timezone: str) -> str:
    """`Nov 1, 2026` for a stored date, in the configured zone."""
    return friendly_date(value, timezone, with_time=False)


def plain_chip(key: str, label: str, browser_filter: BrowserFilter) -> str:
    """One filter chip in a person's words."""
    f = browser_filter
    if key == "media" and f.media in MEDIA_WORDS:
        return MEDIA_WORDS[f.media]
    if key == "source":
        return f"Whose: {person_name(str(f.source))}"
    if key == "state" and f.state in STATE_WORDS:
        return STATE_WORDS[f.state]
    if key == "confidence":
        return DATE_WORDS.get(f.confidence, "Date missing")
    if key == "kind" and f.kind in KIND_WORDS:
        return KIND_WORDS[f.kind]
    if key == "reason":
        return REASON_WORDS.get(f.reason, "Needs a date")
    if key == "cloud" and f.cloud in CLOUD_WORDS:
        return CLOUD_WORDS[f.cloud]
    return label
#: Slice 19: the search box waits a little longer; a query may embed the words through a provider.
QUERY_DELAY_MS = 500
#: The one section a ranked search result sits under.
RANKED_SECTION = "Search results, best match first"

#: How many grid pixmaps stay decoded in memory. Bounded, because a long
#: scroll through a hundred thousand cells must not keep a hundred thousand
#: pixmaps; the cache on disk is the durable copy.
PIXMAP_CACHE = 600

#: The corner pill a classified cell carries (slice 13): screenshots and
#: documents only; a photo and an unknown carry none.
KIND_MARKS = {KIND_SCREENSHOT: "SCR", KIND_DOCUMENT: "DOC"}

#: The remembered-state key for the inspector toggle.
STATE_KEY_INSPECTOR = "browser.inspector_visible"
#: How many review cards one page of a needs-you queue builds.
REVIEW_PAGE_SIZE = 50

MARK_SIZE = 20
BADGE_WIDTH = 34
#: Slice 19: the height of the reason strip on a search result's cell.
REASON_BAND = 18


class _PhotoLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _WrapButton(QPushButton):
    """A push button whose text wraps to the width it is given instead of clipping."""

    _PAD_X = 10
    _PAD_Y = 6

    def __init__(self, text: str) -> None:
        super().__init__(text)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def _text_flags(self) -> int:
        return int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        box = self.fontMetrics().boundingRect(0, 0, max(1, width - 2 * self._PAD_X), 10000, self._text_flags(), self.text())
        return box.height() + 2 * self._PAD_Y

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self.heightForWidth(self.width() or super().sizeHint().width()))

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self.heightForWidth(self.width() or 1))

    def paintEvent(self, event) -> None:
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ""
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        area = self.rect().adjusted(self._PAD_X, self._PAD_Y, -self._PAD_X, -self._PAD_Y)
        painter.setPen(option.palette.buttonText().color())
        painter.drawText(area, self._text_flags(), self.text())


class GridView(QAbstractScrollArea):
    """The virtualised grid: paints the visible cells of a `GridModel`, nothing else."""

    #: A cell was double-clicked (its item index): open the preview.
    cell_activated = Signal(int)
    #: A cell was clicked (its item index): the selection for the inspector.
    cell_selected = Signal(int)
    #: The multi-selection changed (slice 14): the selection bar re-reads it.
    selection_changed = Signal()
    #: A group's badge was clicked and the group expanded or collapsed.
    group_toggled = Signal(int, bool)
    #: The grid painted placeholder cells for these file ids and wants entries.
    thumbnails_requested = Signal(object)
    #: The section the viewport's top is in changed.
    section_changed = Signal(int)
    #: Delete was pressed with cells selected: remove them from the library.
    remove_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.model = GridModel()
        self.cache: ThumbnailCache | None = None
        self._pixmaps: OrderedDict[int, QPixmap] = OrderedDict()
        self._wanted: list[int] = []
        self._in_flight: set[int] = set()
        #: Ids a batch already came back for with nothing to paint (the
        #: file is missing, or the batch failed). Not asked for again until
        #: the next catalog read, or every repaint would queue the same job.
        self._tried: set[int] = set()
        self._request_timer = QTimer(self)
        self._request_timer.setSingleShot(True)
        self._request_timer.setInterval(REQUEST_DELAY_MS)
        self._request_timer.timeout.connect(self._flush_requests)
        self._last_section = -1
        #: The multi-selection (slice 14): file ids, with the primary one
        #: the inspector shows. `selected_file_id` below is that primary,
        #: kept as a property so the slice 10 callers read the same thing.
        self.selection = SelectionModel()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        #: Counters the tests and the self-test read: how many cells were
        #: painted from a cached pixmap and how many as placeholders in the
        #: last paint.
        self.painted_ready = 0
        self.painted_placeholder = 0
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.verticalScrollBar().valueChanged.connect(self._on_scrolled)
        self.viewport().setMinimumSize(QSize(self.model.cell + 2 * self.model.margin, self.model.cell))

    # -- data --------------------------------------------------------------

    def set_index(self, index: BrowserIndex) -> None:
        self.cache = ThumbnailCache(index.thumbnails_root)
        self._pixmaps.clear()
        self._in_flight.clear()
        self._tried.clear()
        self.model.replace(index.items, section_label=RANKED_SECTION if index.ranked else None)
        self.model.layout(self.viewport().width())
        self.selection.prune(self.model.all_items)
        self._update_range()
        self.viewport().update()
        # Always, not only when the count moved: the selected files' facts
        # may have changed with this read (placed, corrected, answered),
        # and the selection bar offers what fits them now.
        self.selection_changed.emit()

    def thumbnails_done(self, file_ids: Sequence[int]) -> None:
        """Entries for these files were just written (or tried): repaint them."""
        for file_id in file_ids:
            self._in_flight.discard(int(file_id))
            self._tried.add(int(file_id))
            self._pixmaps.pop(int(file_id), None)
        self.viewport().update()

    def requests_pending(self) -> int:
        return len(self._in_flight)

    # -- selection and groups ----------------------------------------------

    @property
    def selected_file_id(self) -> int | None:
        """The primary selected file (the one last clicked), which the inspector shows."""
        return self.selection.primary

    @selected_file_id.setter
    def selected_file_id(self, file_id: int | None) -> None:
        if file_id is None:
            self.selection.clear()
        else:
            self.selection.set_ids(self.model.items, (file_id,))
            self.selection.primary = file_id
        self.selection_changed.emit()

    def select_index(self, index: int | None) -> None:
        """Select one cell alone (None clears). Emits `cell_selected` for a cell."""
        if index is None or not (0 <= index < len(self.model)):
            self.selection.clear()
            self.viewport().update()
            self.selection_changed.emit()
            return
        self.selection.click(self.model.items, index)
        self.viewport().update()
        self.selection_changed.emit()
        self.cell_selected.emit(index)

    def toggle_index(self, index: int) -> None:
        """Ctrl-click: add or remove one cell. The cell becomes the primary when added."""
        if not (0 <= index < len(self.model)):
            return
        self.selection.toggle(self.model.items, index)
        self.viewport().update()
        self.selection_changed.emit()
        if self.selection.primary is not None:
            primary = self.model.index_of(self.selection.primary)
            if primary is not None:
                self.cell_selected.emit(primary)

    def extend_to_index(self, index: int, *, add: bool = False) -> None:
        """Shift-click: the range from the anchor to this cell, across the rows the filter kept."""
        if not (0 <= index < len(self.model)):
            return
        self.selection.extend(self.model.items, index, add=add)
        self.viewport().update()
        self.selection_changed.emit()
        self.cell_selected.emit(index)

    def select_all(self) -> int:
        """Every file the current filter kept, the ones folded into collapsed groups included. Answers the count."""
        self.selection.select_all(self.model.all_items)
        self._prefer_shown_primary()
        self.viewport().update()
        self.selection_changed.emit()
        return len(self.selection)

    def select_ids(self, file_ids: Sequence[int]) -> int:
        """Select exactly these files among the filter's result, folded ones included (the refused list, a Dashboard shortcut)."""
        found = self.selection.set_ids(self.model.all_items, file_ids)
        self._prefer_shown_primary()
        self.viewport().update()
        self.selection_changed.emit()
        if self.selection.primary is not None:
            primary = self.model.index_of(self.selection.primary)
            if primary is not None:
                self.cell_selected.emit(primary)
        return found

    def _prefer_shown_primary(self) -> None:
        """The inspector shows a cell: when the primary is folded away, the first selected cell shown takes its
        place, and with none shown there is no primary (the files stay selected under their groups' cells)."""
        if self.selection.primary is not None and self.model.index_of(self.selection.primary) is None:
            self.selection.primary = next((item.file_id for item in self.model.items if item.file_id in self.selection), None)

    def selected_items(self) -> list[BrowserItem]:
        """The selected items in grid order, the ones folded into collapsed groups included."""
        return self.selection.items_of(self.model.all_items)

    def _is_selected_cell(self, item: BrowserItem) -> bool:
        """Whether the cell carries the selection frame: itself selected, or standing for a selected folded file."""
        if item.file_id in self.selection:
            return True
        return item.is_group and any(folded.file_id in self.selection for folded in flatten_items(item.folded))

    def selected_index(self) -> int | None:
        if self.selected_file_id is None:
            return None
        return self.model.index_of(self.selected_file_id)

    def toggle_group(self, index: int) -> bool:
        """Expand or collapse the group at `index`; the grid re-lays out around it."""
        expanded = self.model.toggle_group(index)
        self.model.layout(self.viewport().width())
        # A selected copy that folded back into its group stays selected
        # (its group's cell carries the frame for it) but is no longer a
        # cell the inspector can show, so the primary moves to one that is.
        before = self.selection.primary
        self._prefer_shown_primary()
        self._update_range()
        self.viewport().update()
        if self.selection.primary != before:
            self.selection_changed.emit()
        self.group_toggled.emit(index, expanded)
        return expanded

    def badge_rect(self, cell) -> QRect:
        """Where the count badge of a group cell is painted, in content coordinates."""
        return QRect(cell.x + cell.size - BADGE_WIDTH - 3, cell.y + 4, BADGE_WIDTH, MARK_SIZE)

    def variant_badge_rect(self, cell) -> QRect:
        """Where the variant badge is painted: under the copy badge's place, top right."""
        return QRect(cell.x + cell.size - BADGE_WIDTH - 3, cell.y + 4 + MARK_SIZE + 3, BADGE_WIDTH, MARK_SIZE)

    def _badge_hit(self, item: BrowserItem, cell, content: QPoint) -> bool:
        """Whether `content` is on a badge that toggles this cell's group."""
        if item.members and self.badge_rect(cell).contains(content):
            return True
        return bool(item.variants) and self.variant_badge_rect(cell).contains(content)

    # -- navigation --------------------------------------------------------

    def scroll_to_section(self, section: int) -> None:
        self.verticalScrollBar().setValue(self.model.section_top(section))

    def scroll_to_index(self, index: int) -> None:
        _x, y, _w, _h = self.model.cell_rect(index)
        self.verticalScrollBar().setValue(max(0, y - self.model.header - self.model.spacing))

    def current_section(self) -> int:
        return self.model.section_at(self.verticalScrollBar().value())

    def visible_cells(self) -> list:
        """What the last layout says is in view, for tests and the self-test."""
        scroll = self.verticalScrollBar().value()
        return [
            entry
            for entry in self.model.visible(scroll, self.viewport().height(), self.viewport().width())
            if hasattr(entry, "item")
        ]

    # -- Qt events ---------------------------------------------------------

    def viewportEvent(self, event) -> bool:
        """Slice 19: a search result's full reason as the cell's tooltip; everything else as before."""
        if event.type() == QEvent.Type.ToolTip:
            index, _content = self._index_under(event)
            if index is not None:
                item = self.model.item(index)
                if item.reason:
                    QToolTip.showText(event.globalPos(), f"{item.name}\n{item.reason}", self.viewport())
                    return True
            QToolTip.hideText()
            return True
        return super().viewportEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.model.layout(self.viewport().width())
        self._update_range()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        self.viewport().update()

    def _index_under(self, event) -> tuple[int | None, QPoint]:
        position = event.position().toPoint()
        content = QPoint(position.x(), position.y() + self.verticalScrollBar().value())
        return self.model.index_at(content.x(), content.y()), content

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        index, content = self._index_under(event)
        if index is None:
            return
        item = self.model.item(index)
        if item.is_group:
            x, y, size, _ = self.model.cell_rect(index)
            if self._badge_hit(item, _Rect(x, y, size), content):
                self.toggle_group(index)
                return
        modifiers = event.modifiers()
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        if shift:
            self.extend_to_index(index, add=ctrl)
        elif ctrl:
            self.toggle_index(index)
        else:
            self.select_index(index)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_A and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.select_all()
            return
        if event.key() == Qt.Key.Key_Escape and len(self.selection):
            self.select_index(None)
            return
        if event.key() == Qt.Key.Key_Delete and len(self.selection):
            self.remove_requested.emit()
            return
        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        index, content = self._index_under(event)
        if index is None:
            return
        item = self.model.item(index)
        if item.is_group:
            x, y, size, _ = self.model.cell_rect(index)
            if self._badge_hit(item, _Rect(x, y, size), content):
                return
        self.cell_activated.emit(index)

    def paintEvent(self, event) -> None:
        painter = QPainter(self.viewport())
        painter.fillRect(self.viewport().rect(), self.palette().base())
        scroll = self.verticalScrollBar().value()
        self.painted_ready = 0
        self.painted_placeholder = 0
        wanted: list[int] = []
        font = QFont(painter.font())
        font.setBold(True)
        for entry in self.model.visible(scroll, self.viewport().height(), self.viewport().width()):
            if hasattr(entry, "item"):
                self._paint_cell(painter, entry, scroll, wanted)
            else:
                painter.setFont(font)
                painter.setPen(self.palette().text().color())
                rect = QRect(entry.x, entry.y - scroll, entry.width, entry.height)
                painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, entry.label)
        painter.end()
        if wanted:
            self._wanted = [
                file_id for file_id in wanted if file_id not in self._in_flight and file_id not in self._tried
            ]
            if self._wanted and not self._request_timer.isActive():
                self._request_timer.start()

    # -- painting ----------------------------------------------------------

    def _paint_cell(self, painter: QPainter, cell, scroll: int, wanted: list[int]) -> None:
        item: BrowserItem = cell.item
        rect = QRect(cell.x, cell.y - scroll, cell.size, cell.size)
        painter.fillRect(rect, self.palette().alternateBase())
        pixmap = self._pixmap_for(item)
        if pixmap is not None:
            self.painted_ready += 1
            scaled = pixmap.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            target = QRect(
                rect.x() + (rect.width() - scaled.width()) // 2,
                rect.y() + (rect.height() - scaled.height()) // 2,
                scaled.width(),
                scaled.height(),
            )
            painter.drawPixmap(target, scaled)
        else:
            self.painted_placeholder += 1
            lookup = self.cache.lookup(item.file_id, item.sha256, SIZE_GRID) if self.cache is not None else None
            if lookup is None or lookup.status == LOOKUP_ABSENT:
                wanted.append(item.file_id)
                label = "..."
            elif lookup.reason == PLACEHOLDER_VIDEO:
                label = ""
            elif lookup.reason == PLACEHOLDER_UNSUPPORTED:
                label = "HEIC\nno decoder"
            else:
                label = "unreadable"
            painter.setPen(PLACEHOLDER_TEXT)
            painter.setFont(QFont(painter.font()))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
            if lookup is not None and lookup.status == LOOKUP_PLACEHOLDER and lookup.reason == PLACEHOLDER_VIDEO:
                _draw_play(painter, rect.center(), 22)
        self._paint_marks(painter, rect, item)
        if item.reason:
            _draw_reason(painter, rect, item.reason)
        if item.member_of is not None:
            painter.setPen(QPen(MARK_COLORS["duplicate"], 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect.adjusted(1, 1, -1, -1))
        if self._is_selected_cell(item):
            painter.setPen(QPen(MARK_COLORS["selection"], 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect.adjusted(1, 1, -2, -2))
            if len(self.selection) > 1:
                # Many selected: a filled corner so the count is visible at a glance.
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(MARK_COLORS["selection"])
                painter.drawRect(QRect(rect.center().x() - 6, rect.top() + 2, 12, 12))

    def _pixmap_for(self, item: BrowserItem) -> QPixmap | None:
        cached = self._pixmaps.get(item.file_id)
        if cached is not None:
            self._pixmaps.move_to_end(item.file_id)
            return cached
        if self.cache is None:
            return None
        lookup = self.cache.lookup(item.file_id, item.sha256, SIZE_GRID)
        if not lookup.ready or lookup.path is None:
            return None
        pixmap = QPixmap(str(lookup.path))
        if pixmap.isNull():
            return None
        self._pixmaps[item.file_id] = pixmap
        while len(self._pixmaps) > PIXMAP_CACHE:
            self._pixmaps.popitem(last=False)
        return pixmap

    def _paint_marks(self, painter: QPainter, rect: QRect, item: BrowserItem) -> None:
        size = MARK_SIZE
        if item.needs_review:
            _draw_mark(painter, QRect(rect.left() + 4, rect.top() + 4, size, size), MARK_COLORS["review"], "R")
        elif item.set_aside:
            _draw_mark(painter, QRect(rect.left() + 4, rect.top() + 4, size, size), MARK_COLORS["set_aside"], "S")
        if item.export_excluded:
            top = rect.top() + 4 if not (item.needs_review or item.set_aside) else rect.top() + 4 + size + 3
            _draw_mark(painter, QRect(rect.left() + 4, top, size, size), MARK_COLORS["set_aside"], "X")
        if item.members:
            badge = QRect(rect.right() - BADGE_WIDTH - 2, rect.top() + 4, BADGE_WIDTH, size)
            _draw_mark(painter, badge, MARK_COLORS["duplicate"], f"×{item.group_size}")
        elif item.duplicate:
            _draw_mark(painter, QRect(rect.right() - size - 3, rect.top() + 4, size, size), MARK_COLORS["duplicate"], "D")
        if item.variants:
            badge = QRect(rect.right() - BADGE_WIDTH - 2, rect.top() + 4 + size + 3, BADGE_WIDTH, size)
            _draw_mark(painter, badge, MARK_COLORS["variant"], f"~{item.variant_size}")
        elif item.in_variant_group:
            _draw_mark(painter, QRect(rect.right() - size - 3, rect.top() + 4 + size + 3, size, size), MARK_COLORS["variant"], "V")
        if item.live:
            _draw_mark(painter, QRect(rect.left() + 4, rect.bottom() - size - 3, BADGE_WIDTH, size), MARK_COLORS["live"], "LIVE")
        if item.kind in KIND_MARKS:
            top = rect.bottom() - size - 3 - (size + 3 if item.live else 0)
            _draw_mark(painter, QRect(rect.left() + 4, top, BADGE_WIDTH, size), MARK_COLORS["kind"], KIND_MARKS[item.kind])
        if item.video:
            centre = QPoint(rect.right() - size // 2 - 3, rect.bottom() - size // 2 - 3)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(MARK_COLORS["video"])
            painter.drawEllipse(centre, size // 2, size // 2)
            _draw_play(painter, centre, size // 2 - 4)

    # -- requests ----------------------------------------------------------

    def _flush_requests(self) -> None:
        wanted = [
            file_id for file_id in self._wanted if file_id not in self._in_flight and file_id not in self._tried
        ]
        self._wanted = []
        if not wanted:
            return
        self._in_flight.update(wanted)
        self.thumbnails_requested.emit(list(wanted))

    def _on_scrolled(self, _value: int) -> None:
        section = self.current_section()
        if section != self._last_section:
            self._last_section = section
            self.section_changed.emit(section)

    def _update_range(self) -> None:
        bar = self.verticalScrollBar()
        bar.setRange(0, max(0, self.model.content_height - self.viewport().height()))
        bar.setSingleStep(self.model.cell // 2)
        bar.setPageStep(max(1, self.viewport().height()))


class _Rect:
    """The three numbers `badge_rect` needs of a cell, when there is no `Cell` to hand."""

    def __init__(self, x: int, y: int, size: int) -> None:
        self.x, self.y, self.size = x, y, size


def _draw_reason(painter: QPainter, rect: QRect, reason: str) -> None:
    """Slice 19: the reason strip along the cell's bottom, the caption line that matched, elided to the width."""
    band = QRect(rect.left(), rect.bottom() - REASON_BAND + 1, rect.width(), REASON_BAND)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 170))
    painter.drawRect(band)
    painter.setPen(QColor("#ffffff"))
    font = QFont(painter.font())
    font.setPointSize(max(7, font.pointSize() - 1))
    painter.setFont(font)
    text = painter.fontMetrics().elidedText(reason, Qt.TextElideMode.ElideRight, band.width() - 8)
    painter.drawText(band.adjusted(4, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


def _draw_mark(painter: QPainter, rect: QRect, color: QColor, letter: str) -> None:
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawRoundedRect(rect, 4, 4)
    painter.setPen(QPen(QColor("white")))
    font = QFont(painter.font())
    font.setBold(True)
    if len(letter) > 2:
        font.setPointSizeF(max(6.0, font.pointSizeF() - 2))
    painter.setFont(font)
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, letter)


def _draw_play(painter: QPainter, centre: QPoint, radius: int) -> None:
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("white"))
    triangle = QPolygon(
        [
            QPoint(centre.x() - radius // 2, centre.y() - radius),
            QPoint(centre.x() - radius // 2, centre.y() + radius),
            QPoint(centre.x() + radius, centre.y()),
        ]
    )
    painter.drawPolygon(triangle)


class PreviewView(QWidget):
    """The preview page: one item at preview size, with Previous, Next and Back."""

    back_requested = Signal()
    thumbnails_requested = Signal(object)
    #: The page now shows this item index (opened, previous, next).
    item_shown = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.model: GridModel | None = None
        self.cache: ThumbnailCache | None = None
        self.index: int | None = None
        self._pixmap: QPixmap | None = None
        self._waiting_for: int | None = None

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.back = QPushButton("Back to grid")
        self.back.clicked.connect(self.back_requested.emit)
        header.addWidget(self.back)
        self.previous_button = QPushButton("Previous")
        self.previous_button.clicked.connect(self.show_previous)
        header.addWidget(self.previous_button)
        self.next_button = QPushButton("Next")
        self.next_button.clicked.connect(self.show_next)
        header.addWidget(self.next_button)
        self.caption = QLabel("")
        self.caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(self.caption, stretch=1)
        layout.addLayout(header)

        self.image = QLabel("")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.image.setMinimumSize(QSize(64, 64))
        self.image.setStyleSheet("background: #202020; color: #dddddd;")
        layout.addWidget(self.image, stretch=1)

        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setStyleSheet(f"color: {MUTED};")
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.detail)

    def attach(self, model: GridModel, cache: ThumbnailCache | None) -> None:
        self.model = model
        self.cache = cache

    @property
    def has_image(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    def show_item(self, index: int) -> None:
        if self.model is None or not (0 <= index < len(self.model)):
            return
        self.index = index
        item = self.model.item(index)
        self._pixmap = None
        self._waiting_for = None
        total = len(self.model)
        self.caption.setText(f"{index + 1} of {total}: {item.name}")
        marks = [
            text
            for flag, text in (
                (item.needs_review, "needs a date"),
                (item.duplicate, "saved more than once"),
                (item.members, f"{item.group_size} copies"),
                (item.variants, f"{item.variant_size} similar photos"),
                (not item.variants and item.in_variant_group, "one of several similar photos"),
                (item.kind in KIND_MARKS, f"{item.kind}"),
                (item.live, "Live Photo"),
                (item.video, "video"),
            )
            if flag
        ]
        where = "in your folders" if item.placed else "waiting to be put in folders"
        when = item.chosen or "no date"
        self.detail.setText(
            f"{Path(item.path).name}\n{person_name(item.account)}, {where}, {when}" + (f"; {', '.join(marks)}" if marks else "")
        )
        self.previous_button.setEnabled(index > 0)
        self.next_button.setEnabled(index + 1 < total)
        self._load(item, request=True)
        self.item_shown.emit(index)

    def stop_waiting(self) -> None:
        """Forget any batch the page is waiting on: leaving the page, or a new read of the catalog."""
        self._waiting_for = None

    def _load(self, item: BrowserItem, *, request: bool) -> None:
        """Paint the preview entry, or its placeholder words.

        With `request`, an absent entry is asked for once (`show_item`:
        opening the page, previous, next, or a refresh). Without, which is
        how a finished batch calls back, an entry still absent settles as
        unavailable rather than asking again: a missing original, a hash
        that no longer matches, or a cache that cannot be written would
        otherwise keep one job and one audit line after another going.
        """
        if self.cache is None:
            self.image.setText("No thumbnail cache.")
            return
        lookup = self.cache.lookup(item.file_id, item.sha256, SIZE_PREVIEW)
        if lookup.ready and lookup.path is not None:
            pixmap = QPixmap(str(lookup.path))
            if not pixmap.isNull():
                self._pixmap = pixmap
                self._fit()
                return
            self.image.setText("The preview could not be read.")
            return
        if lookup.status == LOOKUP_PLACEHOLDER:
            if lookup.reason == PLACEHOLDER_VIDEO:
                self.image.setText("Video. A frame and the duration come in a later slice.")
            elif lookup.reason == PLACEHOLDER_UNSUPPORTED:
                self.image.setText("HEIC: no HEIF decoder in this build.")
            else:
                self.image.setText("This file could not be decoded.")
            return
        if not request:
            self.image.setText(PREVIEW_UNAVAILABLE)
            return
        self.image.setText("Making the preview...")
        self._waiting_for = item.file_id
        self.thumbnails_requested.emit([item.file_id])

    def thumbnails_done(self, file_ids: Sequence[int]) -> None:
        """A batch finished: paint the entry it made, or settle the page if it made none."""
        if self._waiting_for is None or self.index is None or self.model is None:
            return
        if self._waiting_for not in {int(f) for f in file_ids}:
            return
        self._waiting_for = None
        self._load(self.model.item(self.index), request=False)

    def show_previous(self) -> None:
        if self.index is not None and self.index > 0:
            self.show_item(self.index - 1)

    def show_next(self) -> None:
        if self.index is not None and self.model is not None and self.index + 1 < len(self.model):
            self.show_item(self.index + 1)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Left:
            self.show_previous()
        elif event.key() == Qt.Key.Key_Right:
            self.show_next()
        elif event.key() == Qt.Key.Key_Escape:
            self.back_requested.emit()
        else:
            super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        if self._pixmap is None:
            return
        size = self.image.size()
        if size.width() < 8 or size.height() < 8:
            return
        self.image.setPixmap(
            self._pixmap.scaled(size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )


class FilterBar(QWidget):
    """The filter row: eight choices and a name box. Emits the whole `BrowserFilter` on any change."""

    changed = Signal(object)

    def __init__(self, sources: Sequence[str], parent=None) -> None:
        super().__init__(parent)
        self._syncing = False
        self._base_filter = BrowserFilter()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)
        self.filter_dialog = QDialog(self)
        self.filter_dialog.setWindowTitle("Filter photos")
        self.filter_dialog.setWindowFlag(Qt.WindowType.Popup)
        #: The panel's contents sit in a scroll area so that, on a screen too
        #: small for all of it, it scrolls instead of running off the edge.
        filter_panel = QWidget()
        scrollable_panel(self.filter_dialog, filter_panel)
        dialog_layout = QVBoxLayout(filter_panel)
        dialog_layout.setContentsMargins(16, 16, 16, 16)
        dialog_layout.setSpacing(10)

        cols = QHBoxLayout()
        cols.setSpacing(16)

        left_col = QVBoxLayout()
        left_col.setSpacing(8)
        left_col.addWidget(QLabel("<b>Which photos</b>"))
        left_col.addWidget(QLabel("Photo or video:"))
        self.media = QComboBox()
        self.media.addItem("Photos and videos", None)
        for media in MEDIA_TYPES:
            self.media.addItem(MEDIA_WORDS.get(media, MEDIA_LABELS[media]), media)
        left_col.addWidget(self.media)

        left_col.addWidget(QLabel("Whose photos:"))
        self.source = QComboBox()
        self.source.addItem("Everyone's", None)
        for source in sources:
            self.source.addItem(person_name(source), source)
        left_col.addWidget(self.source)

        left_col.addWidget(QLabel("Show:"))
        self.state = QComboBox()
        self.state.addItem("All photos", None)
        for state in STATES:
            self.state.addItem(STATE_WORDS.get(state, STATE_LABELS[state]), state)
        left_col.addWidget(self.state)

        left_col.addWidget(QLabel("Year:"))
        self.year = QComboBox()
        self.year.addItem("Any year", None)
        left_col.addWidget(self.year)

        left_col.addWidget(QLabel("Month:"))
        self.month = QComboBox()
        self.month.addItem("Any month", None)
        for number, name in enumerate(MONTH_NAMES, start=1):
            self.month.addItem(name, f"{number:02d}")
        left_col.addWidget(self.month)

        cols.addLayout(left_col)

        right_col = QVBoxLayout()
        right_col.setSpacing(8)
        right_col.addWidget(QLabel("<b>More</b>"))

        right_col.addWidget(QLabel("Date:"))
        self.confidence = QComboBox()
        self.confidence.addItem("Any date", None)
        for confidence in CONFIDENCES:
            self.confidence.addItem(DATE_WORDS.get(confidence, "Date missing"), confidence)
        right_col.addWidget(self.confidence)

        right_col.addWidget(QLabel("Photos, screenshots or documents:"))
        self.kind = QComboBox()
        self.kind.addItem("Anything", None)
        for kind in KIND_FILTERS:
            self.kind.addItem(KIND_WORDS.get(kind, KIND_FILTER_LABELS[kind]), kind)
        right_col.addWidget(self.kind)

        right_col.addWidget(QLabel("iCloud:"))
        self.cloud = QComboBox()
        self.cloud.addItem("Anywhere", None)
        for cloud in CLOUD_FILTERS:
            self.cloud.addItem(CLOUD_WORDS.get(cloud, CLOUD_FILTER_LABELS[cloud]), cloud)
        self.cloud.setToolTip("Whether PhotoFlow has checked that iCloud holds a copy.")
        right_col.addWidget(self.cloud)

        right_col.addWidget(QLabel("Why the date is unsure:"))
        self.reason = QComboBox()
        self.reason.addItem("Any reason", None)
        for reason in REASONS:
            self.reason.addItem(REASON_WORDS.get(reason, "Needs a date"), reason)
        right_col.addWidget(self.reason)

        right_col.addWidget(QLabel("Tag:"))
        self.tag = QComboBox()
        self.tag.addItem("Any tag", None)
        self.tag.setToolTip("Words PhotoFlow noticed. Search finds these words.")
        self.tag.hide()

        cols.addLayout(right_col)
        dialog_layout.addLayout(cols)

        name_layout = QHBoxLayout()
        name_layout.addWidget(QLabel("File name:"))
        self.name = QLineEdit()
        self.name.setPlaceholderText("File name contains...")
        self.name.setClearButtonEnabled(True)
        name_layout.addWidget(self.name, 1)
        dialog_layout.addLayout(name_layout)

        btn_layout = QHBoxLayout()
        self.clear_button = QPushButton("Clear filters")
        self.clear_button.clicked.connect(lambda: self.set_filter(BrowserFilter(), emit=True))
        btn_layout.addWidget(self.clear_button)
        btn_layout.addStretch(1)
        close_button = QPushButton("Done")
        close_button.clicked.connect(self.filter_dialog.close)
        btn_layout.addWidget(close_button)
        dialog_layout.addLayout(btn_layout)
        #: Slice 19: the search box. Plain words and a few structured terms
        #: (years, months, "last summer", Christmas, screenshot, video,
        #: duplicates, an album, a source, a person) read by
        #: `photoflow.search`; the chips show how the words were read.
        self.query = QLineEdit()
        self.query.setPlaceholderText("Search photos, dates, albums and people...")
        self.query.setClearButtonEnabled(True)
        self.query.setToolTip(
            "Years, months, seasons and holidays, screenshot or video, duplicates or photos that need a date, "
            "whose photos, an album, a photo book year, a person's name, and plain words over names, albums, "
            "people and captions."
        )
        header = QHBoxLayout()
        self.filter_button = QPushButton("Filter")
        self.filter_button.clicked.connect(self._show_filters)
        header.addWidget(self.query, stretch=1)
        header.addWidget(self.filter_button)
        outer.addLayout(header)

        for combo in (self.year, self.month, self.media, self.source, self.state, self.confidence, self.kind, self.reason, self.cloud, self.tag):
            combo.currentIndexChanged.connect(self._on_change)
        self._name_timer = QTimer(self)
        self._name_timer.setSingleShot(True)
        self._name_timer.setInterval(NAME_FILTER_DELAY_MS)
        self._name_timer.timeout.connect(self._on_change)
        self.name.textEdited.connect(lambda _text: self._name_timer.start())
        self.name.returnPressed.connect(self._on_change)
        self._query_timer = QTimer(self)
        self._query_timer.setSingleShot(True)
        self._query_timer.setInterval(QUERY_DELAY_MS)
        self._query_timer.timeout.connect(self._on_change)
        self.query.textEdited.connect(lambda _text: self._query_timer.start())
        self.query.returnPressed.connect(self._on_change)

    def _show_filters(self) -> None:
        show_popup_for(self.filter_dialog, self.filter_button)

    def set_years(self, years: Sequence[str]) -> None:
        """Refill the year choices from a read, keeping the chosen year if it is still there."""
        chosen = self.year.currentData()
        self._syncing = True
        try:
            self.year.clear()
            self.year.addItem("Any year", None)
            for year in years:
                self.year.addItem(year, year)
            if chosen is not None and chosen not in years:
                self.year.addItem(chosen, chosen)
            self._select(self.year, chosen)
        finally:
            self._syncing = False

    def set_tags(self, tags) -> None:
        """Refill the tag choices from a read (`(tag, count)` pairs), keeping the chosen tag if it is still there."""
        chosen = self.tag.currentData()
        self._syncing = True
        try:
            self.tag.clear()
            self.tag.addItem("Any tag", None)
            names = []
            for tag, count in tags:
                self.tag.addItem(f"{tag} ({count})", tag)
                names.append(tag)
            if chosen is not None and chosen not in names:
                self.tag.addItem(chosen, chosen)
            self._select(self.tag, chosen)
        finally:
            self._syncing = False

    def current(self) -> BrowserFilter:
        return BrowserFilter(
            year=self.year.currentData(),
            month=self.month.currentData(),
            media=self.media.currentData(),
            source=self.source.currentData(),
            state=self.state.currentData(),
            confidence=self.confidence.currentData(),
            name=self.name.text(),
            kind=self.kind.currentData(),
            reason=self.reason.currentData(),
            cloud=self.cloud.currentData(),
            query=self.query.text(),
            tag=self.tag.currentData(),
            album=self._base_filter.album,
            person=self._base_filter.person,
            file_ids=self._base_filter.file_ids,
        )

    def set_filter(self, browser_filter: BrowserFilter, *, emit: bool = False) -> None:
        """Show a filter in the widgets without re-querying, unless `emit`."""
        self._base_filter = browser_filter
        self._syncing = True
        try:
            if browser_filter.year is not None and self.year.findData(browser_filter.year) < 0:
                self.year.addItem(browser_filter.year, browser_filter.year)
            self._select(self.year, browser_filter.year)
            self._select(self.month, browser_filter.month)
            self._select(self.media, browser_filter.media)
            if browser_filter.source is not None and self.source.findData(browser_filter.source) < 0:
                self.source.addItem(person_name(browser_filter.source), browser_filter.source)
            self._select(self.source, browser_filter.source)
            self._select(self.state, browser_filter.state)
            self._select(self.confidence, browser_filter.confidence)
            self._select(self.kind, browser_filter.kind)
            self._select(self.reason, browser_filter.reason)
            self._select(self.cloud, browser_filter.cloud)
            if browser_filter.tag is not None and self.tag.findData(browser_filter.tag) < 0:
                self.tag.addItem(browser_filter.tag, browser_filter.tag)
            self._select(self.tag, browser_filter.tag)
            self.name.setText(browser_filter.name)
            if self.query.text() != browser_filter.query:
                self.query.setText(browser_filter.query)
        finally:
            self._syncing = False
        if emit:
            self.changed.emit(self.current())

    @staticmethod
    def _select(combo: QComboBox, value) -> None:
        position = combo.findData(value) if value is not None else 0
        combo.setCurrentIndex(position if position >= 0 else 0)

    def set_sources(self, sources: Sequence[str]) -> None:
        """Replace the source choices, keeping the chosen one if it is still configured."""
        chosen = self.source.currentData()
        self.source.blockSignals(True)
        self.source.clear()
        self.source.addItem("Everyone's", None)
        for source in sources:
            self.source.addItem(person_name(source), source)
        self.source.setCurrentIndex(max(self.source.findData(chosen), 0))
        self.source.blockSignals(False)
        if chosen is not None and self.source.currentData() is None:
            self._on_change()

    def _on_change(self) -> None:
        if self._syncing:
            return
        self._name_timer.stop()
        self._query_timer.stop()
        self.changed.emit(self.current())


class ChipRow(QWidget):
    """The active filters as removable chips. Clicking a chip removes that filter."""

    removed = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self.count = QLabel("")
        self._layout.addWidget(self.count)
        self._layout.addStretch(1)
        self.chips: list[QPushButton] = []

    def show_filter(self, browser_filter: BrowserFilter, count_text: str, albums=(), parsed=None, people=()) -> None:
        """The chips for `browser_filter`; `albums` and `people` (the index's lists) name those chips by label.

        `parsed` (slice 19, the index's parse of the query) gives one chip
        per term the words were read as; without it the query is one chip.
        """
        for chip in self.chips:
            self._layout.removeWidget(chip)
            chip.hide()
            chip.deleteLater()
        self.chips = []
        self.count.setText(count_text)
        for position, (key, label) in enumerate(browser_filter.chips(albums, parsed, people)):
            label = plain_chip(key, label, browser_filter)
            chip = QPushButton(f"{label}  ×")
            chip.setToolTip(f"Remove the {label} filter")
            chip.setProperty("chip_key", key)
            chip.clicked.connect(lambda _checked=False, key=key: self.removed.emit(key))
            self._layout.insertWidget(1 + position, chip)
            self.chips.append(chip)
        self.setVisible(True)

    def labels(self) -> list[str]:
        return [chip.text()[: -len("  ×")] for chip in self.chips]


class SelectionBar(QWidget):
    """The selection bar (slice 14): the count, and the batch actions that fit the selection.

    Shown while anything is selected. Every action is one `BATCH` job
    through `BatchModel`, never one job per file and never the CLI as a
    subprocess; the worker's report lands in `show_report`, with the
    refused files listed and a button that re-selects exactly those.
    """

    #: Select every cell the grid shows (the current filter's result).
    select_all_requested = Signal()
    #: Clear the selection.
    clear_requested = Signal()
    #: Re-select these file ids (the refused list of the last batch).
    reselect_requested = Signal(object)
    #: Slice 21: compare models on the selected files (their ids).
    compare_requested = Signal(object)

    def __init__(self, submit, parent=None) -> None:
        super().__init__(parent)
        self.model = BatchModel(submit)
        self._selected_ids: tuple[int, ...] = ()
        self.refused_ids: tuple[int, ...] = ()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        top = QVBoxLayout()
        self.count = QLabel("")
        self.count.setStyleSheet("font-weight: bold;")
        top.addWidget(self.count)
        self.select_all_button = QPushButton("Select all shown")
        self.select_all_button.setToolTip("Every cell the current filter shows (Ctrl+A in the grid).")
        self.select_all_button.clicked.connect(self.select_all_requested.emit)
        top.addWidget(self.select_all_button)
        self.clear_button = QPushButton("Clear selection")
        self.clear_button.clicked.connect(self.clear_requested.emit)
        top.addWidget(self.clear_button)
        top.addSpacing(16)
        top.addWidget(QLabel("Use a date from:"))
        self.sources = QComboBox()
        self.sources.setToolTip("Only the sources every selected file has a candidate from are offered.")
        top.addWidget(self.sources)
        self.accept_button = QPushButton("Use this date for all")
        self.accept_button.clicked.connect(self._on_accept)
        top.addWidget(self.accept_button)
        top.addSpacing(16)
        top.addWidget(QLabel("Kind:"))
        self.kinds = QComboBox()
        for kind in BATCH_KINDS:
            self.kinds.addItem(KIND_LABELS[kind], kind)
        top.addWidget(self.kinds)
        self.kind_button = QPushButton("Change type for all")
        self.kind_button.clicked.connect(self._on_kind)
        top.addWidget(self.kind_button)
        top.addStretch(1)
        layout.addLayout(top)

        dates = QVBoxLayout()
        dates.addWidget(QLabel("Date:"))
        self.date = QLineEdit()
        self.date.setPlaceholderText("2025-04-12 or 2025-04-12T14:03")
        dates.addWidget(self.date, stretch=1)
        self.set_button = QPushButton("Set date for photos that need one")
        self.set_button.setToolTip("Give every selected photo that needs a date this date; PhotoFlow then puts them in your folders.")
        self.set_button.clicked.connect(self._on_set)
        dates.addWidget(self.set_button)
        self.correct_button = QPushButton("Change date for photos in my folders")
        self.correct_button.setToolTip("Change the date of every selected photo in your folders. You can undo it.")
        self.correct_button.clicked.connect(self._on_correct)
        dates.addWidget(self.correct_button)
        self.undo_button = QPushButton("Undo corrections")
        self.undo_button.clicked.connect(self._on_undo)
        dates.addWidget(self.undo_button)
        dates.addSpacing(16)
        self.consolidate_button = QPushButton("Remove extra copies")
        self.consolidate_button.setToolTip(
            "For every set of duplicates or similar photos you selected, keep the best one and move the others "
            "to Removed. You can put them back. Nothing is deleted."
        )
        self.consolidate_button.clicked.connect(self._on_consolidate)
        dates.addWidget(self.consolidate_button)
        dates.addSpacing(16)
        albums = QVBoxLayout()
        albums.addWidget(QLabel("Album:"))
        #: Slice 16: the album to add the selection to, typed (a new album)
        #: or picked (one of the owner's). The worker creates a new name.
        self.album = QComboBox()
        self.album.setEditable(True)
        self.album.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.album.setMinimumWidth(180)
        self.album.setToolTip("Type a new album's name or pick one of yours. No photo moves.")
        albums.addWidget(self.album, stretch=1)
        self.add_album_button = QPushButton("Add to album")
        self.add_album_button.setToolTip("Put every selected file in this album, new or existing, as one batch. Nothing moves.")
        self.add_album_button.clicked.connect(self._on_add_album)
        albums.addWidget(self.add_album_button)
        self.remove_album_button = QPushButton("Remove from album")
        self.remove_album_button.setToolTip(
            "Take every selected file out of the album the grid is filtered to. Offered for your albums; "
            "a book year's members follow the files' dates."
        )
        self.remove_album_button.clicked.connect(self._on_remove_album)
        albums.addWidget(self.remove_album_button)
        albums.addSpacing(16)
        self.compare_button = QPushButton("Compare captions")
        self.compare_button.setToolTip(
            "Open the Compare page with these photos as the targets: two or more profiles caption them side by side, "
            "through the authorization gate, and nothing is stored until you accept a result."
        )
        self.compare_button.clicked.connect(lambda: self.compare_requested.emit(list(self._selected_ids)))
        albums.addWidget(self.compare_button)
        albums.addStretch(1)
        self.reselect_button = QPushButton("Select photos that need attention")
        self.reselect_button.setToolTip("Select just the files the last batch refused or failed on.")
        self.reselect_button.clicked.connect(lambda: self.reselect_requested.emit(list(self.refused_ids)))
        self.reselect_button.setVisible(False)
        albums.addWidget(self.reselect_button)
        layout.addLayout(dates)
        layout.addLayout(albums)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        #: The refused and failed files of the last batch, one line each
        #: with the reason: a bounded, scrollable box, because a camera
        #: dump can refuse hundreds and a label would push the grid away.
        self.refusals = QPlainTextEdit()
        self.refusals.setReadOnly(True)
        self.refusals.setMaximumHeight(96)
        self.refusals.setVisible(False)
        layout.addWidget(self.refusals)
        self.show_selection([])

    def show_selection(self, items: Sequence[BrowserItem]) -> None:
        """Take the selected items and offer what fits them. Hidden when nothing is selected."""
        self.model.replace(items)
        self._selected_ids = tuple(item.file_id for item in items)
        count = len(items)
        self.setVisible(count > 0)
        if count == 0:
            self.count.setText("")
            return
        held, placed, corrected = self.model.held, self.model.placed, self.model.corrected
        grouped = self.model.grouped
        parts = []
        if held:
            parts.append(f"{held} waiting for a date")
        if placed:
            parts.append(f"{placed} in your folders")
        if corrected:
            parts.append(f"{corrected} with changed dates")
        if grouped:
            parts.append(f"{grouped} with copies or look-alikes")
        self.count.setText(f"{count} selected" + (f" ({', '.join(parts)})" if parts else ""))
        chosen = self.sources.currentData()
        self.sources.clear()
        for source in self.model.sources:
            name = {"exif": "Camera", "icloud_asset_date": "iCloud", "filesystem": "File", "filename": "File name"}.get(source, "Date")
            self.sources.addItem(name, source)
        if chosen is not None and self.sources.findData(chosen) >= 0:
            # A read re-offers the same sources: the owner's pick stays.
            self.sources.setCurrentIndex(self.sources.findData(chosen))
        self.accept_button.setEnabled(bool(self.model.sources))
        self.set_button.setEnabled(held > 0)
        self.correct_button.setEnabled(placed > 0)
        self.undo_button.setEnabled(corrected > 0)
        self.consolidate_button.setEnabled(grouped > 0)
        self.kind_button.setEnabled(True)
        self._offer_albums()

    def set_albums(self, albums, active: str | None) -> None:
        """The albums the last read listed and the grid's album filter (slice 16): what the album row offers."""
        self.model.set_albums(albums, active)
        self._offer_albums()

    def _offer_albums(self) -> None:
        typed = self.album.currentText()
        self.album.blockSignals(True)
        try:
            self.album.clear()
            for name in self.model.album_choices:
                self.album.addItem(name)
            self.album.setEditText(typed)
        finally:
            self.album.blockSignals(False)
        active = self.model.active_album
        self.remove_album_button.setEnabled(active is not None and len(self.model) > 0)
        self.remove_album_button.setText(f"Remove from {active!r}" if active is not None else "Remove from album")
        self.add_album_button.setEnabled(len(self.model) > 0)

    def show_report(self, report: BatchReport) -> None:
        """The worker's report: the counts, the refused files with their reasons, and the re-select button."""
        self.refused_ids = report.refused_ids
        self.reselect_button.setVisible(bool(self.refused_ids))
        if self.refused_ids:
            self.reselect_button.setText(f"Select photos needing attention ({len(self.refused_ids)})")
        self._say(f"Updated {report.applied} photos. {len(self.refused_ids)} need attention.", error=not report.ok)
        names = {item.file_id: item.name for item in self.model.items}
        self.refusals.setPlainText("\n".join(f"{names.get(item.file_id, 'Photo')}: could not complete this action" for item in report.refused_items))
        self.refusals.setVisible(bool(self.refused_ids))

    def show_failure(self, message: str) -> None:
        self._say(message, error=True)

    def _on_accept(self) -> None:
        self._run(lambda: self.model.accept(str(self.sources.currentData() or "")))

    def _on_set(self) -> None:
        if self._run(lambda: self.model.set_date(self.date.text())):
            self.date.clear()

    def _on_correct(self) -> None:
        if self._run(lambda: self.model.correct(self.date.text())):
            self.date.clear()

    def _on_undo(self) -> None:
        self._run(self.model.undo)

    def _on_consolidate(self) -> None:
        self._run(self.model.consolidate)

    def _on_kind(self) -> None:
        self._run(lambda: self.model.set_kind(str(self.kinds.currentData() or "")))

    def _on_add_album(self) -> None:
        self._run(lambda: self.model.add_to_album(self.album.currentText()))

    def _on_remove_album(self) -> None:
        self._run(self.model.remove_from_album)

    def _run(self, action) -> bool:
        try:
            job = action()
        except BatchError as exc:
            self._say(str(exc), error=True)
            return False
        self.reselect_button.setVisible(False)
        self.refusals.setVisible(False)
        self._say("Working on the selected photos…")
        return True

    def _say(self, text: str, *, error: bool = False) -> None:
        self.status.setStyleSheet("color: #b3261e;" if error else "")
        self.status.setText(text)


def _friendly_error_reason(msg: str | None) -> str:
    low = str(msg or "").lower()
    if "lock" in low or "busy" in low:
        return "PhotoFlow is in use by another program"
    if "not a database" in low or "corrupt" in low or "malformed" in low:
        return "the file PhotoFlow keeps its records in looks damaged"
    if "unable to open" in low or "no such file" in low or "not found" in low or "cannot open" in low:
        return "the file PhotoFlow keeps its records in could not be found"
    if "permission" in low or "access denied" in low:
        return "PhotoFlow does not have permission to read the catalog file"
    return "the catalog file could not be read"


class BrowserTab(QWidget):
    """The tab: the filters, the month list, the grid, the preview page, the inspector, and the engine plumbing."""

    #: Slice 21: the selection bar asked for the Compare page over these file ids (the window routes it).
    compare_requested = Signal(object)
    event_requested = Signal(int)
    sync_requested = Signal()
    sources_requested = Signal()
    #: The landing banner's "Change schedule" (the window opens Settings, New photos).
    schedule_requested = Signal()

    def __init__(self, controller, config, context=None, parent=None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._config = config
        self.index: BrowserIndex | None = None
        self.filter = BrowserFilter()
        self._refresh_pending = False
        self._refresh_again = False
        self._in_flight_filter = BrowserFilter()
        self._index_changed = False
        self._summary_base = ""
        self._last_loaded_at = None
        self._inspect_pending: int | None = None
        self._inspect_again: int | None = None
        #: A Dashboard shortcut's file ids, with the filter they were asked
        #: under: selected when the read with that filter lands, not when
        #: an older read still in flight does.
        self._pending_selection: tuple[BrowserFilter, tuple[int, ...]] | None = None
        self.state = UiState(state_path_for(config))
        self.review_model = NeedsReviewModel(controller.submit if controller is not None else (lambda job: False))
        self._review_images = {}
        self._queue_mode = None
        self._queue_pages = 1
        self._queue_rendered = 0
        self._keeper_choices: dict[int, int] = {}
        self._card_status = {}
        self._notice = ""
        self._pending_card = None
        self._pending_screenshot = {}
        self._failed_local_copies = {}
        self._repair_results = {}
        self._pending_icloud_repairs = {}
        self._queue_counts = {}
        #: The Removed view is open (the tree's Removed entry), and what the worker last read of it.
        self._removed_open = False
        self._removed_result: RemovedResult | None = None
        #: The removal just made, for the "Put back" beside its notice (`r<n>`).
        self._last_removal = ""
        self._removed_count = 0
        self._bulk_duplicates = False

        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.summary = QLabel("Not refreshed yet." if config is not None else "Set up your folders in Settings.")
        bar.addWidget(self.summary, stretch=1)
        self.inspector_button = QPushButton("Photo panel")
        self.inspector_button.setCheckable(True)
        self.inspector_button.setToolTip("Show the photo details beside the photos again.")
        self.inspector_button.toggled.connect(self.show_inspector)
        # The panel is simply there beside the photos; the button shows only while it is hidden, to bring it back.
        self.inspector_button.setText("Show photo details")
        self.inspector_button.setVisible(False)
        bar.addWidget(self.inspector_button)
        layout.addLayout(bar)
        self.words_notice = QWidget()
        words_row = QHBoxLayout(self.words_notice)
        self.words_explanation = QLabel("")
        self.words_explanation.setWordWrap(True)
        words_row.addWidget(self.words_explanation, 1)
        words_close = QPushButton("Got it")
        words_close.clicked.connect(self.words_notice.hide)
        words_row.addWidget(words_close)
        self.words_notice.hide()
        layout.addWidget(self.words_notice)
        self._event_target = None
        self._event_token = None
        self.event_bar = QWidget()
        event_row = QHBoxLayout(self.event_bar)
        self.event_title = QLabel("")
        event_row.addWidget(self.event_title, 1)
        self.event_rename = QPushButton("Rename event")
        self.event_rename.clicked.connect(lambda: self.event_requested.emit(self.filter.album_id))
        event_row.addWidget(self.event_rename)
        self.event_add = QPushButton("Add photos to this event")
        self.event_add.clicked.connect(self._event_add_clicked)
        event_row.addWidget(self.event_add)
        self.event_cancel = QPushButton("Cancel adding photos")
        self.event_cancel.clicked.connect(self._cancel_event_add)
        event_row.addWidget(self.event_cancel)
        self.event_remove = QPushButton("Take selected photos out")
        self.event_remove.clicked.connect(self._event_remove_clicked)
        event_row.addWidget(self.event_remove)
        self.event_manage = QPushButton("Event details")
        self.event_manage.clicked.connect(lambda: self.event_requested.emit(self.filter.album_id))
        event_row.addWidget(self.event_manage)
        self.event_bar.hide()
        layout.addWidget(self.event_bar)
        self.event_note = QLabel("")
        self.event_note.setWordWrap(True)
        layout.addWidget(self.event_note)
        self.event_undo = QPushButton("Undo event change")
        self.event_undo.hide()
        self.event_undo.clicked.connect(self._event_undo_clicked)
        layout.addWidget(self.event_undo)
        self.notice = QLabel("")
        self.notice.setWordWrap(True)
        self.notice.hide()
        layout.addWidget(self.notice)
        # What a removal just did, with the one click that takes it back.
        self.removal_notice = QWidget()
        removal_row = QHBoxLayout(self.removal_notice)
        removal_row.setContentsMargins(0, 0, 0, 0)
        self.removal_text = QLabel("")
        self.removal_text.setWordWrap(True)
        removal_row.addWidget(self.removal_text, 1)
        self.removal_undo = QPushButton("Put back")
        self.removal_undo.clicked.connect(self._undo_removal)
        removal_row.addWidget(self.removal_undo)
        self.removal_show = QPushButton("Show Removed")
        self.removal_show.setProperty("variant", "ghost")
        self.removal_show.clicked.connect(self.open_removed)
        removal_row.addWidget(self.removal_show)
        self.removal_dismiss = QPushButton("Dismiss")
        self.removal_dismiss.setProperty("variant", "ghost")
        self.removal_dismiss.clicked.connect(self.removal_notice.hide)
        removal_row.addWidget(self.removal_dismiss)
        self.removal_notice.hide()
        layout.addWidget(self.removal_notice)
        # The one-line banner the first run lands on (board frame F3), with Dismiss.
        self.banner = QWidget()
        banner_row = QHBoxLayout(self.banner)
        banner_row.setContentsMargins(0, 0, 0, 0)
        banner_row.setSpacing(8)
        self.banner_text = QLabel("")
        self.banner_text.setProperty("lattice", "banner")
        self.banner_text.setWordWrap(True)
        banner_row.addWidget(self.banner_text, stretch=1)
        self.banner_action = QPushButton("")
        self.banner_action.setProperty("variant", "ghost")
        self.banner_action.clicked.connect(self.schedule_requested.emit)
        self.banner_action.hide()
        banner_row.addWidget(self.banner_action)
        self.banner_dismiss = QPushButton("Dismiss")
        self.banner_dismiss.setProperty("variant", "ghost")
        self.banner_dismiss.clicked.connect(self.clear_banner)
        banner_row.addWidget(self.banner_dismiss)
        self.banner.hide()
        layout.addWidget(self.banner)
        self.error_banner = QWidget()
        error_row = QHBoxLayout(self.error_banner)
        error_row.setContentsMargins(0, 0, 0, 0)
        self.error_text = QLabel("")
        self.error_text.setWordWrap(True)
        error_row.addWidget(self.error_text, stretch=1)
        self.error_retry = QPushButton("Try again")
        self.error_retry.clicked.connect(self.request_refresh)
        error_row.addWidget(self.error_retry)
        self.error_banner.hide()
        layout.addWidget(self.error_banner)

        sources = list(config.source_names()) if config is not None else []
        self.filters = FilterBar(sources)
        self.filters.changed.connect(self.set_filter)
        layout.addWidget(self.filters)
        self.chips = ChipRow()
        self.chips.removed.connect(self._on_chip_removed)
        layout.addWidget(self.chips)
        self.selection_tools = QWidget()
        selection_tools = QHBoxLayout(self.selection_tools)
        selection_tools.setContentsMargins(0, 0, 0, 0)
        self.selection_count = QLabel("")
        selection_tools.addWidget(self.selection_count)
        self.selection_all = QPushButton("Select all")
        self.selection_all.setToolTip("Select every photo these filters show (Ctrl+A).")
        self.selection_all.clicked.connect(self.select_all)
        selection_tools.addWidget(self.selection_all)
        self.selection_date = QPushButton("Set date…")
        self.selection_album = QPushButton("Add to album…")
        self.selection_kind = QPushButton("Mark as…")
        self.selection_more = QPushButton("More")
        self.selection_clear = QPushButton("Clear")
        for button in (self.selection_date, self.selection_album, self.selection_kind, self.selection_more, self.selection_clear):
            selection_tools.addWidget(button)
        selection_tools.addStretch(1)
        # Remove sits apart at the far end, outlined in red: the one action here that takes photos out.
        self.selection_remove = QPushButton("Remove…")
        self.selection_remove.setObjectName("selection-remove")
        self.selection_remove.setStyleSheet(
            "QPushButton#selection-remove { color: #a22c1c; border: 1px solid #a22c1c; }"
            "QPushButton#selection-remove:disabled { color: palette(mid); border-color: palette(mid); }"
        )
        self.selection_remove.setToolTip(
            "Take the selected photos out of your photos and put them in Removed. You can put them back (Delete)."
        )
        self.selection_remove.clicked.connect(self.remove_selected)
        selection_tools.addWidget(self.selection_remove)
        self.selection_tools.hide()
        layout.addWidget(self.selection_tools)
        self.selection_bar = SelectionBar(controller.submit if controller is not None else (lambda job: False))
        self.selection_bar.select_all_requested.connect(self.select_all)
        self.selection_bar.clear_requested.connect(lambda: self.select_file(None))
        self.selection_bar.reselect_requested.connect(self.select_ids)
        # Slice 21: the bar's compare button, offered only with AI on.
        self.selection_bar.compare_button.setVisible(bool(getattr(getattr(config, "ai", None), "enabled", False)))
        self.selection_bar.compare_requested.connect(self.compare_requested.emit)
        self.selection_dialog = QDialog(self)
        self.selection_dialog.setWindowTitle("Selected photos")
        selection_layout = QVBoxLayout(self.selection_dialog)
        selection_scroll = QScrollArea()
        selection_scroll.setWidgetResizable(True)
        selection_scroll.setWidget(self.selection_bar)
        selection_layout.addWidget(selection_scroll)
        self.selection_dialog.resize(500, 600)
        self.selection_date.clicked.connect(lambda: self._open_selection_action(self.selection_bar.date))
        self.selection_album.clicked.connect(lambda: self._open_selection_action(self.selection_bar.album))
        self.selection_kind.clicked.connect(lambda: self._open_selection_action(self.selection_bar.kinds))
        self.selection_more.clicked.connect(self.selection_dialog.show)
        self.selection_clear.clicked.connect(lambda: self.select_file(None))
        self.actions_button = QPushButton("Selection actions")
        self.actions_button.clicked.connect(self.selection_dialog.show)
        self.actions_button.setEnabled(False)
        # The actions row appears by itself when photos are selected.
        self.actions_button.setVisible(False)
        bar.addWidget(self.actions_button)

        body = QHBoxLayout()
        splitter = QSplitter(Qt.Orientation.Horizontal)
        side_host = QWidget()
        side_host.setMinimumWidth(135)
        side_host.setMaximumWidth(230)
        side = QVBoxLayout(side_host)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemClicked.connect(self._tree_clicked)
        side.addWidget(self.tree, stretch=1)
        side.setContentsMargins(0, 0, 0, 0)
        splitter.addWidget(side_host)

        self.pages = QStackedWidget()
        self.grid = GridView()
        self.grid.cell_activated.connect(self.open_preview)
        self.grid.cell_selected.connect(self._on_cell_selected)
        self.grid.selection_changed.connect(self._on_selection_changed)
        self.grid.group_toggled.connect(self._on_group_toggled)
        self.grid.thumbnails_requested.connect(self._request_thumbnails)
        self.grid.remove_requested.connect(self.remove_selected)
        self.pages.addWidget(self.grid)
        self.preview = PreviewView()
        self.preview.back_requested.connect(self.show_grid)
        self.preview.thumbnails_requested.connect(self._request_thumbnails)
        self.preview.item_shown.connect(self._on_preview_shown)
        self.pages.addWidget(self.preview)
        self.review_scroll = QScrollArea()
        self.review_scroll.setWidgetResizable(True)
        self.review_scroll.viewport().installEventFilter(self)
        self.review_host = QWidget()
        self.review_layout = QVBoxLayout(self.review_host)
        self.review_scroll.setWidget(self.review_host)
        self.pages.addWidget(self.review_scroll)
        self.empty_page = QWidget()
        empty_layout = QVBoxLayout(self.empty_page)
        empty_layout.addStretch(1)
        self.empty_text = QLabel()
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_text.setWordWrap(True)
        empty_layout.addWidget(self.empty_text)
        self.empty_sync_button = QPushButton("Check now")
        self.empty_sync_button.clicked.connect(self.sync_requested.emit)
        empty_layout.addWidget(self.empty_sync_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self.empty_import_button = QPushButton("Add a folder…")
        self.empty_import_button.clicked.connect(self.sources_requested.emit)
        empty_layout.addWidget(self.empty_import_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self.clear_empty_button = QPushButton("Clear filters and search")
        self.clear_empty_button.clicked.connect(lambda: self.set_filter(BrowserFilter()))
        empty_layout.addWidget(self.clear_empty_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self.retry_button = QPushButton("Try again")
        self.retry_button.clicked.connect(self.request_refresh)
        empty_layout.addWidget(self.retry_button, alignment=Qt.AlignmentFlag.AlignCenter)
        empty_layout.addStretch(1)
        self.pages.addWidget(self.empty_page)
        self.removed_page = removed_ui.RemovedPage(self._removed_picture)
        self.removed_page.requested.connect(self._submit_removed)
        self.pages.addWidget(self.removed_page)
        grid_host = QWidget()
        grid_layout = QVBoxLayout(grid_host)
        grid_layout.setContentsMargins(0, 0, 0, 0)
        grid_layout.addWidget(self.pages, stretch=1)
        size_row = QHBoxLayout()
        self.progress_note = QLabel("")
        self.progress_note.setWordWrap(True)
        size_row.addWidget(self.progress_note, stretch=1)
        size_row.addStretch(1)
        size_row.addWidget(QLabel("Size"))
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(96, 224)
        self.size_slider.setValue(self.grid.model.cell)
        self.size_slider.setMaximumWidth(150)
        self.size_slider.valueChanged.connect(self._set_cell_size)
        size_row.addWidget(self.size_slider)
        grid_layout.addLayout(size_row)
        splitter.addWidget(grid_host)
        splitter.setStretchFactor(1, 1)

        self.inspector = InspectorPane(controller.submit if controller is not None else (lambda job: False))
        self.inspector.export_requested.connect(self._set_export_exclusion)
        self.inspector.add_album_requested.connect(lambda: self._open_selection_action(self.selection_bar.album))
        self.inspector.name_people_requested.connect(self.selection_dialog.show)
        splitter.addWidget(self.inspector)
        self.splitter = splitter
        width = self.state.get("browser.inspector_width", 220)
        splitter.setSizes([200, 600, width if isinstance(width, int) else 220])
        splitter.splitterMoved.connect(self._remember_width)
        body.addWidget(splitter)
        layout.addLayout(body, stretch=1)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._selection_menu)

        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)
            # the documented contract: thumbnails made by the background preparation, and how far it is.
            if hasattr(controller, "thumbnails_ready"):
                controller.thumbnails_ready.connect(self.on_thumbnails_ready)
            if hasattr(controller, "preparation_changed"):
                controller.preparation_changed.connect(self.on_preparation)
        self._tree_signature = None
        self._syncing_inspector = True
        try:
            visible = bool(self.state.get(STATE_KEY_INSPECTOR, True))
            self.inspector_button.setChecked(visible)
            self.inspector.setVisible(visible)
            self.inspector_button.setVisible(not visible)
        finally:
            self._syncing_inspector = False

    def _fill_tree(self, index: BrowserIndex) -> None:
        counts: dict[int, int] = {}
        for item in index.items:
            for person_id, _label in item.approved_people:
                counts[person_id] = counts.get(person_id, 0) + 1
        albums = [
            (album.id, f"{album.label} ({album.count})", album.event,
             album.note or ("A book year; its members follow the files' dates" if album.book_year else ("An accepted event" if album.event else "Your album")))
            for album in index.albums
        ]
        people = [
            (person.id, f"{person.label} ({counts.get(person.id, person.approved_faces)})",
             f"{person.approved_faces} face(s) you put with this name")
            for person in index.people
        ]
        signature = (
            index.years, index.months, tuple(albums), tuple(people), tuple(sorted(self._queue_counts.items())),
            self._queue_mode, self._removed_count, self._removed_open,
        )
        if signature == self._tree_signature:
            return
        self._tree_signature = signature
        self.tree.clear()
        library = QTreeWidgetItem(self.tree, ["All photos"])
        library.setData(0, Qt.ItemDataRole.UserRole, ("all", None))
        for year in index.years:
            parent = QTreeWidgetItem(library, [year])
            parent.setData(0, Qt.ItemDataRole.UserRole, ("year", year))
            for month_year, month, count in index.months:
                if month_year == year:
                    child = QTreeWidgetItem(parent, [f"{MONTH_NAMES[int(month)-1]} ({count})"])
                    child.setData(0, Qt.ItemDataRole.UserRole, ("month", (year, month)))
            parent.setExpanded(year == index.years[0])
        # One "To do" entry, only while something waits.
        waiting = sum(self._queue_counts.get(mode) or 0 for mode in TODO_QUEUES)
        needs = None
        if waiting:
            needs = QTreeWidgetItem(self.tree, [f"To do ({waiting:,})"])
            needs.setData(0, Qt.ItemDataRole.UserRole, ("todo", None))
            if self._queue_mode in TODO_QUEUES:
                self.tree.setCurrentItem(needs)
        # Duplicates and Removed are places of their own, shown while they hold something.
        copies = sum(self._queue_counts.get(mode) or 0 for mode in DUPLICATE_QUEUES)
        if copies or self._queue_mode in DUPLICATE_QUEUES:
            entry = QTreeWidgetItem(self.tree, [f"Duplicates ({copies:,})"])
            entry.setData(0, Qt.ItemDataRole.UserRole, ("duplicates", None))
            entry.setToolTip(0, "Photos saved more than once, and photos that look the same")
            if self._queue_mode in DUPLICATE_QUEUES:
                self.tree.setCurrentItem(entry)
        if self._removed_count or self._removed_open:
            entry = QTreeWidgetItem(self.tree, [f"Removed ({self._removed_count:,})"])
            entry.setData(0, Qt.ItemDataRole.UserRole, ("removed", None))
            entry.setToolTip(0, "Photos you took out. They stay here until you delete them or put them back")
            if self._removed_open:
                self.tree.setCurrentItem(entry)
        album_root = QTreeWidgetItem(self.tree, ["Albums"])
        event_root = QTreeWidgetItem(self.tree, ["Events"])
        event_years = {}
        album_rows = {a.id: a for a in index.albums}
        for album_id, text, event, tip in albums:
            parent = event_root if event else album_root
            if event:
                note = album_rows[album_id].note
                year = note[:4] if len(note) >= 4 and note[:4].isdigit() else "Earlier events"
                if year not in event_years:
                    event_years[year] = QTreeWidgetItem(event_root, [year])
                    event_years[year].setExpanded(True)
                parent = event_years[year]
            item = QTreeWidgetItem(parent, [text])
            item.setData(0, Qt.ItemDataRole.UserRole, ("album", album_id))
            item.setToolTip(0, tip)
        people_root = QTreeWidgetItem(self.tree, ["People"])
        for person_id, text, tip in people:
            item = QTreeWidgetItem(people_root, [text])
            item.setData(0, Qt.ItemDataRole.UserRole, ("person", person_id))
            item.setToolTip(0, tip)
        for root in (library, album_root, event_root, people_root):
            root.setExpanded(True)

    def _tree_clicked(self, item, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        kind, value = data
        if kind == "all":
            self.show_grid()
            self.set_filter(BrowserFilter())
        elif kind == "year":
            self.show_grid()
            self.set_filter(BrowserFilter(year=value))
        elif kind == "month":
            self.show_grid()
            self.set_filter(BrowserFilter(year=value[0], month=value[1]))
        elif kind == "todo":
            self.open_todo()
        elif kind == "duplicates":
            self.open_duplicates()
        elif kind == "removed":
            self.open_removed()
        elif kind == "queue":
            self.open_queue(value)
        elif kind == "album":
            self._open_album(value)
        elif kind == "person":
            self._open_person(value)

    def open_todo(self) -> None:
        """The "To do" entry: the first queue with something waiting (the one open already, if it still has some)."""
        if self._queue_mode in TODO_QUEUES and self._queue_counts.get(self._queue_mode):
            return
        for mode in TODO_QUEUES:
            if self._queue_counts.get(mode):
                self.open_queue(mode)
                return

    def open_duplicates(self) -> None:
        """The Duplicates entry: exact copies first, then look-alikes (the one open already, if it still has some)."""
        if self._queue_mode in DUPLICATE_QUEUES and self._queue_counts.get(self._queue_mode):
            return
        for mode in DUPLICATE_QUEUES:
            if self._queue_counts.get(mode):
                self.open_queue(mode)
                return
        self.open_queue(DUPLICATE_QUEUES[0])

    def open_removed(self) -> None:
        """The Removed entry: what was taken out, by removal, with Put back and Delete forever."""
        self._removed_open = True
        self._queue_mode = None
        self.removal_notice.hide()
        self.select_file(None)
        self.removed_page.show_result(self._removed_result, timezone=self.index.timezone if self.index else None)
        self.pages.setCurrentWidget(self.removed_page)
        self.set_filter(BrowserFilter(state=STATE_SET_ASIDE))
        self._read_removed()

    def _read_removed(self) -> None:
        if self._controller is not None:
            self._controller.submit(Job(JobKind.REMOVED_LIST, EVERY_SOURCE))

    def _todo_switcher(self) -> QWidget:
        """A row to move between the things waiting; shown only when more than one thing waits."""
        host = QWidget()
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        family = DUPLICATE_QUEUES if self._queue_mode in DUPLICATE_QUEUES else TODO_QUEUES
        waiting = [mode for mode in family if self._queue_counts.get(mode)]
        if len(waiting) > 1:
            row.addWidget(QLabel("<b>Duplicates</b>" if family is DUPLICATE_QUEUES else "<b>To do</b>"))
            for mode in waiting:
                choice = QPushButton(f"{QUEUE_TITLES[mode]} ({self._queue_counts[mode]:,})")
                choice.setCheckable(True)
                choice.setChecked(mode == self._queue_mode)
                choice.clicked.connect(lambda _checked=False, mode=mode: self.open_queue(mode))
                row.addWidget(choice)
            row.addStretch(1)
        else:
            host.hide()
        return host

    def open_queue(self, mode: str) -> None:
        if mode != self._queue_mode:
            self._queue_pages = 1
        self._queue_mode = mode
        self.set_filter(BrowserFilter(state={"dates": STATE_NEEDS_REVIEW, "variants": STATE_VARIANT, "duplicates": STATE_DUPLICATE, "missing": None}[mode]))
        if self.index is not None and self.index.filter == self.filter:
            self.pages.setCurrentWidget(self.review_scroll)
            self._render_queue()
        else:
            self._show_message("Loading your photos…")

    def _review_picture(self, item: BrowserItem) -> QLabel:
        image = _PhotoLabel("Photo unavailable")
        image.clicked.connect(lambda fid=item.file_id: self._select_card(fid))
        image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        image.setFixedSize(110, 100)
        pixmap = self.grid._pixmap_for(item)
        if pixmap is not None:
            image.setPixmap(pixmap.scaled(image.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            self._review_images.setdefault(item.file_id, []).append((image, item))
        return image

    def _select_card(self, file_id: int) -> None:
        self.show_inspector(True)
        self.grid.select_ids([file_id])
        self.grid.selection.primary = file_id
        self._inspect(file_id, force=True)

    def _queue_slice(self, entries: Sequence) -> list:
        return entries[:self._queue_pages * REVIEW_PAGE_SIZE]

    def _add_pager(self, total: int) -> None:
        shown = min(total, self._queue_pages * REVIEW_PAGE_SIZE)
        if shown >= total:
            return
        row = QHBoxLayout()
        row.addWidget(QLabel(f"Showing {shown:,} of {total:,}"))
        more = QPushButton("Show more")
        more.clicked.connect(self._show_more_cards)
        row.addWidget(more)
        row.addStretch(1)
        holder = QWidget()
        holder.setLayout(row)
        self.review_layout.addWidget(holder)

    def _show_more_cards(self) -> None:
        self._queue_pages += 1
        self._render_queue(append=True)

    def _render_queue(self, *, append: bool = False) -> None:
        previous_images = set(self._review_images) if append else set()
        start = self._queue_rendered if append else 0
        if append:
            last = self.review_layout.takeAt(self.review_layout.count() - 1)
            if last and last.widget():
                last.widget().deleteLater()
            pager = self.review_layout.takeAt(self.review_layout.count() - 1)
            if pager and pager.widget():
                pager.widget().hide()
                pager.widget().deleteLater()
        else:
            while self.review_layout.count():
                child = self.review_layout.takeAt(0)
                if child.widget():
                    child.widget().hide()
                    child.widget().deleteLater()
            self._review_images = {}
            self._queue_rendered = 0
        if self.index is None:
            return
        title = QUEUE_TITLES.get(self._queue_mode, "To do")
        if not append:
            self.review_layout.addWidget(self._todo_switcher())
            if self._queue_mode == "dates":
                count = self.index.matched
                heading = QLabel(f"<b>{count:,} photo{' needs' if count == 1 else 's need'} a date</b>")
                self.review_layout.addWidget(heading)
                description = QLabel("Choose a date for each one. PhotoFlow then puts it in the right month folder.")
                description.setWordWrap(True)
                self.review_layout.addWidget(description)
                camera_ids = [item.file_id for item in flatten_items(self.index.items) if "exif" in item.candidate_sources()]
                if camera_ids:
                    accept_all = QPushButton(f"Use the camera date for all {len(camera_ids):,}")
                    accept_all.clicked.connect(lambda _checked=False, ids=camera_ids: self._accept_camera_dates(ids))
                    self.review_layout.addWidget(accept_all)
            if self._queue_mode != "dates":
                heading = QLabel(f"<b>{title}</b>")
                self.review_layout.addWidget(heading)
                blurb = QLabel(QUEUE_BLURBS.get(self._queue_mode, ""))
                blurb.setWordWrap(True)
                self.review_layout.addWidget(blurb)
            if self._queue_mode in DUPLICATE_QUEUES:
                self._add_duplicates_header()
            self.cards_host = QWidget()
            self.cards_grid = QGridLayout(self.cards_host)
            self.cards_grid.setContentsMargins(0, 0, 0, 0)
            self.review_layout.addWidget(self.cards_host)
        if self._queue_mode == "missing":
            self._render_missing(start=start, previous_images=previous_images)
            return
        if self._queue_mode == "dates":
            entries = flatten_items(self.index.items)
        elif self._queue_mode == "duplicates":
            by_hash = {}
            for member in self.grid.model.all_items:
                by_hash.setdefault(member.sha256, []).append(member)
            entries = []
            for copies in by_hash.values():
                active = [copy for copy in copies if not copy.set_aside and not copy.kept_apart and not copy.waiting_copy]
                if len(active) > 1:
                    entries.append(_replace(active[0], members=tuple(active[1:]), variants=()))
        else:
            entries = []
            for item in self.index.items:
                members = flatten_items((item,))
                active = [member for member in members if not member.set_aside and not member.waiting_copy]
                if len({member.sha256 for member in active}) > 1:
                    entries.append(_replace(active[0], members=tuple(active[1:]), variants=()))
        self._fill_tree(self.index)
        visible = self._queue_slice(entries)
        items = visible[start:]
        self._queue_rendered = len(visible)
        review_items = []
        if self._queue_mode == "dates":
            for item in items:
                candidates = DateDecision.candidates_from_json(item.candidates_json)
                reason = item.review_reason or ""
                message = {"conflict": "Two dates disagree", "low": "Date is only a guess", "ambiguous": "Check this date", "unreadable": "This photo could not be read", "no_evidence": "No date could be read"}.get(reason, "Choose a date for this photo.")
                review_items.append(ReviewItem(item.file_id, item.account, item.path, reason, message,
                                              tuple((c.source, c.key, c.value) for c in candidates)))
            self.review_model.replace([*self.review_model.items(), *review_items] if append else review_items)
        for position, item in enumerate(items):
            card = QFrame()
            card.setFrameShape(QFrame.Shape.StyledPanel)
            row = QHBoxLayout(card)
            if self._queue_mode == "dates":
                review = review_items[position]
                row.addWidget(self._review_picture(item))
                details = QVBoxLayout()
                heading = QLabel(review.message)
                heading.setWordWrap(True)
                details.addWidget(heading)
                name = QLabel(f"{item.name} · {person_name(item.account)}")
                name.setTextFormat(Qt.TextFormat.PlainText)
                name.setWordWrap(True)
                details.addWidget(name)
                # One button per distinct moment: the three EXIF fields and the iCloud
                # date often say the same thing. The file's own modification time (when
                # it was downloaded) is not offered; the screenshot button below uses it.
                shown_choices: list[tuple[tuple[str, str, str], str, str]] = []
                seen_moments: set[object] = set()
                for candidate, label in zip(review.candidates, review.candidate_labels):
                    if candidate[0] == "filesystem":
                        continue
                    moment_key = _moment_key(candidate[2])
                    if moment_key in seen_moments:
                        continue
                    seen_moments.add(moment_key)
                    shown_choices.append((candidate, label, friendly_date(candidate[2], self.index.timezone)))
                # Two different moments can read the same (the repeated 1:30 AM when the
                # clocks go back): add the offset so the choices can be told apart.
                same_text = {text for _c, _l, text in shown_choices
                             if sum(1 for _c2, _l2, other in shown_choices if other == text) > 1}
                shown_choices = [
                    (candidate, label, f"{text} ({_offset_text(candidate[2])})" if text in same_text else text)
                    for candidate, label, text in shown_choices
                ]
                day_texts = [_day_only(candidate[2], self.index.timezone) for candidate, _l, _t in shown_choices]
                for candidate, label, date_text in shown_choices:
                    source = {"exif": "Camera", "icloud_asset_date": "iCloud", "filesystem": "File"}.get(candidate[0], "Date")
                    day = _day_only(candidate[2], self.index.timezone)
                    # "Use Nov 1, 2026"; the time only when two choices fall on one day.
                    shown = date_text if day_texts.count(day) > 1 else day
                    button = _WrapButton(f"Use {shown}")
                    button.setToolTip(f"The date from the {source.lower()}: {date_text}")
                    button.clicked.connect(lambda _checked=False, fid=item.file_id, value=label: self._accept_review(fid, value))
                    details.addWidget(button)
                file_candidate = next((label for candidate, label in zip(review.candidates, review.candidate_labels)
                                       if candidate[0] == "filesystem"), None)
                if file_candidate:
                    screenshot = _WrapButton("Mark as screenshot and use the file date")
                    screenshot.clicked.connect(lambda _checked=False, photo=item, candidate=file_candidate: self._mark_screenshot(photo, candidate))
                    details.addWidget(screenshot)
                other = QPushButton("Another date…")
                other.clicked.connect(lambda _checked=False, fid=item.file_id: self._choose_date(fid))
                details.addWidget(other)
                row.addLayout(details, 1)
            else:
                group = QButtonGroup(card)
                group.setExclusive(True)
                members = QGridLayout()
                lead = item.file_id
                chosen = self._keeper_choices.get(lead)
                card_members = (item, *item.folded)
                blocked_staged = any(not member.placed for member in card_members)
                for position, member in enumerate(card_members):
                    column = QVBoxLayout()
                    column.addWidget(self._review_picture(member))
                    member_label = QLabel(f"{member.name}\n{self._member_detail(member)}\n{'In your folders' if member.placed else 'Waiting to be put in folders'}{' · Best quality' if member.variant_keeper else ''}")
                    member_label.setTextFormat(Qt.TextFormat.PlainText)
                    member_label.setWordWrap(True)
                    member_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                    column.addWidget(member_label)
                    keep = QPushButton("Keep this one")
                    keep.setCheckable(True)
                    keep.setEnabled(member.placed and not blocked_staged)
                    keep.setChecked(member.file_id == chosen and keep.isEnabled())
                    group.addButton(keep, member.file_id)
                    column.addWidget(keep)
                    members.addLayout(column, position // 2, position % 2)
                group_layout = QVBoxLayout()
                group_layout.addLayout(members)
                found = self._duplicate_group(card_members)
                if found is not None:
                    why = QLabel(found.reason + (f" · frees {library_model.size_words(found.reclaim_bytes)}" if found.reclaim_bytes else ""))
                    why.setWordWrap(True)
                    why.setStyleSheet(f"color: {MUTED};")
                    group_layout.addWidget(why)
                    by_member = {member.file_id: position for position, member in enumerate(found.members)}
                    for fact, values in found.differences[:4]:
                        shown = [values[by_member[member.file_id]] for member in card_members if member.file_id in by_member]
                        line = QLabel(f"{fact}: " + "  |  ".join(shown))
                        line.setTextFormat(Qt.TextFormat.PlainText)
                        line.setWordWrap(True)
                        line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                        group_layout.addWidget(line)
                actions = QHBoxLayout()
                set_aside = QPushButton("Remove the rest")
                set_aside.setEnabled(group.checkedId() != -1 and self._pending_card is None)
                group.idClicked.connect(lambda keeper, button=set_aside, lead=lead: (button.setEnabled(self._pending_card is None), self._keeper_choices.__setitem__(lead, keeper)))
                group_ref = f"d{item.sha256}" if self._queue_mode == "duplicates" else f"v{item.variant_group}"
                # Nothing is deleted and the copies can be put back, so one click does it.
                set_aside.setToolTip("Moves the other copies to Removed. You can put them back.")
                set_aside.clicked.connect(lambda _checked=False, buttons=group, ref=group_ref, card_key=lead: self._keep_group(buttons.checkedId(), ref, card_key))
                actions.addWidget(set_aside)
                if found is not None:
                    compare = QPushButton("Compare…")
                    compare.setToolTip("Look at them side by side, larger, with what differs.")
                    compare.clicked.connect(lambda _checked=False, chosen=found, card_key=lead: self._compare_group(chosen, card_key))
                    actions.addWidget(compare)
                    leave = QPushButton("Keep all" if found.kind == KIND_EXACT else "Not the same photo")
                    leave.setToolTip("Leave these as they are. PhotoFlow will not suggest them again.")
                    leave.clicked.connect(lambda _checked=False, chosen=found: self._dismiss_group(chosen))
                    actions.addWidget(leave)
                message = QLabel(self._card_status.get(lead, ""))
                message.setWordWrap(True)
                if blocked_staged:
                    message.setText("Already in your folders. This extra copy is waiting to be put in folders." if any(member.placed for member in card_members) else "These photos are waiting to be put in folders.")
                    set_aside.hide()
                    for button in group.buttons():
                        button.hide()
                    target = next((member.file_id for member in card_members if member.placed), card_members[0].file_id)
                    show_photo = QPushButton("Show photo")
                    show_photo.clicked.connect(lambda _checked=False, fid=target: self._show_in_library(fid))
                    actions.addWidget(show_photo)
                group_layout.addWidget(message)
                actions.addStretch(1)
                group_layout.addLayout(actions)
                row.addLayout(group_layout)
                row.addStretch(1)
            self._add_review_card(card)
        if not entries:
            self.review_layout.addWidget(QLabel("Nothing to do here."))
        self._add_pager(len(entries))
        self.review_layout.addStretch(1)
        new_images = set(self._review_images) - previous_images
        if new_images:
            self._request_thumbnails(sorted(new_images))

    def _add_review_card(self, card: QWidget) -> None:
        count = self.cards_grid.count()
        columns = 2 if self.review_scroll.viewport().width() >= 600 else 1
        self.cards_grid.addWidget(card, count // columns, count % columns)

    def eventFilter(self, watched, event) -> bool:
        if hasattr(self, "review_scroll") and watched is self.review_scroll.viewport() and event.type() == QEvent.Type.Resize:
            QTimer.singleShot(0, self._reflow_review_cards)
        return super().eventFilter(watched, event)

    def _reflow_review_cards(self) -> None:
        if not hasattr(self, "cards_grid"):
            return
        grid = self.cards_grid
        try:
            grid.count()
        except RuntimeError:
            return
        widgets = []
        while grid.count():
            item = grid.takeAt(0)
            if item.widget():
                widgets.append(item.widget())
        columns = 2 if self.review_scroll.viewport().width() >= 600 else 1
        for index, widget in enumerate(widgets):
            grid.addWidget(widget, index // columns, index % columns)

    @staticmethod
    def _member_detail(member: BrowserItem) -> str:
        parts = [format_label(member.path) or "Photo"]
        if member.width and member.height:
            parts.append(f"{member.width}x{member.height}")
        parts.append(format_bytes(member.byte_size) if member.byte_size is not None else "size unknown")
        return " · ".join(parts)

    def _render_missing(self, *, start: int = 0, previous_images: set[int] | None = None) -> None:
        items = self.grid.model.all_items
        damaged = [item for item in items if item.damaged]
        self._fill_tree(self.index)
        by_hash = {}
        for item in items:
            by_hash.setdefault(item.sha256, []).append(item)
        visible = self._queue_slice(damaged)
        self._queue_rendered = len(visible)
        for item in visible[start:]:
            card = QFrame()
            card.setFrameShape(QFrame.Shape.StyledPanel)
            row = QHBoxLayout(card)
            if item.verify_class == "missing":
                missing_picture = QLabel("File missing")
                missing_picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
                missing_picture.setFixedSize(110, 100)
                row.addWidget(missing_picture)
            else:
                row.addWidget(self._review_picture(item))
            details = QVBoxLayout()
            title = QLabel(f"Changed or removed: {item.name}")
            title.setTextFormat(Qt.TextFormat.PlainText)
            title.setWordWrap(True)
            details.addWidget(title)
            failed = self._failed_local_copies.get(item.file_id, {})
            copies = [copy for copy in by_hash[item.sha256] if copy.file_id != item.file_id
                      and not copy.damaged and copy.file_id not in failed]
            for place in failed.values():
                message = QLabel(f"The copy in {place} has changed since it was recorded.")
                message.setWordWrap(True)
                details.addWidget(message)
            if item.file_id in self._repair_results:
                message = QLabel(self._repair_results[item.file_id])
                message.setWordWrap(True)
                details.addWidget(message)
            local_sources = getattr(self._config, "local_sources", ()) if self._config is not None else ()
            repairable_locally = bool(copies) and item.verify_class == "missing"
            if copies:
                copy = copies[0]
                details.addWidget(QLabel("Another copy in your collection"))
                details.addWidget(self._review_picture(copy))
                if repairable_locally:
                    place = self._copy_place(copy)
                    source_label = QLabel(f"Restore from {place}. A new file will be made in the original place; this copy stays where it is.")
                    source_label.setWordWrap(True)
                    details.addWidget(source_label)
                    if self._controller is not None:
                        repair = QPushButton("Repair from this copy")
                        repair.clicked.connect(lambda _checked=False, target=item, source=copy: self._repair_local(target, source))
                        details.addWidget(repair)
            elif not failed:
                details.addWidget(QLabel("PhotoFlow has no other copy of this photo."))
            if not repairable_locally:
                if self._controller is not None and not any(source.name == item.account for source in local_sources):
                    source_label = QLabel(f"Try restoring from {person_name(item.account)} in iCloud.")
                    source_label.setWordWrap(True)
                    details.addWidget(source_label)
                    repair = QPushButton("Repair from iCloud")
                    repair.clicked.connect(lambda _checked=False, target=item: self._repair_source(target))
                    details.addWidget(repair)
                elif failed:
                    details.addWidget(QLabel("No other repair is available."))
            row.addLayout(details)
            self._add_review_card(card)
        if not damaged:
            self.review_layout.addWidget(QLabel("No photos have been changed or removed."))
        self._add_pager(len(damaged))
        self.review_layout.addStretch(1)
        new_images = set(self._review_images) - (previous_images or set())
        if new_images:
            self._request_thumbnails(sorted(new_images))

    def _copy_place(self, item: BrowserItem) -> str:
        local_sources = getattr(self._config, "local_sources", ()) if self._config is not None else ()
        if any(source.name == item.account for source in local_sources):
            return item.account.replace("_", " ").replace("-", " ")
        return "your folders" if item.placed else "the waiting folder"

    def _repair_local(self, target: BrowserItem, source: BrowserItem) -> None:
        if self._controller is not None and self._controller.submit(
            Job(JobKind.LOCAL_REPAIR, target.account, file_id=target.file_id, value=str(source.file_id))
        ):
            self._repair_results.pop(target.file_id, None)
            self.summary.setText("Restoring the photo from your local copy.")

    def _repair_source(self, target: BrowserItem) -> None:
        if self._controller is not None and self._controller.submit(Job(JobKind.VERIFY, target.account, repair=True)):
            self._pending_icloud_repairs.setdefault(target.account, set()).add(target.file_id)
            self.summary.setText("Checking and repairing photos from iCloud.")

    def _mark_screenshot(self, item: BrowserItem, candidate: str) -> None:
        if self._controller is None:
            return
        if self._controller.submit(Job(JobKind.CLASSIFY_SET, item.account, file_id=item.file_id, value=KIND_SCREENSHOT)):
            self._pending_screenshot[item.file_id] = (item.account, candidate)
            self.notice.setText("Saving your choice…")
            self.notice.show()

    def _accept_camera_dates(self, file_ids: list[int]) -> None:
        self.grid.select_ids(file_ids)
        position = self.selection_bar.sources.findData("exif")
        if position >= 0:
            self.selection_bar.sources.setCurrentIndex(position)
            self.selection_bar.accept_button.click()
            self.notice.setText("Saving camera dates…")
            self.notice.show()

    def _accept_review(self, file_id: int, candidate: str) -> None:
        try:
            self.review_model.accept(file_id, candidate)
            self.summary.setText("Saving the date…")
        except ReviewError as exc:
            self.summary.setText(str(exc))

    def _starting_date(self, file_id: int) -> QDateTime:
        item = next((item for item in flatten_items(self.index.items) if item.file_id == file_id), None) if self.index is not None else None
        if item is not None:
            candidates = DateDecision.candidates_from_json(item.candidates_json)
            for value in ([candidates[0].value] if candidates else []) + ([item.chosen] if item.chosen else []):
                moment = chosen_moment(value, self.index.timezone)
                if moment is not None:
                    return QDateTime(moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second)
        return QDateTime.currentDateTime()

    def _choose_date(self, file_id: int) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Choose a date")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("Choose the date and time this photo was taken."))
        date = QDateTimeEdit()
        date.setDisplayFormat("MMM d, yyyy h:mm AP")
        date.setCalendarPopup(True)
        date.setDateTime(self._starting_date(file_id))
        layout.addWidget(date)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self.review_model.set_date(file_id, date.dateTime().toString("yyyy-MM-ddTHH:mm:ss"))
                self.summary.setText("Saving the date…")
            except ReviewError as exc:
                self.summary.setText(str(exc))

    def _show_in_library(self, file_id: int) -> None:
        self.show_grid()
        self.set_filter(BrowserFilter(), select_ids=[file_id])

    def _keep_group(self, file_id: int, group_ref: str, card_key: int) -> None:
        member = next((item for item in self.grid.model.all_items if item.file_id == file_id), None)
        if member is None or self._controller is None:
            return
        self._card_status[card_key] = "Removing the other copies…"
        self._pending_card = (file_id, card_key)
        if not self._controller.submit(Job(JobKind.CONSOLIDATE, member.account, file_id=file_id, value=group_ref)):
            self._pending_card = None
            self._card_status[card_key] = "Could not remove the other copies. Please try again."
        self._render_queue()

    # -- duplicates --------------------------------------------------------

    def _duplicates_view(self):
        """Every group of copies among the files the grid was last given."""
        return build_duplicates(self.grid.model.all_items)

    def _duplicate_group(self, card_members):
        """The group a card stands for (its reason, what differs, what removing the extras frees), or None."""
        wanted = frozenset(member.file_id for member in card_members)
        view = self._duplicates_view()
        groups = view.exact if self._queue_mode == "duplicates" else view.lookalike
        return next((group for group in groups if frozenset(m.file_id for m in group.members) == wanted), None)

    def _add_duplicates_header(self) -> None:
        """What the duplicates add up to, and the one approval for every set of exact copies."""
        view = self._duplicates_view()
        if self._queue_mode == "duplicates":
            ready = view.ready_exact
            words = library_model.duplicates_heading(len(view.exact), sum(g.extra for g in view.exact), 0, sum(g.reclaim_bytes for g in view.exact))
        else:
            ready = ()
            words = library_model.duplicates_heading(0, 0, len(view.lookalike), sum(g.reclaim_bytes for g in view.lookalike))
        total = QLabel(words)
        total.setWordWrap(True)
        self.duplicates_total = total
        self.review_layout.addWidget(total)
        self.remove_exact_button = None
        if len(ready) > 1:
            extra = sum(group.extra for group in ready)
            button = QPushButton(
                f"Remove all {extra:,} extra exact copies ({library_model.size_words(sum(g.reclaim_bytes for g in ready))})"
            )
            button.setToolTip(
                "For every set of identical files, keeps the oldest copy in your folders and moves the others to "
                "Removed. They are byte for byte the same, and you can put them back."
            )
            button.clicked.connect(self._remove_all_exact)
            self.remove_exact_button = button
            self.review_layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)

    def _remove_all_exact(self) -> None:
        """One approval for every set of exact copies: the suggested copy of each stays, the rest go to Removed."""
        ready = self._duplicates_view().ready_exact
        if not ready or self._controller is None:
            return
        extra = sum(group.extra for group in ready)
        dialog = removed_ui.ConfirmDialog(
            f"Remove {library_model.count_words(extra, 'extra copy', 'extra copies')}?",
            f"{library_model.count_words(len(ready), 'photo has', 'photos have')} identical copies. One copy of each stays "
            "in your photos, the oldest one, and it stays in every album the others were in.\n\n"
            "The others go to Removed. You can put them back any time until you empty Removed.",
            f"Remove {extra:,}",
            parent=self,
        )
        if removed_ui.ask(dialog) != QDialog.DialogCode.Accepted:
            return
        ids = tuple(int(group.keeper_id) for group in ready)
        if self._controller.submit(Job(JobKind.BATCH, EVERY_SOURCE, batch=BatchRequest(ACTION_CONSOLIDATE, ids, CONSOLIDATE_EXACT))):
            self._bulk_duplicates = True
            self.notice.setText("Removing the extra copies…")
            self.notice.show()

    def _compare_group(self, group, card_key: int) -> None:
        dialog = removed_ui.CompareCopiesDialog(group, self._compare_picture, parent=self)
        if removed_ui.ask(dialog) != QDialog.DialogCode.Accepted or dialog.decision is None:
            return
        what, value = dialog.decision
        if what == "keep":
            self._keeper_choices[card_key] = int(value)
            self._keep_group(int(value), group.ref, card_key)
        else:
            self._dismiss_group(group)

    def _dismiss_group(self, group) -> None:
        if self._controller is None:
            return
        request = RemovedRequest(
            DISMISS, ids=tuple(member.file_id for member in group.members), kind=group.kind,
            how=HOW_KEEP_ALL if group.kind == KIND_EXACT else HOW_NOT_SAME,
        )
        if self._controller.submit(Job(JobKind.REMOVED_ACTION, EVERY_SOURCE, removed=request)):
            self.notice.setText("PhotoFlow will not suggest those again.")
            self.notice.show()

    def _compare_picture(self, item: BrowserItem, size: int) -> QWidget:
        """One side of the Compare dialog: the preview-size picture when it is made, else the grid's."""
        label = QLabel("Photo unavailable")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setMinimumSize(size, int(size * 0.75))
        pixmap = None
        cache = self.grid.cache
        if cache is not None:
            lookup = cache.lookup(item.file_id, item.sha256, SIZE_PREVIEW)
            if lookup.ready and lookup.path is not None:
                pixmap = QPixmap(str(lookup.path))
        if pixmap is None or pixmap.isNull():
            pixmap = self.grid._pixmap_for(item)
        if pixmap is not None and not pixmap.isNull():
            label.setPixmap(pixmap.scaled(size, int(size * 0.75), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        return label

    # -- remove ------------------------------------------------------------

    def _removal_label(self, count: int) -> str:
        """What the owner removed, in the words the filters showed: `214 photos: Screenshots, 2025`."""
        words = [text for text in self.chips.labels() if text]
        head = library_model.count_words(count, "photo", "photos")
        return f"{head}: {', '.join(words)}" if words else head

    def remove_selected(self) -> None:
        """The Remove button, the Delete key and the menu: take the selection out of the library, into Removed.

        A small removal of plain photos is one click, because one click
        puts it back. A large one, or one that takes photos out of an album
        or a book year, or includes photos whose kind is only a guess, is
        asked about first.
        """
        if self._controller is None or self._removed_open:
            return
        items = [item for item in self.grid.selected_items() if not item.set_aside]
        if not items:
            return
        waiting = [item for item in items if not item.placed]
        items = [item for item in items if item.placed]
        if not items:
            self.notice.setText(
                "Those photos are still waiting for a date, so they are not in your folders yet. Give them a date first."
            )
            self.notice.show()
            return
        book_years = {album.id for album in (self.index.albums if self.index is not None else ()) if album.book_year}
        in_book = sum(1 for item in items if any(album_id in book_years for album_id, _name in item.albums))
        in_albums = sum(1 for item in items if any(album_id not in book_years for album_id, _name in item.albums))
        unsure = sum(1 for item in items if item.kind_guess)
        question = library_model.remove_confirmation(len(items), unsure=unsure, in_albums=in_albums, in_book=in_book)
        if question is not None:
            title, body, action = question
            dialog = removed_ui.ConfirmDialog(title, body, action, danger=True, parent=self)
            if removed_ui.ask(dialog) != QDialog.DialogCode.Accepted:
                return
        ids = tuple(item.file_id for item in items)
        request = RemovedRequest(REMOVE, ids=ids, label=self._removal_label(len(ids)))
        if self._controller.submit(Job(JobKind.REMOVED_ACTION, EVERY_SOURCE, removed=request)):
            self.removal_notice.hide()
            skipped = f" {library_model.count_words(len(waiting), 'photo', 'photos')} still waiting for a date left alone." if waiting else ""
            self.notice.setText(f"Removing {library_model.count_words(len(ids), 'photo', 'photos')}…{skipped}")
            self.notice.show()
            self.select_file(None)

    def _undo_removal(self) -> None:
        if self._last_removal and self._controller is not None:
            if self._controller.submit(Job(JobKind.REMOVED_ACTION, EVERY_SOURCE, removed=RemovedRequest(RESTORE, group=self._last_removal))):
                self.removal_notice.hide()
                self.notice.setText("Putting them back…")
                self.notice.show()

    def _submit_removed(self, request) -> None:
        if self._controller is None or not self._controller.submit(Job(JobKind.REMOVED_ACTION, EVERY_SOURCE, removed=request)):
            self.removed_page.show_result(self._removed_result)
            self.removed_page.say("PhotoFlow is busy. Try that again in a moment.", bad=True)

    def _removed_picture(self, file_id: int):
        """One removed photo's picture for its card, or None when the grid has no such file."""
        item = next((item for item in self.grid.model.all_items if item.file_id == file_id), None)
        return self._review_picture(item) if item is not None else None

    def _show_removed(self) -> None:
        self._review_images = {}
        self.removed_page.show_result(self._removed_result, timezone=self.index.timezone if self.index else None)
        if self._review_images:
            self._request_thumbnails(sorted(self._review_images))

    def _set_cell_size(self, size: int) -> None:
        self.grid.model.cell = size
        self.grid.model.layout(self.grid.viewport().width())
        self.grid._update_range()
        self.grid.viewport().update()

    def _remember_width(self, _position: int, _index: int) -> None:
        if self.inspector.isVisible():
            self.state.set("browser.inspector_width", self.splitter.sizes()[-1])

    def _set_selection_kind(self, kind: str) -> None:
        idx = self.selection_bar.kinds.findData(kind)
        if idx >= 0:
            self.selection_bar.kinds.setCurrentIndex(idx)
            self.selection_bar.kind_button.click()

    def _selection_menu(self, point: QPoint) -> None:
        index = self.grid.model.index_at(point.x(), point.y() + self.grid.verticalScrollBar().value())
        if index is not None and self.grid.model.item(index).file_id not in self.grid.selection.ids:
            self.grid.select_index(index)
        if not self.grid.selection.ids:
            return
        menu = QMenu(self)
        chosen = self.grid.selected_index()
        if chosen is not None and len(self.grid.selection) == 1:
            menu.addAction("Open", lambda: self.open_preview(chosen))
            menu.addSeparator()
        menu.addAction("Set date…", lambda: self._open_selection_action(self.selection_bar.date))
        mark_as = menu.addMenu("Mark as")
        mark_as.addAction("Photo", lambda: self._set_selection_kind("photo"))
        mark_as.addAction("Screenshot", lambda: self._set_selection_kind("screenshot"))
        mark_as.addAction("Document", lambda: self._set_selection_kind("document"))
        menu.addAction("Add to album…", lambda: self._open_selection_action(self.selection_bar.album))
        menu.addAction("Remove from album…", lambda: self._open_selection_action(self.selection_bar.remove_album_button))
        menu.addSeparator()
        if len(self.grid.selection) <= 1:
            menu.addAction("Keep this one and remove the other copies", self._keep_selection)
        else:
            menu.addAction("Remove extra copies", lambda: self._open_selection_action(self.selection_bar.consolidate_button))

        selected_items = self.grid.selected_items()
        all_excluded = bool(selected_items) and all(item.export_excluded for item in selected_items)
        if all_excluded:
            menu.addAction("Include in photo books", lambda: self._set_export_exclusion(False))
        else:
            menu.addAction("Leave out of photo books", lambda: self._set_export_exclusion(True))

        if not self.selection_bar.compare_button.isHidden():
            menu.addAction("Compare", self.selection_bar.compare_button.click)
        menu.addSeparator()
        if chosen is not None and len(self.grid.selection) == 1:
            item = self.grid.model.item(chosen)
            menu.addAction("Show in folder", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(item.path).parent))))
        menu.addAction("Details", lambda: self.show_inspector(True))
        menu.addAction("More actions…", self.selection_dialog.show)
        menu.addAction("Clear selection", lambda: self.select_file(None))
        menu.addSeparator()
        count = len(self.grid.selection)
        menu.addAction("Remove…" if count != 1 else "Remove", self.remove_selected)
        self._context_menu = menu
        menu.popup(self.grid.viewport().mapToGlobal(point))

    def _keep_selection(self) -> None:
        if len(self.grid.selection) == 1:
            chosen = self.grid.selected_index()
            if chosen is not None and 0 <= chosen < len(self.grid.model):
                item = self.grid.model.item(chosen)
                if self.inspector.file_id == item.file_id and self.inspector.consolidations.can_consolidate(item.file_id):
                    self.inspector._on_consolidate()
                    return
        self._open_selection_action(self.selection_bar.consolidate_button)

    def set_ai_enabled(self, enabled: bool) -> None:
        """Update AI-dependent controls when AI is toggled live in settings."""
        self.selection_bar.compare_button.setVisible(enabled)

    def _set_export_exclusion(self, excluded: bool) -> None:
        ids = self.selected_ids()
        if not ids or self._controller is None:
            return
        action = "exclude" if excluded else "include"
        if self._controller.submit(Job(JobKind.EXPORT_EXCLUSION, EVERY_SOURCE, file_ids=ids, value=action)):
            self.notice.setText("Updating the photo book choices…")
        else:
            self.notice.setText("Could not update the photo book choices. Please try again.")
        self.notice.show()

    def _open_selection_action(self, widget: QWidget) -> None:
        self.selection_dialog.show()
        widget.setFocus()

    def _show_message(self, text: str, *, sync: bool = False, import_folder: bool = False, clear: bool = False, retry: bool = False) -> None:
        self.empty_text.setText(text)
        self.empty_sync_button.setVisible(sync)
        self.empty_import_button.setVisible(import_folder)
        self.clear_empty_button.setVisible(clear)
        self.retry_button.setVisible(retry)
        self.pages.setCurrentWidget(self.empty_page)

    # -- refresh -----------------------------------------------------------

    def refresh_names(self) -> None:
        """Draw the people's names again (after a rename or an applied setting), keeping their stored keys."""
        config = self._config
        self.filters.set_sources(list(config.source_names()) if config is not None else [])

    def reconfigure(self, config) -> None:
        """Adopt a config applied in place: its state file, its source list, and a fresh read."""
        self._config = config
        self.state.relocate(state_path_for(config))
        self.refresh_names()
        self.request_refresh()

    def request_refresh(self) -> None:
        """Queue one browser read with the current filter, unless one is already in flight.

        A read queued while one is in flight is remembered and run when the
        first lands, so a filter changed twice in a second costs two reads,
        not one per keystroke, and the grid ends on the last filter.
        """
        if self._config is None or self._controller is None:
            return
        if self._refresh_pending:
            self._refresh_again = True
            return
        self._refresh_pending = True
        self._in_flight_filter = self.filter
        self.summary.setText("Updating photos…" if self.index is not None else "")
        job = Job(JobKind.BROWSER, EVERY_SOURCE, filter=self.filter if self.filter.active else None)
        if not self._controller.submit(job):
            self._refresh_pending = False
            return
        if (
            not self._queue_mode and not self._removed_open and self.pages.currentWidget() is not self.preview
            and (self.index is None or self.index.filter != self.filter)
        ):
            self._show_message("Loading your photos…")

    def set_filter(self, browser_filter: BrowserFilter, *, requery: bool = True, select_ids=None) -> None:
        """Take a filter from the bar, a chip, the month list or a test; re-query unless told not to.

        `select_ids` (slice 14, the Dashboard's "select all with this
        reason") are selected once the read with this filter lands; a read
        for an earlier filter landing first does not consume them.
        """
        if not isinstance(browser_filter, BrowserFilter):
            return
        if select_ids is not None:
            self._pending_selection = (browser_filter, tuple(int(file_id) for file_id in select_ids))
        self.filter = browser_filter
        expected = {"dates": STATE_NEEDS_REVIEW, "variants": STATE_VARIANT, "duplicates": STATE_DUPLICATE, "missing": None}.get(self._queue_mode)
        if self._queue_mode and browser_filter.state != expected:
            self._queue_mode = None
            self.pages.setCurrentWidget(self.grid)
        if self._removed_open and browser_filter.state != STATE_SET_ASIDE:
            self._removed_open = False
            self.pages.setCurrentWidget(self.grid)
        self.filters.set_filter(browser_filter)
        albums = self.index.albums if self.index is not None else ()
        people = self.index.people if self.index is not None else ()
        parsed = self.index.parsed if self.index is not None else None
        self.chips.show_filter(browser_filter, self.chips.count.text(), albums, parsed, people)
        self.selection_bar.set_albums(albums, browser_filter.album)
        if requery:
            self.request_refresh()

    def _on_chip_removed(self, key: str) -> None:
        parsed = self.index.parsed if self.index is not None else None
        self.set_filter(self.filter.without(key, parsed))

    def render(self, index: BrowserIndex, *, start_pass: bool = True) -> None:
        """Show one read of the catalog. Called on the UI thread with the job's payload.

        `start_pass=False` renders without queuing the background pass:
        the self-test, which must queue no job.
        """
        self.index = index
        if index.tags and not self.state.get("browser.words_explained", False):
            examples = ", ".join(word for word, _count in index.tags[:3])
            count = sum(count for _word, count in index.tags)
            self.words_explanation.setText(
                f"PhotoFlow noticed {count:,} words, such as {examples}, to help search. "
                "There is nothing to approve. A wrong word can be taken off in a photo's details."
            )
            self.words_notice.show()
            self.state.set("browser.words_explained", True)
        self._last_loaded_at = datetime.now()
        if index.queue_counts:
            self._queue_counts.update(index.queue_counts)
        self._removed_count = index.removed
        self.inspector.setVisible(index.total != 0 and self.inspector_button.isChecked())
        self.grid.set_index(index)
        if self._queue_mode and index.filter == self.filter:
            self._render_queue()
            self.pages.setCurrentWidget(self.review_scroll)
        self.preview.attach(self.grid.model, self.grid.cache)
        if self._removed_open and index.filter == self.filter:
            self._show_removed()
            self.pages.setCurrentWidget(self.removed_page)
        elif not self._queue_mode and self.pages.currentWidget() != self.preview:
            if index.total == 0:
                self._show_message("<b>No photos yet</b><br><span style='color:#666;'>Check for new photos from Home, or add a folder from this computer.</span>", sync=True, import_folder=True)
            elif index.matched == 0:
                hint = "Try clearing a filter or search."
                if self.filter.year:
                    year_count = sum(c for y, m, c in index.months if y == self.filter.year)
                    if year_count:
                        hint = f"{self.filter.year} has {year_count:,} photos. Try clearing other filters."
                term = f'"{escape(self.filter.query)}"' if self.filter.query else "your filters"
                self._show_message(f"<b>No photos match {term}</b><br><span style='color:#666;'>{hint}</span>", clear=True)
            else:
                self.pages.setCurrentWidget(self.grid)
        self.filters.set_years(index.years)
        # PhotoFlow's words are found through search, without a tag approval list.
        self._sync_event_bar()
        self.selection_bar.set_albums(index.albums, self.filter.album)
        self._fill_tree(index)
        self._sync_selection_tools()
        months = len(self.grid.model.sections)
        month_word = f"{months} month{'s' if months != 1 else ''}"
        if index.total == 0:
            self._summary_base = ""
            count_text = ""
        elif index.ranked:
            self._summary_base = f"{index.matched:,} of {index.total:,} photos match, best match first"
            count_text = ""
        elif index.filter.active:
            self._summary_base = f"{index.matched:,} of {index.total:,} photos match in {month_word}"
            count_text = ""
        else:
            self._summary_base = f"{index.total:,} photo{'s' if index.total != 1 else ''} in {month_word}"
            count_text = ""
        if index.note:
            # Slice 19: one line on the semantic layer, from the search itself.
            self._summary_base += f"; search: {index.note.replace('catalog words', 'words')}"
        if self._removed_open:
            self._summary_base = "Removed"
            self.chips.hide()
        elif self._queue_mode:
            family = "Duplicates" if self._queue_mode in DUPLICATE_QUEUES else "To do"
            self._summary_base = f"{family}: {QUEUE_TITLES[self._queue_mode]}"
            self.chips.hide()
        else:
            self.chips.show_filter(index.filter, count_text, index.albums, index.parsed, index.people)
        if not self.summary.text().startswith(("The date was saved", "Extra copies removed")):
            self.summary.setText(self._summary_base)
        if self.pages.currentIndex() == PAGE_PREVIEW and self.preview.index is not None:
            if self.preview.index < len(self.grid.model):
                self.preview.show_item(self.preview.index)
            else:
                self.show_grid()
        if self._pending_selection is not None and self._pending_selection[0] == index.filter:
            (_filter, wanted), self._pending_selection = self._pending_selection, None
            self.grid.select_ids(wanted)
        # The selection follows the file: still shown, it is re-inspected
        # (an action may have changed what the catalog says); gone from
        # this read, the pane says so.
        selected = self.grid.selected_file_id
        if selected is not None:
            self._inspect(selected, force=True)
        elif self.inspector.file_id is not None:
            self.inspector.clear()
            self.inspector.overview.setText("Selected photo is outside these results.")
        if start_pass:
            self._start_background_pass()

    def _preparing(self) -> bool:
        """The window's background preparation is running the documented contract, so no pass is started from here."""
        return bool(getattr(self._controller, "preparing", False))

    def _start_background_pass(self) -> None:
        """One `thumbnails` job at the lowest priority; the engine chains the rest.

        Only when no background preparation is running (the self-test, a
        window opened without its launch checks). In the window itself the
        preparation makes every thumbnail by itself, from launch, whether
        or not this screen is ever opened.
        """
        if self._preparing():
            return
        if self._config is None or self.index is None or not len(self.index) or self._controller.has_background_pass(JobKind.THUMBNAILS):
            return
        self._controller.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))

    def _start_index_pass(self) -> None:
        """Slice 19: one `index` batch at the lowest priority once the thumbnails are done; the engine chains the rest.

        With AI off the batch does nothing and reports no more work, so the
        chain is one quiet job per Browser read.
        """
        if self._preparing():
            return
        if self._config is None or self._controller is None or self.index is None or not len(self.index) or self._controller.has_background_pass(JobKind.INDEX):
            return
        self._controller.submit(Job(JobKind.INDEX, EVERY_SOURCE))

    def _request_thumbnails(self, file_ids) -> None:
        ids = tuple(int(file_id) for file_id in file_ids)
        if not ids or self._config is None:
            return
        # the documented contract: the cells in view go to the front of the background preparation, which makes
        # them even while a check holds the worker. With no preparation running the worker makes them.
        request = getattr(self._controller, "request_thumbnails", None)
        if self._preparing() and request is not None and request(ids):
            return
        self._controller.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE, limit=len(ids), file_ids=ids))

    def on_thumbnails_ready(self, file_ids) -> None:
        """The background preparation made these files' thumbnails: repaint their cells."""
        self._thumbnails_done(tuple(int(file_id) for file_id in file_ids or ()))

    def on_preparation(self, progress) -> None:
        """How far the background preparation is: the note under the grid while it is making pictures."""
        left = int(progress.total) - int(progress.done) if progress is not None else 0
        making = progress is not None and progress.state == "working" and progress.stage == "thumbnails" and left > 0
        self.progress_note.setText(f"Making thumbnails, {left:,} left. You can keep browsing." if making else "")

    def _thumbnails_done(self, touched) -> None:
        self.grid.thumbnails_done(touched)
        for file_id in touched:
            for label, item in self._review_images.pop(file_id, []):
                pixmap = self.grid._pixmap_for(item)
                if pixmap is not None:
                    label.setPixmap(pixmap.scaled(label.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        self.preview.thumbnails_done(touched)
        selected = self.grid.selected_file_id
        if selected in touched:
            position = self.grid.model.index_of(selected)
            if position is not None:
                pixmap = self.grid._pixmap_for(self.grid.model.item(position))
                if pixmap is not None:
                    self.inspector.picture.setPixmap(pixmap.scaled(175, 130, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def _on_job_finished(self, result) -> None:
        from photoflow.events import EventRequest
        if result.job.kind == JobKind.SUGGEST_ACTION and isinstance(result.job.suggest, EventRequest):
            self.inspector.show_result(result)
            self.request_refresh()
            if self.inspector.file_id is not None:
                self._inspect(self.inspector.file_id, force=True)
        if result.job.kind == JobKind.SUGGEST_ACTION and isinstance(result.job.suggest, EventRequest) and result.job.suggest.action in ("members-add", "members-remove", "word-remove", "undo"):
            self.event_note.setText(getattr(result.payload, "message", "") or result.message or "Event updated.")
            self._event_token = getattr(result.payload, "undo", None)
            self.event_undo.setText("Undo word removal" if result.job.suggest.action == "word-remove" else "Undo change")
            self.event_undo.setVisible(self._event_token is not None)
        kind = result.job.kind
        if kind == JobKind.BROWSER:
            self._refresh_pending = False
            if isinstance(result.payload, BrowserIndex):
                self.error_banner.hide()
                self.render(result.payload)
                if self._refresh_again or self._in_flight_filter != self.filter:
                    # The filter moved while this read was out: read again.
                    self._refresh_again = False
                    self.request_refresh()
            else:
                self._refresh_again = False
                self.summary.setText("Could not read your photos.")
                reason = _friendly_error_reason(result.message)
                if self.index is not None and self.index.filter == self.filter:
                    loaded = self._last_loaded_at.strftime("%I:%M %p").lstrip("0") if self._last_loaded_at else "earlier"
                    self.error_text.setText(f"Couldn't update your photos ({reason}). Showing what was loaded at {loaded}.")
                    self.error_banner.show()
                    self.pages.setCurrentWidget(self.review_scroll if self._queue_mode else self.grid)
                else:
                    self._show_message(f"Couldn't read your photos ({reason}). Try again.", retry=True)
            return
        if kind == JobKind.REMOVED_LIST:
            if isinstance(result.payload, RemovedResult):
                self._removed_result = result.payload
                if self._removed_open:
                    self._show_removed()
            return
        if kind == JobKind.REMOVED_ACTION:
            self._on_removed_action(result)
        if kind == JobKind.INSPECT:
            self._inspect_pending = None
            wanted = self.grid.selected_file_id if len(self.grid.selection) <= 1 else None
            if result.job.file_id == wanted:
                if result.ok:
                    payload = result.payload if isinstance(result.payload, InspectorFacts) else None
                    self.inspector.show_facts(
                        payload, result.job.file_id, self.index.timezone if self.index else "UTC",
                        roots=tuple(r for r in (getattr(self._config, "library_root", None),
                                                getattr(self._config, "videos_root", None)) if r is not None),
                    )
                else:
                    self.inspector.show_facts(None, result.job.file_id)
                    self.inspector.overview.setText("Could not read this photo's details.")
            if self._inspect_again is not None:
                again, self._inspect_again = self._inspect_again, None
                if again == self.grid.selected_file_id and again != result.job.file_id:
                    self._inspect(again)
            return
        if kind == JobKind.THUMBNAILS:
            report = result.payload
            touched = tuple(getattr(report, "file_ids", ()) or ())
            if result.job.file_ids is not None:
                # The cells asked for, whether or not the batch reached them:
                # a cell left over is repainted as a placeholder and asked
                # for again on the next paint, and the engine chained the rest.
                touched = touched or tuple(result.job.file_ids)
                if not result.ok:
                    touched = tuple(result.job.file_ids)
            else:
                remaining = getattr(report, "remaining", 0) or 0
                if not result.ok or remaining <= 0:
                    note = "" if result.ok else f"; thumbnails stopped: {result.message or result.status}"
                    if result.ok:
                        # Slice 19: the thumbnails are done, so the semantic
                        # index can be built from them, at the same priority.
                        self._start_index_pass()
                else:
                    note = f"; making thumbnails, {remaining:,} left"
                self.progress_note.setText(f"Making thumbnails, {remaining:,} left. You can keep browsing." if result.ok and remaining > 0 else "")
            self._thumbnails_done(touched)
            return
        if kind == JobKind.INDEX:
            # Slice 19: one batch of the index landed; the engine chains the
            # rest while the report says more is left. The summary says how
            # far it is, and a batch that did something re-reads the grid
            # once the chain ends so captions can show as reasons.
            report = result.payload
            more = bool(getattr(report, "more", False)) and result.ok
            did = (getattr(report, "captioned", 0) or 0) + (getattr(report, "embedded", 0) or 0)
            self._index_changed = self._index_changed or did > 0
            if more:
                note = f"; indexing, {getattr(report, 'remaining', 0):,} left"
            else:
                message = getattr(report, "message", "") if result.ok else (result.message or str(result.status))
                ended_badly = not result.ok or getattr(report, "stopped", False) or (getattr(report, "failed", 0) or 0) > 0
                note = f"; index: {message}" if message and ended_badly else ""
                if self._index_changed and self.filter.query.strip():
                    self._index_changed = False
                    self.request_refresh()
            if self._summary_base:
                self.summary.setText(self._summary_base + note)
            return
        if kind == JobKind.BATCH and getattr(result.job.batch, "action", None) in SUGGEST_ACTIONS:
            # Slice 20: a suggestion batch's ids are suggestion ids, not
            # file ids; its report belongs to the Suggestions page, and the
            # refresh below still re-reads the grid for a new event album.
            pass
        elif kind == JobKind.BATCH:
            # Slice 14: the report with every file's outcome lands in the
            # selection bar; the refused list is kept for re-selection, and
            # the refresh below re-reads the grid.
            if isinstance(result.payload, BatchReport) and self._bulk_duplicates:
                self._bulk_duplicates = False
                report = result.payload
                self.notice.setText(
                    f"Extra copies removed from {library_model.count_words(report.applied, 'photo', 'photos')}. "
                    "You can put them back from Removed."
                    + (f" {library_model.count_words(len(report.refused_ids), 'photo', 'photos')} could not be cleaned up." if report.refused_ids else "")
                )
                self.notice.show()
            if isinstance(result.payload, BatchReport):
                self.selection_bar.show_report(result.payload)
                if self._queue_mode == "dates":
                    self.notice.setText(f"Saved dates for {result.payload.applied} photos. {len(result.payload.refused_ids)} need attention.")
                    self.notice.show()
            else:
                self.selection_bar.show_failure(result.message or f"{result.job.label}: {result.status}")
            self.selection_bar.setVisible(True)
        if kind == JobKind.EXPORT_EXCLUSION:
            self.notice.setText(("Photos will be left out of photo books." if result.job.value == "exclude" else "Photos will be included in photo books.") if result.ok else "Could not update the photo book choices. Please try again.")
            self.notice.show()
            if result.ok:
                self.request_refresh()
                if self.inspector.facts is not None and self.inspector.facts.file_id in (result.job.file_ids or ()):
                    self._inspect(self.inspector.facts.file_id)
        if kind == JobKind.LOCAL_REPAIR:
            target_id = result.job.file_id
            if result.payload == "local-copy-mismatch":
                source_id = int(result.job.value)
                source = next((item for item in self.grid.model.all_items if item.file_id == source_id), None)
                place = self._copy_place(source) if source is not None else "your collection"
                self._failed_local_copies.setdefault(target_id, {})[source_id] = place
                message = f"The copy in {place} has changed since it was recorded. See the card for other options."
            else:
                message = ("The photo was restored from your local copy." if result.ok
                           else "Could not restore the photo from that copy. Check that it is accessible and try again.")
                if not result.ok:
                    self._repair_results[target_id] = message
            self.notice.setText(message)
            self.notice.show()
        if kind == JobKind.VERIFY and result.job.repair:
            targets = self._pending_icloud_repairs.pop(result.job.account, set())
            message = ("iCloud repair finished. Check the photo's status below." if result.ok
                       else "Could not restore from iCloud. Check your connection and iCloud account, then try again.")
            for target_id in targets:
                self._repair_results[target_id] = message
            if targets:
                self.notice.setText(message)
                self.notice.show()
        if kind == JobKind.CONSOLIDATE and self._pending_card and result.job.file_id == self._pending_card[0]:
            _, key = self._pending_card
            self._pending_card = None
            self._card_status[key] = ("Extra copies removed. You can put them back from Removed." if result.ok
                                      else "Could not remove the other copies. Make sure each copy is in your folders, then try again.")
            if result.ok:
                self._notice = self._card_status[key]
                self.notice.setText(self._notice)
                self.notice.show()
            if self._queue_mode in ("duplicates", "variants"):
                self._render_queue()
        if kind in JobKind.REVIEW or kind == JobKind.CLASSIFY_SET or kind in JobKind.CONSOLIDATION:
            self.inspector.show_result(result)
            if kind in JobKind.REVIEW and self._queue_mode == "dates":
                self._notice = "The date was saved. PhotoFlow will put the photo in its month folder at the next check for new photos." if result.ok else "The date could not be saved. Please try again."
                self.notice.setText(self._notice)
                self.notice.show()
        if kind == JobKind.CLASSIFY_SET and result.job.file_id in self._pending_screenshot:
            account, candidate = self._pending_screenshot.pop(result.job.file_id)
            if result.ok and self._controller is not None:
                self._controller.submit(Job(JobKind.REVIEW_ACCEPT, account, file_id=result.job.file_id, value=candidate))
            else:
                self.notice.setText("Could not save your choice. Please try again.")
                self.notice.show()
        if kind == JobKind.CLASSIFY_SET:
            # The owner's word changed one catalog row: re-read the pane's
            # file so the block shows it, and the grid for the mark.
            if result.job.file_id == self.grid.selected_file_id and result.job.file_id is not None:
                self._inspect(result.job.file_id, force=True)
        if kind in JobKind.QUIET:
            return
        # Any run that finished may have added, placed or marked files.
        self.request_refresh()

    def _on_removed_action(self, result) -> None:
        """A remove, put back, delete or "leave alone" finished: say what happened; the refresh that follows redraws."""
        payload = result.payload if isinstance(result.payload, RemovedResult) else None
        if payload is None:
            self.notice.setText(result.message or "That could not be done. Please try again.")
            self.notice.show()
            self.removed_page.show_result(self._removed_result)
            return
        self._removed_result = payload
        words = library_model.removed_words(payload)
        if payload.action == REMOVE and payload.done:
            self._last_removal = payload.removal_ref
            self.notice.hide()
            self.removal_text.setText(words)
            self.removal_undo.setVisible(bool(self._last_removal))
            self.removal_notice.show()
        else:
            self.removal_notice.hide()
            self.notice.setText(words)
            self.notice.setVisible(bool(words))
        if self._removed_open:
            self._show_removed()

    # -- the inspector -----------------------------------------------------

    def names_for(self, ids) -> tuple[str, ...]:
        """The file names of these photos, for pages that show a choice of photos in words."""
        by_id = {item.file_id: item.name for item in self.grid.model.all_items}
        return tuple(by_id.get(int(file_id), "a photo") for file_id in ids)

    def show_inspector(self, visible: bool) -> None:
        """Show or hide the pane, remember the choice, and read the selection when it appears."""
        self.inspector.setVisible(bool(visible))
        self.inspector_button.setVisible(not visible)
        if self.inspector_button.isChecked() != bool(visible):
            self.inspector_button.setChecked(bool(visible))
        if not self._syncing_inspector:
            self.state.set(STATE_KEY_INSPECTOR, bool(visible))
        if visible and self.grid.selected_file_id is not None and self.inspector.loaded_file_id != self.grid.selected_file_id:
            self._inspect(self.grid.selected_file_id)

    def use_state_path(self, path) -> None:
        """Remember the window's state in another file (the self-test's scratch folder)."""
        self.state.relocate(path)

    def select_file(self, file_id: int | None, *, inspect: bool = True) -> None:
        """Select the cell showing this file (None clears). With `inspect`, read its facts."""
        if file_id is None:
            self.grid.select_index(None)
            self.inspector.clear()
            return
        index = self.grid.model.index_of(file_id)
        if index is None:
            return
        self.grid.selected_file_id = file_id
        self.grid.viewport().update()
        pixmap = self.grid._pixmap_for(self.grid.model.item(index))
        if pixmap is not None:
            self.inspector.picture.setPixmap(pixmap.scaled(175, 130, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            self.inspector.picture.clear()
        if inspect:
            self._inspect(file_id)

    def select_all(self) -> int:
        """Select every cell the grid shows (the current filter's result)."""
        count = self.grid.select_all()
        if self.grid.selected_file_id is not None and len(self.grid.selection) == 1:
            self._inspect(self.grid.selected_file_id)
        return count

    def select_ids(self, file_ids) -> int:
        """Select exactly these files where the grid shows them (the refused list)."""
        return self.grid.select_ids([int(file_id) for file_id in file_ids])

    def selected_ids(self) -> tuple[int, ...]:
        return self.grid.selection.ordered

    def _on_selection_changed(self) -> None:
        items = self.grid.selected_items()
        self.selection_bar.show_selection(items)
        self._sync_event_bar()
        self.actions_button.setEnabled(bool(items))
        self._sync_selection_tools(items)
        if len(items) > 1:
            self.inspector.clear()
            zone = self.index.timezone if self.index else "UTC"
            dates = sorted(
                (item.chosen for item in items if item.chosen),
                key=lambda value: chosen_moment(value, zone) or datetime.max,
            )
            span = (
                f"\nTaken {friendly_date(dates[0], zone, with_time=False)} to {friendly_date(dates[-1], zone, with_time=False)}"
                if dates else ""
            )
            self.inspector.overview.setText(f"{len(items)} photos selected{span}")
        if (
            len(self.grid.selection) == 0
            and self.inspector.file_id is not None
            and self.grid.model.index_of(self.inspector.file_id) is not None
        ):
            # Deselected by the owner (Escape, Clear): the pane empties. A
            # file that left the grid with a new read is not this case; the
            # render says it is gone.
            self.inspector.clear()

    def _sync_selection_tools(self, items=None) -> None:
        """The row above the grid: what is selected and what can be done with it.

        With filters on and nothing selected it still offers "Select all
        N", so a filtered set (every screenshot of one year) is two clicks
        from being acted on.
        """
        items = self.grid.selected_items() if items is None else items
        shown = len(self.grid.model.all_items) if self.grid.model is not None else 0
        filtered = self.index is not None and self.index.filter.active and not self._queue_mode and not self._removed_open
        offer_all = bool(filtered and shown and len(items) < shown)
        self.selection_tools.setVisible(bool(items) or offer_all)
        self.selection_count.setText(f"{len(items):,} selected" if items else "")
        self.selection_count.setVisible(bool(items))
        self.selection_all.setVisible(offer_all)
        self.selection_all.setText(f"Select all {shown:,}")
        for button in (self.selection_date, self.selection_album, self.selection_kind, self.selection_more,
                       self.selection_clear, self.selection_remove):
            button.setVisible(bool(items))
        removable = sum(1 for item in items if item.placed and not item.set_aside)
        self.selection_remove.setEnabled(removable > 0)
        self.selection_remove.setText(library_model.remove_label(len(items)))

    def _on_cell_selected(self, index: int) -> None:
        if len(self.grid.selection) > 1:
            return
        item = self.grid.model.item(index)
        pixmap = self.grid._pixmap_for(item)
        if pixmap is not None:
            self.inspector.picture.setPixmap(pixmap.scaled(175, 130, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        else:
            self.inspector.picture.clear()
        self._inspect(item.file_id)

    def _on_group_toggled(self, _index: int, _expanded: bool) -> None:
        if self.grid.selected_file_id is None and self.inspector.file_id is not None:
            self.inspector.clear()

    def _on_preview_shown(self, index: int) -> None:
        if 0 <= index < len(self.grid.model):
            self.grid.selected_file_id = self.grid.model.item(index).file_id
            self._inspect(self.grid.selected_file_id)

    def _inspect(self, file_id: int, *, force: bool = False) -> None:
        """Queue one inspect read for the file, when the pane is showing; coalesced to one in flight.

        Without `force`, a file whose facts the pane already holds is not
        read again (the preview stepping back onto the selected cell); a
        new read of the catalog forces it, because an action may have
        changed the facts. The test is the loaded file, not the one last
        asked for: a pending read may have been asked for since.
        """
        if self._config is None or self._controller is None or not self.inspector.isVisibleTo(self):
            return
        if not force and self._inspect_pending is None and self.inspector.loaded_file_id == file_id:
            return
        if self._inspect_pending is not None:
            if self._inspect_pending != file_id:
                self._inspect_again = file_id
                self.inspector.show_loading(file_id)
            return
        self._inspect_pending = file_id
        self.inspector.show_loading(file_id)
        if not self._controller.submit(Job(JobKind.INSPECT, EVERY_SOURCE, file_id=file_id)):
            self._inspect_pending = None

    # -- pages -------------------------------------------------------------

    def open_preview(self, index: int) -> None:
        self.preview.show_item(index)
        self.pages.setCurrentIndex(PAGE_PREVIEW)
        self.preview.setFocus()

    def show_banner(self, text: str, tone: str = "ok", action: str | None = None) -> None:
        """One line above the grid that stays until Dismiss: what the first import did.

        `action` names an optional button beside Dismiss; it asks the window
        for Settings, New photos.
        """
        self.banner_action.setText(action or "")
        self.banner_action.setVisible(bool(action))
        self.banner_text.setText(text)
        self.banner_text.setProperty("status", tone)
        self.banner_text.style().unpolish(self.banner_text)
        self.banner_text.style().polish(self.banner_text)
        self.banner.show()

    def clear_banner(self) -> None:
        self.banner.hide()
        self.banner_text.clear()

    def show_grid(self) -> None:
        self._queue_mode = None
        self.preview.stop_waiting()
        self.pages.setCurrentIndex(PAGE_GRID)
        if self.preview.index is not None and len(self.grid.model):
            self.grid.scroll_to_index(min(self.preview.index, len(self.grid.model) - 1))
        self.grid.viewport().update()

    def _open_person(self, person_id: int) -> None:
        if self.pages.currentIndex() != PAGE_GRID:
            self.show_grid()
        current = self.filter.person_id
        self.set_filter(_replace(self.filter, person=None if current == person_id else f"#{int(person_id)}", file_ids=None))

    def _sync_event_bar(self):
        if self.index is None:
            return
        album = next((a for a in self.index.albums if a.id == self.filter.album_id and a.event), None)
        target = self._event_target or album
        self.event_bar.setVisible(target is not None)
        if target is None:
            return
        ids = self.selected_ids()
        self.event_title.setText(target.name)
        self.event_cancel.setVisible(self._event_target is not None)
        self.event_rename.setVisible(album is not None)
        self.event_manage.setVisible(album is not None)
        self.event_remove.setVisible(album is not None)
        self.event_remove.setText(f"Take {len(ids)} selected photos out")
        self.event_remove.setEnabled(bool(ids))
        self.event_add.setText(f"Add {len(ids)} selected photos" if self._event_target else "Add photos to this event")
        self.event_add.setEnabled(self._event_target is None or bool(ids))
        if not ids and self._event_token is None:
            self.event_note.setText("Select photos to add or take out of the event.")

    def _cancel_event_add(self):
        target, self._event_target = self._event_target, None
        if target is not None:
            self._open_album(target.id)

    def _event_add_clicked(self):
        from photoflow.events import EventRequest
        if self._event_target is None:
            self._event_target = next((a for a in self.index.albums if a.id == self.filter.album_id and a.event), None)
            self.set_filter(BrowserFilter())
            return
        target = self._event_target
        self._controller.submit(Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=EventRequest("members-add", token=target.id, expected=self.selected_ids())))
        self._event_target = None
        self._open_album(target.id)

    def _event_remove_clicked(self):
        from photoflow.events import EventRequest
        self._controller.submit(Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=EventRequest("members-remove", token=self.filter.album_id, expected=self.selected_ids())))

    def _event_undo_clicked(self):
        from photoflow.events import EventRequest
        if self._event_token is not None:
            self._controller.submit(Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=EventRequest("undo",token=self._event_token)))

    def _open_album(self, album_id: int) -> None:
        if self.pages.currentIndex() != PAGE_GRID:
            self.show_grid()
        self.set_filter(_replace(self.filter, album=f"#{int(album_id)}", file_ids=None))

    def _tree_labels(self, root: str) -> list[str]:
        """The rows under one tree root as shown, for tests and the self-test."""
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            if top.text(0) == root:
                def leaves(parent):
                    for j in range(parent.childCount()):
                        child = parent.child(j)
                        if child.childCount():
                            yield from leaves(child)
                        else:
                            yield child.text(0)
                return list(leaves(top))
        return []

    def album_labels(self) -> list[str]:
        return self._tree_labels("Albums")

    def event_labels(self) -> list[str]:
        return self._tree_labels("Events")

    def people_labels(self) -> list[str]:
        return self._tree_labels("People")
