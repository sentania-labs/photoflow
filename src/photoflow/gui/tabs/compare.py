"""The Compare page (roadmap slice 21): one task, several models, a few targets, side by side.

The owner picks the task (caption photos, or name event candidates), ticks
two or more profiles (a cloud profile shows its locality and the
authorization that covers the run, or is greyed out with the reason) and
the targets (file ids, prefilled by the Browser's "Compare models on
these"; or the open event candidates), and clicks Run. The result is a
table per target with one column per model: the output, the time, the
usage the provider reported, the confidence or "not reported", and
Accept and Decline in every answered cell.

Nothing here applies anything itself and nothing here sends anything: the
page queues jobs (`COMPARE_READ` for the read, `COMPARE_ACTION` for run,
accept, decline and forget, each through the console's own
`run_compare_command` on the worker) and renders what the worker read.
With AI off the window hides this page.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from photoflow.compare import COMPARE_TASKS
from photoflow.gui.compare_model import TASK_CHOICES, CompareRequest, CompareView, cell_text, summary_line, table_cells
from photoflow.gui import collisions
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.widgets import busy_note, offer, show_note

__all__ = ["CompareTab", "ResultCell"]

MUTED = "#666666"
ERROR_COLOR = "#b3261e"


class ResultCell(QWidget):
    """One cell of the table: the model's answer with its time, usage and confidence, and Accept and Decline when it is open."""

    accept_requested = Signal(int)
    decline_requested = Signal(int)

    def __init__(self, row, parent=None) -> None:
        super().__init__(parent)
        self.result_id = row.id if row is not None else None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        self.label = QLabel(cell_text(row))
        self.label.setWordWrap(True)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if row is None or not row.answered:
            self.label.setStyleSheet(f"color: {MUTED};")
        layout.addWidget(self.label)
        buttons = QHBoxLayout()
        self.accept_button = QPushButton("Accept")
        self.accept_button.setToolTip("A caption becomes this file's stored caption; an event name becomes the accepted event (an album of kind event).")
        self.decline_button = QPushButton("Decline")
        self.decline_button.setToolTip("Record your no on this answer. The cell stays as the record.")
        open_answer = row is not None and row.answered and row.state == "suggested"
        for button in (self.accept_button, self.decline_button):
            button.setVisible(open_answer)
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        if self.result_id is not None:
            self.accept_button.clicked.connect(lambda: self.accept_requested.emit(self.result_id))
            self.decline_button.clicked.connect(lambda: self.decline_requested.emit(self.result_id))

    def text(self) -> str:
        return self.label.text()


class CompareTab(QWidget):
    def __init__(self, controller, config, context, parent=None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._config = config
        self.view: CompareView | None = None
        self._refresh_pending = False
        self._loaded = False
        self._preset_ids: tuple[int, ...] = ()
        self._shown_run: int | None = None

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(QLabel("<b>Compare models</b>"))
        header.addStretch(1)
        self.refreshed = QLabel("")
        self.refreshed.setStyleSheet(f"color: {MUTED};")
        header.addWidget(self.refreshed)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setToolTip("Read the profiles, the event candidates and the last run again. Nothing is asked of a provider.")
        self.refresh_button.clicked.connect(self.request_refresh)
        header.addWidget(self.refresh_button)
        layout.addLayout(header)

        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.privacy = QLabel(
            "A run sends each ticked profile the task's payload and nothing more: caption sends the grid thumbnail "
            "(long edge 256 pixels), never the original; name event candidates sends dates, counts, location words, stored "
            "captions and approved people's names, never a file name or image. A cloud profile runs only under your "
            "authorization for that payload kind. Every call is audited with the bytes sent. Nothing is applied until you accept a result."
        )
        self.privacy.setStyleSheet(f"color: {MUTED};")
        self.privacy.setWordWrap(True)
        layout.addWidget(self.privacy)

        picks = QHBoxLayout()
        task_box = QVBoxLayout()
        task_box.addWidget(QLabel("Task"))
        self.task = QComboBox()
        for label, task in TASK_CHOICES:
            self.task.addItem(label, task)
        self.task.currentIndexChanged.connect(self._on_task_changed)
        task_box.addWidget(self.task)
        task_box.addStretch(1)
        picks.addLayout(task_box)

        profiles_box = QVBoxLayout()
        profiles_box.addWidget(QLabel("Models (tick two or more)"))
        self.profiles = QListWidget()
        self.profiles.setMinimumHeight(96)
        self.profiles.itemChanged.connect(lambda _item: self._update_buttons())
        profiles_box.addWidget(self.profiles)
        picks.addLayout(profiles_box, stretch=2)

        targets_box = QVBoxLayout()
        self.targets_label = QLabel("Photos")
        targets_box.addWidget(self.targets_label)
        self.targets = QStackedWidget()
        ids_page = QWidget()
        ids_layout = QVBoxLayout(ids_page)
        ids_layout.setContentsMargins(0, 0, 0, 0)
        #: The photos picked in Photos, shown by name. Their ids are kept in `_preset_ids`; nobody types them.
        self.ids = QLineEdit()
        self.ids.setReadOnly(True)
        self.ids.setPlaceholderText("Select photos in Photos, then choose \"Compare models on these\"")
        self.ids.textChanged.connect(lambda _text: self._update_buttons())
        ids_layout.addWidget(self.ids)
        ids_layout.addStretch(1)
        self.targets.addWidget(ids_page)
        self.events = QListWidget()
        self.events.setMinimumHeight(96)
        self.events.itemChanged.connect(lambda _item: self._update_buttons())
        self.targets.addWidget(self.events)
        targets_box.addWidget(self.targets)
        picks.addLayout(targets_box, stretch=2)
        layout.addLayout(picks)

        run_row = QHBoxLayout()
        self.run_button = QPushButton("Run comparison")
        self.run_button.setToolTip("Ask every ticked profile in turn, through the authorization gate, and show the answers side by side.")
        self.run_button.clicked.connect(self._on_run)
        run_row.addWidget(self.run_button)
        run_row.addSpacing(16)
        run_row.addWidget(QLabel("Show run:"))
        self.runs = QComboBox()
        self.runs.setMinimumWidth(240)
        self.runs.currentIndexChanged.connect(self._on_run_picked)
        run_row.addWidget(self.runs)
        run_row.addStretch(1)
        self.forget_button = QPushButton("Forget AI comparisons")
        self.forget_button.setToolTip("Delete every comparison run and result. Accepted captions and event albums are yours and stay. Audited.")
        self.forget_button.clicked.connect(lambda: self._submit(CompareRequest("forget")))
        run_row.addWidget(self.forget_button)
        layout.addLayout(run_row)

        self.table = QTableWidget(0, 0)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setWordWrap(True)
        layout.addWidget(self.table, stretch=1)

        #: What is going on, when a button on this page is grey because of it. Hidden otherwise.
        self.busy_note = busy_note()
        layout.addWidget(self.busy_note)
        self.message = QLabel("")
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.message)

        self._action_buttons = [self.run_button, self.forget_button]
        self._render_placeholder()
        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)
            # Not the engine's idle state: only a comparison, or a change to the AI connections it asks, greys a button here the documented contract.
            if hasattr(controller, "work_changed"):
                controller.work_changed.connect(self._update_buttons)

    # -- refresh -----------------------------------------------------------

    def showEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().showEvent(event)
        if not self._loaded:
            self.request_refresh()

    def reconfigure(self, config) -> None:
        """Adopt a config applied in place; the next refresh reads from it."""
        self._config = config

    def request_refresh(self, run_id: int | None = None) -> None:
        """Queue the read. Coalesced: one in flight at a time; nothing with no config."""
        if self._config is None or self._controller is None or self._refresh_pending:
            return
        request = CompareRequest("show", run_id=run_id) if run_id is not None else None
        if self._controller.submit(Job(JobKind.COMPARE_READ, EVERY_SOURCE, compare=request)):
            self._refresh_pending = True
            self._loaded = True
            self.refreshed.setText("Refreshing...")

    def preset(self, task: str | None, ids=(), names=()) -> None:
        """What another page asked for: the task and the targets (the Browser's selection, slice 21's bar button)."""
        if task in COMPARE_TASKS:
            index = self.task.findData(task)
            if index >= 0:
                self.task.setCurrentIndex(index)
        if ids:
            self._preset_ids = tuple(int(i) for i in ids)
            shown = [str(name) for name in names] or ["a photo"] * len(self._preset_ids)
            text = ", ".join(shown[:3])
            if len(shown) > 3:
                text += f" and {len(shown) - 3:,} more"
            self.ids.setText(text)
        self._update_buttons()

    def _on_job_finished(self, result) -> None:
        if result.job.kind == JobKind.COMPARE_READ:
            self._refresh_pending = False
        if result.job.kind not in (JobKind.COMPARE_READ, JobKind.COMPARE_ACTION):
            return
        if isinstance(result.payload, CompareView):
            self.render(result.payload)
            self.refreshed.setText("Refreshed")
        elif result.job.kind == JobKind.COMPARE_READ:
            self.refreshed.setText(f"Refresh failed: {result.message or result.status}")
        if result.job.kind == JobKind.COMPARE_ACTION:
            self._say(f"{result.job.label}: {'done' if result.ok else (result.message or str(result.status))}", error=not result.ok)

    # -- rendering ---------------------------------------------------------

    def _render_placeholder(self) -> None:
        if self._config is None:
            self.summary.setText("Set up your folders in Settings, then add the people whose photos you want under Whose photos.")
            self._update_buttons()
            return
        self.summary.setText("Not read yet. The page reads the profiles and the last run when it opens or when you click Refresh.")
        self._update_buttons()

    def render(self, view: CompareView) -> None:
        """Rebuild the pickers and the table from one read. UI thread only."""
        self.view = view
        self.summary.setText(summary_line(view))
        self._render_profiles()
        self._render_events()
        self._render_runs()
        self._render_table()
        self._update_buttons()

    def current_task(self) -> str:
        return str(self.task.currentData() or "caption")

    def _on_task_changed(self, _index: int) -> None:
        task = self.current_task()
        self.targets.setCurrentIndex(0 if task == "caption" else 1)
        self.targets_label.setText("Photos" if task == "caption" else "Event candidates (tick the ones to name)")
        self._render_profiles()
        self._update_buttons()

    def _render_profiles(self) -> None:
        ticked = set(self.ticked_profiles())
        self.profiles.blockSignals(True)
        try:
            self.profiles.clear()
            if self.view is None:
                return
            for choice in self.view.profiles.get(self.current_task(), ()):
                item = QListWidgetItem(choice.text)
                item.setData(Qt.ItemDataRole.UserRole, choice.name)
                if choice.eligible:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Checked if choice.name in ticked else Qt.CheckState.Unchecked)
                else:
                    item.setFlags((item.flags() | Qt.ItemFlag.ItemIsUserCheckable) & ~Qt.ItemFlag.ItemIsEnabled)
                    item.setCheckState(Qt.CheckState.Unchecked)
                    item.setToolTip(choice.reason)
                self.profiles.addItem(item)
        finally:
            self.profiles.blockSignals(False)

    def _render_events(self) -> None:
        ticked = set(self.ticked_events())
        self.events.blockSignals(True)
        try:
            self.events.clear()
            if self.view is None:
                return
            for event in self.view.events:
                item = QListWidgetItem(f"{event.id}: {event.text}")
                item.setData(Qt.ItemDataRole.UserRole, event.id)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if event.id in ticked else Qt.CheckState.Unchecked)
                self.events.addItem(item)
            if not self.view.events:
                hint = QListWidgetItem("No occasions ready yet. Events appear as photos are prepared.")
                hint.setFlags(Qt.ItemFlag.NoItemFlags)
                self.events.addItem(hint)
        finally:
            self.events.blockSignals(False)

    def _render_runs(self) -> None:
        self.runs.blockSignals(True)
        try:
            self.runs.clear()
            if self.view is None:
                return
            for run in self.view.runs:
                self.runs.addItem(f"run {run.id}: {run.task}, {', '.join(run.profiles)}, {run.created_at[:16].replace('T', ' ')}", run.id)
            if self.view.run is not None:
                index = self.runs.findData(self.view.run.id)
                if index >= 0:
                    self.runs.setCurrentIndex(index)
                self._shown_run = self.view.run.id
            else:
                self._shown_run = None
        finally:
            self.runs.blockSignals(False)

    def _render_table(self) -> None:
        self.table.clear()
        if self.view is None or self.view.run is None:
            self.table.setRowCount(0)
            self.table.setColumnCount(0)
            return
        run = self.view.run
        rows = table_cells(self.view)
        self.table.setColumnCount(len(run.profiles))
        self.table.setHorizontalHeaderLabels(list(run.profiles))
        self.table.setRowCount(len(rows))
        self.table.setVerticalHeaderLabels([label.heading for label, _cells in rows])
        for r, (_label, cells) in enumerate(rows):
            for c, cell in enumerate(cells):
                widget = ResultCell(cell)
                widget.accept_requested.connect(self._on_accept)
                widget.decline_requested.connect(self._on_decline)
                self.table.setCellWidget(r, c, widget)
        self.table.resizeRowsToContents()

    def cell_texts(self) -> list[list[str]]:
        """The table's cells as text, row by row, for a test and the self-test."""
        out: list[list[str]] = []
        for r in range(self.table.rowCount()):
            row: list[str] = []
            for c in range(self.table.columnCount()):
                widget = self.table.cellWidget(r, c)
                row.append(widget.text() if isinstance(widget, ResultCell) else "")
            out.append(row)
        return out

    def row_headings(self) -> list[str]:
        return [self.table.verticalHeaderItem(r).text() if self.table.verticalHeaderItem(r) is not None else "" for r in range(self.table.rowCount())]

    def ticked_profiles(self) -> tuple[str, ...]:
        out: list[str] = []
        for i in range(self.profiles.count()):
            item = self.profiles.item(i)
            if item.checkState() == Qt.CheckState.Checked and bool(item.flags() & Qt.ItemFlag.ItemIsEnabled):
                out.append(str(item.data(Qt.ItemDataRole.UserRole)))
        return tuple(out)

    def ticked_events(self) -> tuple[int, ...]:
        out: list[int] = []
        for i in range(self.events.count()):
            item = self.events.item(i)
            data = item.data(Qt.ItemDataRole.UserRole)
            if data is not None and item.checkState() == Qt.CheckState.Checked:
                out.append(int(data))
        return tuple(out)

    def typed_ids(self) -> tuple[int, ...]:
        """The photos picked in Photos (their ids, which are never shown)."""
        return tuple(dict.fromkeys(self._preset_ids))

    def current_targets(self) -> tuple[int, ...]:
        return self.typed_ids() if self.current_task() == "caption" else self.ticked_events()

    def _update_buttons(self) -> None:
        """Offer Run and Forget, or grey them with the reason in the tip. Called on a new read, a new choice and whenever the work in hand changes."""
        no_config = "" if self._config is not None else "Choose your photos folder in Settings first."
        busy = collisions.blocked(self._controller, collisions.COMPARE)
        missing = no_config
        if not missing and (self.view is None or not self.view.enabled):
            missing = "The page has not been read yet. Press Refresh." if self.view is None else "AI is off, so nothing can be compared."
        if not missing and len(self.ticked_profiles()) < 2:
            missing = "Tick at least two models to compare."
        if not missing and not self.current_targets():
            missing = "Choose what to compare them on first."
        offer(self.run_button, not (missing or busy), missing or busy)
        offer(self.forget_button, not (no_config or busy), no_config or busy)
        show_note(self.busy_note, "" if no_config else busy)

    def _say(self, text: str, *, error: bool = False) -> None:
        self.message.setStyleSheet(f"color: {ERROR_COLOR};" if error else "")
        self.message.setText(text)

    # -- actions -----------------------------------------------------------

    def _submit(self, request: CompareRequest) -> None:
        if self._controller is None or self._config is None:
            return
        if self._controller.submit(Job(JobKind.COMPARE_ACTION, EVERY_SOURCE, compare=request)):
            self._say(f"Queued: {request.label}")
        else:
            self._say("photoflow is closing; nothing queued.", error=True)

    def _on_run(self) -> None:
        profiles = self.ticked_profiles()
        if len(profiles) < 2:
            self._say("Tick two or more profiles. One model alone is not a comparison.", error=True)
            return
        targets = self.current_targets()
        if not targets:
            if self.current_task() == "caption":
                self._say("Select photos in Photos, then choose \"Compare models on these\".", error=True)
            else:
                self._say("Tick one or more event candidates.", error=True)
            return
        self._submit(CompareRequest("run", task=self.current_task(), profiles=profiles, ids=targets))

    def _on_run_picked(self, _index: int) -> None:
        run_id = self.runs.currentData()
        if run_id is None or run_id == self._shown_run:
            return
        self.request_refresh(run_id=int(run_id))

    def _on_accept(self, result_id: int) -> None:
        self._submit(CompareRequest("accept", ids=(int(result_id),), run_id=self._shown_run))

    def _on_decline(self, result_id: int) -> None:
        self._submit(CompareRequest("decline", ids=(int(result_id),), run_id=self._shown_run))
