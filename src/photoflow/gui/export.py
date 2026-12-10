"""The Photo books screen: one folder of JPEG copies for one book year.

The person picks a book year from one dropdown and presses one button. What
goes in is already chosen (screenshots and the short videos from Live Photos
are left out, HEIC photos always become JPEG); the few remaining choices sit
behind a "Change" door. Progress and results are worded for the person, with
a cooperative Stop. If the catalog has no dated photos an empty state is
shown; if the destination is refused or unreachable, a banner explains why.

Every behaviour underneath is the export engine's, unchanged: the plan, the
copy-verify-delete rules, the catalog rows, the audit lines and the CLI. This
file is only the window onto them, so its words never say export, manifest,
variant or derived.
"""

from __future__ import annotations

import json
import os
import re
import time
import tomllib
from dataclasses import replace
from html import escape
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from photoflow.export import (
    EXPORT_COMPLETE,
    REASON_DOCUMENT,
    REASON_DUPLICATE,
    REASON_LIVE_VIDEO,
    REASON_MISSING,
    REASON_NEEDS_REVIEW,
    REASON_NO_DATE,
    REASON_NOT_IN_LIBRARY,
    REASON_OWNER,
    REASON_SCREENSHOT,
    REASON_SET_ASIDE,
    REASON_VARIANT,
    ExportReport,
)
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.export_model import (
    ExportStateRequest,
    ExportViewState,
    build_export_state,
    format_duration,
    target_words,
    translate_folder_error,
)

__all__ = [
    "EXCLUSION_DISPLAY",
    "ExportView",
    "ExportViewState",
    "build_export_state",
    "save_export_root_to_config",
]


def save_export_root_to_config(config_path: Path, new_root: Path) -> None:
    """Save export_root under [paths] in config.toml, replacing the file only with valid TOML."""
    root_str = Path(new_root).as_posix()
    line = f"export_root = {json.dumps(root_str, ensure_ascii=False)}"
    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        new_content = f"[paths]\n{line}\n"
    else:
        content = config_path.read_text(encoding="utf-8")
        header = re.search(r"(?m)^\[paths\][ \t]*(?:#.*)?$", content)
        if header is None:
            new_content = content.rstrip() + f"\n\n[paths]\n{line}\n"
        else:
            next_table = re.search(r"(?m)^\[", content[header.end():])
            end = header.end() + next_table.start() if next_table else len(content)
            body = content[header.end():end]
            key = re.search(r"(?m)^[ \t]*export_root[ \t]*=.*$", body)
            if key:
                body = body[:key.start()] + line + body[key.end():]
            else:
                body = "\n" + line + body
            new_content = content[:header.end()] + body + content[end:]
        config_path.with_suffix(".toml.bak").write_text(content, encoding="utf-8")

    if tomllib.loads(new_content).get("paths", {}).get("export_root") != root_str:
        raise ValueError("Could not set export_root in the config file.")
    temp_path = config_path.with_name(config_path.name + ".tmp")
    temp_path.write_text(new_content, encoding="utf-8")
    os.replace(temp_path, config_path)


#: Plain wording for left-out files: (short title, explanation, action key or None).
#: The action keys are "dates" (open the photos that need a date), "show"
#: (open Photos) and "home" (go to Home); each has its button text in
#: `EXCLUSION_ACTIONS`.
EXCLUSION_DISPLAY = {
    REASON_NEEDS_REVIEW: ("need a date", "Choose a date for each in Photos first", "dates"),
    REASON_SCREENSHOT: ("screenshots", "Left out, as chosen above", None),
    REASON_DOCUMENT: ("documents", "Left out, as chosen above", None),
    REASON_LIVE_VIDEO: ("short videos from Live Photos", "Left out, as chosen above", None),
    REASON_DUPLICATE: ("copies of a photo already in the book", "The book has the photo once", None),
    REASON_OWNER: ("you left out", "You chose to leave these out", "show"),
    REASON_VARIANT: ("similar photos", "A better copy of the same photo is in the book", None),
    REASON_NOT_IN_LIBRARY: ("not in your folders yet", "They go into your folders at the next check for new photos", "home"),
    REASON_NO_DATE: ("with no date", "No date could be found", "dates"),
    REASON_MISSING: ("missing from your folders", "PhotoFlow cannot find the file", None),
    REASON_SET_ASIDE: ("removed", "You removed it, or it was an extra copy", None),
}

EXCLUSION_ACTIONS = {"dates": "Choose dates", "show": "Show them", "home": "Open Home"}

#: How many sample photos the picture strip shows, at most.
STRIP_PHOTOS = 8
STRIP_SIZE = (88, 66)


def label(text: str, role: str = "body", status: str | None = None) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("lattice", role)
    if status:
        widget.setProperty("status", status)
    return widget


def button(text: str, action, primary: bool = False, ghost: bool = False) -> QPushButton:
    widget = QPushButton(text)
    widget.clicked.connect(action)
    if primary:
        widget.setProperty("variant", "primary")
    elif ghost:
        widget.setProperty("variant", "ghost")
    return widget


def card(title: str | None = None) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setProperty("lattice", "card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 14, 18, 14)
    layout.setSpacing(10)
    layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
    if title:
        layout.addWidget(label(title.upper(), "section-label"))
    return frame, layout


def clear(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()
        elif item.layout() is not None:
            clear(item.layout())


def photos_phrase(count: int) -> str:
    return "1 photo" if count == 1 else f"{count:,} photos"


def left_out_sentence(state: ExportViewState) -> str:
    """The one line under the picture strip: what is left out, in a person's words."""
    leaving = []
    if state.leave_out_screenshots:
        leaving.append("Screenshots")
    if not state.include_live_video:
        leaving.append("videos" if leaving else "Videos")
    if not leaving:
        text = "Nothing is left out on purpose."
    elif len(leaving) == 2:
        text = f"{leaving[0]} and {leaving[1]} are left out."
    else:
        text = f"{leaving[0]} are left out."
    plan = state.plan
    if plan is not None:
        needing = plan.excluded_counts().get(REASON_NEEDS_REVIEW, 0)
        if needing:
            word = "photo needs" if needing == 1 else "photos need"
            text += f" {needing:,} {word} a date first."
    return text


REFRESH_AFTER = frozenset({JobKind.SYNC, JobKind.IMPORT_LOCAL, JobKind.DOWNLOAD, *JobKind.REVIEW, JobKind.CLASSIFY_SET})


class _Strip(QWidget):
    """A row of photo tiles that shows as many as fit. It never asks the page to be wider than one tile."""

    def __init__(self) -> None:
        super().__init__()
        self.tiles: list[QLabel] = []
        self.gap = 8
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(STRIP_SIZE[1])

    def set_tiles(self, tiles: list[QLabel]) -> None:
        for old in self.tiles:
            old.hide()
            old.deleteLater()
        self.tiles = tiles
        for tile in tiles:
            tile.setParent(self)
        self._place()

    def minimumSizeHint(self) -> QSize:
        return QSize(STRIP_SIZE[0], STRIP_SIZE[1])

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place()

    def _place(self) -> None:
        step = STRIP_SIZE[0] + self.gap
        room = max(1, (self.width() + self.gap) // step)
        for position, tile in enumerate(self.tiles):
            tile.setVisible(position < room)
            tile.move(position * step, 0)


class ExportView(QWidget):
    """The Photo books screen. (The class keeps its engine-side name; the person never sees it.)"""

    navigate = Signal(str)
    review_requested = Signal(str)
    export_started = Signal()
    export_finished = Signal(object)

    def __init__(self, controller, config, parent: QWidget | None = None, context=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.config = config
        self.context = context
        self._current_state = ExportViewState()
        self._override_root: Path | None = None
        self._updating_controls = False
        self._start_time: float = 0.0
        self._pending_target = ""
        self._queued = False
        self._refreshing = False
        self._refresh_again = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 18)
        outer.setSpacing(6)

        # Header
        self.title_label = label("Photo books", "page-title")
        outer.addWidget(self.title_label)
        self.subtitle_label = label(
            "Make a folder of copies for one book year, ready to upload to Shutterfly.", "muted"
        )
        outer.addWidget(self.subtitle_label)
        outer.addSpacing(8)

        # Main scrollable body
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.pages = QStackedWidget()
        scroll.setWidget(self.pages)
        outer.addWidget(scroll, 1)

        self._build_normal_page()
        self._build_writing_page()
        self._build_done_page()
        self._build_empty_page()
        self._build_error_page()

        if self.controller is not None:
            self.controller.job_started.connect(self._on_job_started)
            self.controller.job_finished.connect(self._on_job_finished)
            self.controller.audit_event.connect(self._on_audit)

    def reconfigure(self, config) -> None:
        self.config = config

    def config_path(self) -> Path:
        if self.context and getattr(self.context, "config_path", None):
            return Path(self.context.config_path)
        win = self.window()
        if win and hasattr(win, "context") and getattr(win.context, "config_path", None):
            return Path(win.context.config_path)
        from photoflow.runtime import default_config_path
        return default_config_path()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._current_state.state != "done":
            self.request_refresh()

    # -- Page builders ----------------------------------------------------

    def _build_normal_page(self) -> None:
        self.page_normal = QWidget()
        page = QVBoxLayout(self.page_normal)
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(14)

        # The one card: which book, how many photos, a few of them, the button.
        book_card, book = card()
        book.setSpacing(14)
        top = QHBoxLayout()
        top.setSpacing(24)
        pick = QVBoxLayout()
        pick.setSpacing(6)
        pick.addWidget(label("Which book", "muted"))
        self.combo_book_year = QComboBox()
        self.combo_book_year.setMinimumWidth(300)
        self.combo_book_year.currentIndexChanged.connect(self._on_book_year_changed)
        pick.addWidget(self.combo_book_year)
        self.by_subtext = label("", "muted")
        self.by_subtext.hide()
        pick.addWidget(self.by_subtext)
        top.addLayout(pick)
        count = QVBoxLayout()
        count.setSpacing(0)
        self.stat_photos_val = label("0", "page-title")
        self.stat_photos_val.setStyleSheet("font-size: 28px;")
        count.addWidget(self.stat_photos_val)
        self.stat_photos_note = label("photos", "muted")
        self.stat_photos_note.setWordWrap(False)
        count.addWidget(self.stat_photos_note)
        top.addLayout(count)
        top.addStretch(1)
        book.addLayout(top)

        self.thumb_host = _Strip()
        self.thumb_host.hide()
        book.addWidget(self.thumb_host)

        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.left_out_note = label("", "muted")
        bottom.addWidget(self.left_out_note, 1)
        self.change_button = button("Change", self._toggle_change, ghost=True)
        bottom.addWidget(self.change_button)
        self.est_time_label = label("", "muted")
        bottom.addWidget(self.est_time_label)
        self.write_folder_btn = button("Make the photo book folder", self.write_export, primary=True)
        self.write_folder_btn.setEnabled(False)
        bottom.addWidget(self.write_folder_btn)
        book.addLayout(bottom)
        self.plan_error_label = label("", "muted", status="bad")
        self.plan_error_label.hide()
        book.addWidget(self.plan_error_label)
        page.addWidget(book_card)

        # Behind "Change": the few remaining choices.
        self.change_panel, change = card("What goes in the book")
        self.radio_group = QButtonGroup(self)
        self.radio_book_year = QRadioButton("A whole book year")
        self.radio_book_year.setChecked(True)
        self.radio_group.addButton(self.radio_book_year, 1)
        change.addWidget(self.radio_book_year)
        self.radio_albums = QRadioButton("Albums or events instead")
        self.radio_group.addButton(self.radio_albums, 2)
        change.addWidget(self.radio_albums)
        self.albums_subtext = label("One folder per album. Pick as many as you like.", "muted")
        self.albums_subtext.hide()
        change.addWidget(self.albums_subtext)
        self.albums_list_widget = QListWidget()
        self.albums_list_widget.setFixedHeight(120)
        self.albums_list_widget.hide()
        self.albums_list_widget.itemChanged.connect(self._on_album_selection_changed)
        change.addWidget(self.albums_list_widget)
        self.radio_group.idToggled.connect(self._on_mode_toggled)

        self.check_screenshots = QCheckBox("Leave out screenshots and documents")
        self.check_screenshots.setChecked(True)
        self.check_screenshots.toggled.connect(self._on_option_toggled)
        change.addWidget(self.check_screenshots)
        self.check_live_video = QCheckBox("Include the short videos from Live Photos")
        self.check_live_video.setChecked(False)
        self.check_live_video.toggled.connect(self._on_option_toggled)
        change.addWidget(self.check_live_video)

        self.left_out_card = QWidget()
        self.left_out_layout = QVBoxLayout(self.left_out_card)
        self.left_out_layout.setContentsMargins(0, 6, 0, 0)
        self.left_out_layout.setSpacing(6)
        self.left_out_layout.addWidget(label("WHAT IS LEFT OUT", "section-label"))
        self.left_out_body = QVBoxLayout()
        self.left_out_body.setSpacing(6)
        self.left_out_layout.addLayout(self.left_out_body)
        change.addWidget(self.left_out_card)

        folder_row = QHBoxLayout()
        folder_row.setSpacing(10)
        self.writes_to_label = label("", "muted")
        folder_row.addWidget(self.writes_to_label, 1)
        self.change_folder_btn = button("Choose a different folder...", self.choose_folder, ghost=True)
        folder_row.addWidget(self.change_folder_btn)
        change.addLayout(folder_row)
        self.change_panel.hide()
        page.addWidget(self.change_panel)

        # Earlier books.
        self.history_title = label("Made before", "subhead")
        page.addWidget(self.history_title)
        self.history_body = QVBoxLayout()
        self.history_body.setSpacing(8)
        page.addLayout(self.history_body)

        page.addStretch(1)
        self.pages.addWidget(self.page_normal)

    def _build_writing_page(self) -> None:
        self.page_writing = QWidget()
        layout = QVBoxLayout(self.page_writing)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        card_frame, card_layout = card("Making your photo book folder")
        self.writing_title = label("", "subhead")
        card_layout.addWidget(self.writing_title)

        row_counts = QHBoxLayout()
        self.writing_counts_label = label("0 of 0 photos", "subhead")
        row_counts.addWidget(self.writing_counts_label)
        row_counts.addStretch(1)
        self.writing_eta_label = label("", "muted")
        row_counts.addWidget(self.writing_eta_label)
        card_layout.addLayout(row_counts)

        self.writing_progress = QProgressBar()
        self.writing_progress.setFixedHeight(8)
        self.writing_progress.setTextVisible(False)
        card_layout.addWidget(self.writing_progress)

        self.writing_file_label = label(
            "Copying your photos. You can keep using your computer.",
            "muted",
        )
        card_layout.addWidget(self.writing_file_label)

        stop_row = QHBoxLayout()
        stop_row.setSpacing(10)
        self.stop_btn = button("Stop", self.request_stop)
        stop_row.addWidget(self.stop_btn)
        self.stop_note_label = label(
            "Photos already copied stay. Making the folder again picks up where it stopped.", "muted"
        )
        stop_row.addWidget(self.stop_note_label)
        stop_row.addStretch(1)
        card_layout.addLayout(stop_row)

        layout.addWidget(card_frame)
        layout.addStretch(1)
        self.pages.addWidget(self.page_writing)

    def _build_done_page(self) -> None:
        self.page_done = QWidget()
        layout = QVBoxLayout(self.page_done)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        self.done_banner = label("", "banner", status="ok")
        layout.addWidget(self.done_banner)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.open_folder_btn = button("Open folder", self._open_dest_folder, primary=True)
        btn_row.addWidget(self.open_folder_btn)
        self.run_again_btn = button("Make it again", self._run_again, ghost=True)
        btn_row.addWidget(self.run_again_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        self.next_label = label(
            "Next: upload the month folders to Shutterfly. PhotoFlow does not upload anything for you.",
            "muted",
        )
        layout.addWidget(self.next_label)

        layout.addStretch(1)
        self.pages.addWidget(self.page_done)

    def _build_empty_page(self) -> None:
        self.page_empty = QWidget()
        layout = QVBoxLayout(self.page_empty)
        layout.setContentsMargins(40, 40, 40, 40)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(12)

        title = label("No photo books yet", "page-title")
        layout.addWidget(title, 0, Qt.AlignmentFlag.AlignCenter)

        sub = label(
            "A book year shows up here once photos with a date are in your folders.", "muted"
        )
        layout.addWidget(sub, 0, Qt.AlignmentFlag.AlignCenter)

        home_btn = button("Go to Home", lambda: self.navigate.emit("home"), primary=True)
        layout.addWidget(home_btn, 0, Qt.AlignmentFlag.AlignCenter)

        self.pages.addWidget(self.page_empty)

    def _build_error_page(self) -> None:
        self.page_error = QWidget()
        layout = QVBoxLayout(self.page_error)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        self.error_banner = label("", "banner", status="bad")
        layout.addWidget(self.error_banner)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        try_btn = button("Try again", self.request_refresh)
        btn_row.addWidget(try_btn)
        choose_btn = button("Choose another folder...", self.choose_folder)
        btn_row.addWidget(choose_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        self.error_explanation = expl = label(
            "The photo book folder must be separate from your photos folder and the waiting folder, "
            "and neither may be inside the other. Please choose a different folder for your photo books.",
            "muted",
        )
        layout.addWidget(expl)

        layout.addStretch(1)
        self.pages.addWidget(self.page_error)

    # -- Rendering --------------------------------------------------------

    def render(self, state: ExportViewState) -> None:
        """Render the given state onto the UI widgets."""
        self._current_state = state
        self._updating_controls = True

        self.writes_to_label.setText(f"The photo book folder is {state.root}")

        if state.state == "normal":
            self._render_normal(state)
            self.pages.setCurrentWidget(self.page_normal)
        elif state.state == "writing":
            self._render_writing(state)
            self.pages.setCurrentWidget(self.page_writing)
        elif state.state == "done":
            self._render_done(state)
            self.pages.setCurrentWidget(self.page_done)
        elif state.state == "empty":
            self.pages.setCurrentWidget(self.page_empty)
        elif state.state == "folder_error":
            self._render_error(state)
            self.pages.setCurrentWidget(self.page_error)

        self._updating_controls = False

    def _toggle_change(self) -> None:
        show = not self.change_panel.isVisibleTo(self)
        self.change_panel.setVisible(show)
        self.change_button.setText("Done" if show else "Change")

    def _render_normal(self, state: ExportViewState) -> None:
        # Book year and albums
        self.radio_book_year.setChecked(state.selected_mode == "book_year")
        self.radio_albums.setChecked(state.selected_mode == "albums")
        self.combo_book_year.setEnabled(state.selected_mode == "book_year")
        self.albums_list_widget.setVisible(state.selected_mode == "albums")
        self.albums_subtext.setVisible(state.selected_mode == "albums")
        self.by_subtext.setVisible(state.selected_mode == "albums")
        self.by_subtext.setText("Making a book from the albums picked under Change." if state.selected_mode == "albums" else "")

        self.combo_book_year.clear()
        for idx, by in enumerate(state.book_years):
            self.combo_book_year.addItem(by["combo_text"], by["year"])
            if by["year"] == state.selected_book_year:
                self.combo_book_year.setCurrentIndex(idx)

        # Albums list
        self.albums_list_widget.clear()
        for alb in state.albums:
            row_label = alb.get("row_label")
            if not row_label:
                kind_label = alb.get("kind_label") or ("Event" if alb.get("kind") == "event" else "Album")
                row_label = f"{alb['name']} ({kind_label}, {photos_phrase(alb['count'])})"
            item = QListWidgetItem(row_label)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            ref = alb.get("ref", f"#{alb['id']}")
            item.setCheckState(
                Qt.CheckState.Checked if ref in state.selected_album_names else Qt.CheckState.Unchecked
            )
            item.setData(Qt.ItemDataRole.UserRole, ref)
            self.albums_list_widget.addItem(item)

        # Options. HEIC to JPEG is always on: the planner is always asked to convert.
        self.check_screenshots.setChecked(state.leave_out_screenshots)
        self.check_live_video.setChecked(state.include_live_video)
        self.left_out_note.setText(left_out_sentence(state))

        plan = state.plan
        if plan is not None:
            items_count = len(plan.items)
            self.stat_photos_val.setText(f"{items_count:,}")
            months = len({(i.folder, i.dest_path.parent.name) for i in plan.items})
            self.stat_photos_note.setText(
                f"{'photo' if items_count == 1 else 'photos'}, in {months} month {'folder' if months == 1 else 'folders'}"
                if items_count else "photos"
            )
            self.write_folder_btn.setEnabled(items_count > 0 and not self._queued)
            est_mins = max(1, round(items_count * 0.08 / 60))
            self.est_time_label.setText(
                "Waiting for PhotoFlow to finish what it is doing." if self._queued
                else f"about {est_mins} min" if items_count else ""
            )
            self._fill_strip(plan)
            self.plan_error_label.hide()

            # Left out reasons
            clear(self.left_out_body)
            by_reason = plan.excluded_counts()
            if not by_reason:
                self.left_out_body.addWidget(label("Nothing is left out.", "muted"))
            for reason, count in by_reason.items():
                title_word, explanation, action = EXCLUSION_DISPLAY.get(reason, (reason, "", None))
                row_layout = QHBoxLayout()
                row_layout.setSpacing(8)
                lbl_title = label(f"{title_word[:1].upper()}{title_word[1:]}: {count:,}")
                lbl_title.setMinimumWidth(180)
                row_layout.addWidget(lbl_title)
                row_layout.addWidget(label(explanation, "muted"), 1)
                if action:
                    if action == "dates":
                        btn = button(EXCLUSION_ACTIONS[action], lambda: self.review_requested.emit("dates"), ghost=True)
                    elif action == "show":
                        btn = button(EXCLUSION_ACTIONS[action], lambda: self.navigate.emit("browser"), ghost=True)
                    else:
                        btn = button(EXCLUSION_ACTIONS[action], lambda: self.navigate.emit("home"), ghost=True)
                    btn.setFixedHeight(24)
                    row_layout.addWidget(btn)
                self.left_out_body.addLayout(row_layout)
        else:
            self.stat_photos_val.setText("0")
            self.stat_photos_note.setText("photos")
            self.write_folder_btn.setEnabled(False)
            self.est_time_label.setText("")
            self._fill_strip(None)
            clear(self.left_out_body)
            self.plan_error_label.setText(state.plan_error or "")
            self.plan_error_label.setVisible(bool(state.plan_error))
            self.left_out_body.addWidget(label("Nothing to show yet.", "muted"))

        self._fill_history(state)

    def _fill_strip(self, plan) -> None:
        """A few of the book's photos, from the thumbnails PhotoFlow already made. Nothing is generated here."""
        pictures = []
        cache = self._thumbnail_cache()
        if plan is not None and plan.items and cache is not None:
            items = list(plan.items)
            step = max(1, len(items) // STRIP_PHOTOS)
            for item in items[::step]:
                try:
                    found = cache.lookup(item.file_id, item.source_sha256)
                except OSError:
                    continue
                if not found.ready or found.path is None:
                    continue
                pixmap = QPixmap(str(found.path))
                if pixmap.isNull():
                    continue
                pictures.append(pixmap)
                if len(pictures) == STRIP_PHOTOS:
                    break
        tiles = []
        for pixmap in pictures:
            tile = QLabel()
            tile.setFixedSize(*STRIP_SIZE)
            tile.setPixmap(pixmap.scaled(
                tile.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation
            ))
            tile.setScaledContents(False)
            tile.setAlignment(Qt.AlignmentFlag.AlignCenter)
            tiles.append(tile)
        self.thumb_host.set_tiles(tiles)
        self.thumb_host.setVisible(bool(pictures))

    def _thumbnail_cache(self):
        if self.config is None:
            return None
        try:
            from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for

            return ThumbnailCache(thumbnails_root_for(self.config))
        except (AttributeError, TypeError, ValueError):
            return None

    def _fill_history(self, state: ExportViewState) -> None:
        clear(self.history_body)
        self.history_title.setVisible(bool(state.history))
        for item in state.history:
            frame, row_layout = card()
            row_layout.setContentsMargins(16, 10, 16, 10)
            h_row = QHBoxLayout()
            h_row.setSpacing(12)
            text = QVBoxLayout()
            text.setSpacing(2)
            name_lbl = label(item["name"])
            name_lbl.setStyleSheet("font-weight: bold;")
            text.addWidget(name_lbl)
            made = f" · made {item['date']}" if item.get("date") else ""
            text.addWidget(label(f"{item['summary']}{made}", "muted"))
            h_row.addLayout(text, 1)
            open_btn = button(
                "Open folder",
                lambda _=False, path=item["root"]: self._open_path(path),
                ghost=True,
            )
            h_row.addWidget(open_btn)
            row_layout.addLayout(h_row)
            self.history_body.addWidget(frame)

    def _render_writing(self, state: ExportViewState) -> None:
        self.writing_title.setText(state.writing_target)
        self.writing_counts_label.setText(f"{state.done_files:,} of {photos_phrase(state.total_files)}")
        self.writing_eta_label.setText(state.eta_text)
        self.writing_progress.setMaximum(max(1, state.total_files))
        self.writing_progress.setValue(state.done_files)
        self.stop_btn.setEnabled(True)
        self.stop_btn.setText("Stop")

    def _render_done(self, state: ExportViewState) -> None:
        self.done_banner.setText(f"<b>{escape(state.done_title)}</b> {escape(state.done_message)}")
        self.done_banner.setTextFormat(Qt.TextFormat.RichText)

    def _render_error(self, state: ExportViewState) -> None:
        err = state.root_error or "The photo book folder cannot be used right now."
        title = state.error_title or "The photo book folder can't be used."
        self.error_banner.setText(f"{title}\n{err}")
        self.error_explanation.setVisible(state.error_title is None)

    # -- User interactions ------------------------------------------------

    def choose_folder(self) -> None:
        current = str(self._current_state.root)
        chosen = QFileDialog.getExistingDirectory(self, "Choose the photo book folder", current)
        if not chosen:
            return
        chosen_path = Path(chosen)
        if self.config:
            from photoflow.export import ExportRefused, check_export_root
            try:
                check_export_root(chosen_path, library_root=self.config.library_root, staging_root=self.config.staging_root)
            except ExportRefused as exc:
                self.render(
                    replace(
                        self._current_state,
                        state="folder_error",
                        root=chosen_path,
                        root_error=translate_folder_error(str(exc)),
                        error_title="The photo book folder can't be used.",
                    )
                )
                return

        try:
            save_export_root_to_config(self.config_path(), chosen_path)
        except Exception as exc:
            self.render(
                replace(
                    self._current_state,
                    state="folder_error",
                    root=chosen_path,
                    root_error=f"The choice could not be saved: {exc}",
                    error_title="The photo book folder was not changed.",
                )
            )
            return
        if self.config:
            self.config = replace(self.config, export_root=chosen_path)
            win = self.window()
            if win is not self and hasattr(win, "reconfigure"):
                win.reconfigure(self.config)
            elif self.controller:
                self.controller.set_config(self.config)
        self._override_root = None
        self.request_refresh()

    def request_refresh(self) -> None:
        """Read the catalog for the picker's choices, off the GUI thread, one read at a time."""
        if self._current_state.state == "writing" or self._queued:
            return
        if self.controller is None or self.config is None:
            self.render(build_export_state(self.config, None, override_root=self._override_root))
            return
        if self._refreshing:
            self._refresh_again = True
            return
        self._refreshing = True
        self._refresh_again = False
        if self.pages.currentWidget() is self.page_normal:
            self.write_folder_btn.setEnabled(False)
            self.est_time_label.setText("Counting the photos...")
        chosen = self._current_state
        request = ExportStateRequest(
            selected_mode=chosen.selected_mode,
            selected_book_year=chosen.selected_book_year,
            selected_album_names=tuple(chosen.selected_album_names),
            leave_out_screenshots=chosen.leave_out_screenshots,
            include_live_video=chosen.include_live_video,
            # HEIC to JPEG is not a choice: Shutterfly needs JPEG.
            convert_heic=True,
            override_root=self._override_root,
        )
        self.controller.submit(Job(JobKind.EXPORT_STATE, EVERY_SOURCE, export_state=request))

    def _on_state_read(self, result) -> None:
        self._refreshing = False
        if self._current_state.state == "writing":
            return
        if self._refresh_again:
            self.request_refresh()
            return
        state = result.payload
        if state is None:
            state = replace(
                self._current_state,
                state="folder_error",
                error_title="The Photo books page could not load.",
                root_error="Your photos could not be read.",
            )
        self.render(state)

    def _run_again(self) -> None:
        self._current_state.state = "normal"
        self.pages.setCurrentWidget(self.page_normal)
        self.request_refresh()

    def _on_mode_toggled(self, btn_id: int, checked: bool) -> None:
        if self._updating_controls or not checked:
            return
        mode = "book_year" if btn_id == 1 else "albums"
        self._current_state.selected_mode = mode
        self.albums_list_widget.setVisible(mode == "albums")
        self.albums_subtext.setVisible(mode == "albums")
        self.combo_book_year.setEnabled(mode == "book_year")
        self.request_refresh()

    def _on_book_year_changed(self, index: int) -> None:
        if self._updating_controls or index < 0:
            return
        year = self.combo_book_year.itemData(index)
        self._current_state.selected_book_year = year
        self.request_refresh()

    def _on_album_selection_changed(self) -> None:
        if self._updating_controls:
            return
        selected = []
        for i in range(self.albums_list_widget.count()):
            item = self.albums_list_widget.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                selected.append(item.data(Qt.ItemDataRole.UserRole))
        self._current_state.selected_album_names = selected
        self.request_refresh()

    def _on_option_toggled(self) -> None:
        if self._updating_controls:
            return
        self._current_state.leave_out_screenshots = self.check_screenshots.isChecked()
        self._current_state.include_live_video = self.check_live_video.isChecked()
        self.request_refresh()

    def write_export(self) -> None:
        plan = self._current_state.plan
        if (
            self.controller is None or self._queued or self._refreshing
            or self._current_state.state != "normal" or plan is None or not plan.items
        ):
            return

        if plan.stale:
            from PySide6.QtWidgets import QMessageBox

            # The one confirmation kept: files an earlier run wrote are removed
            # from the folder. Nothing of the person's own photos is touched.
            files_word = photos_phrase(len(plan.stale))
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Replace the photo book folder?")
            box.setText(
                f"Making this photo book takes {files_word} out of the folder.\n\n"
                "They were copied there before and are no longer part of this book. "
                "Your own photos are not touched."
            )
            replace_button = box.addButton("Replace", QMessageBox.ButtonRole.AcceptRole)
            cancel_button = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(cancel_button)
            box.exec()
            if box.clickedButton() is not replace_button:
                return

        self._pending_target = target_words(self._current_state)
        self._queued = True
        self.write_folder_btn.setEnabled(False)
        self.est_time_label.setText("Waiting for PhotoFlow to finish what it is doing.")
        self.export_started.emit()
        self.controller.submit(Job(JobKind.EXPORT, EVERY_SOURCE, export=plan))

    def request_stop(self) -> None:
        if self._current_state.state != "writing":
            return
        if self.controller is not None and not self.controller.engine.request_stop():
            return
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("Stopping")
        self.stop_note_label.setText("Finishing the photo it is on, then stopping.")

    def _open_dest_folder(self) -> None:
        folder = self._current_state.dest_folder or self._current_state.root
        self._open_path(folder)

    def _open_path(self, path: Path | str) -> None:
        p = Path(path)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.resolve() if p.exists() else p)))

    # -- Engine callbacks -------------------------------------------------

    def _on_job_started(self, job: Job) -> None:
        if job.kind != JobKind.EXPORT:
            return
        plan = job.export
        state = self._current_state
        self._queued = False
        self._start_time = time.monotonic()
        state.state = "writing"
        state.writing_target = self._pending_target
        state.total_files = len(plan.items)
        state.done_files = 0
        state.current_file = Path(plan.items[0].source_path).name if plan.items else ""
        est_mins = max(1, round(len(plan.items) * 0.08 / 60))
        state.eta_text = f"about {est_mins} min left"
        self.render(state)

    def _on_audit(self, event: str, fields: dict) -> None:
        if event != "export.file" or self._current_state.state != "writing":
            return
        if fields.get("stale"):
            return
        self._current_state.done_files += 1
        total = max(1, self._current_state.total_files)
        done = self._current_state.done_files

        src = fields.get("source_path", "")
        if src:
            file_name = Path(src).name
            self._current_state.current_file = file_name

        elapsed = time.monotonic() - self._start_time
        remaining = max(0, self._current_state.total_files - done)
        self._current_state.eta_text = (
            f"about {format_duration(elapsed / done * remaining)} left" if remaining else "finishing up"
        )
        self.writing_counts_label.setText(f"{done:,} of {photos_phrase(self._current_state.total_files)}")
        self.writing_eta_label.setText(self._current_state.eta_text)
        self.writing_progress.setMaximum(total)
        self.writing_progress.setValue(done)

    def _on_job_finished(self, result) -> None:
        if result.job.kind == JobKind.EXPORT_STATE:
            self._on_state_read(result)
            return
        # A hidden tab reads nothing; showEvent refreshes when the user comes back.
        if result.job.kind in REFRESH_AFTER and self.isVisible() and self._current_state.state in ("normal", "empty"):
            self.request_refresh()
        if result.job.kind != JobKind.EXPORT:
            return
        self._queued = False
        report: ExportReport | None = result.payload
        state = self._current_state
        if report is None:
            state.state = "folder_error"
            state.error_title = "The photo book folder was not made."
            state.root_error = "Nothing was copied. Try again."
            self.render(state)
            self.export_finished.emit(None)
            return

        plan = report.plan
        total_written = report.count("written") + report.count("present")
        failed_count = report.count("failed")
        removed_count = sum(1 for _s, outcome in report.removed if outcome == "removed")

        folder_count = len(plan.folders)
        if folder_count == 1:
            dest_folder = plan.root / plan.folders[0][0]
        else:
            dest_folder = plan.root

        msg = f"{photos_phrase(total_written)} copied."
        if removed_count:
            msg += f" {photos_phrase(removed_count)} no longer in the book {'was' if removed_count == 1 else 'were'} taken out of the folder."
        if report.outcome == EXPORT_COMPLETE:
            state.done_title = "Your photo book folder is ready."
        elif report.outcome == "stopped":
            state.done_title = "Stopped before the end."
            msg += f" {photos_phrase(len(plan.items) - len(report.results))} not copied yet. Make it again to finish."
        else:
            state.done_title = "Some photos could not be copied."
            msg += f" {photos_phrase(failed_count)} could not be copied. Make it again to try them once more."

        state.state = "done"
        state.done_message = msg
        state.dest_folder = dest_folder
        state.folder_count = folder_count
        state.manifest_path = dest_folder / "manifest.csv" if folder_count == 1 else dest_folder
        self.render(state)
        self.export_finished.emit(report)
