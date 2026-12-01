'The People page the documented contract: single faces to name, questions to answer, and nothing done to more faces than the button says.'

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QAction, QColor, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from photoflow.faces import (
    MODELS_TOTAL_BYTES,
    PERSON_FACES,
    PERSON_PHOTOS,
    QUESTIONS_AFTER_PEOPLE,
    SAMPLE_FACES,
    FacesError,
    FaceUnit,
    NamedPerson,
    PeopleView,
    PersonPage,
)
from photoflow.gui import collisions
from photoflow.gui.engine import JobKind
from photoflow.gui.people_model import (
    KEPT_DAYS,
    PeopleModel,
    count_words,
    dismiss_words,
    erase_words,
    just_like_it,
    month_words,
    name_button_words,
    remove_words,
    when_words,
    yes_words,
)
from photoflow.gui.people_widgets import ACCENT, OK, ConfirmSheet, FaceTile, FaceView, button, card, clear, face_pixmap, label, pile
from photoflow.gui.widgets import busy_note, offer, show_note
from photoflow.thumbnails import SIZE_GRID, ThumbnailCache

__all__ = ["PeopleTab"]

GRID_COLUMNS = 7
TILE = 92
PANEL_WIDTH = 312
PHOTO_COLUMNS = 6
PHOTO_SIZE = (156, 117)
FACE_COLUMNS = 11
CARD_WIDTH = 146
MORE_WIDTH = 96
#: How many dismissals the Dismissed list draws at a time (eight rows of seven). A person who has
#: dismissed two thousand times gets the newest of them at once and the rest as they ask, because
#: drawing a card for every one stopped the window answering for seconds.
DISMISSED_PAGE = 56
_NUMBER_WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight"}


def _divider() -> QFrame:
    line = QFrame()
    line.setFixedHeight(1)
    line.setStyleSheet("background: palette(mid);")
    return line


def _section(title: str, hint: str = "") -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(10)
    row.addWidget(label(title, "section-label", wrap=False))
    if hint:
        row.addWidget(label(hint, "hint"), 1)
    else:
        row.addStretch(1)
    return row


def _scroll() -> tuple[QScrollArea, QVBoxLayout]:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    holder = QWidget()
    layout = QVBoxLayout(holder)
    layout.setContentsMargins(0, 0, 8, 0)
    layout.setSpacing(8)
    area.setWidget(holder)
    return area, layout


def _photo_pixmap(path: Path, width: int, height: int) -> QPixmap:
    out = QPixmap(width, height)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    clip = QPainterPath()
    clip.addRoundedRect(QRectF(0, 0, width, height), 5, 5)
    painter.setClipPath(clip)
    source = QPixmap(str(path)) if path.is_file() else QPixmap()
    if source.isNull():
        painter.fillRect(0, 0, width, height, QColor("#2a3038"))
    else:
        scaled = source.scaled(QSize(width, height), Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap((width - scaled.width()) // 2, (height - scaled.height()) // 2, scaled)
    painter.end()
    return out


def _link(text: str) -> QPushButton:
    """A line of text that is pressed like a link."""
    control = QPushButton(text)
    control.setFlat(True)
    control.setCursor(Qt.CursorShape.PointingHandCursor)
    control.setStyleSheet("QPushButton { border: none; background: transparent; color: palette(link); padding: 0px; font-size: 12px; }")
    return control


def _tip(control: QPushButton, text: str) -> None:
    """Change a button's usual tip, keeping a reason it is grey for in place (`offer` keeps the usual one beside it)."""
    control.setProperty("usual_tip", text)
    if control.isEnabled():
        control.setToolTip(text)


def _small(control: QPushButton) -> QPushButton:
    control.setStyleSheet("padding: 4px 9px; font-size: 12px;")
    return control


class PeopleTab(QWidget):
    def __init__(self, controller, config, context, parent=None) -> None:
        super().__init__(parent)
        del context
        self._controller = controller
        self._config = config
        self._window = None
        self.view: PeopleView | None = None
        self.model = PeopleModel(controller.submit if controller is not None else (lambda job: False))
        self._refresh_pending = False
        #: How many dismissals the Dismissed list has been asked to show (it grows with "Show more").
        self._dismissed_wanted = DISMISSED_PAGE
        #: How many answers from the worker this page has drawn (a read, or the view that comes back with a change).
        self.reads_drawn = 0
        #: The lead face of the unit the panel is showing, and the faces of it clicked out as wrong.
        self._selected: int | None = None
        self._excluded: set[int] = set()
        self._name_text = ""
        #: Whether the panel, open on faces PhotoFlow is asking about, also shows the way to name them as somebody else or dismiss them.
        self._panel_more = False
        self._panel_shown: tuple | None = None
        self._units: dict[int, FaceUnit] = {}
        #: "photos" or "faces" on a person's page, and the face picked in the Faces view.
        self._person_mode = "photos"
        self._picked_face: int | None = None
        self._renaming = False
        #: The name just given, so its picture is ringed in "People you have named" until the next change.
        self._fresh: str | None = None
        #: Buttons to grey while colliding work is in hand, by the part of the page they are in:
        #: `(button, the action in the collisions table, why it cannot be pressed whatever else is going on)`.
        self._gates: dict[str, list[tuple[object, str, str]]] = {"main": [], "panel": [], "person": [], "dismissed": [], "bar": [], "sheet": []}
        self.who_tiles: dict[int, FaceTile] = {}
        self.question_cards: dict[int, QFrame] = {}
        self.person_tiles: dict[int, FaceTile] = {}
        self.sample_views: dict[int, FaceView] = {}
        self.pick_buttons: dict[int, QPushButton] = {}
        self.name_edit: QLineEdit | None = None
        self.name_button: QPushButton | None = None
        self.dismiss_button: QPushButton | None = None
        #: The Yes and No in the panel, there while the panel is open on faces PhotoFlow is asking about.
        self.panel_yes: QPushButton | None = None
        self.panel_no: QPushButton | None = None
        self.person_note: QLabel | None = None
        self.dismissed_note: QLabel | None = None
        self.unname_action: QAction | None = None
        self.remove_person_action: QAction | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 6, 14, 12)
        root.setSpacing(8)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.bar = self._build_bar()
        root.addWidget(self.bar)
        self.main_page = self._build_main()
        self.person_page, self.person_layout = self._build_blank()
        self.dismissed_page, self.dismissed_layout = self._build_blank()
        for page in (self.main_page, self.person_page, self.dismissed_page):
            self.stack.addWidget(page)
        self.sheet = ConfirmSheet(self)
        self._render_all()
        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)
            # Not the engine's idle state: a date being filed is not this page's business the documented contract.
            if hasattr(controller, "work_changed"):
                controller.work_changed.connect(self._sync_buttons)

    # -- construction ------------------------------------------------------

    def set_main_window(self, window) -> None:
        self._window = window

    def _build_blank(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        return page, layout

    def _build_main(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        head = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(3)
        titles.addWidget(label("People", "page-title", wrap=False))
        self.summary = label("", "muted")
        titles.addWidget(self.summary)
        head.addLayout(titles, 1)
        self.dismissed_button = button(
            "Dismissed (0)", self.open_dismissed, variant="ghost", tip="The faces you dismissed and the face data you removed, with a way to bring each back."
        )
        head.addWidget(self.dismissed_button, alignment=Qt.AlignmentFlag.AlignTop)
        self.more_button = QPushButton("\N{MIDLINE HORIZONTAL ELLIPSIS}")
        self.more_button.setToolTip("More: look for faces now, look at every photo again, remove all face data.")
        self.menu = QMenu(self.more_button)
        self.menu.setToolTipsVisible(True)
        self.look_action = QAction("Look for new faces now", self.menu)
        self.look_action.triggered.connect(lambda: self._on_scan(refresh=False))
        self.rescan_action = QAction("Look at every photo again", self.menu)
        self.rescan_action.triggered.connect(lambda: self._on_scan(refresh=True))
        self.remove_all_action = QAction("Remove all face data...", self.menu)
        self.remove_all_action.triggered.connect(lambda: self.ask_remove(None))
        for action, tip in (
            (self.look_action, "Look through the photos not yet looked at, now. PhotoFlow also does this by itself as photos are made ready."),
            (self.rescan_action, "Look at every photo again. The names you gave and the faces you dismissed are kept."),
            (self.remove_all_action, f"Remove every face PhotoFlow found. It asks first, and it can be brought back for {KEPT_DAYS} days."),
        ):
            action.setProperty("usual_tip", tip)
        self.menu.addAction(self.look_action)
        self.menu.addAction(self.rescan_action)
        self.menu.addSeparator()
        self.menu.addAction(self.remove_all_action)
        self.more_button.setMenu(self.menu)
        head.addWidget(self.more_button, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)
        #: What is going on, when a button on this page is grey because of it. Hidden otherwise.
        self.busy_note = busy_note()
        layout.addWidget(self.busy_note)
        #: One line and at most one button in the grid's place while there is nothing to show: the download, or "no faces yet".
        self.setup, setup_layout = card()
        setup_row = QHBoxLayout()
        self.setup_text = label("", "ui")
        setup_row.addWidget(self.setup_text, 1)
        self.download_button = button(
            f"Download (about {MODELS_TOTAL_BYTES // 1_000_000} MB)", self._on_download, variant="primary",
            tip="Fetch the two face models once into PhotoFlow's own folder. They run on this computer; nothing is sent.",
        )
        setup_row.addWidget(self.download_button)
        setup_layout.addLayout(setup_row)
        layout.addWidget(self.setup)

        body = QHBoxLayout()
        body.setSpacing(16)
        self.scroll, self.left = _scroll()
        body.addWidget(self.scroll, 1)
        # The panel scrolls when the window is too short for what is in it: nothing in it is squeezed or cut off.
        self.panel, panel_frame = card((4, 4, 4, 4), 0)
        self.panel.setFixedWidth(PANEL_WIDTH)
        panel_area, self.panel_layout = _scroll()
        panel_area.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        self.panel_layout.setContentsMargins(12, 10, 12, 12)
        panel_frame.addWidget(panel_area)
        body.addWidget(self.panel)
        layout.addLayout(body, 1)
        return page

    def _build_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("people-bar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(14, 9, 12, 9)
        row.setSpacing(12)
        self.bar_mark = QLabel("\N{CHECK MARK}")
        row.addWidget(self.bar_mark)
        words = QVBoxLayout()
        words.setSpacing(1)
        self.bar_text = label("", "ui")
        self.bar_text.setStyleSheet("font-weight: 600;")
        self.bar_hint = label("", "hint")
        words.addWidget(self.bar_text)
        words.addWidget(self.bar_hint)
        row.addLayout(words, 1)
        self.undo_button = button("Undo", self._on_undo, tip="Put back the change this line is about.")
        self.show_dismissed_button = button("Show dismissed", self.open_dismissed, variant="ghost")
        row.addWidget(self.undo_button)
        row.addWidget(self.show_dismissed_button)
        bar.setVisible(False)
        return bar

    def _say(self, text: str, hint: str = "", *, undo: bool = False, dismissed: bool = False, error: bool = False) -> None:
        """Show the bar: what just happened, with Undo when it can still be undone. Empty text hides it."""
        colour, tint = ("#d95926", "rgba(217, 89, 38, 31)") if error else (OK, "rgba(25, 158, 112, 36)")
        self.bar.setStyleSheet(f"QFrame#people-bar {{ background: {tint}; border-left: 3px solid {colour}; border-radius: 6px; }}")
        self.bar_mark.setText("!" if error else "\N{CHECK MARK}")
        self.bar_mark.setStyleSheet(f"color: {colour}; font-size: 16px; font-weight: 700;")
        self.bar_text.setText(text)
        self.bar_hint.setText(hint)
        self.bar_hint.setVisible(bool(hint))
        self.undo_button.setVisible(undo)
        self.show_dismissed_button.setVisible(dismissed)
        self.bar.setVisible(bool(text))
        self._gates["bar"] = [(self.undo_button, collisions.PEOPLE_EDIT, "")] if undo else []
        self._sync_buttons()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        if self.sheet.isVisible():
            self.sheet.setGeometry(0, 0, self.width(), self.height())

    # -- reading -----------------------------------------------------------

    def reconfigure(self, config) -> None:
        """Adopt a config applied in place; the next refresh reads from it."""
        self._config = config

    def clear(self) -> None:
        """Forget what was read: PhotoFlow's records were switched, and nothing drawn here is about the new ones."""
        self.view = None
        self.model.replace(None)
        self.model.query = type(self.model.query)()
        self._units, self._selected, self._excluded, self._name_text, self._fresh = {}, None, set(), "", None
        self._refresh_pending = False
        self.sheet.close_sheet()
        self._say("")
        self._render_all()

    def _ai_on(self) -> bool:
        return bool(getattr(getattr(self._config, "ai", None), "enabled", False))

    def request_refresh(self) -> None:
        """Queue a read of what the page has open. Coalesced: one in flight at a time; nothing with no config or AI off."""
        self._read()

    def _read(self, **changes) -> None:
        if self._config is None or self._controller is None or not self._ai_on():
            return
        if self._refresh_pending and not changes:
            return
        if self._controller.submit(self.model.read(**changes)):
            self._refresh_pending = True

    def _on_job_finished(self, result) -> None:
        kind = result.job.kind
        if kind == JobKind.PEOPLE:
            self._refresh_pending = False
        if kind not in (JobKind.PEOPLE, JobKind.PEOPLE_ACTION):
            return
        if kind == JobKind.PEOPLE_ACTION:
            # Whoever was just named is ringed until the next change, whatever that is.
            self._fresh = self._just_named(result)
        if isinstance(result.payload, PeopleView):
            self.render(result.payload)
            self.reads_drawn += 1
        elif kind == JobKind.PEOPLE:
            self._say(f"The people could not be read: {result.message or result.status}", error=True)
        if kind == JobKind.PEOPLE_ACTION:
            self._after(result)

    def _just_named(self, result) -> str | None:
        """The name a change that worked just put faces with, or None."""
        request = result.job.people
        if not result.ok or getattr(request, "action", "") not in ("name", "yes"):
            return None
        who = " ".join((getattr(request, "name", None) or "").split())
        view = result.payload if isinstance(result.payload, PeopleView) else self.view
        if not who and view is not None:
            who = next((person.name for person in view.people if f"#{person.id}" == getattr(request, "person", "")), "")
        return who or None

    def _after(self, result) -> None:
        """The bar for a change that just came back: the number, and Undo while it can be undone."""
        request = result.job.people
        action = getattr(request, "action", "")
        if not result.ok:
            self._say(result.message or "That could not be done. Nothing was changed.", error=True)
            return
        undo = self.view.undo if self.view is not None else None
        done = undo.summary if undo is not None else ""
        can_undo = undo is not None
        if action in ("name", "yes"):
            who = self._fresh or ""
            self._say(done, f"Changed your mind later? Open {who} to rename, take faces out or remove the name." if who else "", undo=can_undo)
        elif action == "no":
            self._say(done, "They stay under Who is this?, to be named as somebody else or dismissed.", undo=can_undo)
        elif action == "dismiss":
            self._say(f"{done} PhotoFlow will not ask about them again. Nothing was deleted.", undo=can_undo, dismissed=True)
        elif action == "take-out":
            self._say(done, "It is back under Who is this?", undo=can_undo)
        elif action == "unname":
            self._say(done, "They are back under Who is this? Nothing was deleted.", undo=can_undo)
        elif action == "remove":
            self._say(done, f"No photo was touched. It can be brought back from Dismissed for {KEPT_DAYS} days.", undo=can_undo)
        elif action in ("bring-back", "rename"):
            self._say(done, undo=can_undo)
        elif action == "undo":
            self._say("Undone.")
        elif action == "restore":
            self._say(f"Brought back face data for {count_words(int(getattr(request, 'expect', 0) or 0))}.")
        elif action == "erase":
            self._say(f"Erased face data for {count_words(int(getattr(request, 'expect', 0) or 0))}. It cannot be brought back.")
        elif action == "download-models":
            self._say("The face models are downloaded.")
        elif action in ("scan", "refresh"):
            self._say("PhotoFlow has looked for faces.")

    # -- drawing -----------------------------------------------------------

    def render(self, view: PeopleView) -> None:
        """Draw the page from one `PeopleView`. UI thread only."""
        self.view = view
        self.model.replace(view)
        self._units = {unit.lead.face_id: unit for unit in view.who}
        self._units.update({unit.lead.face_id: unit for unit in view.questions})
        if view.person is not None:
            self._units.update({unit.lead.face_id: unit for unit in view.person.questions})
        if view.unit is not None:
            self._units[view.unit.lead.face_id] = view.unit
        if self._selected is not None and self._selected not in self._units:
            self._selected, self._excluded, self._name_text, self._panel_more = None, set(), "", False
        self._render_all()

    def _render_all(self) -> None:
        view = self.view
        if view is not None and view.person is not None:
            self._render_person(view.person)
            self.stack.setCurrentWidget(self.person_page)
        elif view is not None and view.dismissed is not None:
            self._render_dismissed()
            self.stack.setCurrentWidget(self.dismissed_page)
        else:
            self.stack.setCurrentWidget(self.main_page)
        self._render_main()
        self._sync_buttons()

    def _crop(self, key: str) -> Path | None:
        if self.view is None or not key:
            return None
        return self.view.crops_root / f"{key}.jpg"

    def _not_ready(self) -> str:
        """Why nothing on this page can be pressed yet, or "" when the people have been read."""
        if self._config is None:
            return "Set up your folders in Settings, then add the people whose photos you want under Whose photos."
        if self.view is None:
            if not self._ai_on():
                return "AI is off, so PhotoFlow looks for no faces."
            return "PhotoFlow is reading the faces."
        return "" if self.view.enabled else "AI is off, so PhotoFlow looks for no faces."

    def _render_main(self) -> None:
        view = self.view
        self._gates["main"] = []
        self.who_tiles, self.person_tiles = {}, {}
        if self.stack.currentWidget() is self.main_page:
            self.question_cards = {}
        clear(self.left)
        waiting = self._not_ready()
        self.summary.setText(waiting or view.summary())
        self.dismissed_button.setText(f"Dismissed ({view.totals.dismissed_faces:,})" if view is not None else "Dismissed (0)")
        if waiting:
            self.setup.setVisible(False)
            self.left.addStretch(1)
            self._render_panel()
            return
        self._render_setup(view)
        self._render_named(view)
        if view.questions_on:
            self._render_questions(view)
        self._render_who(view)
        if not view.people and not view.totals.dismissed_faces and view.who:
            self._render_steps()
        self.left.addStretch(1)
        self._render_panel()

    def _render_setup(self, view: PeopleView) -> None:
        text, download = "", False
        unsorted = view.totals.faces - view.totals.named_faces - view.totals.dismissed_faces
        if not view.models.models_present and not view.totals.faces:
            text, download = "Looking for faces needs a download first, once. The models run on this computer and nothing is sent.", True
        elif not view.models.models_present:
            text, download = "The face models are not on this computer, so PhotoFlow cannot look for new faces. Download them again, once.", True
        elif not view.totals.faces and not view.can_run:
            text = "This copy of PhotoFlow cannot look for faces yet. Settings, Advanced says what is missing."
        elif not view.totals.faces:
            text = "PhotoFlow looks for faces as your photos are made ready. None have been found yet."
        elif not view.who and not view.questions and view.stale and unsorted > view.totals.open_faces:
            text = "PhotoFlow is sorting the faces it found. They will be here in a moment."
        self.setup_text.setText(text)
        self.download_button.setVisible(download)
        self.setup.setVisible(bool(text))

    def _render_named(self, view: PeopleView) -> None:
        if not view.people:
            self.left.addLayout(_section("People you have named", "Nobody yet. Pick a face below and say who it is."))
            self.left.addWidget(_divider())
            return
        self.left.addLayout(_section("People you have named", "Click one to see their photos."))
        row = QHBoxLayout()
        row.setSpacing(12)
        for person in view.people:
            tile = FaceTile(self._crop(person.cover.crop_key) if person.cover else None, count_words(person.faces), size=52, round_=True, title=person.name)
            tile.setToolTip(f"Open {person.name}'s photos")
            if self._fresh == person.name:
                tile.face.set_ring(OK)
            tile.clicked.connect(lambda person_id=person.id: self.open_person(person_id))
            self.person_tiles[person.id] = tile
            row.addWidget(tile)
        row.addStretch(1)
        self.left.addLayout(row)
        if view.names_needed and not view.questions_on:
            more = _NUMBER_WORDS.get(view.names_needed, str(view.names_needed))
            note = label(
                f"{more} more name{'s' if view.names_needed != 1 else ''} and PhotoFlow starts asking. With "
                f"{_NUMBER_WORDS[QUESTIONS_AFTER_PEOPLE].lower()} people named it can tell them apart well enough to ask "
                '"Is this Scott?" about the faces that look a bit like each of them.',
                "muted",
            )
            note.setStyleSheet("border: 1px dashed palette(mid); border-radius: 8px; padding: 9px 12px;")
            self.left.addWidget(note)

    def _question_card(self, unit: FaceUnit, people: dict[int, NamedPerson], *, month_for_many: bool = False) -> QFrame:
        frame, layout = card((10, 9, 10, 10), 6)
        person = people.get(unit.person_id) if unit.person_id is not None else None
        ask = QHBoxLayout()
        ask.setSpacing(6)
        ask.addStretch(1)
        if person is not None and person.cover is not None:
            ask.addWidget(FaceView(self._crop(person.cover.crop_key), 20, round_=True))
        question = label(f"Is this {unit.person_name}?", "ui", wrap=False)
        question.setStyleSheet("font-weight: 700;")
        ask.addWidget(question)
        ask.addStretch(1)
        layout.addLayout(ask)
        many = unit.faces > 1
        look = (
            f"Look through these {unit.faces:,} faces before you answer, and click out any that are not {unit.person_name}."
            if many else "See this face, name it as somebody else, or dismiss it."
        )
        face = FaceView(self._crop(unit.lead.crop_key), 76)
        face.setCursor(Qt.CursorShape.PointingHandCursor)
        face.setToolTip(look)
        face.clicked.connect(lambda lead=unit.lead.face_id: self.look_through(lead))
        layout.addWidget(face, alignment=Qt.AlignmentFlag.AlignHCenter)
        when = month_words(unit.lead.month)
        look_button: QPushButton | None = None
        if many:
            # The count is the way in: the owner sees every one of them before a Yes covers them.
            text = (f"{unit.faces:,} alike, {when[-4:]}" if when and month_for_many else f"{unit.faces:,} that look alike") + " \N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}"
            look_button = _link(text)
            look_button.setToolTip(look)
            look_button.clicked.connect(lambda _checked=False, lead=unit.lead.face_id: self.look_through(lead))
            layout.addWidget(look_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        else:
            text = f"1 face, {when}" if when else "1 face"
            caption = label(text, "hint", wrap=False)
            caption.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            layout.addWidget(caption)
        answers = QHBoxLayout()
        answers.setSpacing(6)
        said = self._card_yes(unit.faces, unit.faces)
        yes = button(said, lambda u=unit: self._on_answer(u, yes=True))
        yes.setStyleSheet("color: #67c9a2; font-weight: 600; font-size: 12px; padding: 4px 6px;")
        no = button("\N{MULTIPLICATION X} No", lambda u=unit: self._on_answer(u, yes=False))
        no.setStyleSheet("font-size: 12px; padding: 4px 6px;")
        answers.addWidget(yes, 1)
        answers.addWidget(no)
        layout.addLayout(answers)
        # Wide enough for the whole of "Yes, these 1,234": a number that is cut off is not a number stated.
        metrics = self.fontMetrics()
        widest_yes = max(metrics.horizontalAdvance(said), metrics.horizontalAdvance(self._card_yes(max(1, unit.faces - 1), unit.faces)))
        widest = max(widest_yes + metrics.horizontalAdvance("\N{MULTIPLICATION X} No") + 62, metrics.horizontalAdvance(text) + 28)
        frame.setFixedWidth(max(CARD_WIDTH, widest))
        frame.yes_button, frame.no_button, frame.look_button, frame.unit = yes, no, look_button, unit
        self._sync_card(frame)
        return frame

    @staticmethod
    def _card_yes(kept: int, faces: int) -> str:
        """A card's Yes: the number it covers, which is fewer than the unit once faces were clicked out."""
        return yes_words(kept, some=kept != faces) if faces > 1 else f"\N{CHECK MARK} {yes_words(kept)}"

    def _sync_card(self, frame: QFrame) -> None:
        """A card's Yes and No say the number they cover now: the unit, without the faces clicked out in the panel."""
        unit = frame.unit
        kept = self._kept(unit) if unit.lead.face_id == self._selected else unit.faces
        these = "this face" if kept <= 1 else f"these {kept:,} faces"
        frame.yes_button.setText(self._card_yes(kept, unit.faces))
        frame.setStyleSheet(f'QFrame[lattice="card"] {{ border: 1px solid {ACCENT}; }}' if unit.lead.face_id == self._selected else "")
        _tip(frame.yes_button, f"Adds {these} to {unit.person_name}.")
        _tip(frame.no_button, f"Someone else. PhotoFlow stops asking about {unit.person_name} for {these}.")

    def _sync_cards(self) -> None:
        for frame in self.question_cards.values():
            self._sync_card(frame)

    def _more_tile(self, faces: int) -> QFrame:
        frame = QFrame()
        frame.setObjectName("people-more")
        frame.setStyleSheet("QFrame#people-more { border: 1px dashed palette(mid); border-radius: 9px; }")
        layout = QVBoxLayout(frame)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        count = label(f"{faces:,} more", "subhead", wrap=False)
        count.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        note = label("Shown as you\nanswer these", "hint", wrap=False)
        note.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(count)
        layout.addWidget(note)
        frame.setMinimumWidth(MORE_WIDTH - 10)
        return frame

    def _question_row(self, units, total_faces: int, people: dict[int, NamedPerson], part: str, room: int, *, month_for_many: bool = False) -> QHBoxLayout:
        """The question cards that fit in `room` pixels, then how many faces are still to ask about."""
        row = QHBoxLayout()
        row.setSpacing(10)
        shown = 0
        used = 0
        for unit in units:
            frame = self._question_card(unit, people, month_for_many=month_for_many)
            if shown and used + frame.width() + 10 + MORE_WIDTH > room:
                frame.deleteLater()
                break
            used += frame.width() + 10
            self.question_cards[unit.lead.face_id] = frame
            for control in (frame.yes_button, frame.no_button):
                self._gates[part].append((control, collisions.PEOPLE_EDIT, ""))
            row.addWidget(frame)
            shown += unit.faces
        if total_faces - shown > 0:
            row.addWidget(self._more_tile(total_faces - shown), 1)
        else:
            row.addStretch(1)
        return row

    def _render_questions(self, view: PeopleView) -> None:
        people = {person.id: person for person in view.people}
        head = _section("PhotoFlow is asking", "Yes adds the faces. No means it is someone else.")
        chosen = view.query.question_person
        total = sum(person.question_faces for person in view.people)
        self.chips: dict[int | None, QPushButton] = {}
        for person_id, text in [(None, f"All {total:,}")] + [(p.id, f"{p.name} {p.question_faces:,}") for p in view.people if p.question_faces]:
            chip = QPushButton(text)
            chip.setCheckable(True)
            chip.setChecked(person_id == chosen)
            chip.setStyleSheet("padding: 2px 9px; border-radius: 10px; font-size: 11.5px;")
            chip.setToolTip("Every question" if person_id is None else f"Only the questions about {people[person_id].name}")
            chip.clicked.connect(lambda _checked=False, pid=person_id: self._read(question_person=pid))
            self.chips[person_id] = chip
            head.addWidget(chip)
        self.left.addLayout(head)
        if not view.questions:
            self.left.addWidget(label("Nothing to ask right now. Questions show up here as PhotoFlow finds faces that look a bit like someone you named.", "hint"))
            return
        room = self.scroll.viewport().width() - 10 if self.scroll.viewport().width() > 400 else 720
        self.left.addLayout(self._question_row(view.questions, view.question_faces, people, "main", room))

    def _render_who(self, view: PeopleView) -> None:
        if not view.who:
            if view.totals.faces and (view.people or view.totals.dismissed_faces) and not self.setup.isVisibleTo(self):
                self.left.addLayout(_section("Who is this?", "No more faces to name right now."))
            return
        hint = (
            "Faces that do not look like anyone you have named. The ones PhotoFlow sees most often come first."
            if view.people
            else "Single faces, the ones PhotoFlow sees most often first. Pick one to name it or dismiss it."
        )
        self.left.addLayout(_section("Who is this?", hint))
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        for index, unit in enumerate(view.who):
            tile = FaceTile(self._crop(unit.lead.crop_key), just_like_it(unit.faces), size=TILE)
            tile.setToolTip("Pick this face to name it or dismiss it.")
            tile.set_selected(unit.lead.face_id == self._selected)
            tile.clicked.connect(lambda lead=unit.lead.face_id: self.select_unit(lead))
            self.who_tiles[unit.lead.face_id] = tile
            grid.addWidget(tile, index // GRID_COLUMNS, index % GRID_COLUMNS)
        grid.setColumnStretch(GRID_COLUMNS, 1)
        self.left.addLayout(grid)
        more = QHBoxLayout()
        left = view.who_units - len(view.who)
        self.more_faces_button = _small(button("Show more faces", self._on_more_faces))
        offer(self.more_faces_button, left > 0, "Every face that can be named is already shown.")
        more.addWidget(self.more_faces_button)
        words = f"There {'are' if left != 1 else 'is'} {left:,} more. " if left > 0 else ""
        more.addWidget(label(f"{words}You do not have to get through them: name the people you care about and dismiss or ignore the rest.", "hint"), 1)
        self.left.addLayout(more)

    def _render_steps(self) -> None:
        row = QHBoxLayout()
        row.setSpacing(12)
        after = _NUMBER_WORDS[QUESTIONS_AFTER_PEOPLE].lower()
        steps = (
            ("Name a few people", "Start with the faces you know best. A name goes on that face and the ones just like it, nothing looser."),
            ("Then answer yes or no", f'After {after} names PhotoFlow starts asking "Is this Scott?" about faces that look a bit like them.'),
            ("Dismiss the rest", "Strangers and faces in the background: dismiss them or leave them. Nothing is deleted."),
        )
        for number, (title, text) in enumerate(steps, 1):
            frame, layout = card((12, 10, 12, 11), 3)
            head = label(f"{number}.  {title}", "ui", wrap=False)
            head.setStyleSheet("font-weight: 700;")
            layout.addWidget(head)
            layout.addWidget(label(text, "hint"))
            row.addWidget(frame, 1)
        self.left.addSpacing(6)
        self.left.addLayout(row)

    # -- the panel ----------------------------------------------------------

    def select_unit(self, face_id: int | None) -> None:
        """Open the panel on the unit this face leads (or close it with None). Changes nothing."""
        if self.view is not None and (self.view.person is not None or self.view.dismissed is not None) and face_id is not None:
            # A question's face on another page: the panel lives on the People page, and it is read with the unit
            # so the panel opens on it even when the People page is asking about other faces just now.
            self._selected, self._excluded, self._name_text, self._panel_more = face_id, set(), "", False
            self._read(person=None, dismissed=False, unit=face_id)
            return
        if face_id != self._selected:
            self._excluded, self._name_text, self._panel_more = set(), "", False
        self._selected = face_id if face_id in self._units else None
        for lead, tile in self.who_tiles.items():
            tile.set_selected(lead == self._selected)
        self._render_panel()
        self._sync_cards()
        self._sync_buttons()

    def look_through(self, face_id: int) -> None:
        """Open the panel on the faces a question covers, every one of them, to click any out before answering. Changes nothing."""
        elsewhere = self.view is not None and (self.view.person is not None or self.view.dismissed is not None)
        self.select_unit(face_id)
        unit = self.selected_unit()
        if not elsewhere and unit is not None and len(unit.sample) < unit.others:
            self._read(unit=face_id)

    def selected_unit(self) -> FaceUnit | None:
        return self._units.get(self._selected) if self._selected is not None else None

    def _asked(self, unit: FaceUnit | None) -> bool:
        """Whether PhotoFlow is asking "Is this NAME?" about this unit: it looks a bit like someone, and enough people are named to ask."""
        return unit is not None and unit.person_id is not None and bool(unit.person_name) and self.view is not None and self.view.questions_on

    def _kept(self, unit: FaceUnit) -> int:
        """How many faces a name would cover now: the unit without the faces clicked out."""
        return max(1, unit.faces - len(self._excluded & set(unit.face_ids)))

    def _render_panel(self) -> None:
        unit = self.selected_unit()
        people = self.view.people if self.view is not None else ()
        asked = self._asked(unit)
        other = not asked or self._panel_more
        shown = (
            (unit.lead.face_id, unit.face_ids, tuple(face.face_id for face in unit.sample), tuple((p.id, p.name) for p in people), asked, other)
            if unit else None
        )
        if shown is not None and shown == self._panel_shown:
            return
        self._panel_shown = shown
        self._gates["panel"] = []
        clear(self.panel_layout)
        self.sample_views, self.pick_buttons = {}, {}
        self.name_edit = self.name_button = self.dismiss_button = self.panel_yes = self.panel_no = self.pick_label = None
        layout = self.panel_layout
        if unit is None:
            layout.addStretch(1)
            ring = QLabel("?")
            ring.setFixedSize(76, 76)
            ring.setAlignment(Qt.AlignmentFlag.AlignCenter)
            ring.setStyleSheet("border: 2px dashed palette(mid); border-radius: 38px; font-size: 28px; color: palette(placeholder-text);")
            layout.addWidget(ring, alignment=Qt.AlignmentFlag.AlignHCenter)
            for text, role in (
                ("Pick a face", "subhead"),
                ("Say who it is, or dismiss it if it is not someone you want to keep track of.", "muted"),
                ("A name goes only on that face and the ones that are almost certainly the same person. PhotoFlow shows you how many, and which, before it applies.", "hint"),
            ):
                line = label(text, role)
                line.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                layout.addWidget(line)
            layout.addStretch(1)
            return
        head = QHBoxLayout()
        head.addWidget(label(f"Is this {unit.person_name}?" if asked else "Who is this?", "subhead", wrap=False), 1)
        close = QPushButton("\N{MULTIPLICATION X}")
        close.setProperty("variant", "ghost")
        close.setFixedSize(26, 26)
        close.setToolTip("Close this panel. Nothing is changed.")
        close.clicked.connect(lambda: self.select_unit(None))
        head.addWidget(close)
        layout.addLayout(head)
        top = QHBoxLayout()
        top.setSpacing(12)
        top.addWidget(FaceView(self._crop(unit.lead.crop_key), 76))
        numbers = QVBoxLayout()
        numbers.setSpacing(3)
        self.unit_count = label(count_words(unit.faces), "page-title", wrap=False)
        self.unit_count.setStyleSheet("font-size: 21px; font-weight: 700;")
        numbers.addWidget(self.unit_count)
        numbers.addWidget(label(
            f"This face and {unit.others:,} that {'are' if unit.others != 1 else 'is'} almost certainly the same person."
            if unit.others else "Only this face. PhotoFlow found no other that is just like it.",
            "muted",
        ))
        top.addLayout(numbers, 1)
        layout.addLayout(top)
        if unit.sample:
            whole = len(unit.sample) >= unit.others or len(unit.sample) > SAMPLE_FACES
            faces = unit.sample
            if unit.others == 1:
                text = "The other one:"
            elif len(faces) >= unit.others:
                text = f"All {unit.others:,} of them, the least alike first:"
            elif len(faces) in _NUMBER_WORDS:
                text = f"{_NUMBER_WORDS[len(faces)]} of them, the least alike first:"
            else:
                text = f"The {len(faces):,} least alike of them:"
            layout.addWidget(label(text, "label"))
            holder = QWidget()
            grid = QGridLayout(holder)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(6)
            # A little smaller when they scroll, so four still fit across beside the scroll bar.
            edge = 54 if len(faces) > SAMPLE_FACES else 60
            for index, face in enumerate(faces):
                view = FaceView(self._crop(face.crop_key), edge)
                view.setCursor(Qt.CursorShape.PointingHandCursor)
                view.setToolTip(
                    f"Not {unit.person_name}? Click to take this face out before you answer." if asked
                    else "Not the same person? Click to take this face out before you name the rest."
                )
                view.set_out(face.face_id in self._excluded)
                view.clicked.connect(lambda face_id=face.face_id: self._toggle_out(face_id))
                self.sample_views[face.face_id] = view
                grid.addWidget(view, index // 4, index % 4)
            grid.setColumnStretch(4, 1)
            if len(faces) > SAMPLE_FACES:
                # Every face of the unit, to scroll through: four rows at a time beside a question, two when the names are below.
                # The part of a row left showing at the bottom says there is more.
                area = QScrollArea()
                area.setWidgetResizable(True)
                area.setFrameShape(QFrame.Shape.NoFrame)
                area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                area.setFixedHeight((2 if other else 4) * (edge + 12) + 20)
                area.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
                area.setWidget(holder)
                layout.addWidget(area)
            else:
                layout.addWidget(holder)
            foot = QHBoxLayout()
            foot.addWidget(label("Wrong face in here? Click it to take it out.", "hint"), 1)
            if not whole:
                self.see_all_button = _link(f"See all {unit.faces:,}")
                self.see_all_button.clicked.connect(lambda _checked=False, lead=unit.lead.face_id: self._read(unit=lead))
                foot.addWidget(self.see_all_button)
            layout.addLayout(foot)
        layout.addWidget(_divider())
        if asked:
            # The same Yes and No as the card, here beside the faces they cover.
            answers = QHBoxLayout()
            answers.setSpacing(8)
            self.panel_yes = button("", lambda: self._on_answer(unit, yes=True), variant="primary")
            self.panel_no = button("\N{MULTIPLICATION X} No", lambda: self._on_answer(unit, yes=False))
            answers.addWidget(self.panel_yes, 1)
            answers.addWidget(self.panel_no)
            layout.addLayout(answers)
            self.answer_note = label("", "hint")
            layout.addWidget(self.answer_note)
            self._gates["panel"].extend([(self.panel_yes, collisions.PEOPLE_EDIT, ""), (self.panel_no, collisions.PEOPLE_EDIT, "")])
            if not other:
                # The question is what the panel is for; naming them as somebody else or dismissing them is one click further.
                self.other_button = _link("Someone else, or nobody to keep track of \N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}")
                self.other_button.setToolTip("Name these faces as somebody else, or dismiss them.")
                self.other_button.clicked.connect(lambda _checked=False: self._show_other())
                layout.addWidget(self.other_button, alignment=Qt.AlignmentFlag.AlignLeft)
                layout.addStretch(1)
                self._sync_panel_words()
                return
            layout.addWidget(_divider())
            people = tuple(person for person in people if person.id != unit.person_id)[:6]
        if people:
            self.pick_label = label("", "label")
            layout.addWidget(self.pick_label)
            for person in people[:6]:
                pick = QPushButton(f"  {person.name}")
                pick.setStyleSheet("text-align: left; font-weight: 600; padding: 5px 8px;")
                pick.setIcon(face_pixmap(self._crop(person.cover.crop_key) if person.cover else None, 26, round_=True))
                pick.setIconSize(QSize(26, 26))
                pick.clicked.connect(lambda _checked=False, name=person.name: self._on_name(name))
                self.pick_buttons[person.id] = pick
                self._gates["panel"].append((pick, collisions.PEOPLE_EDIT, ""))
                layout.addWidget(pick)
        else:
            layout.addWidget(label("Name", "label"))
        self.name_edit = QLineEdit(self._name_text)
        self.name_edit.setPlaceholderText("Someone new: type a name" if people else "Type a name")
        self.name_edit.setMaxLength(80)
        self.name_edit.textChanged.connect(self._on_name_typed)
        self.name_edit.returnPressed.connect(lambda: self._on_name(self.name_edit.text()))
        layout.addWidget(self.name_edit)
        self.name_button = button(
            "", lambda: self._on_name(self.name_edit.text()), variant=None if asked else "primary",
            tip="Give this face, and the ones just like it, this name. Nothing looser is named.",
        )
        layout.addWidget(self.name_button)
        self.only_note = label("", "hint")
        layout.addWidget(self.only_note)
        layout.addWidget(_divider())
        row = QHBoxLayout()
        row.setSpacing(10)
        self.dismiss_button = button("Dismiss", self._on_dismiss, tip="Hide this face and the ones just like it. Nothing is deleted, and Dismissed can bring them back.")
        row.addWidget(self.dismiss_button, alignment=Qt.AlignmentFlag.AlignTop)
        self.dismiss_note = label("", "hint")
        row.addWidget(self.dismiss_note, 1)
        layout.addLayout(row)
        layout.addStretch(1)
        self._gates["panel"].append((self.dismiss_button, collisions.PEOPLE_EDIT, ""))
        self._sync_panel_words()

    def _show_other(self) -> None:
        """Under a question: also show the names, the name box and Dismiss. Changes nothing."""
        self._panel_more = True
        self._render_panel()
        self._sync_buttons()

    def _sync_panel_words(self) -> None:
        """The numbers in the panel, after a face was clicked out or back in, or a letter typed."""
        unit = self.selected_unit()
        if unit is None:
            return
        kept = self._kept(unit)
        these = "this face" if kept == 1 else f"these {kept:,} faces"
        if self.panel_yes is not None and self.panel_no is not None:
            out = unit.faces - kept
            self.panel_yes.setText(yes_words(kept, some=out > 0))
            _tip(self.panel_yes, f"Adds {these} to {unit.person_name}.")
            _tip(self.panel_no, f"Someone else. PhotoFlow stops asking about {unit.person_name} for {these}.")
            # Said only once a face is out: what becomes of it.
            self.answer_note.setText(
                f"The {count_words(out)} you took out {'stays' if out == 1 else 'stay'} under Who is this? and {'is' if out == 1 else 'are'} "
                f"not asked about {unit.person_name} again."
                if out else ""
            )
            self.answer_note.setVisible(out > 0)
        if self.name_button is None:
            return
        self.name_button.setText(name_button_words(self._name_text, kept))
        if self.pick_label is not None:
            self.pick_label.setText(f"Someone else? One click names {these}." if self.panel_yes is not None else f"Who is it? One click names {these}.")
        self.only_note.setText(
            f"Only {'this face gets' if kept == 1 else f'these {kept:,} get'} the name. Faces that look less like this one are asked about afterwards, a yes or no each."
        )
        self.dismiss_note.setText(dismiss_words(unit.faces))

    def _toggle_out(self, face_id: int) -> None:
        if face_id in self._excluded:
            self._excluded.discard(face_id)
        else:
            self._excluded.add(face_id)
        view = self.sample_views.get(face_id)
        if view is not None:
            view.set_out(face_id in self._excluded)
        self._sync_panel_words()
        self._sync_cards()
        self._sync_buttons()

    def _on_name_typed(self, text: str) -> None:
        self._name_text = text
        self._sync_panel_words()
        self._sync_buttons()

    # -- one person's page ---------------------------------------------------

    def open_person(self, person_id: int) -> None:
        self._person_mode, self._picked_face, self._renaming = "photos", None, False
        self._selected, self._excluded, self._name_text, self._panel_more = None, set(), "", False
        self._read(person=person_id, dismissed=False, unit=None, person_faces_offset=0)

    def open_dismissed(self) -> None:
        self._selected, self._excluded, self._name_text, self._panel_more = None, set(), "", False
        self._dismissed_wanted = DISMISSED_PAGE
        self._read(dismissed=True, person=None, unit=None)

    def back_to_people(self) -> None:
        self._read(person=None, dismissed=False)

    def _back_row(self, picture: QWidget | None, text: str, sub: str) -> QHBoxLayout:
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(
            button("\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK} People", self.back_to_people, variant="ghost", tip="Back to the People page."),
            alignment=Qt.AlignmentFlag.AlignVCenter,
        )
        if picture is not None:
            head.addWidget(picture)
        words = QVBoxLayout()
        words.setSpacing(2)
        words.addWidget(label(text, "page-title", wrap=False))
        words.addWidget(label(sub, "muted"))
        head.addLayout(words, 1)
        return head

    def _render_person(self, page: PersonPage) -> None:
        self._gates["person"] = []
        self.question_cards = {}
        clear(self.person_layout)
        person = page.person
        people = {entry.id: entry for entry in self.view.people}
        cover = FaceView(self._crop(person.cover.crop_key) if person.cover else None, 46, round_=True)
        head = self._back_row(cover, person.name, f"{count_words(person.faces)} in {count_words(page.photos, 'photo')}")
        self.photos_toggle = button("Photos", lambda: self._set_person_mode("photos"))
        self.faces_toggle = button("Faces", lambda: self._set_person_mode("faces"), tip=f"Every face of {person.name}, to take a wrong one out.")
        for toggle, mode in ((self.photos_toggle, "photos"), (self.faces_toggle, "faces")):
            toggle.setCheckable(True)
            toggle.setChecked(self._person_mode == mode)
            head.addWidget(toggle)
        self.rename_button = button("Rename", self._start_rename)
        head.addWidget(self.rename_button)
        self.person_more = QPushButton("\N{MIDLINE HORIZONTAL ELLIPSIS}")
        self.person_more.setToolTip(f"More: remove the name, or remove {person.name}'s face data.")
        self.person_menu = QMenu(self.person_more)
        self.person_menu.setToolTipsVisible(True)
        self.unname_action = QAction("Remove the name...", self.person_menu)
        self.unname_action.setProperty("usual_tip", "The faces go back under Who is this? Nothing is deleted. PhotoFlow asks first, with the number.")
        self.unname_action.triggered.connect(lambda: self.ask_unname(person))
        self.remove_person_action = QAction(f"Remove face data for {person.name}...", self.person_menu)
        self.remove_person_action.setProperty("usual_tip", f"PhotoFlow asks first, with the number. It can be brought back for {KEPT_DAYS} days.")
        self.remove_person_action.triggered.connect(lambda: self.ask_remove(person))
        self.person_menu.addAction(self.unname_action)
        self.person_menu.addAction(self.remove_person_action)
        self.person_more.setMenu(self.person_menu)
        head.addWidget(self.person_more)
        self.person_layout.addLayout(head)
        self._gates["person"].append((self.rename_button, collisions.PEOPLE_EDIT, ""))
        if self._renaming:
            row = QHBoxLayout()
            self.rename_edit = QLineEdit(person.name)
            self.rename_edit.setMaxLength(80)
            self.rename_edit.returnPressed.connect(self._on_rename)
            row.addWidget(self.rename_edit, 1)
            save = button("Save the name", self._on_rename, variant="primary")
            row.addWidget(save)
            row.addWidget(button("Cancel", self._stop_rename, variant="ghost"))
            self._gates["person"].append((save, collisions.PEOPLE_EDIT, ""))
            self.person_layout.addLayout(row)
        self.person_note = busy_note()
        self.person_layout.addWidget(self.person_note)

        scroll, body = _scroll()
        if self._person_mode == "faces":
            self._render_person_faces(page, body)
        else:
            self._render_person_photos(page, body)
        body.addStretch(1)
        self.person_layout.addWidget(scroll, 1)

        if self.view.questions_on:
            strip, layout = card((16, 12, 16, 14), 6)
            top = QHBoxLayout()
            top.setSpacing(10)
            top.addWidget(label(f"Is this {person.name}?", "subhead", wrap=False))
            if page.question_faces:
                looks = "looks" if page.question_faces == 1 else "look"
                top.addWidget(label(f"{count_words(page.question_faces)} {looks} a bit like {person.name}. PhotoFlow is not sure, so it asks instead of guessing.", "muted"), 1)
            else:
                top.addWidget(label(f"Nothing to ask about {person.name} right now.", "muted"), 1)
            layout.addLayout(top)
            if page.questions:
                layout.addWidget(label(
                    f"Yes adds the face to {person.name}.     No means it is someone else: PhotoFlow stops asking about {person.name} for that face, "
                    "and it stays under Who is this?",
                    "label",
                ))
                room = self.width() - 64 if self.width() > 500 else 1000
                layout.addLayout(self._question_row(page.questions, page.question_faces, people, "person", room, month_for_many=True))
            self.person_layout.addWidget(strip)

    def _render_person_photos(self, page: PersonPage, body: QVBoxLayout) -> None:
        if not page.photo_rows:
            body.addWidget(label("No photos to show yet.", "hint"))
            return
        cache = ThumbnailCache(self.view.thumbnails_root)
        month: object = object()
        grid: QGridLayout | None = None
        index = 0
        for photo in page.photo_rows:
            if photo.month != month:
                month = photo.month
                head = label(month_words(photo.month) or "No date", "ui", wrap=False)
                head.setStyleSheet("font-weight: 700;")
                body.addWidget(head)
                grid = QGridLayout()
                grid.setSpacing(8)
                grid.setColumnStretch(PHOTO_COLUMNS, 1)
                body.addLayout(grid)
                index = 0
            picture = QLabel()
            picture.setFixedSize(*PHOTO_SIZE)
            picture.setPixmap(_photo_pixmap(cache.path_for(photo.file_id, photo.sha256, SIZE_GRID), *PHOTO_SIZE))
            assert grid is not None
            grid.addWidget(picture, index // PHOTO_COLUMNS, index % PHOTO_COLUMNS)
            index += 1
        if page.photos > len(page.photo_rows):
            row = QHBoxLayout()
            row.addWidget(label(f"These are the newest {PERSON_PHOTOS}. {page.person.name} is in {page.photos:,}.", "hint"))
            if self._window is not None:
                row.addWidget(_small(button(f"See all {page.photos:,} in Photos", lambda: self._open_in_photos(page.person))))
            row.addStretch(1)
            body.addLayout(row)

    def _render_person_faces(self, page: PersonPage, body: QVBoxLayout) -> None:
        person = page.person
        row = QHBoxLayout()
        self.not_them_button = button(
            f"Not {person.name}", self._on_take_out,
            tip=f"Take the picked face out of {person.name}. It goes back under Who is this? and is not asked about {person.name} again.",
        )
        row.addWidget(self.not_them_button)
        row.addWidget(label(f"Pick a face that is not {person.name}, then press the button. It goes back under Who is this?", "hint"), 1)
        body.addLayout(row)
        self._gates["person"].append((self.not_them_button, collisions.PEOPLE_EDIT, "" if self._picked_face is not None else "Pick a face first."))
        self.newer_faces_button = self.older_faces_button = None
        if person.faces > len(page.faces):
            # Every face can be reached, a screen at a time, so a wrong one put with them long ago can still be taken out.
            first, last = page.faces_offset + 1, page.faces_offset + len(page.faces)
            more = QHBoxLayout()
            more.setSpacing(10)
            self.newer_faces_button = _small(button("\N{SINGLE LEFT-POINTING ANGLE QUOTATION MARK} Newer", lambda: self._on_person_faces(older=False)))
            self.older_faces_button = _small(button("Older \N{SINGLE RIGHT-POINTING ANGLE QUOTATION MARK}", lambda: self._on_person_faces(older=True)))
            offer(self.newer_faces_button, page.faces_offset > 0, "These are the newest faces.")
            offer(self.older_faces_button, last < person.faces, "These are the oldest faces.")
            more.addWidget(self.newer_faces_button)
            more.addWidget(self.older_faces_button)
            more.addWidget(label(f"Faces {first:,} to {last:,} of {person.faces:,}, the newest first, {PERSON_FACES} at a time.", "hint"), 1)
            body.addLayout(more)
        grid = QGridLayout()
        grid.setSpacing(8)
        self.face_views: dict[int, FaceView] = {}
        for index, face in enumerate(page.faces):
            view = FaceView(self._crop(face.crop_key), 76)
            view.setCursor(Qt.CursorShape.PointingHandCursor)
            view.set_ring(ACCENT if face.face_id == self._picked_face else None)
            view.clicked.connect(lambda face_id=face.face_id: self._pick_face(face_id))
            self.face_views[face.face_id] = view
            grid.addWidget(view, index // FACE_COLUMNS, index % FACE_COLUMNS)
        grid.setColumnStretch(FACE_COLUMNS, 1)
        body.addLayout(grid)

    def _redraw_person(self) -> None:
        if self.view is not None and self.view.person is not None:
            self._render_person(self.view.person)
            self._sync_buttons()

    def _set_person_mode(self, mode: str) -> None:
        self._person_mode, self._picked_face = mode, None
        self._redraw_person()

    def _pick_face(self, face_id: int) -> None:
        self._picked_face = face_id if face_id != self._picked_face else None
        self._redraw_person()

    def _start_rename(self) -> None:
        self._renaming = True
        self._redraw_person()
        if self.view is not None and self.view.person is not None:
            self.rename_edit.setFocus()
            self.rename_edit.selectAll()

    def _stop_rename(self) -> None:
        self._renaming = False
        self._redraw_person()

    def _open_in_photos(self, person: NamedPerson) -> None:
        if self._window is None:
            return
        from photoflow.browser import BrowserFilter

        self._window.open_browser_with(BrowserFilter(person=f"#{person.id}"))

    # -- the Dismissed page ---------------------------------------------------

    def _render_dismissed(self) -> None:
        view = self.view
        self._gates["dismissed"] = []
        clear(self.dismissed_layout)
        self.dismissed_layout.addLayout(self._back_row(
            None, "Dismissed",
            "Faces you said not to keep track of. PhotoFlow does not ask about them and leaves them out of People. Nothing here is deleted.",
        ))
        self.dismissed_note = busy_note()
        self.dismissed_layout.addWidget(self.dismissed_note)
        entries = view.dismissed or ()
        faces = sum(entry.faces for entry in entries)
        times = f"{len(entries):,} time{'s' if len(entries) != 1 else ''}"
        hint = f"{count_words(faces)}, dismissed {times}. Bring back puts them under Who is this? again." if entries else "Nothing is dismissed."
        self.dismissed_layout.addLayout(_section("Dismissed faces", hint))
        self.bring_back_buttons: dict[int, QPushButton] = {}
        self.restore_buttons: dict[int, QPushButton] = {}
        self.erase_buttons: dict[int, QPushButton] = {}
        scroll, body = _scroll()
        body.setSpacing(10)
        grid = QGridLayout()
        grid.setSpacing(12)
        grid.setColumnStretch(GRID_COLUMNS, 1)
        body.addLayout(grid)
        # The newest dismissals first, a screenful at a time; "Show more" adds the next below what is drawn.
        self._dismissed_grid, self._dismissed_drawn = grid, 0
        self.dismissed_shown = label("", "hint", wrap=False)
        self.dismissed_more_button = _small(button("Show more", self._on_more_dismissed))
        pager = QHBoxLayout()
        pager.setSpacing(10)
        pager.addWidget(self.dismissed_shown)
        pager.addWidget(self.dismissed_more_button)
        pager.addStretch(1)
        body.addLayout(pager)
        self._draw_dismissed(max(DISMISSED_PAGE, self._dismissed_wanted))
        body.addSpacing(8)
        body.addLayout(_section(
            "Removed face data",
            f"Kept for {KEPT_DAYS} days in case it was a mistake, then erased for good." if view.removed else "Nothing has been removed.",
        ))
        for entry in view.removed:
            frame, layout = card((14, 10, 14, 10), 4)
            frame.setMaximumWidth(780)
            row = QHBoxLayout()
            row.setSpacing(14)
            if entry.crop_keys:
                row.addWidget(pile([self._crop(key) for key in entry.crop_keys], 38))
            words = QVBoxLayout()
            words.setSpacing(1)
            what = f", named {entry.name}" if entry.name else (", every face PhotoFlow had found" if entry.scope == "all" else ", no name")
            head = label(count_words(entry.faces) + what, "ui", wrap=False)
            head.setStyleSheet("font-weight: 700;")
            words.addWidget(head)
            words.addWidget(label(f"Removed {when_words(entry.removed_at)}. Erased for good on {when_words(entry.erase_after)}.", "hint"))
            row.addLayout(words, 1)
            action = collisions.FORGET_FACES if entry.scope == "all" else collisions.PEOPLE_EDIT
            back = _small(button("Bring back", lambda e=entry: self._on_restore(e), tip=f"Put back the face data for {count_words(entry.faces)} as it was."))
            erase = _small(button("Erase now...", lambda e=entry: self.ask_erase(e), variant="ghost", tip="Erase it for good today. PhotoFlow asks first."))
            row.addWidget(back)
            row.addWidget(erase)
            self.restore_buttons[entry.id], self.erase_buttons[entry.id] = back, erase
            self._gates["dismissed"].extend([(back, action, ""), (erase, action, "")])
            layout.addLayout(row)
            body.addWidget(frame)
        body.addStretch(1)
        self.dismissed_layout.addWidget(scroll, 1)

    def _draw_dismissed(self, upto: int) -> None:
        """Draw the dismissals not drawn yet, up to the newest `upto` of them, and say how many of how many are on screen."""
        entries = (self.view.dismissed if self.view is not None else None) or ()
        grid = self._dismissed_grid
        last = min(int(upto), len(entries))
        for index in range(self._dismissed_drawn, last):
            entry = entries[index]
            frame, layout = card((12, 12, 12, 12), 4)
            frame.setFixedWidth(146)
            layout.addWidget(FaceView(self._crop(entry.face.crop_key), 92), alignment=Qt.AlignmentFlag.AlignHCenter)
            count = label(count_words(entry.faces), "ui", wrap=False)
            count.setStyleSheet("font-weight: 700;")
            count.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            layout.addWidget(count)
            when = label(f"Dismissed {when_words(entry.dismissed_at)}", "hint", wrap=False)
            when.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            layout.addWidget(when)
            these = "this face" if entry.faces <= 1 else f"these {entry.faces:,} faces"
            back = _small(button("Bring back", lambda e=entry: self._on_bring_back(e), tip=f"Put {these} under Who is this? again."))
            layout.addWidget(back, alignment=Qt.AlignmentFlag.AlignHCenter)
            self.bring_back_buttons[entry.id] = back
            self._gates["dismissed"].append((back, collisions.PEOPLE_EDIT, ""))
            grid.addWidget(frame, index // GRID_COLUMNS, index % GRID_COLUMNS)
        self._dismissed_drawn = max(self._dismissed_drawn, last)
        rest = len(entries) - self._dismissed_drawn
        self.dismissed_shown.setText(f"Showing the newest {self._dismissed_drawn:,} of {len(entries):,} dismissals." if rest > 0 else "")
        self.dismissed_shown.setVisible(rest > 0)
        self.dismissed_more_button.setText(f"Show {min(rest, DISMISSED_PAGE):,} more")
        self.dismissed_more_button.setVisible(rest > 0)

    def _on_more_dismissed(self) -> None:
        self._dismissed_wanted = self._dismissed_drawn + DISMISSED_PAGE
        self._draw_dismissed(self._dismissed_wanted)
        self._sync_buttons()

    # -- greying -------------------------------------------------------------

    def _sync_buttons(self) -> None:
        """Offer each button, or grey it with the reason in its tip. Called on a new view, a pick and whenever the work in hand changes."""
        waiting = self._not_ready()
        view = self.view
        busy = {
            action: collisions.blocked(self._controller, action)
            for action in (collisions.FACE_MODELS_DOWNLOAD, collisions.FIND_FACES, collisions.RESCAN_FACES, collisions.PEOPLE_EDIT, collisions.FORGET_FACES)
        }
        shown: list[str] = []

        def decide(control, action: str, missing: str) -> None:
            """`missing` is what the page itself lacks for this button; a collision is said only when the button would otherwise be live."""
            why = waiting or missing or busy[action]
            if why and not (waiting or missing):
                shown.append(why)
            if isinstance(control, QAction):
                control.setEnabled(not why)
                control.setToolTip(why or control.property("usual_tip") or "")
            else:
                offer(control, not why, why)

        cannot_scan = ""
        if view is not None and not waiting and not view.can_run:
            cannot_scan = (
                "The face models are not downloaded yet." if not view.models.models_present
                else "This copy of PhotoFlow cannot look for faces." if not view.models.ready
                else "PhotoFlow has nothing set up to look for faces with. See Settings, Advanced."
            )
        scanned = view is not None and view.totals.scanned_files > 0
        decide(self.download_button, collisions.FACE_MODELS_DOWNLOAD, "The face models are already downloaded." if view is not None and view.models.models_present else "")
        decide(self.look_action, collisions.FIND_FACES, cannot_scan)
        decide(self.rescan_action, collisions.RESCAN_FACES, cannot_scan or ("" if scanned else "No photo has been looked at for faces yet."))
        decide(self.remove_all_action, collisions.FORGET_FACES, "" if view is not None and view.totals.faces > 0 else "There is no face data to remove.")
        offer(self.dismissed_button, not waiting, waiting)
        page = self.stack.currentWidget()
        parts = ["bar"] + (["person"] if page is self.person_page else ["dismissed"] if page is self.dismissed_page else ["main", "panel"])
        if self.sheet.isVisible():
            parts.append("sheet")
        for part in parts:
            for control, action, missing in self._gates[part]:
                decide(control, action, missing)
        if page is self.main_page and self.selected_unit() is not None and self.name_button is not None:
            decide(self.name_button, collisions.PEOPLE_EDIT, "" if " ".join(self._name_text.split()) else "Type a name first.")
        if page is self.person_page and self.unname_action is not None:
            for control in (self.unname_action, self.remove_person_action):
                decide(control, collisions.PEOPLE_EDIT, "")
        notes = {self.main_page: self.busy_note, self.person_page: self.person_note, self.dismissed_page: self.dismissed_note}
        current = notes.get(page) or self.busy_note
        for note in {self.busy_note, self.person_note, self.dismissed_note} - {None}:
            show_note(note, (shown[0] if shown else "") if note is current else "")

    # -- changes -------------------------------------------------------------

    def _try(self, make: Callable[[], object]) -> bool:
        try:
            make()
        except FacesError as exc:
            self._say(str(exc), error=True)
            return False
        return True

    def _on_name(self, name: str) -> None:
        unit = self.selected_unit()
        if unit is not None:
            self._try(lambda: self.model.name(unit, name, sorted(self._excluded & set(unit.face_ids))))

    def _on_dismiss(self) -> None:
        unit = self.selected_unit()
        if unit is not None:
            self._try(lambda: self.model.dismiss(unit))

    def _on_answer(self, unit: FaceUnit, *, yes: bool) -> None:
        # The faces clicked out in the panel are out of the answer, whether it is given there or on the card.
        out = sorted(self._excluded & set(unit.face_ids)) if unit.lead.face_id == self._selected else []
        self._try(lambda: self.model.answer(unit, yes=yes, exclude=out))

    def _on_undo(self) -> None:
        self._fresh = None
        self._try(self.model.undo)

    def _on_take_out(self) -> None:
        if self._picked_face is not None:
            face_id, self._picked_face = self._picked_face, None
            self._try(lambda: self.model.take_out(face_id))

    def _on_rename(self) -> None:
        if self.view is None or self.view.person is None:
            return
        person = self.view.person.person
        if self._try(lambda: self.model.rename(person.id, self.rename_edit.text())):
            self._renaming = False

    def _on_bring_back(self, entry) -> None:
        self._try(lambda: self.model.bring_back(entry))

    def _on_restore(self, entry) -> None:
        self._try(lambda: self.model.restore(entry))

    def _on_person_faces(self, *, older: bool) -> None:
        if self._controller is not None and self._config is not None:
            self._picked_face = None
            self._controller.submit(self.model.person_faces(older=older))

    def _on_more_faces(self) -> None:
        if self._controller is not None and self._config is not None:
            self._controller.submit(self.model.more_faces())

    def _on_download(self) -> None:
        if self._try(self.model.download_models):
            self._say("Downloading the face models. This page says when they are here.")

    def _on_scan(self, *, refresh: bool) -> None:
        if self._try(lambda: self.model.scan(refresh=refresh)):
            self._say("PhotoFlow is looking for faces. Home says when it starts and when it is done.")

    # -- the count box ---------------------------------------------------------

    def ask_remove(self, person: NamedPerson | None) -> None:
        """The question before face data is removed: the person, the number, what goes, what stays and how it is undone."""
        try:
            request = self.model.remove_request(person)
        except FacesError as exc:
            self._say(str(exc), error=True)
            return
        faces = int(request.expect or 0)
        page = self.view.person if self.view is not None else None
        mine = page is not None and person is not None and page.person.id == person.id
        if person is not None:
            crops = [self._crop(face.crop_key) for face in (page.faces[:5] if mine else ())]
            photos = page.photos if mine else 0
            title = f"Remove face data for {person.name}?"
            removes = (
                f"The name {person.name}, the {faces:,} small face picture{'s' if faces != 1 else ''} PhotoFlow cut out of your photos, "
                f"your yes and no answers about {person.name}, and what it learned about these faces."
            )
            undo = f"Bring it back from Dismissed at any time in the next {KEPT_DAYS} days. After that it is erased for good."
            keep, hint = f"Keep {person.name}", "Only want the name gone? Use Remove the name instead."
        else:
            crops = [self._crop(unit.lead.crop_key) for unit in (self.view.who[:5] if self.view is not None else ())]
            photos = 0
            title = "Remove all face data?"
            removes = (
                f"Every name, every yes, no and dismissal, the {faces:,} small face picture{'s' if faces != 1 else ''} PhotoFlow cut out of your photos, "
                "and what it learned about them."
            )
            undo = (
                f"Bring it back from Dismissed at any time in the next {KEPT_DAYS} days. After that it is erased for good, "
                "and PhotoFlow starts looking for faces again while AI is on."
            )
            keep, hint = "Keep everything", "Turn AI off in Settings if PhotoFlow should stop looking for faces."
        shown = [crop for crop in crops if crop is not None]
        self.sheet.ask(
            title=title,
            count=count_words(faces),
            sub=f"in {count_words(photos, 'photo')}" if photos else "",
            faces=shown,
            more=f"and {faces - len(shown):,} more" if faces > len(shown) and shown else "",
            rows=(("Removes", removes), ("Keeps", "Every photo. Nothing in your library, in iCloud or in a photo book changes."), ("Undo", undo)),
            hint=hint,
            keep=keep,
            go=remove_words(faces),
            on_go=lambda: self._try(lambda: self.model.send(request)),
        )
        self._gate_sheet(collisions.FORGET_FACES if person is None else collisions.PEOPLE_EDIT)

    def _gate_sheet(self, action: str) -> None:
        """The count box's red button greys, with the reason, for the same work as the control that opened the box."""
        self.sheet.go_button.setProperty("usual_tip", "")
        self._gates["sheet"] = [(self.sheet.go_button, action, "")]
        self._sync_buttons()

    def ask_unname(self, person: NamedPerson) -> None:
        request = self.model.unname_request(person)
        faces = int(request.expect or 0)
        self.sheet.ask(
            title=f"Remove the name {person.name}?",
            count=count_words(faces),
            sub="",
            faces=[self._crop(person.cover.crop_key)] if person.cover else [],
            more="",
            rows=(
                ("Removes", f"Only the name. The {count_words(faces)} go{'es' if faces == 1 else ''} back under Who is this?"),
                ("Keeps", "Every face and every photo. Nothing is deleted."),
                ("Undo", "Undo straight afterwards, or name them again."),
            ),
            hint="",
            keep=f"Keep {person.name}",
            go=f"Remove the name from {count_words(faces)}",
            on_go=lambda: self._try(lambda: self.model.send(request)),
        )
        self._gate_sheet(collisions.PEOPLE_EDIT)

    def ask_erase(self, entry) -> None:
        request = self.model.erase_request(entry)
        faces = int(request.expect or 0)
        self.sheet.ask(
            title="Erase this face data for good?",
            count=count_words(faces),
            sub=f"named {entry.name}" if entry.name else "",
            faces=[self._crop(key) for key in entry.crop_keys],
            more="",
            rows=(
                ("Removes", f"The {count_words(faces, 'small face picture')} PhotoFlow cut out and what it learned about them, today, for good."),
                ("Keeps", "Every photo. Nothing in your library, in iCloud or in a photo book changes."),
                ("Undo", "None. After this it cannot be brought back."),
            ),
            hint=f"Left alone, it is erased on {when_words(entry.erase_after)}.",
            keep="Keep it for now",
            go=erase_words(faces),
            on_go=lambda: self._try(lambda: self.model.send(request)),
        )
        self._gate_sheet(collisions.FORGET_FACES if entry.scope == "all" else collisions.PEOPLE_EDIT)
