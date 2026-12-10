"""Settings on one page, and the three pages behind it: Advanced, Help and About.

The page is five groups and nothing else: Whose photos, Where photos go, New
photos, Photo books, and More. There is no Apply and no Discard. A change is
saved the moment it is made, and a value that is not valid is never written:
the control says why and goes back to what is in force. Where a change is
risky or slow (new photos going to a different folder, PhotoFlow's records
moving) the same previewed question as before is asked first.

`SettingsPage` owns the saving. Each group is a small card that asks it to
`save` a change to the config; the page takes the engine's settings lock,
writes through the shared config writer, and reconfigures the whole window in
place. Behind the page are:

* Advanced: download speed, the waiting folder, where PhotoFlow keeps its
  records, thumbnails and logs, the time zone, the dates rule, what the
  nightly check covers, and the AI features.
* Help: save a report to send for help, and open the log folder.
* About: the version, the update link and the third-party licences.
"""

from __future__ import annotations

import contextlib
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from photoflow import __version__, releases
from photoflow.audit import LEVEL_DETAILED, LEVEL_NORMAL
from photoflow.catalog import checkpoint_file
from photoflow.cli import Config, ConfigError
from photoflow.gui import collisions
from photoflow.gui.cards import (
    Card,
    NavRow,
    Row,
    Toggle,
    muted,
    repolish,
    section,
)
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.config_writer import plain_config_error, write_config_file
from photoflow.gui.folders import MoveLibraryDialog, validate_path
from photoflow.gui.sources import SourcesTab, _confirm
from photoflow.gui.tabs import LaunchContext
from photoflow.gui.tabs.book_year import (
    MAX_AGREEMENT_MINUTES,
    BookYearCard,
    available_timezones,
    system_timezone_name,
)
from photoflow.gui.tabs.config import SetupBanner
from photoflow.gui.tabs.licenses import LicensesTab
from photoflow.gui.tabs.schedule import (
    COVERAGE,
    NightCard,
    _custom_words,
    read_installed_task,
)
from photoflow.help_report import build_report
from photoflow.naming import (
    DEFAULT_FOLDER_LAYOUT,
    DEFAULT_NAME_FORMAT,
    LAYOUT_PRESETS,
    NAME_PRESETS,
    FolderLayoutError,
    NameFormatError,
    layout_caution,
    render_folder,
    render_name,
    show_layout,
    validate_folder_layout,
    validate_name_format,
)
from photoflow.period import SCHEDULED_DEFAULT
from photoflow.runtime import default_config_path, default_photos_folder, working_folder

__all__ = [
    "BUSY",
    "DOWNLOAD_SPEEDS",
    "FOLDER_LABELS",
    "PAGES",
    "AboutPage",
    "AdvancedPage",
    "AiPage",
    "HelpPage",
    "PlacesCard",
    "SettingsPage",
]

#: The pages the stack holds. "main" is Settings itself.
PAGES = ("main", "advanced", "help", "about", "ai")

BUSY = "PhotoFlow is busy right now. Try that again in a moment."

#: How a folder is named when something has to be said about it.
FOLDER_LABELS = {
    "Library": "your photos folder",
    "Shutterfly export": "the photo book folder",
    "Downloads": "the waiting folder",
    "Catalog": "PhotoFlow's records",
    "Thumbnails": "the thumbnails folder",
    "Logs": "the logs folder",
}

#: The six folders, by the short key the page uses, with the name `validate_path` rules know them by.
FOLDER_RULE_NAMES = {
    "lib": "Library",
    "stg": "Downloads",
    "exp": "Shutterfly export",
    "cat": "Catalog",
    "thm": "Thumbnails",
    "log": "Logs",
}

#: Download speed as the person sees it, and the number of photos fetched at once it stands for.
DOWNLOAD_SPEEDS = (("Slow", 1), ("Normal", 2), ("Fast", 3), ("Fastest", 4))

#: How much the log says, as the person sees it, and the `[logging] level` it stands for.
LOG_DETAILS = (("Normal", LEVEL_NORMAL), ("Detailed", LEVEL_DETAILED))

#: Two columns once the page is wide enough for them, the right one this wide. Two columns cannot be
#: narrower than about 825, so this must sit above that: below it a page shrunk from wide would stay
#: two columns and scroll sideways.
WIDE_AT = 840
RIGHT_COLUMN = 340


def _default_folders() -> dict[str, str]:
    """The photo library and the export stay where a person would look (Pictures); PhotoFlow's own files go in local app data."""
    photos = default_photos_folder()
    own = working_folder()
    return {
        "lib": str(photos / "Library"),
        "stg": str(own / "Downloads"),
        "exp": str(photos / "Shutterfly export"),
        "cat": str(own / "photoflow.sqlite"),
        "thm": str(own / "Thumbnails"),
        "log": str(own / "logs"),
    }


def folder_values(config: Config) -> dict[str, str]:
    """Where each of the six folders is, with the defaults the config leaves unnamed filled in."""
    staging = Path(config.staging_root)
    catalog = Path(config.catalog_path)
    return {
        "lib": str(config.library_root),
        "stg": str(staging),
        "exp": str(config.export_root or (staging.parent / "Shutterfly export")),
        "cat": str(catalog),
        "thm": str(config.thumbnails_root or (catalog.parent / "Thumbnails")),
        "log": str(config.audit_log_dir),
    }


def _open_folder(path: str) -> None:
    folder = Path(path.strip())
    with contextlib.suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def _small_button(text: str) -> QPushButton:
    return QPushButton(text)


class _Subpage(QWidget):
    """A page behind Settings: a way back, a title, and the cards."""

    def __init__(self, title: str, back_to: str, back_text: str, go, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.layout_ = QVBoxLayout(self)
        self.layout_.setContentsMargins(0, 0, 0, 0)
        self.layout_.setSpacing(14)
        self.back = QPushButton(f"‹ {back_text}")
        self.back.setFlat(True)
        self.back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back.setStyleSheet(
            "QPushButton { border: none; background: transparent; color: palette(link); padding: 2px 0; text-align: left; }"
            "QPushButton:hover { text-decoration: underline; background: transparent; }"
        )
        self.back.clicked.connect(lambda: go(back_to))
        self.layout_.addWidget(self.back, 0)
        self.heading = QLabel(title)
        self.heading.setStyleSheet("font-size: 22px; font-weight: 650;")
        self.layout_.addWidget(self.heading)

    def add(self, widget: QWidget) -> None:
        self.layout_.addWidget(widget)


class PlacesCard(Card):
    """"Where photos go": the photos folder, the photo book folder and how new files are named."""

    def __init__(self, hub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hub = hub
        self.lib_open = _small_button("Open")
        self.lib_change = _small_button("Change...")
        self.lib_row = Row("Your photos", "", self.lib_open, self.lib_change, elide=True)
        self.exp_open = _small_button("Open")
        self.exp_change = _small_button("Change...")
        self.exp_row = Row("Photo book copies", "", self.exp_open, self.exp_change, elide=True)
        self.lib_open.clicked.connect(lambda: _open_folder(self._hub.folder("lib")))
        self.lib_change.clicked.connect(lambda: self._hub.choose_folder("lib"))
        self.exp_open.clicked.connect(lambda: _open_folder(self._hub.folder("exp")))
        self.exp_change.clicked.connect(lambda: self._hub.choose_folder("exp"))
        self.add(self.lib_row)
        # Your videos: off until a folder is chosen. Videos then go there, by year and month, instead of
        # among the photos. Choosing one offers, once, to move the videos already in the photos folder.
        self.vid_open = _small_button("Open")
        self.vid_change = _small_button("Choose...")
        self.vid_off = _small_button("Turn off")
        self.vid_row = Row("Your videos", "", self.vid_open, self.vid_change, self.vid_off, elide=True)
        self.vid_open.clicked.connect(lambda: _open_folder(self.videos_folder()))
        self.vid_change.clicked.connect(self.choose_videos)
        self.vid_off.clicked.connect(lambda: self.set_videos(None))
        self.add(self.vid_row)
        self.clips_toggle = Toggle()
        self.clips_toggle.setAccessibleName("Keep Live Photo clips with their photo")
        self.clips_row = Row(
            "Keep Live Photo clips with their photo",
            "The short clip behind a Live Photo stays beside it, so the photo still plays.",
            self.clips_toggle,
        )
        self.clips_toggle.clicked.connect(self._on_clips_toggled)
        self.add(self.clips_row)
        self._videos_question: tuple[str | None, str | None] | None = None
        controller = getattr(hub, "_controller", None)
        if controller is not None and hasattr(controller, "job_finished"):
            controller.job_finished.connect(self._on_job_finished)
        self.add(self.exp_row)

        # Folder layout and file names: one pair. A change is shown, counted and reviewed before it is
        # saved, because saving it moves the photos already in the folders (`photoflow.reorganize`).
        self.layout_combo = QComboBox()
        for title, _layout in LAYOUT_PRESETS:
            self.layout_combo.addItem(title)
        self.layout_combo.addItem("Custom")
        self.layout_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.layout_combo.setMinimumContentsLength(16)
        self.layout_combo.setAccessibleName("Folder layout")
        self.layout_row = Row("Folder layout", "", self.layout_combo, elide=True)
        self.layout_edit = QLineEdit()
        self.layout_edit.setProperty("lattice", "code")
        self.layout_edit.setFont(QFont("Consolas", 10))
        self.layout_edit.setPlaceholderText("{year}\\{month}-{month_name}")
        self.layout_edit.setAccessibleName("Custom folder layout")
        self.layout_tokens = muted("{year} {month} {month_name} {month_short} {day}   Use \\ to start a new folder level.", size=11.5)
        self.layout_caution = muted("", size=11.5)
        self.layout_custom = QWidget()
        layout_custom = QVBoxLayout(self.layout_custom)
        layout_custom.setContentsMargins(16, 0, 16, 12)
        layout_custom.setSpacing(4)
        layout_custom.addWidget(self.layout_edit)
        layout_custom.addWidget(self.layout_tokens)
        layout_custom.addWidget(self.layout_caution)

        self.name_combo = QComboBox()
        for title, _fmt in NAME_PRESETS:
            self.name_combo.addItem(title)
        self.name_combo.addItem("Custom")
        self.name_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.name_combo.setMinimumContentsLength(16)
        self.name_combo.setAccessibleName("File names")
        self.names_row = Row("File names", "", self.name_combo)
        self.name_edit = QLineEdit()
        self.name_edit.setProperty("lattice", "code")
        self.name_edit.setFont(QFont("Consolas", 10))
        self.name_edit.setPlaceholderText("{date}_{time}_{stem}")
        self.name_edit.setAccessibleName("Custom file name format")
        self.name_tokens = muted("{date} {time} {year} {month} {day} {hour} {minute} {second} {stem} {id}", size=11.5)
        self.custom_area = QWidget()
        custom = QVBoxLayout(self.custom_area)
        custom.setContentsMargins(16, 0, 16, 12)
        custom.setSpacing(4)
        custom.addWidget(self.name_edit)
        custom.addWidget(self.name_tokens)

        # A choice that is not applied yet: what it would move, Discard, and the review.
        self.pending_words = QLabel("")
        self.pending_words.setWordWrap(True)
        self.discard_button = _small_button("Keep what I have")
        self.review_button = _small_button("Review change...")
        self.review_button.setProperty("variant", "primary")
        self.pending_area = QWidget()
        pending = QHBoxLayout(self.pending_area)
        pending.setContentsMargins(16, 4, 16, 12)
        pending.setSpacing(8)
        pending.addWidget(self.pending_words, 1)
        pending.addWidget(self.discard_button)
        pending.addWidget(self.review_button)

        # A reorganize that is running or was stopped: how far it is, and what can be done about it.
        self.layout_status = QLabel("")
        self.layout_status.setWordWrap(True)
        self.layout_stop = _small_button("Stop")
        self.layout_continue = _small_button("Continue")
        self.layout_back = _small_button("Go back...")
        self.status_area = QWidget()
        status = QHBoxLayout(self.status_area)
        status.setContentsMargins(16, 4, 16, 12)
        status.setSpacing(8)
        status.addWidget(self.layout_status, 1)
        for button in (self.layout_stop, self.layout_continue, self.layout_back):
            status.addWidget(button)

        # The earlier layouts: going back is choosing one, reviewed like any other change.
        self.earlier_area = QWidget()
        self.earlier_layout = QVBoxLayout(self.earlier_area)
        self.earlier_layout.setContentsMargins(0, 0, 0, 0)
        self.earlier_layout.setSpacing(0)
        self.earlier_buttons: list[QPushButton] = []
        self.earlier_area.setVisible(False)

        names = QWidget()
        names_layout = QVBoxLayout(names)
        names_layout.setContentsMargins(0, 0, 0, 0)
        names_layout.setSpacing(0)
        for widget in (
            self.layout_row, self.layout_custom, self.names_row, self.custom_area,
            self.pending_area, self.status_area, self.earlier_area,
        ):
            names_layout.addWidget(widget)
        self.add(names)

        self._layout_question: tuple[str, str] | None = None
        self._layout_plan = None
        self._layout_facts = None
        self._layout_running = False
        self._asked_facts = False
        # The count for a pending choice is asked for once the typing pauses.
        self._name_timer = QTimer(self)
        self._name_timer.setSingleShot(True)
        self._name_timer.setInterval(900)
        self._name_timer.timeout.connect(self._ask_plan)
        self.layout_combo.activated.connect(self._on_layout_choice)
        self.layout_edit.textEdited.connect(lambda _text: self._changed())
        self.name_combo.activated.connect(self._on_name_choice)
        self.name_edit.textEdited.connect(lambda _text: self._changed())
        self.discard_button.clicked.connect(self.discard_layout)
        self.review_button.clicked.connect(self.review_layout)
        self.layout_stop.clicked.connect(self._stop_layout)
        self.layout_continue.clicked.connect(self.continue_layout)
        self.layout_back.clicked.connect(self.go_back_layout)
        if controller is not None:
            for signal, slot in (("job_started", self._on_job_started), ("audit_event", self._on_audit)):
                if hasattr(controller, signal):
                    getattr(controller, signal).connect(slot)
        self.reload()

    # -- showing ----------------------------------------------------------------

    def reconfigure(self, config) -> None:
        self.reload()

    def reload(self) -> None:
        folders = self._hub.folders()
        self.lib_row.sub.setText(folders["lib"])
        self.exp_row.sub.setText(folders["exp"])
        self._reload_videos()
        self._set_pair(*self._saved_pair())
        self._show_status()

    # -- your videos -------------------------------------------------------------

    def videos_folder(self) -> str:
        """The videos folder in force, or empty when videos go with the photos."""
        config = self._hub.config
        root = getattr(config, "videos_root", None) if config is not None else None
        return str(root) if root is not None else ""

    def _reload_videos(self) -> None:
        from photoflow.gui import library_model
        from photoflow.place import root_available

        config = self._hub.config
        root = self.videos_folder()
        reachable = not root or root_available(Path(root))
        self.vid_row.set_sub(library_model.videos_row_words(root or None, reachable=reachable), None if reachable else "bad")
        self.vid_open.setVisible(bool(root))
        self.vid_off.setVisible(bool(root))
        self.vid_change.setText("Change..." if root else "Choose...")
        self.vid_change.setEnabled(config is not None)
        self.clips_row.setVisible(bool(root))
        self.clips_toggle.blockSignals(True)
        self.clips_toggle.setChecked(bool(getattr(config, "live_clips_with_photo", True)) if config is not None else True)
        self.clips_toggle.blockSignals(False)

    def choose_videos(self) -> bool:
        """The Choose button: ask where, then `set_videos`."""
        current = self.videos_folder() or str(Path(self._hub.folder("lib")).parent)
        chosen = QFileDialog.getExistingDirectory(self, "Choose a folder for your videos", current)
        return bool(chosen) and self.set_videos(chosen)

    def set_videos(self, value: str | None) -> bool:
        """Use `value` as the videos folder (None turns it off), then ask what to do with the videos already filed.

        The setting is saved first, so new videos follow it from now on
        whatever the answer. A folder that overlaps the photos, the waiting
        folder, thumbnails or the photo book copies is refused with the reason.
        """
        config = self._hub.config
        if config is None:
            self._hub.say("Finish setting up your folders first.", bad=True)
            return False
        old = self.videos_folder() or None
        new = value.strip() if value else None
        if new == old:
            return False
        if not self._hub.save(lambda cfg: replace(cfg, videos_root=Path(new) if new else None)):
            self.reload()
            return False
        self.ask_about_videos(previous=old)
        return True

    def _on_clips_toggled(self, checked: bool) -> None:
        config = self._hub.config
        if config is None or bool(getattr(config, "live_clips_with_photo", True)) == bool(checked):
            return
        if not self._hub.save(lambda cfg: replace(cfg, live_clips_with_photo=bool(checked))):
            self.reload()
            return
        self.ask_about_videos(previous=self.videos_folder() or None)

    def ask_about_videos(self, *, previous: str | None) -> None:
        """Ask the worker what the new setting would move; the answer opens the one-time offer."""
        from photoflow.gui.library_model import VideosRequest

        controller = getattr(self._hub, "_controller", None)
        config = self._hub.config
        if controller is None or config is None:
            return
        root = self.videos_folder() or None
        self._videos_question = (root, previous)
        request = VideosRequest(
            root=root, clips_with_photo=bool(getattr(config, "live_clips_with_photo", True)), previous_root=previous
        )
        controller.submit(Job(JobKind.VIDEOS_STATE, EVERY_SOURCE, videos=request))

    def _on_job_finished(self, result) -> None:
        from photoflow.gui import library_model
        from photoflow.gui.library_model import MOVE, VideosRequest, VideosResult
        from photoflow.gui.tabs import removed as removed_ui

        job = result.job
        if job.kind == JobKind.LAYOUT_STATE and isinstance(result.payload, library_model.LayoutResult):
            self._on_layout_plan(result)
            return
        if job.kind == JobKind.LAYOUT_ACTION:
            if isinstance(result.payload, library_model.LayoutResult):
                self._on_layout_done(result)
            else:
                self._layout_running = False
                self._show_status()
            return
        if job.kind == JobKind.VIDEOS_ACTION and isinstance(result.payload, VideosResult):
            words = library_model.videos_result_words(result.payload)
            if words and result.payload.action == MOVE:
                self._hub.say(words, bad=not result.ok, sticky=not result.ok)
            self._reload_videos()
            return
        if job.kind != JobKind.VIDEOS_STATE or self._videos_question is None or not isinstance(result.payload, VideosResult):
            return
        root, previous = self._videos_question
        if (job.videos.root or None) != root:
            return
        self._videos_question = None
        title, body, action = library_model.videos_offer(result.payload)
        if action is None:
            if result.payload.to_videos or result.payload.to_photos:
                self._hub.say(f"{title} {body}".replace("\n\n", " "), bad=True, sticky=True)
            return
        back = bool(result.payload.to_photos) and not result.payload.to_videos
        cancel = "Leave them there" if back else "Only new videos from now on"
        dialog = removed_ui.ConfirmDialog(title, body, action, cancel=cancel, safe=True, parent=self)
        if removed_ui.ask(dialog) != QDialog.DialogCode.Accepted:
            return
        controller = getattr(self._hub, "_controller", None)
        if controller is not None and controller.submit(
            Job(JobKind.VIDEOS_ACTION, EVERY_SOURCE, videos=VideosRequest(action=MOVE, previous_root=previous))
        ):
            self._hub.say("Moving your videos. You can keep using PhotoFlow.", transient=True)

    # -- folder layout and file names ---------------------------------------------

    def _saved_pair(self) -> tuple[str, str]:
        config = self._hub.config
        if config is None:
            return DEFAULT_FOLDER_LAYOUT, DEFAULT_NAME_FORMAT
        return getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT), config.name_format

    def _set_pair(self, layout: str, fmt: str) -> None:
        """Show a layout and a name format in the controls, saving nothing."""
        layouts = [value for _title, value in LAYOUT_PRESETS]
        presets = [value for _title, value in NAME_PRESETS]
        self._name_timer.stop()
        widgets = (self.layout_combo, self.layout_edit, self.name_combo, self.name_edit)
        for widget in widgets:
            widget.blockSignals(True)
        try:
            self.layout_combo.setCurrentIndex(layouts.index(layout) if layout in layouts else len(layouts))
            self.layout_edit.setText(show_layout(layout))
            self.name_combo.setCurrentIndex(presets.index(fmt) if fmt in presets else len(presets))
            self.name_edit.setText(fmt)
        finally:
            for widget in widgets:
                widget.blockSignals(False)
        self._changed(ask=False)

    def _set_name_format(self, fmt: str) -> None:
        self._set_pair(self._saved_pair()[0], fmt)

    def _show_custom(self) -> None:
        self.custom_area.setVisible(self.name_combo.currentIndex() == len(NAME_PRESETS))
        self.layout_custom.setVisible(self.layout_combo.currentIndex() == len(LAYOUT_PRESETS))

    def name_format(self) -> str:
        """The format the controls show: a preset's, or the custom text."""
        index = self.name_combo.currentIndex()
        if index < len(NAME_PRESETS):
            return NAME_PRESETS[index][1]
        return self.name_edit.text().strip()

    def folder_layout(self) -> str:
        """The layout the controls show, with `/` between levels: a preset's, or the custom text as typed."""
        index = self.layout_combo.currentIndex()
        if index < len(LAYOUT_PRESETS):
            return LAYOUT_PRESETS[index][1]
        return self.layout_edit.text().strip().replace("\\", "/")

    def _show_example(self, fmt: str | None = None) -> bool:
        """One real-looking path under what the controls show; False (with the reason shown) when it cannot be used."""
        from photoflow.place import local_moment

        fmt = self.name_format() if fmt is None else fmt
        layout = self.folder_layout()
        moment = local_moment("2025-07-04T14:32:09", None)
        ok = True
        name = ""
        try:
            validate_name_format(fmt)
        except NameFormatError as exc:
            self.names_row.set_sub(str(exc).capitalize() + ".", "bad")
            self.name_edit.setProperty("status", "bad")
            ok = False
        else:
            config = self._hub.config
            source = config.source_names()[0] if config is not None and config.source_names() else "iCloud"
            name = render_name(fmt, stem="IMG_4821", source=source, fingerprint="3fa91c2e", moment=moment)
            self.names_row.set_sub(f"Like {name}.heic")
            self.name_edit.setProperty("status", None)
        repolish(self.name_edit)
        try:
            validate_folder_layout(layout)
        except FolderLayoutError as exc:
            words = str(exc)
            self.layout_row.set_sub(words[:1].upper() + words[1:] + ".", "bad")
            self.layout_edit.setProperty("status", "bad")
            self.layout_caution.setVisible(False)
            ok = False
        else:
            folders = "\\".join(render_folder(layout, moment))
            self.layout_row.set_sub(f"Like {folders}\\{name or 'IMG_4821'}.heic")
            self.layout_edit.setProperty("status", None)
            caution = layout_caution(layout)
            self.layout_caution.setText((caution + " You can still use it.") if caution else "")
            self.layout_caution.setVisible(bool(caution))
        repolish(self.layout_edit)
        return ok

    def layout_pending(self) -> bool:
        """Whether the controls show a usable pair that is not the saved one."""
        return self._show_example() and (self.folder_layout(), self.name_format()) != self._saved_pair()

    def _changed(self, *, ask: bool = True) -> None:
        """The controls changed: the example, and whether there is a choice waiting to be applied."""
        self._show_custom()
        pending = self.layout_pending()
        self._layout_plan = None
        self._layout_question = None  # a review answers the choice it was asked about, never a later one
        self.pending_area.setVisible(pending and not self._layout_running)
        self.pending_words.setText("Not applied yet. " + library_model_words(None))
        if pending and ask:
            self._name_timer.start()
        else:
            self._name_timer.stop()

    def _on_layout_choice(self, index: int) -> None:
        if index < len(LAYOUT_PRESETS):
            self.layout_edit.blockSignals(True)
            self.layout_edit.setText(show_layout(LAYOUT_PRESETS[index][1]))
            self.layout_edit.blockSignals(False)
        else:
            self.layout_edit.setFocus()
        self._changed()

    def _on_name_choice(self, index: int) -> None:
        if index < len(NAME_PRESETS):
            self.name_edit.blockSignals(True)
            self.name_edit.setText(NAME_PRESETS[index][1])
            self.name_edit.blockSignals(False)
        else:
            self.name_edit.setFocus()
        self._changed()

    def _submit_layout(self, kind, request) -> bool:
        controller = getattr(self._hub, "_controller", None)
        if controller is None or self._hub.config is None:
            return False
        return bool(controller.submit(Job(kind, EVERY_SOURCE, layout=request)))

    def _ask_plan(self) -> None:
        """Ask the worker what the choice on show would move, for the line beside Review."""
        from photoflow.gui.library_model import LayoutRequest

        if self.layout_pending():
            self._submit_layout(
                JobKind.LAYOUT_STATE, LayoutRequest(folder_layout=self.folder_layout(), name_format=self.name_format())
            )

    def ask_layout_facts(self) -> None:
        """Ask the worker whether a reorganize is owed and which earlier layouts there are."""
        from photoflow.gui.library_model import LayoutRequest

        self._asked_facts = self._submit_layout(JobKind.LAYOUT_STATE, LayoutRequest())

    def showEvent(self, event) -> None:  # noqa: N802 (Qt's name)
        super().showEvent(event)
        if not self._asked_facts:
            self.ask_layout_facts()

    def discard_layout(self) -> None:
        """Back to the saved layout and file names. Nothing was changed, so nothing is undone."""
        self._set_pair(*self._saved_pair())

    def review_layout(self) -> bool:
        """The Review button: count what the choice would move, then ask (`_on_layout_plan`). Saves nothing itself."""
        from photoflow.gui.library_model import LayoutRequest

        if not self.layout_pending():
            return False
        self._name_timer.stop()
        self._layout_question = (self.folder_layout(), self.name_format())
        return self._submit_layout(
            JobKind.LAYOUT_STATE, LayoutRequest(folder_layout=self._layout_question[0], name_format=self._layout_question[1])
        )

    def commit_name_format(self) -> bool:
        """Kept for callers of the old name: a file name choice is reviewed like a layout, never saved on its own."""
        return self.review_layout()

    def _on_layout_plan(self, result) -> None:
        """The worker's count for a choice: the pending line, and the question when Review asked for it."""
        from photoflow.gui import library_model
        from photoflow.gui.tabs import removed as removed_ui

        plan = result.payload
        self._show_layout_facts(plan)
        pair = (plan.folder_layout, plan.name_format)
        if not plan.planned or pair != (self.folder_layout(), self.name_format()):
            return
        self._layout_plan = plan
        self.pending_words.setText("Not applied yet. " + library_model.layout_pending_words(plan))
        if self._layout_question != pair:
            return
        self._layout_question = None
        if not plan.available:
            self._hub.say("Your photos or videos folder can't be reached right now, so nothing was changed.", bad=True)
            return
        if plan.to_move:
            title, body, action = library_model.layout_confirmation(
                plan, synced=library_model.in_synced_folder(self._hub.folders().get("lib"))
            )
            dialog = removed_ui.ConfirmDialog(title, body, action, parent=self)
            if removed_ui.ask(dialog) != QDialog.DialogCode.Accepted:
                return
        self.apply_layout(*pair)

    def apply_layout(self, layout: str, fmt: str) -> bool:
        """Save the pair and start the reorganize. Only ever called with the owner's yes, or when nothing moves."""
        from photoflow.gui.library_model import APPLY, LayoutRequest

        if not self._hub.save(lambda cfg: replace(cfg, folder_layout=layout, name_format=fmt)):
            self.reload()
            return False
        if self._submit_layout(JobKind.LAYOUT_ACTION, LayoutRequest(action=APPLY)):
            self._hub.say("Reorganizing your folders. You can keep looking at your photos.", transient=True)
        else:
            self._hub.say("Saved. Your folders are reorganized the next time PhotoFlow gets photos.", sticky=True)
        return True

    def continue_layout(self) -> None:
        from photoflow.gui.library_model import APPLY, LayoutRequest

        self._submit_layout(JobKind.LAYOUT_ACTION, LayoutRequest(action=APPLY))

    def go_back_layout(self) -> None:
        """Paused: show the layout the reorganize was leaving, and review going back to it."""
        facts = self._layout_facts
        if facts is None or not facts.owed or not facts.owed_from[0]:
            return
        self._set_pair(*facts.owed_from)
        self.review_layout()

    def use_earlier(self, layout: str, fmt: str) -> None:
        self._set_pair(layout, fmt)
        self.review_layout()

    def _stop_layout(self) -> None:
        controller = getattr(self._hub, "_controller", None)
        engine = getattr(controller, "engine", None)
        if engine is not None and engine.request_stop():
            self.layout_status.setText("Stopping after the photo it is on…")
            self.layout_stop.setEnabled(False)

    def _on_job_started(self, job) -> None:
        if job.kind != JobKind.LAYOUT_ACTION:
            return
        self._layout_running = True
        self.layout_status.setText("Reorganizing your folders…")
        self._show_status()

    def _on_audit(self, event, fields) -> None:
        if event == "reorganize.progress" and self._layout_running:
            self.layout_status.setText(
                f"Reorganizing your folders: {int(fields.get('done', 0)):,} of {int(fields.get('planned', 0)):,} moved."
            )

    def _show_status(self) -> None:
        """The running or paused line and its buttons."""
        facts = self._layout_facts
        paused = not self._layout_running and facts is not None and facts.owed
        if paused:
            self.layout_status.setText(
                f"Reorganizing is paused. {facts.owed_moved:,} moved so far. "
                "Every photo is in the old folders or the new ones; nothing is lost."
            )
        self.status_area.setVisible(self._layout_running or paused)
        self.layout_stop.setVisible(self._layout_running)
        self.layout_stop.setEnabled(True)
        self.layout_continue.setVisible(paused)
        self.layout_back.setVisible(paused)
        self.pending_area.setVisible(self.layout_pending() and not self._layout_running)
        for widget in (self.layout_combo, self.layout_edit, self.name_combo, self.name_edit, *self.earlier_buttons):
            widget.setEnabled(self._hub.config is not None and not self._layout_running)

    def _show_layout_facts(self, facts) -> None:
        """What every layout answer carries: the reorganize still owed and the earlier layouts."""
        from photoflow.place import local_moment

        self._layout_facts = facts
        while self.earlier_layout.count():
            item = self.earlier_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.earlier_buttons = []
        moment = local_moment("2025-07-04T14:32:09", None)
        for layout, fmt, until in facts.earlier:
            button = _small_button("Use this again...")
            button.setAccessibleName(f"Use the layout {show_layout(layout)} again")
            button.clicked.connect(lambda _checked=False, a=layout, b=fmt: self.use_earlier(a, b))
            try:
                like = "\\".join(render_folder(layout, moment)) + "\\" + render_name(
                    fmt, stem="IMG_4821", source="iCloud", fingerprint="3fa91c2e", moment=moment
                ) + ".heic"
            except Exception:  # noqa: BLE001 - an old row is shown as written rather than not at all
                like = ""
            row = Row(
                f"Earlier: {show_layout(layout)} with {fmt}",
                (f"Like {like}. " if like else "") + f"Used until {until[:10]}.",
                button,
            )
            self.earlier_layout.addWidget(row)
            self.earlier_buttons.append(button)
        self.earlier_area.setVisible(bool(facts.earlier))
        self._show_status()

    def _on_layout_done(self, result) -> None:
        from photoflow.gui import library_model

        self._layout_running = False
        payload = result.payload
        self._hub.say(library_model.layout_result_words(payload), bad=not result.ok and not payload.stopped,
                      sticky=bool(payload.folders_left) or not result.ok)
        self._set_pair(*self._saved_pair())
        self._show_layout_facts(payload)


def library_model_words(plan) -> str:
    from photoflow.gui import library_model

    return library_model.layout_pending_words(plan)


class MoreCard(Card):
    """"More": the three rows that open Advanced, Help and About."""

    def __init__(self, hub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.advanced = NavRow("sliders", "Advanced", "Download speed, app files, time zone")
        self.help = NavRow("help", "Help", "Save a report to send for help")
        self.about = NavRow("info", "About PhotoFlow", f"Version {__version__}, licences")
        self.add(self.advanced)
        self.add(self.help)
        self.add(self.about)
        self.advanced.clicked.connect(lambda: hub.show_page("advanced"))
        self.help.clicked.connect(lambda: hub.show_page("help"))
        self.about.clicked.connect(lambda: hub.show_page("about"))


class AdvancedPage(_Subpage):
    """Everything an ordinary person never needs, in one list for the rare day someone helping does."""

    def __init__(self, hub, go, parent: QWidget | None = None) -> None:
        super().__init__("Advanced", "main", "Settings", go, parent)
        self._hub = hub

        # Downloading.
        self.speed = QComboBox()
        for text, workers in DOWNLOAD_SPEEDS:
            self.speed.addItem(text, workers)
        self.speed.setAccessibleName("Download speed")
        self.speed_row = Row("Download speed", "Normal is right for most connections. Fast can help on a quick one.", self.speed)
        self.stg_open = _small_button("Open")
        self.stg_change = _small_button("Change...")
        self.stg_row = Row("Waiting folder", "", self.stg_open, self.stg_change, elide=True)
        self.coverage = QComboBox()
        self.coverage.setAccessibleName("What the nightly check covers")
        self.coverage_row = Row("What the nightly check covers", "", self.coverage)
        top = Card()
        top.add(self.speed_row)
        top.add(self.stg_row)
        top.add(self.coverage_row)
        self.add(top)
        self.stg_row.setToolTip("Where new photos wait until they have a date. PhotoFlow chooses this for you.")

        # PhotoFlow's own files.
        self.add(section("Where PhotoFlow keeps its own files"))
        files = Card()
        self.cat_change = _small_button("Change...")
        self.cat_row = Row("Records", "", self.cat_change, elide=True)
        self.thm_change = _small_button("Change...")
        self.thm_row = Row("Thumbnails", "", self.thm_change, elide=True)
        self.log_change = _small_button("Change...")
        self.log_row = Row("Logs", "", self.log_change, elide=True)
        files.add(self.cat_row)
        files.add(self.thm_row)
        files.add(self.log_row)
        self.log_detail = QComboBox()
        for text, level in LOG_DETAILS:
            self.log_detail.addItem(text, level)
        self.log_detail.setAccessibleName("How much the log says")
        self.log_detail_row = Row(
            "How much the log says",
            "Normal leaves out the lines about photos where nothing changed. Choose Detailed when someone helping you needs every line.",
            self.log_detail,
        )
        files.add(self.log_detail_row)
        self.add(files)

        # Dates.
        self.add(section("Dates"))
        dates = Card()
        self.timezone = QComboBox()
        self.timezone.setMinimumWidth(220)
        self.timezone.setAccessibleName("Time zone")
        self.timezone_row = Row("Time zone", "Photo dates are read in this time zone.", self.timezone)
        self.agreement = QSpinBox()
        self.agreement.setRange(0, MAX_AGREEMENT_MINUTES)
        self.agreement.setSuffix(" minutes")
        self.agreement.setKeyboardTracking(False)
        self.agreement.setFixedWidth(130)
        self.agreement.setAccessibleName("Dates count as the same within")
        self.agreement_row = Row("Two dates are the same when within", "", self.agreement)
        dates.add(self.timezone_row)
        dates.add(self.agreement_row)
        self.add(dates)

        # AI.
        self.add(section("AI features"))
        ai = Card()
        self.ai_row = NavRow("sliders", "AI features", "Off")
        ai.add(self.ai_row)
        self.add(ai)
        self.layout_.addStretch(1)

        self.stg_open.clicked.connect(lambda: _open_folder(hub.folder("stg")))
        self.stg_change.clicked.connect(lambda: hub.choose_folder("stg"))
        self.cat_change.clicked.connect(lambda: hub.choose_folder("cat"))
        self.thm_change.clicked.connect(lambda: hub.choose_folder("thm"))
        self.log_change.clicked.connect(lambda: hub.choose_folder("log"))
        self.ai_row.clicked.connect(lambda: hub.show_page("ai"))
        self.speed.activated.connect(self._on_speed)
        self.log_detail.activated.connect(self._on_log_detail)
        self.coverage.activated.connect(self._on_coverage)
        self.timezone.activated.connect(self._on_timezone)
        self.agreement.valueChanged.connect(self._on_agreement)
        self.reload()

    # -- showing ----------------------------------------------------------------

    def reconfigure(self, config) -> None:
        self.reload()

    def reload(self) -> None:
        hub = self._hub
        config = hub.config
        folders = hub.folders()
        self.stg_row.sub.setText(folders["stg"])
        self.cat_row.sub.setText(folders["cat"])
        self.thm_row.sub.setText(folders["thm"])
        self.log_row.sub.setText(folders["log"])

        workers = config.download_workers if config is not None else 2
        with _blocked(self.speed):
            index = self.speed.findData(workers)
            self.speed.setCurrentIndex(index if index >= 0 else 1)

        level = config.audit_log_level if config is not None else LEVEL_NORMAL
        with _blocked(self.log_detail):
            index = self.log_detail.findData(level)
            self.log_detail.setCurrentIndex(max(index, 0))

        spec = config.period.default if config is not None else SCHEDULED_DEFAULT
        with _blocked(self.coverage):
            self.coverage.clear()
            for text, value in COVERAGE:
                self.coverage.addItem(text, value)
            index = next((i for i, (_t, value) in enumerate(COVERAGE) if value == spec), -1)
            if index < 0:
                self.coverage.addItem(_custom_words(spec).capitalize(), spec)
                index = len(COVERAGE)
            self.coverage.setCurrentIndex(index)

        system_tz = system_timezone_name()
        zone = (config.period.timezone if config is not None and config.period.timezone else system_tz)
        zones = available_timezones()
        for extra in (system_tz, zone):
            if extra not in zones:
                zones.append(extra)
        with _blocked(self.timezone):
            self.timezone.clear()
            for name in sorted(zones):
                self.timezone.addItem(f"{name} (this computer)" if name == system_tz else name, name)
            self.timezone.setCurrentIndex(self.timezone.findData(zone))

        tolerance = round(config.dates.tolerance.total_seconds() / 60) if config is not None and config.dates else 2
        with _blocked(self.agreement):
            self.agreement.setValue(tolerance)

        self.set_ai_state(bool(config is not None and config.ai.enabled))
        for widget in (self.speed, self.coverage, self.timezone, self.agreement, self.log_detail):
            widget.setEnabled(config is not None)

    def set_ai_state(self, enabled: bool) -> None:
        self.ai_row.sub.setText("On" if enabled else "Off")

    # -- changing ----------------------------------------------------------------

    def _on_speed(self, _index: int) -> None:
        workers = self.speed.currentData()
        config = self._hub.config
        if config is None or workers == config.download_workers:
            return
        if not self._hub.save(lambda cfg: replace(cfg, download_workers=workers)):
            self.reload()

    def _on_log_detail(self, _index: int) -> None:
        level = self.log_detail.currentData()
        config = self._hub.config
        if config is None or level == config.audit_log_level:
            return
        if not self._hub.save(lambda cfg: replace(cfg, audit_log_level=level)):
            self.reload()

    def _on_coverage(self, _index: int) -> None:
        spec = self.coverage.currentData()
        config = self._hub.config
        if config is None or spec == config.period.default:
            return
        if not self._hub.save(lambda cfg: replace(cfg, period=replace(cfg.period, default=spec))):
            self.reload()

    def _on_timezone(self, _index: int) -> None:
        zone = self.timezone.currentData()
        config = self._hub.config
        if config is None or not zone or zone == config.period.timezone:
            return
        if not self._hub.save(lambda cfg: replace(cfg, period=replace(cfg.period, timezone=zone))):
            self.reload()

    def _on_agreement(self, minutes: int) -> None:
        config = self._hub.config
        if config is None or not 0 <= minutes <= MAX_AGREEMENT_MINUTES:
            return
        current = round(config.dates.tolerance.total_seconds() / 60) if config.dates else 2
        if minutes == current:
            return
        if not self._hub.save(lambda cfg: replace(cfg, dates=replace(cfg.dates, tolerance=timedelta(minutes=minutes)))):
            self.reload()


class HelpPage(_Subpage):
    """Two things: a report to send to whoever is helping, and the folder the log lives in."""

    def __init__(self, hub, go, parent: QWidget | None = None) -> None:
        super().__init__("Help", "main", "Settings", go, parent)
        self._hub = hub
        card = Card()
        self.save_button = QPushButton("Save a report...")
        self.save_row = Row(
            "Save a report to send for help",
            "A file with the log and the facts a helper needs. It never holds passwords, codes or sign-in details.",
            self.save_button,
        )
        self.open_button = QPushButton("Open")
        self.log_row = Row("Open the log folder", "Where PhotoFlow writes down what it does.", self.open_button)
        card.add(self.save_row)
        card.add(self.log_row)
        self.add(card)
        self.result = muted("", size=12)
        self.result.setVisible(False)
        self.add(self.result)
        self.layout_.addStretch(1)
        self.save_button.clicked.connect(self.save_report)
        self.open_button.clicked.connect(self.open_log_folder)

    def reconfigure(self, config) -> None:
        self.save_button.setEnabled(True)
        self.open_button.setEnabled(config is not None)

    def report_text(self) -> str:
        """The report as it would be saved."""
        window = self._hub.main_window
        home = getattr(window, "home", None)
        activity = list(getattr(home, "log_lines", ())) if home is not None else []
        installed = None
        if self._hub.config is not None:
            installed = read_installed_task(self._hub.config.audit_log_dir) is not None
        return build_report(
            self._hub.config, version=__version__, now=datetime.now(), nightly=installed, activity=activity,
        )

    def _choose_path(self) -> str:
        suggested = Path.home() / f"PhotoFlow help report {datetime.now():%Y-%m-%d}.txt"
        chosen, _ = QFileDialog.getSaveFileName(self, "Save a report", str(suggested), "Text files (*.txt)")
        return chosen

    def save_report(self) -> bool:
        chosen = self._choose_path()
        if not chosen:
            return False
        try:
            Path(chosen).write_text(self.report_text(), encoding="utf-8")
        except OSError as exc:
            self._show(f"The report could not be saved: {exc.strerror or exc}", bad=True)
            return False
        self._show("Saved. Send that file to whoever is helping you.")
        return True

    def open_log_folder(self) -> None:
        config = self._hub.config
        if config is not None:
            _open_folder(str(config.audit_log_dir))

    def _show(self, text: str, *, bad: bool = False) -> None:
        self.result.setText(text)
        self.result.setProperty("lattice", "hint" if bad else "muted")
        self.result.setProperty("status", "bad" if bad else None)
        repolish(self.result)
        self.result.setVisible(True)


class AboutPage(_Subpage):
    """The version, the update link, and the licences of the software PhotoFlow is built on."""

    def __init__(self, hub, go, parent: QWidget | None = None) -> None:
        super().__init__("About PhotoFlow", "main", "Settings", go, parent)
        card = Card()
        self.version_label = QLabel(f"PhotoFlow {__version__}")
        self.version_label.setOpenExternalLinks(False)
        self.version_label.linkActivated.connect(lambda _link: QDesktopServices.openUrl(QUrl(releases.RELEASE_PAGE)))
        self.version_label.setStyleSheet("font-size: 13px; font-weight: 600;")
        row = Row("Version", "")
        row.controls.addWidget(self.version_label)
        card.add(row)
        self.add(card)
        self.licenses = LicensesTab()
        self.licenses.layout().setContentsMargins(0, 0, 0, 0)
        self.licenses.setMinimumHeight(260)
        self.add(self.licenses)
        self.layout_.addStretch(1)

    def show_update(self, tag: str) -> None:
        version = tag.removeprefix("v")
        self.version_label.setTextFormat(Qt.TextFormat.RichText)
        self.version_label.setText(f'PhotoFlow {__version__} · <a href="{releases.RELEASE_PAGE}">{version} available</a>')


class AiPage(_Subpage):
    """The AI features page, with a way back to Advanced."""

    def __init__(self, hub, go, controller, config, context, parent: QWidget | None = None) -> None:
        super().__init__("AI features", "advanced", "Advanced", go, parent)
        from photoflow.gui.tabs.providers import ProvidersTab

        self.tab = ProvidersTab(controller, config, context)
        # The page's own heading and margins are replaced by this page's.
        for heading in self.tab.findChildren(QLabel):
            if heading.text() == "<h2>AI</h2>":
                heading.hide()
        self.tab.layout().setContentsMargins(0, 0, 0, 0)
        for scroll in self.tab.findChildren(QScrollArea):
            scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.add(self.tab)
        self.layout_.setStretchFactor(self.tab, 1)


class _blocked:
    """`with _blocked(widget):` keeps a control's signals quiet while it is refilled."""

    def __init__(self, widget: QWidget) -> None:
        self._widget = widget
        self._was = False

    def __enter__(self) -> None:
        self._was = self._widget.blockSignals(True)

    def __exit__(self, *_exc) -> None:
        self._widget.blockSignals(self._was)


class SettingsPage(QWidget):
    """The Settings window: one page of five groups, the pages behind it, and the one way a change is saved."""

    def __init__(self, controller, config, context=None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._config: Config | None = config
        self.context = context or LaunchContext(config_path=default_config_path())
        self.main_window = None
        self._pending = _default_folders()
        self._say_generation = 0
        self._sticky: str | None = None
        self._wide: bool | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(34, 28, 34, 28)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack)

        # -- Settings itself
        self.main = QWidget()
        main = QVBoxLayout(self.main)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(10)
        self.title = QLabel("Settings")
        self.title.setStyleSheet("font-size: 24px; font-weight: 650;")
        main.addWidget(self.title)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setProperty("lattice", "muted")
        self.status.hide()
        main.addWidget(self.status)
        self.banner = SetupBanner(self)
        main.addWidget(self.banner)

        self.people = SourcesTab(controller, config)
        self.places = PlacesCard(self)
        self.night = NightCard(self)
        self.book_year = BookYearCard(self)
        self.more = MoreCard(self)
        self.blocks = {
            "people": self._block("Whose photos", self.people),
            "places": self._block("Where photos go", self.places),
            "night": self._block("New photos", self.night),
            "book_year": self._block("Photo books", self.book_year),
            "more": self._block("More", self.more),
        }
        self.columns = QHBoxLayout()
        self.columns.setSpacing(24)
        self.left = QVBoxLayout()
        self.left.setSpacing(18)
        self.right = QVBoxLayout()
        self.right.setSpacing(18)
        self.columns.addLayout(self.left, 1)
        self.columns.addLayout(self.right, 0)
        main.addSpacing(8)
        main.addLayout(self.columns)
        main.addStretch(1)
        self.stack.addWidget(self.main)

        # -- Behind it
        self.advanced = AdvancedPage(self, self.show_page)
        self.help = HelpPage(self, self.show_page)
        self.about = AboutPage(self, self.show_page)
        self.ai = AiPage(self, self.show_page, controller, config, self.context)
        self.providers = self.ai.tab
        self.pages = {"main": self.main, "advanced": self.advanced, "help": self.help, "about": self.about, "ai": self.ai}
        for key in ("advanced", "help", "about", "ai"):
            self.stack.addWidget(self.pages[key])
        self.providers.enabled_changed.connect(self.advanced.set_ai_state)

        self.licenses = self.about.licenses
        self._relayout()
        self.reconfigure(config)

    # -- the page ---------------------------------------------------------------

    def _block(self, heading: str, card: QWidget) -> QWidget:
        block = QWidget()
        layout = QVBoxLayout(block)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(section(heading))
        layout.addWidget(card)
        return block

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout()

    def _relayout(self) -> None:
        """Two columns when the page is wide enough for them, one when it is not."""
        wide = self.width() >= WIDE_AT
        if wide == self._wide:
            return
        self._wide = wide
        # `removeWidget` and not `takeAt`: it deletes the layout's item for the block, so the item made
        # below is the one the block tells when its size changes. A taken item left alive keeps that role,
        # and a card that grows later (rows that appear) is then never given the room.
        for column in (self.left, self.right):
            for block in self.blocks.values():
                column.removeWidget(block)
            while column.count():
                column.takeAt(0)
        b = self.blocks
        left = ("people", "places") if wide else ("people", "places", "night", "book_year", "more")
        right = ("night", "book_year", "more") if wide else ()
        for key in left:
            self.left.addWidget(b[key])
        for key in right:
            self.right.addWidget(b[key])
        self.left.addStretch(1)
        self.right.addStretch(1)
        for key, block in b.items():
            if key in right:
                block.setFixedWidth(RIGHT_COLUMN)
            else:
                block.setMinimumWidth(0)
                block.setMaximumWidth(16777215)

    def show_page(self, name: str) -> None:
        if name not in self.pages:
            name = "main"
        self.stack.setCurrentWidget(self.pages[name])
        if name == "ai" and getattr(self.main_window, "_refresh_on_navigation", False):
            self.providers.request_refresh()

    def request_refresh(self) -> None:
        """The window navigated here: re-read what the page shows from outside the settings file."""
        self.night.reload()
        self.book_year.reload()
        self.people.request_refresh()
        if self.current_page() == "ai":
            self.providers.request_refresh()

    def current_page(self) -> str:
        current = self.stack.currentWidget()
        return next((key for key, page in self.pages.items() if page is current), "main")

    # -- what the cards ask of the page -------------------------------------------

    @property
    def config(self) -> Config | None:
        return self._config

    def set_main_window(self, window) -> None:
        self.main_window = window
        self.people.set_main_window(window)

    def config_path(self) -> Path:
        path = getattr(self.context, "config_path", None)
        if path is None and self.main_window is not None:
            path = getattr(self.main_window.context, "config_path", None)
        return Path(path) if path is not None else default_config_path()

    def log(self, line: str) -> None:
        home = getattr(self.main_window, "home", None)
        if home is not None and hasattr(home, "log"):
            home.log(line)

    def say(self, text: str, *, bad: bool = False, detail: str = "", transient: bool = False, sticky: bool = False) -> None:
        """One quiet line under the title: what was saved, or why something was not. Gone when there is nothing to say."""
        self._say_generation += 1
        generation = self._say_generation
        if sticky:
            self._sticky = text
        elif not transient and not bad:
            self._sticky = None
        self.status.setText(text)
        self.status.setToolTip(detail)
        self.status.setProperty("lattice", "hint" if bad else "muted")
        self.status.setProperty("status", "bad" if bad else None)
        repolish(self.status)
        self.status.setVisible(bool(text))
        if transient:
            QTimer.singleShot(2500, self, lambda: self._clear_say(generation))  # tied to the page, so it dies with it

    def _clear_say(self, generation: int) -> None:
        if generation == self._say_generation:
            if self._sticky:
                self.say(self._sticky)
            else:
                self.status.setVisible(False)

    def context_error(self, error: str | None) -> None:
        self.context = replace(self.context, error=error)

    def adopt(self, saved: Config) -> None:
        """A new config is in force: hand it to the whole window, or to this page when there is no window."""
        if self.main_window is not None:
            self.main_window.reconfigure(saved)
        else:
            self.reconfigure(saved)

    # -- saving -------------------------------------------------------------------

    def _is_busy(self) -> bool:
        return self._controller is not None and bool(getattr(self._controller, "writing", False))

    def _busy_words(self) -> str:
        """Why a change here was not saved: what is going on, in a person's words, when the engine can say."""
        doing = collisions.doing(self._controller)
        return f"{doing} right now. Try that again in a moment." if doing else BUSY

    def guarded(self, work, *, switching: bool = False) -> bool:
        """Run `work` (which returns True when it saved) while no job can start and, for a records move, none is reading."""
        engine = getattr(self._controller, "engine", None)
        lock = getattr(engine, "settings_lock", None)
        if lock is not None and not lock.acquire(blocking=False):
            self.say(engine.catalog_switch_wait() if switching and engine is not None else self._busy_words(), bad=True)
            return False
        reserved = False
        old_catalog = self._config.catalog_path if self._config is not None else None
        try:
            if switching and engine is not None:
                reserved = engine.begin_catalog_switch()
                if not reserved:
                    self.say(engine.catalog_switch_wait(), bad=True)
                    return False
            if self._is_busy():
                self.say(self._busy_words(), bad=True)
                return False
            return bool(work())
        finally:
            if reserved:
                engine.end_catalog_switch()
                window = self.main_window
                if window is not None and window.config is not None and window.config.catalog_path != old_catalog:
                    window.refresh_after_catalog_switch()
            if lock is not None:
                lock.release()

    def save(self, change, *, switching: bool = False) -> bool:
        """Make `change(config)` the new settings. False, with the reason on the page, when it could not be."""
        if self._config is None:
            return False
        return self.guarded(lambda: self.commit(change(self._config)), switching=switching)

    def commit(self, new_config: Config) -> bool:
        """Write `new_config` and adopt it. The caller holds the settings lock."""
        try:
            saved = write_config_file(self.config_path(), new_config)
        except ConfigError as exc:
            self.say(f"Not saved. {plain_config_error(exc)}", bad=True, detail=str(exc))
            return False
        self.adopt(saved)
        self.say("Saved.", transient=True)
        return True

    def reconfigure(self, config: Config | None) -> None:
        """Show the settings now in force on every control."""
        self._config = config
        if config is not None:
            self._pending = folder_values(config)
        self.banner.refresh()
        if config is not None:
            self.people.reconfigure(config)
        for part in (self.places, self.night, self.book_year, self.advanced, self.help):
            part.reconfigure(config)
        self.providers.reconfigure(config)

    # -- folders ------------------------------------------------------------------

    def folders(self) -> dict[str, str]:
        return folder_values(self._config) if self._config is not None else dict(self._pending)

    def folder(self, key: str) -> str:
        return self.folders()[key]

    def pending_folders(self) -> dict[str, str]:
        return dict(self._pending)

    def pending_problem(self) -> str | None:
        """Why the folders chosen for a first setup cannot be used, or None."""
        folders = self._pending
        for key in ("lib", "stg", "exp", "thm"):
            others = {FOLDER_RULE_NAMES[k]: folders[k] for k in ("lib", "stg", "exp", "thm") if k != key}
            error = validate_path(FOLDER_RULE_NAMES[key], folders[key], others, FOLDER_LABELS)
            if error:
                return error
        return None

    def folder_error(self, key: str, value: str) -> str | None:
        """Why `value` cannot be the folder `key`, in plain words, or None."""
        values = self.folders()
        rule = FOLDER_RULE_NAMES[key]
        if key == "cat":
            if not value.strip():
                return "PhotoFlow's records need a file name."
            if not value.endswith((".sqlite", ".db")):
                return "PhotoFlow's records file must end in .sqlite or .db."
            return validate_path(rule, str(Path(value).parent), {}, FOLDER_LABELS)
        if key == "log":
            return validate_path(rule, value, {}, FOLDER_LABELS)
        others = {FOLDER_RULE_NAMES[k]: values[k] for k in ("lib", "stg", "exp", "thm") if k != key}
        return validate_path(rule, value, others, FOLDER_LABELS)

    def _pick_folder(self, key: str) -> str:
        """Ask for a folder, or for the records file. Empty when the person cancels."""
        current = self.folder(key).strip() or str(Path.home())
        if key == "cat":
            chosen, _ = QFileDialog.getSaveFileName(
                self, "Choose where PhotoFlow keeps its records", current,
                "PhotoFlow records (*.sqlite *.db);;All files (*)",
                options=QFileDialog.Option.DontConfirmOverwrite,
            )
            return chosen
        names = {"lib": "your photos", "exp": "the photo book copies", "stg": "the waiting folder", "thm": "thumbnails", "log": "logs"}
        return QFileDialog.getExistingDirectory(self, f"Choose a folder for {names[key]}", current)

    def choose_folder(self, key: str) -> bool:
        """The Change... button: ask where, then `set_folder`."""
        chosen = self._pick_folder(key)
        return bool(chosen) and self.set_folder(key, chosen)

    def set_folder(self, key: str, value: str) -> bool:
        """Use `value` for the folder `key`: checked, previewed where it is risky, then saved. False when not."""
        value = value.strip()
        if value == self.folder(key):
            return False
        error = self.folder_error(key, value)
        if error:
            self.say(error, bad=True)
            return False
        if self._config is None:
            self._pending[key] = value
            self.say("")
            self.places.reload()
            self.advanced.reload()
            return True
        return self.save_folder(key, value)

    def save_folder(self, key: str, value: str) -> bool:
        config = self._config
        assert config is not None
        field = {
            "lib": "library_root", "stg": "staging_root", "exp": "export_root",
            "cat": "catalog_path", "thm": "thumbnails_root", "log": "audit_log_dir",
        }[key]
        copied: list[Path] = []

        def work() -> bool:
            cfg = self._config
            if cfg is None:
                return False
            if key == "lib" and Path(value) != cfg.library_root:
                old = cfg.library_root
                if old.exists() and any(old.iterdir()):
                    dialog = MoveLibraryDialog(str(old), value, self)
                    if dialog.exec() != QDialog.DialogCode.Accepted:
                        return False
                    if self._is_busy():
                        self.say(self._busy_words(), bad=True)
                        return False
            if key == "cat" and not self._confirm_records(cfg, Path(value), copied):
                return False
            if key == "stg" and not self._confirm_waiting(cfg, value):
                return False
            if self._is_busy():
                self._undo_copy(copied)
                self.say(self._busy_words(), bad=True)
                return False
            changes = {field: Path(value)}
            shown = folder_values(cfg)
            if key == "stg":
                changes["export_root"] = Path(shown["exp"])
            if key == "cat":
                changes["thumbnails_root"] = Path(shown["thm"])
            saved = self.commit(replace(cfg, **changes))
            if not saved:
                self._undo_copy(copied)
            return saved

        ok = self.guarded(work, switching=key == "cat")
        if not ok:
            self.places.reload()
            self.advanced.reload()
        return ok

    @staticmethod
    def _undo_copy(copied: list[Path]) -> None:
        while copied:
            copied.pop().unlink(missing_ok=True)

    def _confirm_records(self, cfg: Config, new: Path, copied: list[Path]) -> bool:
        """Moving PhotoFlow's records: use the file there, or copy the current one, never start empty."""
        old = cfg.catalog_path
        if new.exists():
            text = (
                f"PhotoFlow will use the records already at:\n\n  {new}\n\n"
                "They remember every photo, so what PhotoFlow knows about your photos now comes from that file. "
                f"The records at {old} are left as they are."
            )
        elif old.exists():
            text = (
                f"There are no records at:\n\n  {new}\n\n"
                "PhotoFlow will not start empty ones: it would forget every photo it already has and could get and "
                f"file them again.\n\nCopy the current records ({old}) there and use the copy?"
            )
        else:
            return True
        if not _confirm(self, "Move PhotoFlow's records", text, "Use them" if new.exists() else "Copy and use", "Cancel"):
            return False
        if self._is_busy():
            self.say(self._busy_words(), bad=True)
            return False
        if not new.exists():
            try:
                new.parent.mkdir(parents=True, exist_ok=True)
                # the documented contract: fold the write-ahead log into the records file first, so the
                # file left behind at the old place is whole too. The copy itself is made
                # by SQLite, which reads through the log either way.
                checkpoint_file(old)
                source = sqlite3.connect(old)
                try:
                    target = sqlite3.connect(new)
                    try:
                        source.backup(target)
                    finally:
                        target.close()
                finally:
                    source.close()
            except (OSError, sqlite3.Error) as exc:
                new.unlink(missing_ok=True)
                self.say(f"Not saved: the records could not be copied: {exc}", bad=True)
                return False
            copied.append(new)
        return True

    def _confirm_waiting(self, cfg: Config, new: str) -> bool:
        """Moving the waiting folder: say that photos still waiting in the old one are not moved."""
        old = cfg.staging_root
        if not (old.exists() and any(old.iterdir())):
            return True
        text = (
            f"New photos will wait in:\n\n  {new}\n\n"
            f"Photos still waiting in the old folder stay at:\n\n  {old}\n\n"
            "PhotoFlow will not move them."
        )
        return _confirm(self, "Change the waiting folder", text, "Use this folder", "Cancel")
