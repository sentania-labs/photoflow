"""The Dashboard tab: what is healthy, what needs a person, one click to the fix.

Roadmap slice 8, steering spec section 6.1. The owner's direction: the
application should feel like a library you look at and act in, not a wizard.
This tab is the library's first screen. It is laid out as cards, every number
on it comes from `photoflow.dashboard.build_dashboard` run on the engine's
worker thread (never a disk scan at paint time, never a catalog read on the
UI thread), and every card that reports a problem is a button to the
workflow that fixes it:

* Corrected by you (slice 12), beside Needs Review: how many placed files
  carry a date the owner corrected; plain text, since the undo lives in
  the inspector.
* Needs Review opens the Needs Review page: a table of the held files with
  their candidates, and the two actions `photoflow review` has (set a date,
  accept a candidate), acting through the engine on the worker's catalog.
* duplicate groups opens the groups page;
* variant groups (slice 11) opens the variants page, with the evidence and
  the suggested keeper per group;
* Screenshots and documents (slice 13) counts the files `photoflow
  classify` (or the owner) marked as not photographs and opens the Browser
  filtered to them (`browser_requested`, which the window routes to the
  Browser tab); nothing moves;
* missing or modified files opens the verify report, whose Repair button
  runs `verify --repair` through the engine;
* a source whose last import needed a sign-in gets a Sign in button, which
  is the Accounts tab's own sign-in flow (the same `AUTH` job).

A card with nothing wrong is plain text. Needs Review has its own colour and
heading and is never mixed with the informational cards: the owner's rule is
"flag it, give the user a clearly identified section".

The tab refreshes itself when any engine run finishes and on its Refresh
button. Nothing here blocks the window: a refresh is a queued job, and the
`Dashboard` value it returns is rendered when the job's finished signal
arrives on the UI thread. With no refresh yet (or no config) the tab says so
instead of showing zeros; with an empty catalog it shows the first-run card.

Pages rather than dialogs, on purpose. The views open inside the tab in a
`QStackedWidget` with a Back button, so the window stays one window, the
self-test can open them without constructing a dialog, and a review action's
result lands in the same place the action was taken.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photoflow.browser import CLOUD_NOT_VERIFIED, KIND_NOT_PHOTO, STATE_NEEDS_REVIEW, BrowserFilter
from photoflow.catalog import RunRecord
from photoflow.dashboard import (
    RECENT_WINDOWS,
    Dashboard,
    DuplicateGroup,
    VariantGroup,
    SourceHealth,
    VerifyCard,
    format_bytes,
    format_when,
)
from photoflow.gui import collisions
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.widgets import offer
from photoflow.gui.review_model import COLUMNS, NeedsReviewModel
from photoflow.review import ReviewError

__all__ = [
    "DashboardTab",
    "Card",
    "NeedsReviewSection",
    "NeedsReviewView",
    "DuplicatesView",
    "VerifyReportView",
    "PAGE_CARDS",
    "PAGE_REVIEW",
    "PAGE_DUPLICATES",
    "PAGE_VARIANTS",
    "PAGE_VERIFY",
    "VariantsView",
]

#: The stacked pages, by index.
PAGE_CARDS = 0
PAGE_REVIEW = 1
PAGE_DUPLICATES = 2
PAGE_VERIFY = 3
#: Slice 11: the variant groups, one tree node per group with the evidence.
PAGE_VARIANTS = 4

#: Needs Review's colour. The same amber the Accounts tab uses for "Sign-in
#: needed": the colour of "a person is needed here", distinct from the red
#: of "something is broken" and the plain grey of information.
REVIEW_COLOR = "#9a6700"
REVIEW_BACKGROUND = "#fff8e1"
MUTED = "#666666"

#: The import counts a source card shows from its last successful run.
_SHOWN_ICLOUD = ("observed", "in_period", "downloaded", "skipped", "failed")
_SHOWN_LOCAL = ("seen", "staged", "already_recorded", "unchanged", "skipped", "unreadable", "failed")
_SHOWN_VERIFY = ("checked", "ok", "missing", "modified", "unrecorded", "repaired", "quarantined", "unscanned")


class Card(QFrame):
    """One card: a title, some lines, and at most one button.

    `button` is `(label, callback)`. A card with a button is a problem card;
    a card without one is information. Which one a card is gets decided by
    the tab from the dashboard's numbers, never here.
    """

    def __init__(
        self,
        title: str,
        lines: Sequence[str],
        *,
        button: tuple[str, Callable[[], None]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.title = title
        layout = QVBoxLayout(self)
        heading = QLabel(f"<b>{title}</b>")
        layout.addWidget(heading)
        self._body = QLabel("\n".join(lines))
        self._body.setWordWrap(True)
        self._body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._body)
        self.button: QPushButton | None = None
        if button is not None:
            label, callback = button
            self.button = QPushButton(label)
            self.button.clicked.connect(callback)
            row = QHBoxLayout()
            row.addWidget(self.button)
            row.addStretch(1)
            layout.addLayout(row)
        layout.addStretch(1)

    def text(self) -> str:
        return self._body.text()


class NeedsReviewSection(QFrame):
    """The one section with its own colour: the files a person has to decide."""

    open_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setObjectName("needsReview")
        self.setStyleSheet(
            f"QFrame#needsReview {{ background: {REVIEW_BACKGROUND}; "
            f"border: 2px solid {REVIEW_COLOR}; border-radius: 4px; }}"
        )
        layout = QVBoxLayout(self)
        self.heading = QLabel("<b>Needs Review</b>")
        self.heading.setStyleSheet(f"color: {REVIEW_COLOR}; font-size: 14px;")
        layout.addWidget(self.heading)
        self._body = QLabel("")
        self._body.setWordWrap(True)
        layout.addWidget(self._body)
        self.button = QPushButton("Open Needs Review")
        self.button.clicked.connect(self.open_requested.emit)
        row = QHBoxLayout()
        row.addWidget(self.button)
        row.addStretch(1)
        layout.addLayout(row)
        self.show_counts({})

    def show_counts(self, held_by_reason: dict[str, int]) -> None:
        total = sum(held_by_reason.values())
        self.count = total
        if total == 0:
            self._body.setText("Nothing is held for review.")
            self.button.setVisible(False)
            return
        reasons = ", ".join(f"{reason} {count}" for reason, count in held_by_reason.items())
        plural = "s" if total != 1 else ""
        self._body.setText(
            f"{total} file{plural} held in staging until a person decides the date ({reasons})."
        )
        self.button.setText(f"Open Needs Review ({total})")
        self.button.setVisible(True)

    def text(self) -> str:
        return self._body.text()


class _Page(QWidget):
    """A page with a Back button and a heading. The three views share it."""

    back_requested = Signal()

    def __init__(self, title: str, *, color: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.layout_ = QVBoxLayout(self)
        header = QHBoxLayout()
        self.back = QPushButton("Back to dashboard")
        self.back.clicked.connect(self.back_requested.emit)
        header.addWidget(self.back)
        heading = QLabel(f"<b>{title}</b>")
        if color:
            heading.setStyleSheet(f"color: {color}; font-size: 14px;")
        header.addWidget(heading)
        header.addStretch(1)
        self.layout_.addLayout(header)


class NeedsReviewView(_Page):
    """The Needs Review table and its two actions, rendering `NeedsReviewModel`.

    Slice 14: "Select all with this reason in the Browser" asks for the
    Browser narrowed to the selected row's hold reason with every such
    file selected, so one batch answer covers them.
    """

    #: `(BrowserFilter, file_ids)`: open the Browser on the filter with these files selected.
    select_requested = Signal(object, object)

    def __init__(self, model: NeedsReviewModel, parent=None) -> None:
        super().__init__("Needs Review", color=REVIEW_COLOR, parent=parent)
        self.model = model

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels([column.capitalize() for column in COLUMNS])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._on_selection)
        self.layout_.addWidget(self.table, stretch=1)

        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setStyleSheet(f"color: {MUTED};")
        self.layout_.addWidget(self.detail)

        actions = QHBoxLayout()
        self.candidates = QComboBox()
        actions.addWidget(QLabel("Candidate:"))
        actions.addWidget(self.candidates, stretch=1)
        self.accept_button = QPushButton("Accept candidate")
        self.accept_button.clicked.connect(self._on_accept)
        actions.addWidget(self.accept_button)
        actions.addSpacing(16)
        actions.addWidget(QLabel("Date:"))
        self.date = QLineEdit()
        self.date.setPlaceholderText("2025-04-12 or 2025-04-12T14:03")
        actions.addWidget(self.date, stretch=1)
        self.set_button = QPushButton("Set date")
        self.set_button.clicked.connect(self._on_set)
        actions.addWidget(self.set_button)
        self.layout_.addLayout(actions)

        batch = QHBoxLayout()
        self.select_reason_button = QPushButton("Select all with this reason in the Browser")
        self.select_reason_button.setToolTip(
            "Open the Browser filtered to this hold reason with every such file selected, "
            "so one answer (a candidate source, a date) covers them all."
        )
        self.select_reason_button.clicked.connect(self._on_select_reason)
        batch.addWidget(self.select_reason_button)
        batch.addStretch(1)
        self.layout_.addLayout(batch)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.layout_.addWidget(self.status)
        self.refresh()

    def refresh(self) -> None:
        """Rebuild the table from the model. Keeps the selected file if it is still held."""
        selected = self.selected_file_id()
        rows = self.model.rows()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, text in enumerate(row.cells):
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, row.file_id)
                item.setToolTip(row.message)
                self.table.setItem(index, column, item)
            if row.file_id == selected:
                self.table.selectRow(index)
        if not rows:
            self.detail.setText("Nothing is held for review.")
        self._on_selection()

    def selected_file_id(self) -> int | None:
        items = self.table.selectedItems()
        if not items:
            return None
        value = items[0].data(Qt.ItemDataRole.UserRole)
        return int(value) if value is not None else None

    def _on_selection(self) -> None:
        file_id = self.selected_file_id()
        item = self.model.item(file_id) if file_id is not None else None
        self.candidates.clear()
        if item is None:
            self.accept_button.setEnabled(False)
            self.set_button.setEnabled(False)
            self.select_reason_button.setEnabled(False)
            if len(self.model):
                self.detail.setText("Select a file to act on it.")
            return
        self.candidates.addItems(list(item.candidate_labels))
        self.accept_button.setEnabled(bool(item.candidates))
        self.set_button.setEnabled(True)
        same = self.model.with_reason(item.reason)
        self.select_reason_button.setEnabled(True)
        self.select_reason_button.setText(f"Select all {len(same)} held {item.reason} in the Browser")
        detail = f"file {item.file_id}: {item.message}"
        if item.note:
            detail += f"\nnote: {item.note}"
        self.detail.setText(detail)

    def _on_accept(self) -> None:
        file_id = self.selected_file_id()
        if file_id is None:
            return
        try:
            job = self.model.accept(file_id, self.candidates.currentText())
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self._say(f"Queued: {job.label}. The dashboard refreshes when it is done.")

    def _on_set(self) -> None:
        file_id = self.selected_file_id()
        if file_id is None:
            return
        try:
            job = self.model.set_date(file_id, self.date.text())
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self.date.clear()
        self._say(f"Queued: {job.label}. The dashboard refreshes when it is done.")

    def _on_select_reason(self) -> None:
        file_id = self.selected_file_id()
        item = self.model.item(file_id) if file_id is not None else None
        if item is None:
            return
        ids = self.model.with_reason(item.reason)
        self.select_requested.emit(BrowserFilter(state=STATE_NEEDS_REVIEW, reason=item.reason), ids)
        self._say(f"Browser opened on {len(ids)} file(s) held {item.reason}; the selection bar offers the batch actions.")

    def show_result(self, result) -> None:
        """What the worker did with a queued action, on the page it was queued from.

        A refusal (`ReviewError` on the worker: the hold was answered from
        the CLI meanwhile, the still of a Live Photo half is already placed)
        arrives as a failed job whose message carries the reason, and the
        row comes back on the next refresh; the reason is shown here so the
        owner is not left watching the same row reappear.
        """
        if result.ok:
            self._say(f"Done: {result.job.label}. The next place run moves the file.")
        else:
            self._say(result.message or f"{result.job.label}: {result.status}", error=True)

    def _say(self, text: str, *, error: bool = False) -> None:
        self.status.setStyleSheet("color: #b3261e;" if error else "")
        self.status.setText(text)


class DuplicatesView(_Page):
    """Every exact-duplicate group, one tree node per group."""

    def __init__(self, parent=None) -> None:
        super().__init__("Duplicate groups", parent=parent)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Group", "Source", "File"])
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.layout_.addWidget(self.tree, stretch=1)
        self.note = QLabel(
            "Exact duplicates by bytes. Every copy is preserved; photoflow place puts one "
            "copy in the library and marks the others. Housekeeping (Milestone 3) is where "
            "a retention policy is decided."
        )
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {MUTED};")
        self.layout_.addWidget(self.note)

    def show_groups(self, groups: Sequence[DuplicateGroup]) -> None:
        self.tree.clear()
        for number, group in enumerate(groups, start=1):
            top = QTreeWidgetItem([f"group {number} ({len(group.copies)} copies)", "", group.sha256[:12]])
            for source, path in group.copies:
                top.addChild(QTreeWidgetItem(["", source, path]))
            self.tree.addTopLevelItem(top)
            top.setExpanded(True)


class VariantsView(_Page):
    """Every variant group (slice 11): one tree node per group, a row per member with the evidence."""

    def __init__(self, parent=None) -> None:
        super().__init__("Variant groups", parent=parent)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Group", "Evidence", "Source", "File"])
        for column in range(3):
            self.tree.header().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.layout_.addWidget(self.tree, stretch=1)
        self.note = QLabel(
            "The same picture at another size, quality or format, found by a perceptual hash of "
            "the thumbnails (no AI) with the dates agreeing. Every copy is preserved and nothing "
            "moves; the keeper is a suggestion (most pixels, then the original format, then the "
            "earliest row). Consolidation is the owner's choice, in a later slice."
        )
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {MUTED};")
        self.layout_.addWidget(self.note)

    def show_groups(self, groups: Sequence[VariantGroup]) -> None:
        self.tree.clear()
        for group in groups:
            top = QTreeWidgetItem(
                [
                    f"group {group.group_id} ({group.size} pictures)",
                    f"within {group.max_distance} bits",
                    "",
                    f"suggested keeper: file {group.keeper_file_id}",
                ]
            )
            for member in group.members:
                label = f"file {member.file_id}" + (" (suggested keeper)" if member.keeper else "")
                first = member.copies[0] if member.copies else ("", "")
                row = QTreeWidgetItem([label, member.evidence, first[0], first[1]])
                for source, path in member.copies[1:]:
                    row.addChild(QTreeWidgetItem(["", "exact copy", source, path]))
                top.addChild(row)
                row.setExpanded(True)
            self.tree.addTopLevelItem(top)
            top.setExpanded(True)


class VerifyReportView(_Page):
    """The last verify per source, and a Repair button where something is outstanding."""

    repair_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__("Verify report", parent=parent)
        self._host = QWidget()
        self._rows = QVBoxLayout(self._host)
        self.layout_.addWidget(self._host)
        self.layout_.addStretch(1)
        self.repair_buttons: dict[str, QPushButton] = {}

    def show_cards(self, cards: Sequence[VerifyCard], timezone: str) -> None:
        _clear(self._rows)
        self.repair_buttons = {}
        for card in cards:
            frame = QFrame()
            frame.setFrameShape(QFrame.Shape.StyledPanel)
            row = QHBoxLayout(frame)
            label = QLabel("\n".join(_verify_lines(card, timezone)))
            label.setWordWrap(True)
            row.addWidget(label, stretch=1)
            if card.outstanding:
                button = QPushButton(f"Repair ({card.outstanding})")
                button.clicked.connect(lambda _checked=False, name=card.source: self.repair_requested.emit(name))
                row.addWidget(button)
                self.repair_buttons[card.source] = button
            self._rows.addWidget(frame)
        if not cards:
            self._rows.addWidget(QLabel("No sources are configured."))

    def set_enabled(self, enabled: bool, why: str = "") -> None:
        """Offer Repair, or grey it and say `why` in its tip."""
        for button in self.repair_buttons.values():
            offer(button, enabled, why)


class DashboardTab(QWidget):
    #: Slice 13: a card asks for the Browser with this `BrowserFilter`. The
    #: window connects it to the Browser tab; the tab knows no other tab.
    browser_requested = Signal(object)
    #: Slice 14: the Needs Review page asks for the Browser on a filter
    #: with these file ids selected (`BrowserFilter`, a list of ids).
    browser_selection_requested = Signal(object, object)
    #: Slice 18: the People card asks for the People page.
    people_requested = Signal()
    #: Slice 20: the Suggestions card asks for the Suggestions page.
    suggestions_requested = Signal()

    def __init__(self, controller, config, context, parent=None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._config = config
        self._context = context
        self.dashboard: Dashboard | None = None
        self._refresh_pending = False
        #: The read in flight began while a check was writing, so what it finds is mid-run, not the end.
        self._read_mid_run = False
        self._action_buttons: list[QPushButton] = []

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(QLabel("<b>Dashboard</b>"))
        header.addStretch(1)
        self.refreshed = QLabel("")
        self.refreshed.setStyleSheet(f"color: {MUTED};")
        header.addWidget(self.refreshed)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.request_refresh)
        header.addWidget(self.refresh_button)
        layout.addLayout(header)
        # Slice 17: the one AI line, "AI: off", "AI: local ..." or "AI: cloud
        # authorized: ...", from the dashboard value; the Providers tab holds
        # the detail and the actions.
        self.ai_line = QLabel("")
        self.ai_line.setStyleSheet(f"color: {MUTED};")
        self.ai_line.setWordWrap(True)
        layout.addWidget(self.ai_line)

        self.pages = QStackedWidget()
        layout.addWidget(self.pages, stretch=1)

        # Page 0: the cards, scrollable, the Needs Review section first.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget()
        self._cards_layout = QVBoxLayout(host)
        self.review_section = NeedsReviewSection()
        self.review_section.open_requested.connect(self.open_needs_review)
        self._cards_layout.addWidget(self.review_section)
        self._info_heading = QLabel("<b>Library</b>")
        self._cards_layout.addWidget(self._info_heading)
        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._cards_layout.addWidget(self._grid_host)
        self._cards_layout.addStretch(1)
        scroll.setWidget(host)
        self.pages.addWidget(scroll)

        # Pages 1 to 3: the views each problem card opens.
        self.model = NeedsReviewModel(controller.submit if controller is not None else lambda job: False)
        self.review_view = NeedsReviewView(self.model)
        self.duplicates_view = DuplicatesView()
        self.verify_view = VerifyReportView()
        self.variants_view = VariantsView()
        for view in (self.review_view, self.duplicates_view, self.verify_view, self.variants_view):
            view.back_requested.connect(self.show_cards)
            self.pages.addWidget(view)
        self.verify_view.repair_requested.connect(self._on_repair)
        self.review_view.select_requested.connect(self.browser_selection_requested.emit)

        self.cards: dict[str, Card] = {}
        self._render_placeholder()

        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)
            # Not the engine's idle state: Sign in and Repair grey only for work on the same photos or the same sign-in the documented contract.
            if hasattr(controller, "work_changed"):
                controller.work_changed.connect(self._sync_buttons)

    # -- navigation --------------------------------------------------------

    def show_cards(self) -> None:
        self.pages.setCurrentIndex(PAGE_CARDS)

    def open_needs_review(self) -> None:
        self.review_view.refresh()
        self.pages.setCurrentIndex(PAGE_REVIEW)

    def open_duplicates(self) -> None:
        self.pages.setCurrentIndex(PAGE_DUPLICATES)

    def open_verify_report(self) -> None:
        self.pages.setCurrentIndex(PAGE_VERIFY)

    def open_variants(self) -> None:
        self.pages.setCurrentIndex(PAGE_VARIANTS)

    def open_not_verified(self) -> None:
        """Ask for the Browser filtered to files not verified in iCloud (slice 25)."""
        self.browser_requested.emit(BrowserFilter(cloud=CLOUD_NOT_VERIFIED))

    def open_not_photos(self) -> None:
        """Ask for the Browser filtered to screenshots and documents (slice 13)."""
        self.browser_requested.emit(BrowserFilter(kind=KIND_NOT_PHOTO))

    # -- refresh -----------------------------------------------------------

    def reconfigure(self, config) -> None:
        """Adopt a config applied in place and read the catalog it names."""
        self._config = config
        self.request_refresh()

    def request_refresh(self) -> None:
        """Queue the dashboard query. Coalesced: one in flight at a time.

        Nothing happens with no config, because there is no catalog to ask;
        the placeholder card already points at Settings.
        """
        if self._config is None or self._controller is None or self._refresh_pending:
            return
        mid_run = bool(getattr(self._controller, "writing", False))
        if self._controller.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE)):
            self._refresh_pending = True
            self._read_mid_run = mid_run
            self.refreshed.setText("Refreshing...")

    def _on_job_finished(self, result) -> None:
        if result.job.kind == JobKind.DASHBOARD:
            self._refresh_pending = False
            stale, self._read_mid_run = self._read_mid_run, False
            if stale and not getattr(self._controller, "writing", False):
                # That read saw the check part-way (a stopped check most of all), so read the end of it.
                self.request_refresh()
            if isinstance(result.payload, Dashboard):
                self.render(result.payload)
                self.refreshed.setText(f"Refreshed {datetime.now().strftime('%H:%M:%S')}")
            else:
                # The Accounts tab does not log query jobs, so the reason
                # has to be said here or nowhere.
                self.refreshed.setText(f"Refresh failed: {result.message or result.status}")
            return
        if result.job.kind in (JobKind.REVIEW_SET, JobKind.REVIEW_ACCEPT):
            self.review_view.show_result(result)
        if result.job.kind in JobKind.QUIET:
            # A browser read or a thumbnail batch changes no card.
            return
        # Any run that finished may have changed what the cards say.
        self.request_refresh()

    def _sync_buttons(self) -> None:
        """Sign in and Repair, offered or greyed with the reason in the tip. A button that only opens a page is never greyed."""
        why = collisions.blocked(self._controller, collisions.SIGN_IN)
        for button in self._action_buttons:
            offer(button, not why, why)
        why = collisions.blocked(self._controller, collisions.REPAIR)
        self.verify_view.set_enabled(not why, why)

    # -- actions -----------------------------------------------------------

    def _on_sign_in(self, account: str) -> None:
        self._controller.submit(Job(JobKind.AUTH, account))

    def _on_repair(self, source: str) -> None:
        self._controller.submit(Job(JobKind.VERIFY, source, repair=True))

    # -- rendering ---------------------------------------------------------

    def _render_placeholder(self) -> None:
        _clear(self._grid)
        self.cards = {}
        self.review_section.setVisible(False)
        self._info_heading.setVisible(False)
        if self._config is None:
            where = str(self._context.config_path) if self._context is not None else "the config"
            self._add_card(
                "first_run",
                Card(
                    "photoflow has no config yet",
                    [
                        f"photoflow looked for {where} and found nothing it could load.",
                        "Choose your folders in Settings, then add the people whose photos you want "
                        "under Whose photos.",
                    ],
                ),
                0,
                0,
            )
            return
        self._add_card(
            "not_refreshed",
            Card("Not refreshed yet", ["The dashboard reads the catalog when you click Refresh."]),
            0,
            0,
        )

    def render(self, dashboard: Dashboard) -> None:
        """Rebuild every card from one `Dashboard` value. UI thread only."""
        self.dashboard = dashboard
        self.model.replace(dashboard.review_items)
        self.review_view.refresh()
        self.duplicates_view.show_groups(dashboard.duplicate_groups)
        self.variants_view.show_groups(dashboard.variant_groups)
        self.verify_view.show_cards(dashboard.verify, dashboard.timezone)
        self.ai_line.setText(dashboard.ai_line)

        _clear(self._grid)
        self.cards = {}
        self._action_buttons = []

        if dashboard.empty:
            self.review_section.setVisible(False)
            self._info_heading.setVisible(False)
            where = str(self._context.config_path) if self._context is not None else "the config"
            self._add_card(
                "first_run",
                Card(
                    "Nothing in the catalog yet",
                    [
                        f"photoflow is configured from {where}.",
                        "1. Check your folders under Where photos go in Settings.",
                        "2. Add the people whose photos you want, and sign them in, under Whose photos in Settings.",
                        "3. Choose Sync now on Home. The cards appear once it has run.",
                    ],
                ),
                0,
                0,
            )
            self._sync_buttons()
            return

        self.review_section.setVisible(True)
        self.review_section.show_counts(dashboard.held_by_reason)
        self._info_heading.setVisible(True)

        tz = dashboard.timezone
        cards: list[tuple[str, Card]] = []
        # Needs Review's neighbour (slice 12): the dates the owner corrected.
        corrected = dashboard.corrected
        cards.append(
            (
                "corrected",
                Card(
                    "Corrected by you",
                    [
                        f"{corrected} file(s) carry a date you corrected from the inspector. "
                        "Each sits under its corrected month; Undo correction in the inspector puts it back."
                        if corrected
                        else "No corrected dates. Select a placed file in the Browser and use Correct date "
                        "in the inspector; the file moves to the right month and the change can be undone."
                    ],
                ),
            )
        )
        for source in dashboard.sources:
            cards.append((f"source:{source.name}", self._source_card(source, tz)))
        cards.append(("sync", Card("Last sync", _sync_lines(dashboard.last_sync, dashboard.next_run, tz))))
        cards.append(
            (
                "recent",
                Card(
                    "Recently imported",
                    [f"Last {days} days: {dashboard.recent.get(days, 0)} assets" for days in RECENT_WINDOWS],
                ),
            )
        )
        incomplete = dashboard.incomplete_runs
        cards.append(
            (
                "incomplete",
                Card(
                    "Incomplete runs",
                    [
                        f"{incomplete} run(s) incomplete, interrupted, or still running, and not run "
                        "past since. The next run of the same step picks up where it stopped."
                        if incomplete
                        else "No incomplete or interrupted runs."
                    ],
                ),
            )
        )
        groups = len(dashboard.duplicate_groups)
        cards.append(
            (
                "duplicates",
                Card(
                    "Duplicate groups",
                    [f"{groups} group(s) of identical bytes across sources." if groups else "No exact duplicates."],
                    button=(f"Open duplicate groups ({groups})", self.open_duplicates) if groups else None,
                ),
            )
        )
        variants = len(dashboard.variant_groups)
        pictures = sum(group.size for group in dashboard.variant_groups)
        cards.append(
            (
                "variants",
                Card(
                    "Variants",
                    [
                        f"{variants} group(s), {pictures} pictures that are one picture at another size, "
                        "quality or format. Nothing moves; the keeper is a suggestion."
                        if variants
                        else "No variant groups. Run photoflow variants (sync runs it last) to look."
                    ],
                    button=(f"Open variant groups ({variants})", self.open_variants) if variants else None,
                ),
            )
        )
        kinds = dashboard.kinds
        not_photos = dashboard.not_photos
        screenshots = kinds.get("screenshot", 0)
        documents = kinds.get("document", 0)
        judged = sum(kinds.values())
        cards.append(
            (
                "classify",
                Card(
                    "Screenshots and documents",
                    [
                        f"{screenshots} screenshot(s) and {documents} document(s) among {judged} judged file(s) "
                        f"({kinds.get('photo', 0)} photos, {kinds.get('unknown', 0)} unknown). Judged from the pixel "
                        "size, the container, the EXIF camera facts, the name and the thumbnail; no AI. "
                        "Nothing moves; your own word in the inspector wins."
                        if judged
                        else "No files judged yet. Run photoflow classify (sync runs it after thumbnails) to look."
                    ],
                    button=(f"Open in Browser ({not_photos})", self.open_not_photos) if not_photos else None,
                ),
            )
        )
        damaged = dashboard.damaged
        cards.append(
            (
                "missing",
                Card(
                    "Missing or modified files",
                    _missing_lines(dashboard.verify, tz),
                    button=(f"Open verify report ({damaged})", self.open_verify_report) if damaged else None,
                ),
            )
        )
        set_aside = dashboard.set_aside
        cards.append(
            (
                "set_aside",
                Card(
                    "Set aside",
                    [
                        f"{set_aside.files} file(s), {format_bytes(set_aside.bytes)}, moved aside by "
                        f"{set_aside.consolidations} consolidation(s) you approved. Folder: {set_aside.folder}. "
                        "Undo consolidation in the inspector puts a group back; PhotoFlow never empties the folder, you do."
                        if set_aside.files or set_aside.consolidations
                        else f"Nothing set aside. Folder: {set_aside.folder}. Consolidating a duplicate or variant group "
                        "from the inspector (or the Browser's selection bar) moves the other copies here, reversibly."
                    ],
                ),
            )
        )
        people = dashboard.people
        if dashboard.ai_enabled:
            people_lines = [
                f"{people.approved_people} named; {people.faces} face(s) found in {people.scanned_files} photo(s) looked at, "
                f"{people.unsorted_faces} with no name yet. Found on this computer; a face has a name only when you give it one "
                "on the People page."
                if people.faces or people.scanned_files
                else "No faces found yet. PhotoFlow looks for them as photos are made ready, once the face models are "
                "downloaded on the People page (about 38 MB, once)."
            ]
            people_button = ("Open People", self.people_requested.emit)
        else:
            people_lines = [
                "AI is off ([ai] enabled = false): no faces are found, nothing is sent and the People page is hidden. "
                "Turn AI on in the config and download the face models to start."
            ]
            people_button = None
        cards.append(("people", Card("People", people_lines, button=people_button)))
        # Slice 19: the semantic index, how much exists and who made it.
        cards.append(("indexed", Card("Indexed", dashboard.index.lines())))
        # Slice 20: what the models propose; a button to the page while
        # anything waits for the owner's answer.
        suggestions = dashboard.suggestions
        button = ("Open Events (%d)" % suggestions.open, self.suggestions_requested.emit) if suggestions.open else None
        cards.append(("suggestions", Card("Events", suggestions.lines(), button=button)))
        coverage = dashboard.coverage
        cards.append(
            (
                "coverage",
                Card(
                    "iCloud coverage",
                    coverage.lines(),
                    button=(f"Open not verified in iCloud ({coverage.not_verified})", self.open_not_verified)
                    if coverage.not_verified and coverage.accounts
                    else None,
                ),
            )
        )
        cards.append(("storage", Card("Storage", _storage_lines(dashboard))))

        for index, (key, card) in enumerate(cards):
            self._add_card(key, card, index // 2, index % 2)
        self._sync_buttons()

    def _source_card(self, source: SourceHealth, tz: str) -> Card:
        lines = _source_lines(source, tz)
        button = None
        if source.needs_sign_in:
            lines.append("Sign-in needed: the last import got no session because iCloud needs you to sign in.")
            button = ("Sign in", lambda _checked=False, name=source.name: self._on_sign_in(name))
        kind = "local folder" if source.kind == "local" else "iCloud account"
        card = Card(f"{source.name} ({kind})", lines, button=button)
        if card.button is not None:
            self._action_buttons.append(card.button)
        return card

    def _add_card(self, key: str, card: Card, row: int, column: int) -> None:
        self.cards[key] = card
        self._grid.addWidget(card, row, column)


# ----------------------------------------------------------------------
# Card text. Plain functions so a test can read them without a widget.
# ----------------------------------------------------------------------


def _source_lines(source: SourceHealth, tz: str) -> list[str]:
    what = "import" if source.kind == "local" else "download"
    lines: list[str] = []
    last = source.last_run
    if last is None:
        lines.append(f"No {what} recorded yet.")
    else:
        when = format_when(last.finished_at or last.started_at, tz)
        outcome = last.status if last.finished else "did not finish"
        lines.append(f"Last {what} {when}: {outcome}.")
    shown = _SHOWN_LOCAL if source.kind == "local" else _SHOWN_ICLOUD
    if last is not None and last.finished:
        counts = _counts_text(last, shown)
        if counts:
            lines.append(f"Counts: {counts}.")
    good = source.last_successful
    if good is not None and (last is None or good.id != last.id):
        line = f"Last complete {what} {format_when(good.finished_at or good.started_at, tz)}"
        counts = _counts_text(good, shown)
        lines.append(f"{line}: {counts}." if counts else f"{line}.")
    if source.interrupted_runs:
        lines.append(f"{source.interrupted_runs} {what}(s) incomplete or interrupted and not run past since.")
    if source.local_only is not None:
        lines.append(f"Local only (no iCloud account holds the bytes): {source.local_only}.")
    return lines


def _counts_text(run: RunRecord, shown: Sequence[str]) -> str:
    return ", ".join(f"{name.replace('_', ' ')} {run.counts[name]}" for name in shown if name in run.counts)


def _sync_lines(run: RunRecord | None, next_run: str | None, tz: str) -> list[str]:
    if run is None:
        lines = ["No sync has run yet."]
    else:
        when = format_when(run.finished_at or run.started_at, tz)
        if not run.finished:
            lines = [f"Last sync {when}: did not finish (interrupted, or still running)."]
        else:
            line = f"Last sync {when}: {run.status}"
            finished = run.counts.get("finished")
            if isinstance(finished, int):
                line += f" ({finished} step(s) finished)"
            failed = run.counts.get("failed_steps")
            if isinstance(failed, list) and failed:
                line += f"; failing steps: {', '.join(str(step) for step in failed)}"
            lines = [line + "."]
        log = run.counts.get("log")
        if isinstance(log, str) and log:
            lines.append(f"Log: {log}")
    if next_run:
        lines.append(f"Next scheduled run: {next_run}.")
    else:
        lines.append("No scheduled task found here (photoflow schedule install).")
    return lines


def _verify_lines(card: VerifyCard, tz: str) -> list[str]:
    if card.run is None:
        return [f"{card.source}: no verify run recorded."]
    lines: list[str] = []
    if card.unfinished:
        when = format_when(card.run.started_at, tz)
        lines.append(
            f"{card.source}: verify started {when} was cut short (interrupted, crashed, or still "
            "running); its result is unknown."
        )
    run = card.finished
    if run is None:
        lines.append(f"{card.source}: no verify has finished yet, so nothing is known about the files.")
        return lines
    when = format_when(run.finished_at or run.started_at, tz)
    mode = " with repair" if run.counts.get("repair") else ""
    lines.append(f"{card.source}: last finished verify {when}{mode}: {run.status}.")
    counts = ", ".join(f"{name} {run.counts[name]}" for name in _SHOWN_VERIFY if name in run.counts)
    if counts:
        lines.append(counts)
    if card.outstanding:
        lines.append(
            f"{card.outstanding} file(s) still missing or modified. Repair re-stages them from "
            "the source where it still holds the asset."
        )
    return lines


def _missing_lines(cards: Sequence[VerifyCard], tz: str) -> list[str]:
    if not cards or all(card.run is None for card in cards):
        return ["No verify run recorded yet. The sync runs one after every import."]
    lines: list[str] = []
    for card in cards:
        if card.run is None:
            continue
        if card.finished is None:
            when = format_when(card.run.started_at, tz)
            lines.append(f"{card.source}: unknown, the verify started {when} was cut short.")
            continue
        when = format_when(card.finished.finished_at or card.finished.started_at, tz)
        suffix = ", a newer verify was cut short" if card.unfinished else ""
        if card.outstanding:
            lines.append(f"{card.source}: {card.missing} missing, {card.modified} modified (verify {when}{suffix}).")
        else:
            lines.append(f"{card.source}: nothing missing or modified (verify {when}{suffix}).")
    return lines


def _storage_lines(dashboard: Dashboard) -> list[str]:
    totals = dashboard.storage.totals
    lines = [
        f"Staging: {format_bytes(totals.staging_bytes)} in {totals.staging_files} file(s).",
        f"Library: {format_bytes(totals.library_bytes)} in {totals.library_files} file(s).",
    ]
    if dashboard.storage.by_year:
        lines.append("By year: " + ", ".join(f"{year} {count}" for year, count in dashboard.storage.by_year) + ".")
    return lines


def _clear(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
