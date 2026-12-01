'Wrong-folder review with bounded photo groups and explicit move jobs.'

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from photoflow.gui import mismatch_model
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.home import button, clear, label
from photoflow.gui.mismatch_model import MismatchRequest, MismatchResult
from photoflow.mismatch import MismatchGroup, MismatchItem, MismatchView
from photoflow.thumbnails import (
    SIZE_GRID,
    SIZE_PREVIEW,
    ThumbnailCache,
    thumbnails_root_for,
)

__all__ = ["WrongFolderPage"]

#: A thumbnail in a group's row, and the big picture on the one-photo screen.
STRIP = QSize(86, 62)
BIG = QSize(340, 255)
#: How many pictures a group draws at first and adds each time its "more" link is pressed.
STRIP_MOST = 24
#: How many groups the list draws at first and adds with each "Show more"; and rows of the left-here list.
GROUPS_MOST = 20
LEFT_MOST = 50
AMBER = "#8a5a00"
GREEN = "#1a6b3c"
AMBER_DARK = "#e0a400"
GREEN_DARK = "#4cc38a"


class _Flow(QLayout):
    """Lays its widgets left to right and wraps to the next row, so a group of any size stays inside the window."""

    def __init__(self, parent=None, spacing: int = 8) -> None:
        super().__init__(parent)
        self._items = []
        self._gap = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._place(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect) -> None:
        super().setGeometry(rect)
        self._place(rect, apply=True)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def _place(self, rect, *, apply: bool) -> int:
        x, y, row = rect.x(), rect.y(), 0
        for item in self._items:
            hint = item.sizeHint()
            if x + hint.width() > rect.right() + 1 and row:
                x, y, row = rect.x(), y + row + self._gap, 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + self._gap
            row = max(row, hint.height())
        return y + row - rect.y()


class _Picture(QLabel):
    """A photo that can be clicked. A grey tile until its thumbnail exists."""

    clicked = Signal()

    def __init__(self, size: QSize, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setProperty("lattice", "hint")
        self.setStyleSheet("border-radius: 6px; background: rgba(128,128,128,0.18);")

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


def _link(text: str, action) -> QPushButton:
    """A text-only button: the picture's quiet "Leave here" and "The date is wrong"."""
    widget = QPushButton(text)
    widget.setProperty("variant", "ghost")
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.clicked.connect(action)
    return widget


class WrongFolderPage(QWidget):
    """The three screens. Constructed with the controller and config like every tab."""

    navigate = Signal(str)
    #: "The date is wrong": the Photos screen with this photo open, where its date can be changed.
    date_requested = Signal(int)

    def __init__(self, controller, config, context=None, parent=None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._config = config
        self.result: MismatchResult | None = None
        self._refresh_pending = False
        self._one: MismatchItem | None = None
        self._screen = "many"
        self._came_from_list = False
        self._note = ""
        self._asked: set[int] = set()
        self._pictures: list[tuple[_Picture, MismatchItem, str]] = []
        #: The pictures whose thumbnail is already painted, so a later pass looks only at the ones still grey.
        self._painted: set[int] = set()
        #: How many groups, and rows of the left-here list, the person has asked to see so far.
        self._groups_wanted = GROUPS_MOST
        self._left_wanted = LEFT_MOST

        outer = QVBoxLayout(self)
        outer.setContentsMargins(32, 22, 32, 24)
        outer.setSpacing(10)
        top = QHBoxLayout()
        self.back = _link("‹ Home", self._go_back)
        top.addWidget(self.back)
        top.addStretch(1)
        outer.addLayout(top)
        self.stack = QStackedWidget()
        # The page scrolls: a long list of photos must never push its own buttons off the screen.
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.stack)
        self.scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }")
        outer.addWidget(self.scroll, 1)
        self.many_page = QWidget()
        self.one_page = QWidget()
        self.left_page = QWidget()
        for page in (self.many_page, self.one_page, self.left_page):
            QVBoxLayout(page).setContentsMargins(0, 0, 0, 0)
            self.stack.addWidget(page)
        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)

    # -- the worker ----------------------------------------------------------

    def request_refresh(self) -> None:
        if self._config is None or self._controller is None or self._refresh_pending:
            return
        if self._controller.submit(Job(JobKind.MISMATCH_LIST, EVERY_SOURCE)):
            self._refresh_pending = True

    def reconfigure(self, config) -> None:
        self._config = config

    def _submit(self, action: str, ids) -> None:
        ids = tuple(int(i) for i in ids)
        if not ids or self._controller is None:
            return
        self._controller.submit(Job(JobKind.MISMATCH_ACTION, EVERY_SOURCE, mismatch=MismatchRequest(action, ids)))

    def _on_job_finished(self, result) -> None:
        kind = result.job.kind
        if kind in (JobKind.MISMATCH_LIST, JobKind.MISMATCH_ACTION):
            self._refresh_pending = False
            payload = result.payload
            if isinstance(payload, MismatchResult):
                self.render(payload)
            return
        if kind == JobKind.THUMBNAILS and self.result is not None and self.isVisible():
            # Only while the page is on screen: thumbnails are made in the background all the time.
            self._fill_pictures()

    # -- drawing -------------------------------------------------------------

    def render(self, result: MismatchResult) -> None:
        """Show what the worker read. After a click, say in a line what it did."""
        self.result = result
        words = mismatch_model.moved_words(result)
        if words:
            self._note = words
        view = result.view
        self._asked.clear()
        if self._screen == "one" and self._one is not None:
            current = next((item for item in view.items() if item.file_id == self._one.file_id), None)
            if current is None:
                # Moved, left, or fixed: back to the list, or to nothing left.
                self._screen = "many"
                self._one = None
            else:
                self._one = current
        if self._screen == "left" and not view.left:
            self._screen = "many"
        if self._screen == "many" and view.open == 1 and self._one is None:
            self._one = view.items()[0]
            self._screen = "one"
        self._draw()

    def _draw(self) -> None:
        view = self.result.view if self.result is not None else MismatchView(groups=(), left=())
        self._pictures = []
        self._painted = set()
        for page in (self.many_page, self.one_page, self.left_page):
            clear(page.layout())
        if self._screen == "one" and self._one is not None:
            self._draw_one(self._one, view)
            self.stack.setCurrentWidget(self.one_page)
            self.back.setText("‹ All photos in the wrong folder" if self._came_from_list and view.open > 1 else "‹ Home")
        elif self._screen == "left":
            self._draw_left(view)
            self.stack.setCurrentWidget(self.left_page)
            self.back.setText("‹ Back" if view.open else "‹ Home")
        else:
            self._draw_many(view)
            self.stack.setCurrentWidget(self.many_page)
            self.back.setText("‹ Home")
        self._fill_pictures()

    def _say(self, layout: QVBoxLayout) -> None:
        if self._note:
            note = label(self._note, "hint")
            layout.addWidget(note)

    def _draw_many(self, view: MismatchView) -> None:
        layout = self.many_page.layout()
        total = view.open
        if not total:
            layout.addWidget(label("No photos may be in the wrong folder", "page-title"))
            self._say(layout)
            layout.addWidget(label("Every photo you added sits in a folder that fits its date.", "body"))
            self._left_footer(layout, view)
            layout.addStretch(1)
            return
        head = QHBoxLayout()
        words = QVBoxLayout()
        words.addWidget(label(mismatch_model.page_title(total), "page-title"))
        words.addWidget(label(mismatch_model.page_subtitle(total), "muted"))
        head.addLayout(words, 1)
        head.addWidget(_link("Leave all here", lambda: self._submit(mismatch_model.LEAVE, [i.file_id for i in view.items()])), 0, Qt.AlignmentFlag.AlignBottom)
        head.addWidget(
            button(f"Move all {total:,}", lambda: self._submit(mismatch_model.MOVE, [i.file_id for i in view.items()]), primary=True),
            0, Qt.AlignmentFlag.AlignBottom,
        )
        layout.addLayout(head)
        self._say(layout)
        shown = min(len(view.groups), max(GROUPS_MOST, self._groups_wanted))
        for group in view.groups[:shown]:
            layout.addWidget(self._group_card(group))
        if shown < len(view.groups):
            rest = sum(len(group.items) for group in view.groups[shown:])
            layout.addLayout(self._pager(
                f"Showing {shown:,} of {len(view.groups):,} folders. The other {len(view.groups) - shown:,} hold {rest:,} "
                f"photo{'' if rest == 1 else 's'}.",
                self._more_groups,
            ))
        self._left_footer(layout, view)
        layout.addStretch(1)

    def _pager(self, words: str, more) -> QHBoxLayout:
        """The line under a list that is not all drawn: how much is, and the button that draws the next part."""
        row = QHBoxLayout()
        said = label(words, "muted")
        said.setWordWrap(False)
        row.addWidget(said)
        row.addWidget(button("Show more", more))
        row.addStretch(1)
        return row

    def _more_groups(self) -> None:
        self._groups_wanted = max(GROUPS_MOST, self._groups_wanted) + GROUPS_MOST
        self._draw()

    def _more_left(self) -> None:
        self._left_wanted = max(LEFT_MOST, self._left_wanted) + LEFT_MOST
        self._draw()

    def _group_card(self, group: MismatchGroup) -> QFrame:
        frame = QFrame()
        frame.setProperty("lattice", "card")
        box = QVBoxLayout(frame)
        box.setContentsMargins(18, 14, 18, 14)
        row = QHBoxLayout()
        row.setSpacing(10)
        where = label(f"In {mismatch_model.folder_words(group.folder)}", "subhead")
        where.setStyleSheet(f"color: {self._amber()}; font-weight: 600;")
        goes = label(f"Dated {mismatch_model.folder_words(group.dated)}", "subhead")
        goes.setStyleSheet(f"color: {self._green()}; font-weight: 600;")
        arrow = label("›", "muted")
        count = label(f"{len(group.items):,} photo{'' if len(group.items) == 1 else 's'}", "muted")
        for widget in (where, arrow, goes, count):
            widget.setWordWrap(False)
            row.addWidget(widget)
        row.addStretch(1)
        ids = [item.file_id for item in group.items]
        row.addWidget(_link("Leave here", lambda: self._submit(mismatch_model.LEAVE, ids)))
        row.addWidget(button(mismatch_model.move_label(len(ids)), lambda: self._submit(mismatch_model.MOVE, ids)))
        box.addLayout(row)
        strip = _Flow(spacing=8)
        box.addLayout(strip)
        more = _link("", lambda: draw(pressed=True))
        box.addWidget(more, 0, Qt.AlignmentFlag.AlignLeft)
        drawn = 0

        def draw(*, pressed: bool = False) -> None:
            """The next pictures of this group, after the ones drawn. The buttons above speak for all of them either way."""
            nonlocal drawn
            upto = min(len(group.items), drawn + STRIP_MOST)
            for item in group.items[drawn:upto]:
                picture = _Picture(STRIP)
                picture.setToolTip(item.name)
                picture.clicked.connect(lambda item=item: self._open_one(item))
                self._pictures.append((picture, item, SIZE_GRID))
                strip.addWidget(picture)
            drawn = upto
            rest = len(group.items) - drawn
            more.setText(f"Show the other {rest:,}" if rest <= STRIP_MOST else f"Show {STRIP_MOST:,} more ({rest:,} not shown)")
            more.setVisible(rest > 0)
            if pressed:
                self._fill_pictures()

        draw()
        return frame

    def _left_footer(self, layout: QVBoxLayout, view: MismatchView) -> None:
        if not view.left:
            return
        row = QHBoxLayout()
        n = len(view.left)
        said = label(f"{n:,} photo{'' if n == 1 else 's'} you chose to leave where they are.", "muted")
        said.setWordWrap(False)
        row.addWidget(said)
        row.addWidget(_link("See them", self._open_left))
        row.addStretch(1)
        layout.addLayout(row)

    def _draw_one(self, item: MismatchItem, view: MismatchView) -> None:
        layout = self.one_page.layout()
        layout.addWidget(label(mismatch_model.page_title(1), "page-title"))
        layout.addWidget(label(mismatch_model.page_subtitle(1), "muted"))
        self._say(layout)
        frame = QFrame()
        frame.setProperty("lattice", "card")
        row = QHBoxLayout(frame)
        row.setContentsMargins(22, 22, 22, 22)
        row.setSpacing(28)
        left = QVBoxLayout()
        picture = _Picture(BIG)
        self._pictures.append((picture, item, SIZE_PREVIEW))
        left.addWidget(picture)
        left.addWidget(label(mismatch_model.added_caption(item), "muted"))
        left.addStretch(1)
        row.addLayout(left)
        right = QVBoxLayout()
        right.setSpacing(8)
        right.addWidget(label(f"Taken {mismatch_model.taken_words(item.chosen)}", "page-title"))
        right.addWidget(label("The date comes from the photo itself.", "muted"))
        box = QFrame()
        box.setProperty("lattice", "card")
        grid = QVBoxLayout(box)
        grid.setContentsMargins(14, 8, 14, 8)
        for words, folder, colour in (
            ("It's in", item.folder, self._amber()),
            ("Its date says", item.dated, self._green()),
        ):
            line = QHBoxLayout()
            line.addWidget(label(words, "muted"), 1)
            value = label(mismatch_model.folder_words(folder), "subhead")
            value.setStyleSheet(f"color: {colour}; font-weight: 600;")
            value.setWordWrap(False)
            line.addWidget(value, 2)
            grid.addLayout(line)
        right.addWidget(box)
        buttons = QHBoxLayout()
        buttons.addWidget(button(mismatch_model.move_label(1, item.dated), lambda: self._submit(mismatch_model.MOVE, [item.file_id]), primary=True))
        buttons.addWidget(button("Leave it here", lambda: self._submit(mismatch_model.LEAVE, [item.file_id])))
        buttons.addStretch(1)
        right.addLayout(buttons)
        right.addWidget(_link("The date is wrong", lambda: self.date_requested.emit(item.file_id)), 0, Qt.AlignmentFlag.AlignLeft)
        right.addWidget(
            label(
                "Leave it here and PhotoFlow won't mention this photo again. "
                "Moving is safe: the old copy is only removed once the new one is checked.",
                "muted",
            )
        )
        right.addStretch(1)
        row.addLayout(right, 1)
        layout.addWidget(frame)
        self._left_footer(layout, view)
        layout.addStretch(1)

    def _draw_left(self, view: MismatchView) -> None:
        layout = self.left_page.layout()
        layout.addWidget(label("Photos you chose to leave where they are", "page-title"))
        layout.addWidget(label("PhotoFlow doesn't mention these. Take any of them back to hear about it again.", "muted"))
        self._say(layout)
        shown = min(len(view.left), max(LEFT_MOST, self._left_wanted))
        for item in view.left[:shown]:
            frame = QFrame()
            frame.setProperty("lattice", "card")
            row = QHBoxLayout(frame)
            row.setContentsMargins(14, 10, 14, 10)
            picture = _Picture(STRIP)
            self._pictures.append((picture, item, SIZE_GRID))
            row.addWidget(picture)
            words = QVBoxLayout()
            words.addWidget(label(mismatch_model.added_caption(item), "body"))
            words.addWidget(
                label(
                    f"It's in {mismatch_model.folder_words(item.folder)}. Its date says {mismatch_model.folder_words(item.dated)}.",
                    "muted",
                )
            )
            row.addLayout(words, 1)
            row.addWidget(button("Mention it again", lambda _=False, item=item: self._submit(mismatch_model.MENTION_AGAIN, [item.file_id])))
            layout.addWidget(frame)
        if shown < len(view.left):
            layout.addLayout(self._pager(f"Showing {shown:,} of {len(view.left):,} photos.", self._more_left))
        layout.addStretch(1)

    # -- navigation ----------------------------------------------------------

    def _open_one(self, item: MismatchItem) -> None:
        self._one = item
        self._screen = "one"
        self._came_from_list = True
        self._note = ""
        self._draw()

    def _open_left(self) -> None:
        self._screen = "left"
        self._note = ""
        self._draw()

    def _go_back(self) -> None:
        if self._screen == "one" and self._came_from_list and self.result is not None and self.result.view.open > 1:
            self._screen = "many"
            self._one = None
            self._draw()
        elif self._screen == "left" and self.result is not None and self.result.view.open:
            self._screen = "many"
            self._draw()
        else:
            self.navigate.emit("home")

    def open_left(self) -> None:
        """Home's "See them": the photos the owner chose to leave where they are, whether or not any are still in question."""
        self._note = ""
        self._one = None
        self._came_from_list = False
        self._screen = "left"
        self._left_wanted = LEFT_MOST
        if self.result is not None:
            self._draw()
        self.request_refresh()

    def open_notice(self) -> None:
        """Home's "Take a look": one photo opens its own screen, more than one opens the list."""
        self._note = ""
        self._came_from_list = False
        self._one = None
        self._screen = "many"
        self._groups_wanted = GROUPS_MOST
        if self.result is not None:
            self.render(self.result)
        self.request_refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.result is None:
            self.request_refresh()
        else:
            self._fill_pictures()  # thumbnails made while the page was not on screen

    # -- pictures --------------------------------------------------------------

    def _amber(self) -> str:
        return AMBER_DARK if self._dark() else AMBER

    def _green(self) -> str:
        return GREEN_DARK if self._dark() else GREEN

    def _dark(self) -> bool:
        from photoflow.gui.home import is_dark

        return is_dark(self)

    def _fill_pictures(self) -> None:
        """Paint each thumbnail that exists; ask the worker for the ones that do not, once."""
        if self._config is None:
            return
        cache = ThumbnailCache(thumbnails_root_for(self._config))
        missing: list[int] = []
        for picture, item, size in self._pictures:
            if id(picture) in self._painted:
                continue
            lookup = cache.lookup(item.file_id, item.sha256, size)
            pixmap = QPixmap(str(lookup.path)) if lookup.ready and lookup.path is not None else QPixmap()
            if not pixmap.isNull():
                picture.setPixmap(pixmap.scaled(picture.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
                self._painted.add(id(picture))
            elif item.file_id not in self._asked:
                missing.append(item.file_id)
        if missing and self._controller is not None:
            self._asked.update(missing)
            self._controller.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE, limit=len(missing), file_ids=tuple(missing)))
