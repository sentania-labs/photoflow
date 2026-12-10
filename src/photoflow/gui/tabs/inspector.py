"""The inspector pane: one file's catalog facts beside the grid, and the two review actions.

Roadmap slice 10, steering spec section 6.2 ("metadata inspection"). The
pane renders `photoflow.inspector.InspectorFacts` (read by the engine's
`inspect` job on the worker, never on the UI thread) as labelled lines,
then the audit lines for the file newest first. A held file shows the
same two actions the Dashboard's Needs Review table offers, through the
same `NeedsReviewModel` and the same engine jobs, so the window and the
console disagree about nothing. A placed file (slice 12) shows the
correction block: Correct date (type one, or accept another candidate)
and, once corrected, Undo correction, through `CorrectionModel` and the
same engine. Every file that is not a video (slice 13) shows its kind
block: the kind `photoflow classify` gave with the evidence, the owner's
word when there is one, and a choice and a button to set or withdraw that
word, through `KindModel` and the same engine. Nothing here writes to a
photo file: the pane reads a value and queues jobs.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo
import contextlib
from pathlib import PurePath

from photoflow.dashboard import format_bytes

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QToolButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from photoflow.classify import ClassifyError
from photoflow.consolidate import ConsolidateError
from photoflow.gui.consolidation_model import ConsolidationModel
from photoflow.gui.correction_model import CorrectionModel
from photoflow.gui.engine import JobKind
from photoflow.gui.kind_model import KindModel
from photoflow.gui.names import person_name
from photoflow.gui.review_model import NeedsReviewModel
from photoflow.browser import chosen_moment, friendly_date
from photoflow.inspector import InspectorFacts
from photoflow.place import year_month
from photoflow.review import ReviewError

__all__ = ["InspectorPane", "PANE_WIDTH"]

PANE_WIDTH = 360
MUTED = "#666666"
REVIEW_COLOR = "#9a6700"
#: The correction block's colour: an owner's deliberate change, not a problem.
CORRECTION_COLOR = "#1f5fbf"
#: The kind block's colour (slice 13): the teal of the grid's kind marks.
KIND_COLOR = "#0b7285"
#: The consolidation block's colour (slice 15): the grey of the set-aside mark.
CONSOLIDATION_COLOR = "#5c5c5c"
ERROR_COLOR = "#b3261e"


def _day(value: str, timezone: str) -> str:
    moment = chosen_moment(value, timezone)
    return moment.date().isoformat() if moment else "Date unknown"


def _friendly_date_source(source: str | None) -> str:
    mapping = {
        "exif": "Date taken from the photo itself",
        "quicktime": "Date taken from the video itself",
        "icloud_asset_date": "Date taken from iCloud",
        "filesystem": "Date taken from file timestamp",
        "filename": "Date taken from filename",
        "owner": "Date chosen by you",
    }
    if source in mapping:
        return mapping[source]
    if source:
        return f"Date taken from {source}"
    return "Date taken from recorded metadata"


class InspectorPane(QFrame):
    """The pane. `show_facts` renders a value; the actions queue through `model`."""

    export_requested = Signal(bool)
    add_album_requested = Signal()
    name_people_requested = Signal()

    def __init__(self, submit, parent=None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumWidth(200)
        self.setMaximumWidth(500)
        self._event_submit = submit
        self._word_undo_token = None
        self.model = NeedsReviewModel(submit)
        self.corrections = CorrectionModel(submit)
        self.consolidations = ConsolidationModel(submit)
        self.kinds = KindModel(submit)
        self.facts: InspectorFacts | None = None
        self.file_id: int | None = None

        layout = QVBoxLayout(self)
        self.title = QLabel("<b>Photo</b>")
        layout.addWidget(self.title)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget()
        inner = QVBoxLayout(host)
        self.picture = QLabel()
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.picture.setMinimumHeight(120)
        inner.addWidget(self.picture)
        self.overview = QLabel("Select a photo to see its details.")
        self.overview.setWordWrap(True)
        inner.addWidget(self.overview)
        self.words_host = QWidget()
        self.words_layout = QVBoxLayout(self.words_host)
        inner.addWidget(self.words_host)
        self.word_message = QLabel("")
        self.word_message.setWordWrap(True)
        inner.addWidget(self.word_message)
        self.word_undo = QPushButton("Undo word removal")
        self.word_undo.hide()
        self.word_undo.clicked.connect(self._undo_word)
        inner.addWidget(self.word_undo)

        self.facts_host = QWidget()
        facts_layout = QVBoxLayout(self.facts_host)
        facts_layout.setContentsMargins(0, 0, 0, 0)
        facts_layout.setSpacing(6)

        row_taken = QVBoxLayout()
        row_taken.setContentsMargins(0, 0, 0, 0)
        row_taken.setSpacing(2)
        self.fact_taken = QLabel("")
        self.fact_taken.setWordWrap(True)
        self.set_date_btn = QPushButton("Set date")
        self.set_date_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.set_date_btn.clicked.connect(lambda: self.date_toggle.setChecked(not self.date_toggle.isChecked()))
        row_taken.addWidget(self.fact_taken)
        row_taken.addWidget(self.set_date_btn)
        facts_layout.addLayout(row_taken)

        row_where = QVBoxLayout()
        row_where.setContentsMargins(0, 0, 0, 0)
        row_where.setSpacing(2)
        self.fact_where = QLabel("")
        self.fact_where.setWordWrap(True)
        self.folder_button = QPushButton("Show in folder")
        self.folder_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.folder_button.clicked.connect(self._open_folder)
        row_where.addWidget(self.fact_where)
        row_where.addWidget(self.folder_button)
        facts_layout.addLayout(row_where)

        self.fact_from = QLabel("")
        self.fact_from.setWordWrap(True)
        facts_layout.addWidget(self.fact_from)

        row_kind = QVBoxLayout()
        row_kind.setContentsMargins(0, 0, 0, 0)
        row_kind.setSpacing(2)
        self.fact_kind = QLabel("")
        self.fact_kind.setWordWrap(True)
        self.change_kind_btn = QPushButton("Change")
        self.change_kind_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.change_kind_btn.clicked.connect(lambda: self.kind_toggle.setChecked(not self.kind_toggle.isChecked()))
        kind_box = row_kind
        kind_box.addWidget(self.fact_kind)
        kind_box.addWidget(self.change_kind_btn)
        facts_layout.addLayout(kind_box)

        self.fact_icloud = QLabel("")
        self.fact_icloud.setWordWrap(True)
        facts_layout.addWidget(self.fact_icloud)

        self.fact_local = QLabel("")
        self.fact_local.setWordWrap(True)
        self.fact_local.hide()
        facts_layout.addWidget(self.fact_local)

        row_albums = QVBoxLayout()
        row_albums.setContentsMargins(0, 0, 0, 0)
        row_albums.setSpacing(2)
        self.fact_albums = QLabel("")
        self.fact_albums.setWordWrap(True)
        self.add_album_btn = QPushButton("Add to album")
        self.add_album_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.add_album_btn.clicked.connect(self.add_album_requested.emit)
        row_albums.addWidget(self.fact_albums)
        row_albums.addWidget(self.add_album_btn)
        facts_layout.addLayout(row_albums)

        row_people = QVBoxLayout()
        row_people.setContentsMargins(0, 0, 0, 0)
        row_people.setSpacing(2)
        self.fact_people = QLabel("")
        self.fact_people.setWordWrap(True)
        self.name_people_btn = QPushButton("Name")
        self.name_people_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.name_people_btn.clicked.connect(self.name_people_requested.emit)
        row_people.addWidget(self.fact_people)
        row_people.addWidget(self.name_people_btn)
        facts_layout.addLayout(row_people)

        self.fact_excluded = QLabel("Left out of photo books")
        self.fact_excluded.setStyleSheet(f"color: {MUTED}; font-weight: bold;")
        self.fact_excluded.setWordWrap(True)
        self.fact_excluded.hide()
        facts_layout.addWidget(self.fact_excluded)

        self.facts_host.hide()
        inner.addWidget(self.facts_host)

        self.acts_widget = QWidget()
        acts_layout = QVBoxLayout(self.acts_widget)
        acts_layout.setContentsMargins(0, 0, 0, 0)
        acts_layout.setSpacing(4)
        self.open_button = QPushButton("Open")
        self.open_button.clicked.connect(self._open_photo)
        acts_layout.addWidget(self.open_button)
        self.exclude_button = QPushButton("Leave out of photo books")
        self.exclude_button.clicked.connect(lambda: self.export_requested.emit(True))
        acts_layout.addWidget(self.exclude_button)
        self.include_button = QPushButton("Include in photo books")
        self.include_button.clicked.connect(lambda: self.export_requested.emit(False))
        acts_layout.addWidget(self.include_button)
        self.acts_widget.hide()
        inner.addWidget(self.acts_widget)

        self.details_button = QToolButton()
        self.details_button.setText("Details")
        self.details_button.setCheckable(True)
        self.details_button.hide()
        inner.addWidget(self.details_button)
        self.body = QLabel("Select a photo to see its details.")
        self.body.setWordWrap(True)
        self.body.setTextFormat(Qt.TextFormat.RichText)
        self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.body.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        inner.addWidget(self.body)
        self.body.hide()
        self.details_button.toggled.connect(self.body.setVisible)
        self.details_button.toggled.connect(lambda visible: self.audit_heading.setVisible(visible and bool(self.audit.text())))
        self.details_button.toggled.connect(lambda visible: self.audit.setVisible(visible))
        self.details_button.toggled.connect(lambda _visible: self._sync_audit_folder_button())
        self.audit_heading = QLabel("<b>What PhotoFlow did</b>")
        self.audit_heading.setVisible(False)
        inner.addWidget(self.audit_heading)
        self.audit = QLabel("")
        self.audit.setWordWrap(True)
        self.audit.setTextFormat(Qt.TextFormat.RichText)
        self.audit.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.audit.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.audit.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        inner.addWidget(self.audit)
        self.audit.hide()
        self.audit_folder_button = QPushButton("Open the folder")
        self.audit_folder_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.audit_folder_button.clicked.connect(self._open_audit_folder)
        self.audit_folder_button.hide()
        inner.addWidget(self.audit_folder_button)
        scroll.setWidget(host)
        self.scroll = scroll
        self.content = host
        layout.addWidget(scroll, stretch=1)

        self.date_toggle = QToolButton()
        self.date_toggle.setText("Set date…")
        self.date_toggle.setCheckable(True)
        self.date_toggle.hide()
        inner.addWidget(self.date_toggle)
        self.date_toggle.toggled.connect(self._toggle_date)

        # The Needs Review actions, shown only for a held file.
        self.actions = QWidget()
        actions = QVBoxLayout(self.actions)
        actions.setContentsMargins(0, 0, 0, 0)
        self.actions_heading = QLabel("<b>Needs a date</b>")
        self.actions_heading.setStyleSheet(f"color: {REVIEW_COLOR};")
        actions.addWidget(self.actions_heading)
        accept_row = QVBoxLayout()
        self.candidates = QComboBox()
        accept_row.addWidget(self.candidates, stretch=1)
        self.accept_button = QPushButton("Use this date")
        self.accept_button.clicked.connect(self._on_accept)
        accept_row.addWidget(self.accept_button)
        actions.addLayout(accept_row)
        set_row = QVBoxLayout()
        self.date = QLineEdit()
        self.date.setPlaceholderText("2025-04-12 or 2025-04-12T14:03")
        set_row.addWidget(self.date, stretch=1)
        self.set_button = QPushButton("Set date")
        self.set_button.clicked.connect(self._on_set)
        set_row.addWidget(self.set_button)
        actions.addLayout(set_row)
        self.actions.setVisible(False)
        inner.addWidget(self.actions)

        # The correction actions (slice 12), shown only for a placed file.
        self.correction = QWidget()
        correction = QVBoxLayout(self.correction)
        correction.setContentsMargins(0, 0, 0, 0)
        self.correction_heading = QLabel("<b>Correct date</b>")
        self.correction_heading.setStyleSheet(f"color: {CORRECTION_COLOR};")
        correction.addWidget(self.correction_heading)
        correct_accept_row = QVBoxLayout()
        self.correction_candidates = QComboBox()
        correct_accept_row.addWidget(self.correction_candidates, stretch=1)
        self.correct_accept_button = QPushButton("Use this date")
        self.correct_accept_button.clicked.connect(self._on_correct_accept)
        correct_accept_row.addWidget(self.correct_accept_button)
        correction.addLayout(correct_accept_row)
        correct_set_row = QVBoxLayout()
        self.correction_date = QLineEdit()
        self.correction_date.setPlaceholderText("2025-04-12 or 2025-04-12T14:03")
        correct_set_row.addWidget(self.correction_date, stretch=1)
        self.correct_button = QPushButton("Correct date")
        self.correct_button.clicked.connect(self._on_correct_set)
        correct_set_row.addWidget(self.correct_button)
        correction.addLayout(correct_set_row)
        undo_row = QHBoxLayout()
        self.undo_button = QPushButton("Undo correction")
        self.undo_button.clicked.connect(self._on_undo)
        undo_row.addWidget(self.undo_button)
        undo_row.addStretch(1)
        correction.addLayout(undo_row)
        self.correction.setVisible(False)
        inner.addWidget(self.correction)

        self.kind_toggle = QToolButton()
        self.kind_toggle.setText("Change type…")
        self.kind_toggle.setCheckable(True)
        self.kind_toggle.hide()
        inner.addWidget(self.kind_toggle)
        self.kind_toggle.toggled.connect(lambda checked: self.kind.setVisible(checked and self.facts is not None and self.facts.media != "video"))

        # The kind block (slice 13), shown for every file that is not a video.
        self.kind = QWidget()
        kind = QVBoxLayout(self.kind)
        kind.setContentsMargins(0, 0, 0, 0)
        self.kind_heading = QLabel("<b>Type</b>")
        self.kind_heading.setStyleSheet(f"color: {KIND_COLOR};")
        kind.addWidget(self.kind_heading)
        kind_row = QVBoxLayout()
        self.kind_choices = QComboBox()
        kind_row.addWidget(self.kind_choices, stretch=1)
        self.kind_button = QPushButton("Change type")
        self.kind_button.setToolTip("Record your own word on what this file is. The pass never overrides it; nothing moves.")
        self.kind_button.clicked.connect(self._on_set_kind)
        kind_row.addWidget(self.kind_button)
        kind.addLayout(kind_row)
        self.kind.setVisible(False)
        inner.addWidget(self.kind)

        # The consolidation block (slice 15), shown for a file in a duplicate
        # or variant group: keep this file, or undo the group's consolidation.
        self.consolidation = QWidget()
        consolidation = QVBoxLayout(self.consolidation)
        consolidation.setContentsMargins(0, 0, 0, 0)
        self.consolidation_heading = QLabel("<b>Consolidate</b>")
        self.consolidation_heading.setStyleSheet(f"color: {CONSOLIDATION_COLOR};")
        self.consolidation_heading.setWordWrap(True)
        consolidation.addWidget(self.consolidation_heading)
        consolidation_row = QVBoxLayout()
        self.consolidate_button = QPushButton("Keep this one")
        self.consolidate_button.setToolTip(
            "Move every other copy of this group in your folders to Removed. "
            "Nothing is deleted; Put copies back returns them."
        )
        self.consolidate_button.clicked.connect(self._on_consolidate)
        consolidation_row.addWidget(self.consolidate_button)
        self.undo_consolidation_button = QPushButton("Put copies back")
        self.undo_consolidation_button.setToolTip("Put every removed copy of this group back where it was.")
        self.undo_consolidation_button.clicked.connect(self._on_undo_consolidation)
        consolidation_row.addWidget(self.undo_consolidation_button)
        consolidation_row.addStretch(1)
        consolidation.addLayout(consolidation_row)
        self.consolidation.setVisible(False)
        inner.addWidget(self.consolidation)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        inner.addWidget(self.status)
        inner.addStretch(1)
        for label in host.findChildren(QLabel):
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        for edit in host.findChildren(QLineEdit):
            edit.setMinimumWidth(0)
            edit.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for combo in host.findChildren(QComboBox):
            combo.setMinimumWidth(0)
            combo.setMinimumContentsLength(1)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for button in host.findChildren(QPushButton):
            button.setMinimumWidth(0)
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.details_button.hide()

    # -- what the pane shows -------------------------------------------------

    def clear(self) -> None:
        self.facts = None
        self.file_id = None
        from photoflow.gui.people_widgets import clear
        clear(self.words_layout)
        self.word_message.clear()
        self.word_undo.hide()
        self.overview.setText("Select a photo to see its details.")
        self.overview.show()
        self.facts_host.hide()
        self.acts_widget.hide()
        self.picture.clear()
        self.model.replace([])
        self.corrections.replace(None)
        self.consolidations.replace(None)
        self.kinds.replace(None)
        self.title.setText("<b>Photo</b>")
        self.details_button.hide()
        self.open_button.hide()
        self.folder_button.hide()
        self.exclude_button.hide()
        self.include_button.hide()
        self.date_toggle.hide()
        self.kind_toggle.hide()
        self.date_toggle.setChecked(False)
        self.kind_toggle.setChecked(False)
        self.body.setText("Select a photo to see its details.")
        self._show_audit(())
        self.actions.setVisible(False)
        self.correction.setVisible(False)
        self.kind.setVisible(False)
        self.consolidation.setVisible(False)
        self.status.setText("")

    def show_loading(self, file_id: int) -> None:
        """The pane is waiting on this file's read.

        `file_id` is the file asked for; `facts` stays the file whose read
        actually landed. Facts (and the review actions fed by them) for
        another file are dropped here rather than shown under the new
        file's title: a re-read of the same file keeps them on screen.
        """
        self.file_id = file_id
        if self.facts is not None and self.facts.file_id != file_id:
            self.facts = None
            self.model.replace([])
            self.corrections.replace(None)
            self.consolidations.replace(None)
            self.kinds.replace(None)
            self.body.setText("Reading details...")
            self._show_audit(())
            self.actions.setVisible(False)
            self.correction.setVisible(False)
            self.kind.setVisible(False)
            self.consolidation.setVisible(False)
            self.status.setText("")
        self.title.setText("<b>Photo</b>")
        self.overview.setText("Loading photo details…")
        self.overview.show()
        self.facts_host.hide()
        self.acts_widget.hide()
        self.details_button.hide()
        self.body.hide()

    @property
    def loaded_file_id(self) -> int | None:
        """The file whose facts the pane shows, as against the one it was asked for."""
        return None if self.facts is None else self.facts.file_id

    def show_facts(self, facts: InspectorFacts | None, file_id: int | None = None, timezone: str = "UTC",
                   roots: tuple = ()) -> None:
        """Render one file's facts. None means the catalog no longer has the file."""
        if facts is None:
            self.facts = None
            self.file_id = file_id
            self.model.replace([])
            self.corrections.replace(None)
            self.consolidations.replace(None)
            self.kinds.replace(None)
            self.title.setText("<b>Photo</b>")
            self.overview.setText("This photo could not be found." if file_id is not None else "Nothing selected.")
            self.overview.show()
            self.facts_host.hide()
            self.acts_widget.hide()
            self.details_button.hide()
            self.body.hide()
            self.body.setText(
                "This photo is no longer in the catalog." if file_id is not None else "Nothing selected."
            )
            self._show_audit(())
            self.actions.setVisible(False)
            self.correction.setVisible(False)
            self.kind.setVisible(False)
            self.consolidation.setVisible(False)
            return
        self.facts = facts
        self.file_id = facts.file_id
        self.title.setText("<b>Photo</b>")
        date_text = friendly_date(facts.chosen, timezone)
        try:
            folder = year_month(facts.chosen, ZoneInfo(timezone)) if facts.chosen else None
        except ValueError:
            folder = None
        # The folders the file is really in, under the photos or videos folder (`roots`), whatever the layout.
        inside = None
        if facts.placed and facts.library_path:
            for root in roots:
                with contextlib.suppress(ValueError):
                    inside = PurePath(facts.library_path).parent.relative_to(PurePath(str(root))).parts
                    break
        where = ("Your folders / " + " / ".join(inside) if inside else
                 f"Your folders / {folder[0]} / {folder[1]}" if facts.placed and folder else
                 "Your folders" if facts.placed else "Waiting to be put in folders")
        size = format_bytes(facts.byte_size) if facts.byte_size is not None else "Size unknown"
        suffix = PurePath(facts.name).suffix.lstrip(".").upper() or "Photo"

        acc_title = person_name(facts.account)
        if not facts.local_source:
            dl_str = ""
            verb = "placed" if facts.placement_finished_at else "added"
            ts = facts.placement_finished_at or facts.decided_at
            if ts:
                try:
                    moment = datetime.fromisoformat(ts)
                    dl_str = f", {verb} {moment.strftime('%b %d').replace(' 0', ' ')}"
                except ValueError:
                    pass
            from_text = f"{acc_title} (iCloud){dl_str}"
        else:
            from_text = f"{acc_title} (folder)" if not facts.placed else acc_title

        dim_str = f", {facts.width} x {facts.height}" if (facts.width and facts.height) else ""
        kind_name = (facts.kind or ("Video" if facts.media == "video" else "Photo")).title()
        kind_text = f"{kind_name}, {size}{dim_str}"

        # iCloud checks are not a person's business. The one thing worth saying is a photo that only lives here.
        icloud_text = "Only on this computer" if facts.local_source or facts.cloud_status == "absent" else ""

        local_text = ""
        if facts.damaged:
            checked = ""
            if facts.verify_checked_at:
                try:
                    checked = f" (checked {datetime.fromisoformat(facts.verify_checked_at).strftime('%b %d').replace(' 0', ' ')})"
                except ValueError:
                    checked = ""
            local_text = ("missing" if facts.verify_class == "missing" else "changed on disk") + checked

        albums_text = ", ".join(name for _kind, name in facts.albums) if facts.albums else "None"

        if facts.faces:
            named = [f.person_name for f in facts.faces if f.person_name]
            if named:
                people_text = f"{len(facts.faces)} face{'s' if len(facts.faces) != 1 else ''} ({', '.join(named)})"
            else:
                people_text = f"{len(facts.faces)} face{'s' if len(facts.faces) != 1 else ''}, none named"
        else:
            people_text = "None"

        self.fact_taken.setText(f"<b>Taken:</b> {escape(date_text)}")
        self.fact_where.setText(f"<b>Where:</b> {escape(where)}")
        self.fact_from.setText(f"<b>From:</b> {escape(from_text)}")
        self.fact_kind.setText(f"<b>Type:</b> {escape(kind_text)}")
        self.fact_icloud.setText(f"<b>{escape(icloud_text)}</b>")
        self.fact_icloud.setVisible(bool(icloud_text))
        self.fact_local.setText(f"<b>Local copy:</b> {escape(local_text)}")
        self.fact_local.setVisible(bool(local_text))
        self.fact_albums.setText(f"<b>Albums:</b> {escape(albums_text)}")
        self.fact_people.setText(f"<b>People:</b> {escape(people_text)}")
        self.fact_excluded.setVisible(facts.export_excluded)
        from photoflow.gui.people_widgets import clear, label, button
        clear(self.words_layout)
        if facts.tags:
            self.words_layout.addWidget(label("PhotoFlow noticed", "section-title"))
            self.words_layout.addWidget(label("Guesses used in search. A word can be wrong.", "hint"))
            for word in facts.tags:
                self.words_layout.addWidget(button(f"{word}  ×", lambda w=word: self._remove_word(w)))

        overview_lines = [
            f"<b>{escape(facts.name)}</b>",
            f"Taken: {escape(date_text)}",
            f"Where: {escape(where)}",
            f"From: {escape(from_text)}",
            f"Type: {escape(kind_text)}",
            *([escape(icloud_text)] if icloud_text else []),
            *([f"Local copy: {escape(local_text)}"] if local_text else []),
            f"Albums: {escape(albums_text)}",
            f"People: {escape(people_text)}",
        ]
        if facts.export_excluded:
            overview_lines.append("<span style='color: #777777; font-weight: bold;'>Left out of photo books</span>")
        self.overview.setText("<br>".join(overview_lines))

        self.overview.hide()
        self.facts_host.show()
        self.acts_widget.show()
        self.open_button.show()
        self.folder_button.show()
        if facts.export_excluded:
            self.exclude_button.hide()
            self.include_button.show()
        else:
            self.exclude_button.show()
            self.include_button.hide()
        self.details_button.show()
        is_expanded = self.details_button.isChecked()
        self.body.setVisible(is_expanded)
        self.audit_heading.setVisible(is_expanded and bool(self.audit.text()))
        self.audit.setVisible(is_expanded and bool(self.audit.text()))
        self._sync_audit_folder_button()

        details_lines = [
            f"File: {facts.name}",
            f"Size: {size}",
            f"Format: {suffix}",
        ]
        if facts.damaged and facts.repair_from_icloud:
            details_lines.append(f"Repair source: {acc_title} in iCloud")
        if facts.date_source or facts.confidence:
            details_lines.append(_friendly_date_source(facts.date_source))
        self.body.setTextFormat(Qt.TextFormat.PlainText)
        self.body.setText("\n".join(details_lines))
        self._show_audit(facts.audit, facts.audit_error)
        item = facts.review_item
        self.model.replace([item] if item is not None else [])
        self.candidates.clear()
        if item is not None:
            for (source, _key, value), raw in zip(item.candidates, item.candidate_labels):
                label = {"exif": "Camera", "icloud_asset_date": "iCloud", "filesystem": "File"}.get(source, "Date")
                self.candidates.addItem(f"{label}: {_day(value, timezone)}", raw)
            self.accept_button.setEnabled(bool(item.candidates))
            self.set_button.setEnabled(True)
            self.actions_heading.setText("<b>Choose a date</b>")
            self.actions.setVisible(self.date_toggle.isChecked())
        else:
            self.actions.setVisible(False)
        correction = facts.correction_item
        self.corrections.replace(correction)
        self.correction_candidates.clear()
        if correction is not None:
            for (source, _key, value), raw in zip(correction.candidates, correction.candidate_labels):
                label = {"exif": "Camera", "icloud_asset_date": "iCloud", "filesystem": "File"}.get(source, "Date")
                self.correction_candidates.addItem(f"{label}: {_day(value, timezone)}", raw)
            self.correct_accept_button.setEnabled(bool(correction.candidates))
            self.correct_button.setEnabled(True)
            self.undo_button.setVisible(correction.corrected)
            self.correction_heading.setText("<b>Change date</b>" if not correction.corrected else "<b>Date changed</b> (corrected by you)")
            self.correction.setVisible(self.date_toggle.isChecked())
        else:
            self.correction.setVisible(False)
        self.date_toggle.setVisible(item is not None or correction is not None)
        if facts.media == "video":
            self.kinds.replace(None)
            self.kind.setVisible(False)
        else:
            item = facts.kind_item
            self.kinds.replace(item)
            self.kind_choices.clear()
            for value, label in self.kinds.choices:
                self.kind_choices.addItem("Use suggested type" if value == "auto" else label, value)
            shown = item.kind or "not judged yet"
            if item.owner_kind is not None:
                heading = f"<b>Type:</b> {escape(item.owner_kind.title())} (your choice)"
            elif item.judged_kind is not None:
                heading = f"<b>Type:</b> {escape(item.judged_kind.title())}"
            else:
                heading = "<b>Type:</b> not identified yet"
            self.kind_heading.setText(heading)
            self.kind_heading.setToolTip(f"Shown as {shown}. Choose a kind and Set kind to record your own word; nothing moves.")
            position = self.kind_choices.findData(item.kind) if item.kind is not None else -1
            self.kind_choices.setCurrentIndex(position if position >= 0 else 0)
            self.kind.setVisible(self.kind_toggle.isChecked())
        self.kind_toggle.setVisible(facts.media != "video")
        group = facts.consolidation_item
        self.consolidations.replace(group)
        if group is None:
            self.consolidation.setVisible(False)
        else:
            if group.consolidation_id is not None:
                heading = "<b>Extra copies removed</b>"
            elif group.refusal is not None:
                heading = "<b>Copies cannot be removed yet.</b> Some copies may still be waiting to be organized."
            else:
                heading = f"<b>Similar photos:</b> {group.others} other cop{'y' if group.others == 1 else 'ies'}"
            self.consolidation_heading.setText(heading)
            self.consolidate_button.setVisible(group.consolidation_id is None)
            self.consolidate_button.setEnabled(self.consolidations.can_consolidate(facts.file_id))
            self.undo_consolidation_button.setVisible(group.consolidation_id is not None)
            self.undo_consolidation_button.setEnabled(self.consolidations.can_undo(facts.file_id))
            self.consolidation.setVisible(True)

    def _show_audit(self, lines, error: str | None = None) -> None:
        if not lines and error is None:
            self.audit_heading.setVisible(False)
            self.audit.setVisible(False)
            self.audit.setText("")
            self._sync_audit_folder_button()
            return
        is_expanded = self.details_button.isChecked()
        names = {"place.item": "Organized", "asset.downloaded": "Downloaded", "review.set": "Date updated", "verify.item": "Checked"}
        parts = [f"{escape(entry.ts[:10])}: {escape(names.get(entry.event, 'Activity recorded'))}" for entry in lines]
        if error is not None:
            parts.insert(0, f"<span style='color:{ERROR_COLOR}'>{escape(error)}</span>")
        if not lines and error is None:
            parts.append("No audit line names this file.")
        self.audit.setText("<br>".join(parts) if parts else "No audit line names this file.")
        self.audit_heading.setVisible(is_expanded and bool(self.audit.text()))
        self.audit.setVisible(is_expanded and bool(self.audit.text()))
        self._sync_audit_folder_button()

    def _sync_audit_folder_button(self) -> None:
        facts = self.facts
        wanted = facts is not None and facts.audit_folder is not None and facts.audit_error is not None
        self.audit_folder_button.setVisible(bool(wanted) and self.details_button.isChecked())

    def _open_audit_folder(self) -> None:
        if self.facts is not None and self.facts.audit_folder is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.facts.audit_folder))

    def text(self) -> str:
        """The facts as plain text, one `label: value` per line, for tests and the self-test."""
        if self.facts is None:
            return self.body.text()
        return "\n".join(f"{label}: {value}" for label, value in self.facts.lines())

    # -- the two actions -----------------------------------------------------

    def _toggle_date(self, visible: bool) -> None:
        self.actions.setVisible(visible and self.facts is not None and self.facts.review_item is not None)
        self.correction.setVisible(visible and self.facts is not None and self.facts.correction_item is not None)

    def _open_photo(self) -> None:
        if self.facts is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.facts.library_path or self.facts.path))

    def _open_folder(self) -> None:
        if self.facts is not None:
            from pathlib import Path
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.facts.library_path or self.facts.path).parent)))

    def _on_accept(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.model.accept(self.file_id, self.candidates.currentData())
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self._say("Saving the date…")

    def _on_set(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.model.set_date(self.file_id, self.date.text())
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self.date.clear()
        self._say("Saving the date…")

    def _on_correct_accept(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.corrections.accept(self.file_id, self.correction_candidates.currentData())
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self._say("Updating the date…")

    def _on_correct_set(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.corrections.set_date(self.file_id, self.correction_date.text())
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self.correction_date.clear()
        self._say("Updating the date…")

    def _on_undo(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.corrections.undo(self.file_id)
        except ReviewError as exc:
            self._say(str(exc), error=True)
            return
        self._say("Restoring the previous date…")

    def _on_consolidate(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.consolidations.consolidate(self.file_id)
        except ConsolidateError:
            self._say("These copies cannot be removed right now. Check that they are in your library.", error=True)
            return
        self._say("Removing the other copies…")

    def _on_undo_consolidation(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.consolidations.undo(self.file_id)
        except ConsolidateError as exc:
            self._say(str(exc), error=True)
            return
        self._say("Restoring the copies…")

    def _on_set_kind(self) -> None:
        if self.file_id is None:
            return
        try:
            job = self.kinds.set_kind(self.file_id, str(self.kind_choices.currentData() or ""))
        except ClassifyError as exc:
            self._say(str(exc), error=True)
            return
        self._say("Saving your choice…")

    def _remove_word(self, word):
        from photoflow.events import EventRequest
        from photoflow.gui.engine import Job, EVERY_SOURCE
        self._event_submit(Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=EventRequest("word-remove", file_id=self.file_id, value=word)))

    def _undo_word(self):
        from photoflow.events import EventRequest
        from photoflow.gui.engine import Job, EVERY_SOURCE
        if self._word_undo_token is not None:
            self._event_submit(Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=EventRequest("undo", token=self._word_undo_token, file_id=self.file_id)))

    def show_result(self, result) -> None:
        """Show a completed action only for the photo currently in the pane."""
        from photoflow.events import EventRequest, EventsView
        if result.job.kind == JobKind.SUGGEST_ACTION and isinstance(result.job.suggest, EventRequest) and result.job.suggest.file_id is not None:
            if result.job.suggest.file_id != self.file_id:
                return
            self.word_message.setText(result.payload.message if isinstance(result.payload, EventsView) else result.message or "Could not change this word.")
            self._word_undo_token = result.payload.undo if isinstance(result.payload, EventsView) else None
            self.word_undo.setVisible(self._word_undo_token is not None)
            return
        if result.job.file_id != self.file_id:
            return
        if not result.ok:
            self._say("Could not complete that action. Please try again.", error=True)
        elif result.job.kind == JobKind.CLASSIFY_SET:
            self._say("Your choice was saved.")
        elif result.job.kind == JobKind.CONSOLIDATE:
            self._say("The other copies are in Removed.")
        elif result.job.kind == JobKind.CONSOLIDATE_UNDO:
            self._say("The copies have been restored.")
        elif result.job.kind == JobKind.REVIEW_UNDO or (self.facts is not None and self.facts.placed):
            self._say("The photo has been moved to its new folder.")
        else:
            self._say("The date was saved. The next sync will organize the photo.")

    def _say(self, text: str, *, error: bool = False) -> None:
        self.status.setStyleSheet(f"color: {ERROR_COLOR};" if error else "")
        self.status.setText(text)
