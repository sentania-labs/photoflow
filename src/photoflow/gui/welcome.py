'First run: three short steps in the Home slot, with no sidebar until setup ends.'

from __future__ import annotations

import io
import threading
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QRadioButton,
    QScrollArea,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from photoflow.cli import Config, ConfigError, PeriodConfig
from photoflow.gui.config_writer import plain_config_error, write_config_file
from photoflow.gui import collisions
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.widgets import offer
from photoflow.gui.folders import _free_space_str, validate_path
from photoflow.gui.home import button, label, mask_apple_id
from photoflow.gui.names import YOU, person_name
from photoflow.gui.period_picker import PeriodPicker
from photoflow.gui.sources import account_entry_error
from photoflow.gui.state import UiState, state_path_for
from photoflow.gui.tabs.config import _system_timezone
from photoflow.gui.theme import app_icon
from photoflow.icloud.plain import plain_for_message
from photoflow.period import SCHEDULED_DEFAULT
from photoflow.runtime import default_photo_books_folder, working_folder
from photoflow.runtime import default_photos_folder as _default_photos_folder
from photoflow.schedule import (
    DEFAULT_START_TIME,
    ScheduleError,
    build_definition,
    install_task,
)

__all__ = [
    "FIRST_RUN_KEY",
    "STEP_FOLDERS",
    "STEP_IMPORT",
    "STEP_SIGN_IN",
    "FirstRun",
    "PeriodChoice",
    "default_photos_folder",
    "derived_folders",
    "first_run_stage",
    "folder_problem",
    "period_choices",
    "plain_entry_error",
    "sign_in_words",
]

#: The window-state key that says the flow is in progress, and at which step.
FIRST_RUN_KEY = "first_run"
STEP_FOLDERS, STEP_SIGN_IN, STEP_IMPORT = 0, 1, 2
_STATE_FOR_STEP = {STEP_SIGN_IN: "sign-in", STEP_IMPORT: "import"}
_STEP_FOR_STATE = {value: key for key, value in _STATE_FOR_STEP.items()}

STEP_TITLES = ("Where photos go", "Whose photos", "Start")
#: What the first person is called until they type something else; Home speaks of "You" as a person like the rest.
GENERIC_SIGN_IN_ERROR = "PhotoFlow couldn't sign in. Try again in a little while."


def first_run_stage(config, config_path) -> int | None:
    """Which step a launch resumes at, or None when the flow does not apply.

    No settings file at all is step 1. A settings file that exists but did
    not load is the recovery screen's case (Settings), not this
    flow's. A loaded config resumes the flow only while the window state
    says a first run is still in progress.
    """
    if config is None:
        return STEP_FOLDERS if not Path(config_path).exists() else None
    return _STEP_FOR_STATE.get(UiState(state_path_for(config)).get(FIRST_RUN_KEY))


# -- step 1: the one folder ---------------------------------------------------


def default_photos_folder() -> Path:
    """The folder offered for the photos: Pictures > PhotoFlow."""
    return _default_photos_folder()


def default_app_data() -> dict[str, Path]:
    """Default locations for app data, independent of the photo library."""
    base = working_folder()
    return {"catalog": base / "photoflow.sqlite", "thumbnails": base / "Thumbnails", "logs": base / "logs"}


def derived_folders(library: Path) -> dict[str, Path]:
    """Everything the one folder answer implies, so nothing else is asked.

    The photo book folder is made beside the photos folder. The waiting
    folder (where new files sit until they have a date) is PhotoFlow's own
    business, so it lives with its other records in the local app data, which
    also keeps half-finished downloads out of any folder a cloud service
    syncs. Both can be moved later in Settings.
    """
    return {"waiting": working_folder() / "Downloads", "books": default_photo_books_folder(library)}


def folder_problem(text: str) -> str | None:
    """Why this cannot be the photos folder, in words a person uses, or None."""
    cleaned = text.strip()
    if not cleaned:
        return "Choose a folder for your photos."
    derived = derived_folders(Path(cleaned))
    error = validate_path("Photos", cleaned, {"Waiting": str(derived["waiting"]), "Books": str(derived["books"])})
    if error is None:
        return None
    if "repository" in error:
        return "That folder is part of a program's own files. Choose another one."
    if "not writable" in error:
        return "PhotoFlow can't save photos in that folder. Choose another one."
    return "That folder overlaps one PhotoFlow keeps for itself. Choose another one."


def folder_title(path: Path) -> str:
    """'Pictures > PhotoFlow': the last two folders, the way a person says where something is."""
    if path.name and path.parent.name:
        return f"{path.parent.name} › {path.name}"
    return path.name or str(path)


def _month_lines(today: date) -> list[tuple[int, int]]:
    """Last month and this month, the folders the first photos will land in."""
    last = (today.replace(day=1) - timedelta(days=1))
    return [(last.year, last.month), (today.year, today.month)]


# -- step 2: people -----------------------------------------------------------


def _join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _fill(text: str, key: str) -> str:
    """Fill a plain-words template; "You" is a person like the others, so the grammar follows it."""
    name = person_name(key)
    whose = "your" if name == YOU else f"{name}'s"
    who = "you" if name == YOU else name
    return text.format(name=name, who=who, whose=whose, needs="need" if name == YOU else "needs", retry="").strip()


def sign_in_words(text: str | None, name: str) -> str:
    """The one line under a person whose sign-in did not work.

    `text` is what the sign-in printed: a fixed message from `icloud/reasons.py`.
    It goes through the plain-words map, so a provider's own text and the
    operator wording ("run photoflow auth from a terminal") never reach the screen.
    """
    plain = plain_for_message(text)
    line = plain.apple_said or ""
    if not line:
        return GENERIC_SIGN_IN_ERROR
    line = _fill(line, name)
    return line if plain.tone.value in ("your_turn",) else f"{line} Try again in a little while."


def plain_entry_error(name: str, apple_id: str, taken: set[str]) -> str | None:
    """Why this name and Apple ID cannot be added, in plain words, or None."""
    error = account_entry_error(name, apple_id, taken)
    if error is None:
        return None
    if error.startswith("Account name cannot be empty"):
        return "Type a name, like Nora."
    if error.startswith("Name may only contain"):
        return "Use letters and numbers for the name, like Nora."
    if "already in use" in error:
        return f"Someone is already called {name}. Use a different name."
    return "Type the Apple ID email address, like name@icloud.com."


# -- step 3: which photos first -----------------------------------------------


@dataclass(frozen=True)
class PeriodChoice:
    key: str
    spec: str
    title: str
    detail: str


def _people_words(config) -> str:
    names = [("you" if person_name(account.name) == YOU else person_name(account.name)) for account in config.accounts]
    return f"from {_join_names(names)}" if names else ""


def book_year_start_on_or_before(today: date, month: int, day: int) -> date:
    start_year = today.year if (today.month, today.day) >= (month, day) else today.year - 1
    return date(start_year, month, day)


def period_choices(config, today: date) -> list[PeriodChoice]:
    """The two preset choices, computed from today and the configured book year. No estimates are invented.

    "Recent photos" is last month and this month so far, so the first batch
    reaches today instead of stopping at the end of last month.
    """
    last_start = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    people = _people_words(config)
    recent_spec = f"{last_start:%Y-%m}..{today:%Y-%m}"
    recent_detail = f"{last_start:%B} 1 to today" + (f", {people}" if people else "")
    start = book_year_start_on_or_before(today, *config.book_year_start)
    if (start.year, start.month) == (today.year, today.month):
        spec = f"{today:%Y-%m}"
    else:
        spec = f"{start:%Y-%m}..{today:%Y-%m}"
    year_detail = f"{start:%B} {start.day} to today"
    return [
        PeriodChoice("recent", recent_spec, "Recent photos", recent_detail),
        PeriodChoice("book-year", spec, "This photo book year so far", year_detail),
    ]


def nightly_words(start_time: str = DEFAULT_START_TIME) -> str:
    """The nightly check's box, in the computer's own clock style: 'at 2:00 AM'."""
    moment = datetime.strptime(start_time, "%H:%M")
    return f"Check for new photos every night at {moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


NIGHTLY_NOTE = "Your computer needs to be on."


class _ScheduleInstall(threading.Thread):
    """Install the Task Scheduler task off the window thread; `done` carries the outcome."""

    def __init__(self, config_path: Path, log_dir: Path, report) -> None:
        super().__init__(name="photoflow-schedule", daemon=True)
        self.config_path, self.log_dir, self.report = config_path, log_dir, report

    def run(self) -> None:
        out = io.StringIO()
        try:
            definition = build_definition(config_path=self.config_path, log_dir=self.log_dir)
            ok = install_task(definition, stream=out) == 0
            self.report(ok, out.getvalue().strip())
        except (ScheduleError, OSError) as exc:  # the task is a convenience; the import already ran
            self.report(False, str(exc))


#: The radio itself (outline off, accent ring on) comes from the lattice theme; the card only bolds the title.
RADIO_STYLE = "QRadioButton { font-weight: 600; spacing: 10px; }"
CARD_STYLE = (
    "ChoiceCard[selected=\"true\"] { border: 2px solid palette(highlight); }"
)


class ChoiceCard(QFrame):
    """One radio option drawn as a card: a title and a muted line under it, outlined when chosen."""

    def __init__(self, title: str, detail: str, group: QButtonGroup) -> None:
        super().__init__()
        self.setProperty("lattice", "card")
        self.setProperty("selected", False)
        self.setStyleSheet(CARD_STYLE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(2)
        self.radio = QRadioButton(title)
        self.radio.setStyleSheet(RADIO_STYLE)
        self.radio.toggled.connect(self._show_selected)
        group.addButton(self.radio)
        layout.addWidget(self.radio)
        self.detail = label(detail, "muted")
        self.detail.setContentsMargins(26, 0, 0, 0)
        self.detail.setVisible(bool(detail))
        layout.addWidget(self.detail)

    def _show_selected(self, checked: bool) -> None:
        self.setProperty("selected", bool(checked))
        self.style().unpolish(self)
        self.style().polish(self)

    def mousePressEvent(self, event) -> None:
        self.radio.setChecked(True)
        super().mousePressEvent(event)


def _polish(widget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class FirstRun(QWidget):
    """The three steps. Lives in the Home slot until Start runs."""

    #: Start was accepted: the window shows Home's message and progress bar from here.
    finished = Signal()
    #: The schedule installer thread reports here; the connection is queued, so the slot runs on the window thread.
    _schedule_result = Signal(bool, str)

    def __init__(self, controller, config, context, *, start_step: int = STEP_FOLDERS, today: date | None = None) -> None:
        super().__init__()
        self.controller, self.config, self.context = controller, config, context
        self.main_window = None
        self._today = today
        self.signed_in: dict[str, str] = {}
        #: The one sign-in problem on screen: whose, and the words under their name. One at a time.
        self.sign_in_problem: tuple[str, str] | None = None
        self._auth_lines: dict[str, str] = {}
        self.import_job: Job | None = None
        self.schedule_ok: bool | None = None
        #: The nightly box on step 3 was ticked when Start was clicked (it starts ticked).
        self.schedule_wanted = True
        self.schedule_note = ""
        self.schedule_installs = 0
        self._reread_home = False
        self.sources_tab = None
        self._library = Path(config.library_root) if config is not None else default_photos_folder()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        across = QHBoxLayout(content)
        across.setContentsMargins(24, 24, 24, 24)
        across.addStretch(1)
        column = QWidget()
        column.setMaximumWidth(640)
        column.setMinimumWidth(480)
        down = QVBoxLayout(column)
        down.setContentsMargins(0, 0, 0, 0)
        down.setSpacing(16)
        down.addStretch(1)
        down.addWidget(self._build_header())
        down.addLayout(self._build_steps())
        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_folders())
        self.pages.addWidget(self._build_sign_in())
        self.pages.addWidget(self._build_import())
        down.addWidget(self.pages)
        down.addStretch(1)
        across.addWidget(column, 100)
        across.addStretch(1)
        controller.job_finished.connect(self._on_job_finished)
        controller.line_logged.connect(self._on_line)
        if hasattr(controller, "work_changed"):
            controller.work_changed.connect(self._sync_add_buttons)
        self._schedule_result.connect(self._on_schedule_result)
        self.show_step(start_step)

    # -- shared -------------------------------------------------------------

    def set_main_window(self, window) -> None:
        self.main_window = window
        self.sources_tab = window.tab_widgets.get("accounts")
        if self.step == STEP_SIGN_IN:
            self._check_sessions()

    @property
    def step(self) -> int:
        return self.pages.currentIndex()

    def set_today(self, today: date | None) -> None:
        """Pin the clock the choices are computed from (tests and screenshots)."""
        self._today = today
        self._render_folder()
        if self.step == STEP_IMPORT:
            self._render_choices()

    def today(self) -> date:
        if self._today is not None:
            return self._today
        zone = ZoneInfo(self.config.period.timezone) if self.config else None
        return datetime.now(zone).date()

    def _build_header(self) -> QWidget:
        header = QWidget()
        row = QHBoxLayout(header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        self.header_icon = QLabel()
        self.header_icon.setFixedSize(60, 60)
        self.header_icon.setPixmap(app_icon().pixmap(60, 60))
        row.addWidget(self.header_icon)
        words = QVBoxLayout()
        words.setSpacing(2)
        words.addWidget(label("Welcome to PhotoFlow", "page-title"))
        words.addWidget(label("Let’s get your family’s iPhone photos onto this computer.", "muted"))
        row.addLayout(words, 1)
        return header

    def _build_steps(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(10)
        self.step_dots: list[QLabel] = []
        self.step_names: list[QLabel] = []
        for title in STEP_TITLES:
            dot = label("", "pill")
            dot.setWordWrap(False)
            dot.setFixedSize(24, 24)
            dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
            dot.setStyleSheet("border-radius: 12px; padding: 0px; font-weight: 700;")
            name = label(title, "ui")
            name.setWordWrap(False)
            row.addWidget(dot)
            row.addWidget(name)
            row.addSpacing(8)
            self.step_dots.append(dot)
            self.step_names.append(name)
        row.addStretch()
        return row

    def _card(self, title: str, lede: str = "") -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setProperty("lattice", "card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(14)
        layout.addWidget(label(title, "page-title"))
        if lede:
            layout.addWidget(label(lede, "muted"))
        return frame, layout

    def show_step(self, step: int) -> None:
        self.pages.setCurrentIndex(step)
        for index, (dot, name) in enumerate(zip(self.step_dots, self.step_names)):
            dot.setText("✓" if index < step else str(index + 1))
            dot.setProperty("status", "ok" if index < step else ("info" if index == step else None))
            name.setStyleSheet("font-weight: 700;" if index == step else "")
            name.setProperty("lattice", "ui" if index == step else "muted")
            _polish(dot)
            _polish(name)
        if step == STEP_SIGN_IN:
            self._render_accounts()
            self._check_sessions()
        if step == STEP_IMPORT:
            self._render_choices()
        self._remember(step)

    def visible_words(self) -> list[str]:
        """Every string the current step shows (text and placeholders), for the words check."""
        found = []
        for child in self.findChildren(QWidget):
            if not child.isVisibleTo(self):
                continue
            for getter in ("text", "placeholderText", "toolTip"):
                value = getattr(child, getter, None)
                text = value() if callable(value) else ""
                if isinstance(text, str) and text.strip():
                    found.append(text)
        return list(dict.fromkeys(found))

    def _check_sessions(self) -> None:
        if self.sources_tab is None or self.config is None or self.controller is None:
            return
        unknown = [account.name for account in self.config.accounts if account.name not in self.signed_in]
        if unknown:
            self.controller.submit_all([Job(JobKind.AUTH_STATUS, name) for name in unknown])

    def _flow_active(self) -> bool:
        return self.main_window is None or self.main_window.first_run_active

    def _remember(self, step: int) -> None:
        if self.config is None or not self._flow_active():
            return
        state = UiState(state_path_for(self.config))
        if step in _STATE_FOR_STEP:
            state.set(FIRST_RUN_KEY, _STATE_FOR_STEP[step])

    def _forget(self) -> None:
        if self.config is not None:
            UiState(state_path_for(self.config)).remove(FIRST_RUN_KEY)

    def reconfigure(self, config) -> None:
        """The window applied settings (ours or Settings' own); keep the steps true to them."""
        had_config = self.config is not None
        self.config = config
        if config is None:
            return
        self._library = Path(config.library_root)
        self._render_folder()
        if not had_config and self.step == STEP_FOLDERS and self._flow_active():
            self.show_step(STEP_SIGN_IN)
        elif self.step == STEP_SIGN_IN:
            self._render_accounts()
        elif self.step == STEP_IMPORT:
            self._render_choices()

    def _config_path(self) -> Path:
        path = getattr(self.context, "config_path", None)
        if path is None:
            from photoflow.runtime import default_config_path
            path = default_config_path()
        return Path(path)

    def _save(self, config: Config) -> bool:
        try:
            saved = write_config_file(self._config_path(), config)
        except ConfigError as exc:
            self.folder_error.setText(f"PhotoFlow couldn't save that. {plain_config_error(exc)}")
            self.folder_error.setToolTip(str(exc))
            self.folder_error.show()
            return False
        if self.main_window is not None:
            self.main_window.reconfigure(saved)
        else:
            self.reconfigure(saved)
        return True

    # -- step 1: one folder -------------------------------------------------

    def _build_folders(self) -> QWidget:
        card, layout = self._card("Where should your photos go?")
        row_frame = QFrame()
        row_frame.setProperty("lattice", "card")
        row = QHBoxLayout(row_frame)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(14)
        tile = QLabel()
        tile.setProperty("lattice", "account-avatar")
        tile.setFixedSize(48, 48)
        tile.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tile.setPixmap(self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon).pixmap(26, 26))
        row.addWidget(tile)
        words = QVBoxLayout()
        words.setSpacing(2)
        self.folder_name = label("", "subhead")
        self.folder_name.setWordWrap(False)
        words.addWidget(self.folder_name)
        self.folder_detail = label("", "muted")
        words.addWidget(self.folder_detail)
        row.addLayout(words, 1)
        self.change_folder = button("Change...", self._choose_folder)
        row.addWidget(self.change_folder)
        layout.addWidget(row_frame)
        self.folder_error = label("", "hint", "bad")
        self.folder_error.hide()
        layout.addWidget(self.folder_error)
        # A small picture of what it will make: the folder, then year and month inside it.
        self.folder_tree = QVBoxLayout()
        self.folder_tree.setSpacing(4)
        self.folder_tree.setContentsMargins(4, 0, 0, 0)
        layout.addLayout(self.folder_tree)
        layout.addWidget(label("Plain folders by year and month. Open them in File Explorer any time.", "muted"))
        foot = QHBoxLayout()
        foot.addStretch()
        self.folders_continue = button("Continue", self._continue_folders, True)
        foot.addWidget(self.folders_continue)
        layout.addLayout(foot)
        self._render_folder()
        return card

    def photos_folder(self) -> Path:
        return self._library

    def set_photos_folder(self, path: Path | str) -> None:
        self._library = Path(path)
        self._render_folder()

    def _choose_folder(self) -> None:
        start = self._library if self._library.exists() else Path.home()
        chosen = QFileDialog.getExistingDirectory(self, "Where should your photos go?", str(start))
        if chosen:
            self.set_photos_folder(Path(chosen))

    def _render_folder(self) -> None:
        path = self._library
        self.folder_name.setText(folder_title(path))
        free = _free_space_str(path)
        self.folder_detail.setText(f"{path} · {free}" if free else str(path))
        problem = folder_problem(str(path))
        if problem:
            self.folder_error.setText(problem)
            self.folder_error.setToolTip("")
        self.folder_error.setVisible(bool(problem))
        self.folders_continue.setEnabled(problem is None)
        while self.folder_tree.count():
            item = self.folder_tree.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        today = self.today()
        self.folder_tree.addWidget(self._tree_line(path.name or str(path), 0))
        months = _month_lines(today)
        for year in dict.fromkeys(y for y, _ in months):
            self.folder_tree.addWidget(self._tree_line(str(year), 1))
            for y, m in months:
                if y == year:
                    self.folder_tree.addWidget(self._tree_line(f"{m:02d}  ({date(y, m, 1):%B})", 2))

    def _tree_line(self, text: str, depth: int) -> QWidget:
        line = QWidget()
        row = QHBoxLayout(line)
        row.setContentsMargins(20 * depth, 0, 0, 0)
        row.setSpacing(8)
        icon = QLabel()
        icon.setPixmap(self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon).pixmap(14, 14))
        row.addWidget(icon)
        name = label(text, "muted")
        name.setWordWrap(False)
        row.addWidget(name)
        row.addStretch()
        return line

    def _continue_folders(self) -> None:
        library = self._library
        if folder_problem(str(library)):
            self._render_folder()
            return
        derived = derived_folders(library)
        app_data = default_app_data()
        if self.config is None:
            timezone = _system_timezone(self)
            if timezone is None:
                self.folder_error.setText("Choose a time zone to continue.")
                self.folder_error.show()
                return
            config = Config(
                accounts=(), local_sources=(),
                period=PeriodConfig(timezone=timezone, book_year_start_month=4, book_year_start_day=1, default=SCHEDULED_DEFAULT),
                staging_root=derived["waiting"], catalog_path=app_data["catalog"], audit_log_dir=app_data["logs"],
                library_root=library, thumbnails_root=app_data["thumbnails"], export_root=derived["books"],
            )
        else:
            # Back and a new answer: the photo book folder follows the photos folder only while it was still the derived one.
            old = Path(self.config.library_root)
            export = self.config.export_root
            if export is None or Path(export) == derived_folders(old)["books"]:
                export = derived["books"]
            config = replace(self.config, library_root=library, export_root=export)
        self.folder_error.hide()
        if self._save(config):
            self.show_step(STEP_SIGN_IN)

    # -- step 2: whose photos -----------------------------------------------

    def _build_sign_in(self) -> QWidget:
        card, layout = self._card(
            "Whose photos are they?",
            "Add each person who has photos in iCloud. Each signs in once, with a code from one of their Apple devices.",
        )
        self.accounts_box = QVBoxLayout()
        self.accounts_box.setSpacing(8)
        layout.addLayout(self.accounts_box)
        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("Name, like Nora")
        self.name_input.setFixedWidth(160)
        add_row.addWidget(self.name_input)
        self.apple_id_input = QLineEdit()
        self.apple_id_input.setPlaceholderText("Apple ID")
        self.apple_id_input.setFixedWidth(240)
        add_row.addWidget(self.apple_id_input)
        self.add_account = button("Add and sign in", self._add_account)
        add_row.addWidget(self.add_account)
        add_row.addStretch()
        layout.addLayout(add_row)
        self.account_error = label("", "hint", "bad")
        self.account_error.hide()
        layout.addWidget(self.account_error)
        # A quieter way in for photos that are already on this computer.
        folder_row = QHBoxLayout()
        self.add_folder = button("Add a folder instead", self._add_folder)
        self.add_folder.setProperty("variant", "ghost")
        folder_row.addWidget(self.add_folder)
        folder_row.addStretch()
        layout.addLayout(folder_row)
        self.sign_in_note = label("", "muted")
        layout.addWidget(self.sign_in_note)
        foot = QHBoxLayout()
        self.sign_in_back = button("Back", lambda: self.show_step(STEP_FOLDERS))
        self.sign_in_back.setProperty("variant", "ghost")
        foot.addWidget(self.sign_in_back)
        foot.addStretch()
        self.sign_in_continue = button("Continue", lambda: self.show_step(STEP_IMPORT), True)
        foot.addWidget(self.sign_in_continue)
        layout.addLayout(foot)
        return card

    def _account_row(self, name: str, detail: str, kind: str) -> QWidget:
        holder = QWidget()
        stack = QVBoxLayout(holder)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(4)
        frame = QFrame()
        frame.setProperty("lattice", "account-row")
        row = QHBoxLayout(frame)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(12)
        shown = person_name(name)
        avatar = label(shown[:1].upper(), "account-avatar")
        avatar.setFixedSize(30, 30)
        avatar.setWordWrap(False)
        row.addWidget(avatar)
        words = QVBoxLayout()
        words.setSpacing(1)
        words.addWidget(label(shown, "subhead"))
        words.addWidget(label(detail, "muted"))
        row.addLayout(words, 1)

        def pill(text: str, status: str | None = None) -> None:
            mark = label(text, "pill", status)
            mark.setWordWrap(False)
            row.addWidget(mark)

        if kind == "local":
            pill("A folder on this computer")
            remove = button("Remove", lambda _=False, name=name: self._remove_local(name))
        else:
            state = self.signed_in.get(name)
            if state == "ok":
                pill("✓ Signed in", "ok")
            elif state == "checking":
                pill("Checking...")
            else:
                pill("Needs to sign in", "warn" if state else None)
                row.addWidget(button("Sign in", lambda _=False, name=name: self._sign_in(name), True))
            remove = button("Remove", lambda _=False, name=name: self._remove_account(name))
        remove.setProperty("variant", "ghost")
        row.addWidget(remove)
        stack.addWidget(frame)
        if self.sign_in_problem and self.sign_in_problem[0] == name and kind != "local":
            problem = label(self.sign_in_problem[1], "hint", "bad")
            problem.setContentsMargins(12, 0, 12, 0)
            stack.addWidget(problem)
            holder.sign_in_problem = problem
        return holder

    def _render_accounts(self) -> None:
        while self.accounts_box.count():
            item = self.accounts_box.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        config = self.config
        accounts = list(config.accounts) if config else []
        folders = list(config.local_sources) if config else []
        for gone in set(self.signed_in) - {account.name for account in accounts}:
            del self.signed_in[gone]
        if self.sign_in_problem and self.sign_in_problem[0] not in {account.name for account in accounts}:
            self.sign_in_problem = None
        for account in accounts:
            self.accounts_box.addWidget(self._account_row(account.name, mask_apple_id(account.apple_id), "icloud"))
        for source in folders:
            self.accounts_box.addWidget(self._account_row(source.name, str(source.path), "local"))
        # The first person is "You" until they say otherwise; later ones are asked for by name.
        if not accounts and not self.name_input.text().strip():
            self.name_input.setText(YOU)
        self.name_input.setPlaceholderText("Name, like Nora" if accounts else "Your name")
        waiting = [account.name for account in accounts if self.signed_in.get(account.name) != "ok"]
        if not accounts and not folders:
            note = "Add a person or a folder to continue."
        elif waiting:
            note = f"{_join_names([person_name(name) for name in waiting])} can sign in later from Home."
        else:
            note = ""
        self.sign_in_note.setText(note)
        self.sign_in_note.setVisible(bool(note))
        self.sign_in_continue.setEnabled(bool(accounts or folders))
        self._sync_add_buttons()

    def _sync_add_buttons(self) -> None:
        """Adding someone changes the settings, so it waits for work that writes, and its tip says what the documented contract."""
        why = collisions.blocked(self.controller, collisions.SETTINGS)
        if not why and self.controller is not None and bool(getattr(self.controller, "writing", False)):
            why = "PhotoFlow is finishing something. This comes back when it is done."
        for control in (self.add_account, self.add_folder):
            offer(control, self.config is not None and not why, why)

    def _add_account(self) -> None:
        name = self.name_input.text().strip()
        apple_id = self.apple_id_input.text().strip()
        taken = self.sources_tab._taken_names() if self.sources_tab is not None else set()
        error = plain_entry_error(name, apple_id, taken)
        if error:
            self.sign_in_problem = None
            self._render_accounts()
            self.account_error.setText(error)
            self.account_error.show()
            return
        self.account_error.hide()
        self.sign_in_problem = None
        if self.sources_tab is None or not self.sources_tab.add_account(name, apple_id):
            return
        self.name_input.clear()
        self.apple_id_input.clear()
        self.signed_in[name] = "checking"
        self._render_accounts()

    def _sign_in(self, name: str) -> None:
        if self.controller is not None and self.controller.submit(Job(JobKind.AUTH, name)):
            self.signed_in[name] = "checking"
            self.sign_in_problem = None
            self._auth_lines.pop(name, None)
            self._render_accounts()

    def _remove_account(self, name: str) -> None:
        if self.sources_tab is not None:
            self.sources_tab._on_remove_account(name)
            self._render_accounts()

    def _add_folder(self) -> None:
        if self.sources_tab is not None:
            self.sources_tab.add_folder()
            self._render_accounts()

    def _remove_local(self, name: str) -> None:
        if self.sources_tab is not None:
            self.sources_tab._on_remove_local(name)
            self._render_accounts()

    def _on_line(self, line: str) -> None:
        """Keep what a sign-in said about each person: "Nora: iCloud rejected the sign-in."."""
        if self.config is None or ": " not in line:
            return
        who, _, text = line.partition(": ")
        if who in {account.name for account in self.config.accounts}:
            self._auth_lines[who] = text.strip()

    # -- step 3: which photos first -----------------------------------------

    def _build_import(self) -> QWidget:
        card, layout = self._card("Which photos should PhotoFlow get first?")
        self.choice_group = QButtonGroup(self)
        self.recent_card = ChoiceCard("Recent photos", "", self.choice_group)
        self.book_year_card = ChoiceCard("This photo book year so far", "", self.choice_group)
        self.custom_card = ChoiceCard("Another time...", "A past book year, your own dates, or everything", self.choice_group)
        for choice in (self.recent_card, self.book_year_card, self.custom_card):
            layout.addWidget(choice)
        self.recent_card.radio.setChecked(True)
        # The same control Home's "Get earlier photos..." has: a book year, custom dates or everything.
        self.picker = PeriodPicker(self.config)
        self.custom_row = self.picker
        self.picker.hide()
        layout.addWidget(self.picker)
        self.custom_card.radio.toggled.connect(self.picker.setVisible)
        self.picker.changed.connect(self._picker_changed)
        # Ticked, in plain sight: Start installs the nightly task only when this is on.
        rule = QFrame()
        rule.setFrameShape(QFrame.Shape.HLine)
        rule.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(rule)
        self.nightly = QCheckBox(nightly_words())
        self.nightly.setChecked(True)
        self.nightly.setStyleSheet("QCheckBox { font-weight: 600; spacing: 10px; }")
        layout.addWidget(self.nightly)
        note = label(NIGHTLY_NOTE, "muted")
        note.setContentsMargins(30, 0, 0, 0)
        layout.addWidget(note)
        self.import_status = label("", "hint", "bad")
        self.import_status.hide()
        layout.addWidget(self.import_status)
        self.import_note = label("", "muted")
        layout.addWidget(self.import_note)
        foot = QHBoxLayout()
        self.import_back = button("Back", lambda: self.show_step(STEP_SIGN_IN))
        self.import_back.setProperty("variant", "ghost")
        foot.addWidget(self.import_back)
        foot.addStretch()
        self.import_now = button("Start", self._import_now, True)
        foot.addWidget(self.import_now)
        layout.addLayout(foot)
        return card

    def _render_choices(self) -> None:
        if self.config is None:
            return
        today = self.today()
        recent, year = period_choices(self.config, today)
        self.recent_card.detail.setText(recent.detail)
        self.recent_card.detail.show()
        self.book_year_card.detail.setText(year.detail)
        self.book_year_card.detail.show()
        self._choices = {"recent": recent, "book-year": year}
        self.picker.config = self.config
        self.picker.set_today(today)
        has_sources = bool(self.config.accounts or self.config.local_sources)
        self.import_now.setEnabled(has_sources and self.import_job is None)
        self.import_note.setText("" if has_sources else "Add a person or a folder first.")
        self.import_note.setVisible(not has_sources)

    def chosen_spec(self) -> str | None:
        if self.custom_card.radio.isChecked():
            return self.picker.spec()
        key = "book-year" if self.book_year_card.radio.isChecked() else "recent"
        return self._choices[key].spec

    def _picker_changed(self) -> None:
        if self.custom_card.radio.isChecked():
            self.import_status.hide()

    def _import_now(self) -> None:
        if self.config is None or self.import_job is not None:
            return
        if not (self.config.accounts or self.config.local_sources):
            self.import_note.setText("Add a person or a folder first.")
            self.import_note.show()
            return
        spec = self.chosen_spec()
        if spec is None:
            self.import_status.setText(self.picker.problem() or "Choose the dates again.")
            self.import_status.show()
            return
        self.import_status.hide()
        job = Job(JobKind.SYNC, EVERY_SOURCE, period=spec)
        if not self.controller.submit(job):
            self.import_status.setText("PhotoFlow is closing, so it didn't start.")
            self.import_status.show()
            return
        self.import_job = job
        self.import_now.setEnabled(False)
        self._forget()
        self.schedule_wanted = self.nightly.isChecked()
        if self.schedule_wanted:
            self._install_schedule()
        self.finished.emit()

    def _install_schedule(self) -> None:
        if self.schedule_installs or self.config is None:
            return
        self.schedule_installs += 1
        _ScheduleInstall(self._config_path(), Path(self.config.audit_log_dir), self._schedule_done).start()

    def _schedule_done(self, ok: bool, note: str) -> None:
        # Called on the installer thread; the result crosses to the window thread as a queued signal.
        self._schedule_result.emit(ok, note)

    def _on_schedule_result(self, ok: bool, note: str) -> None:
        # Home says "PhotoFlow only checks when you ask" while the nightly check is missing; the reason goes to the log.
        self.schedule_ok = ok
        self.schedule_note = note
        if self.main_window is not None and not ok:
            self.main_window.home.log(f"The nightly check could not be set up: {note}")
        if ok:
            self._refresh_home()

    def _refresh_home(self) -> None:
        """Home reads its next-check line when it reads the library, so a read that came back before the
        task existed keeps saying "PhotoFlow only checks when you ask". Read again now that it does."""
        home = getattr(self.main_window, "home", None)
        if home is None:
            return
        if home.pending:
            # A read is already in flight and may predate the install; read once more when it lands.
            self._reread_home = True
        else:
            home.request_refresh()

    def _on_job_finished(self, result) -> None:
        job = result.job
        if job.kind == JobKind.DASHBOARD and self._reread_home:
            self._reread_home = False
            self._refresh_home()
        if job.kind in (JobKind.AUTH, JobKind.AUTH_STATUS) and self.config is not None:
            from photoflow.exit_codes import RunStatus
            said = self._auth_lines.pop(job.account, "")
            if result.status in (RunStatus.OK, RunStatus.EMPTY_PERIOD):
                self.signed_in[job.account] = "ok"
                if self.sign_in_problem and self.sign_in_problem[0] == job.account:
                    self.sign_in_problem = None
            else:
                self.signed_in[job.account] = "needs" if result.status == RunStatus.AUTH_REQUIRED else "bad"
                # The quiet status check says nothing; a sign-in the person just tried says why it did not work.
                if job.kind == JobKind.AUTH:
                    self.sign_in_problem = (job.account, sign_in_words(said, job.account))
                    self.account_error.hide()
            if self.step == STEP_SIGN_IN:
                self._render_accounts()
