"""The small pieces the People page is drawn from: a face picture, a face tile, and the count box.

Nothing here knows about the engine or the catalog. A face is a small
square JPEG the face pass cached beside the thumbnails; it is read from
disk by path and never an original. Colours come from the stylesheet's
own properties (`lattice`, `variant`, `status`) so the widgets follow the
light and dark themes without a rule of their own, except where a ring or
a scrim has no stylesheet word.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

__all__ = [
    "ACCENT",
    "OK",
    "ConfirmSheet",
    "FaceTile",
    "FaceView",
    "button",
    "card",
    "clear",
    "face_pixmap",
    "label",
    "pile",
]

#: The accent the selected face is ringed with, and the green of "just done" (the lattice tokens' values).
ACCENT = "#3987e5"
OK = "#199e70"
_PLACEHOLDER = "#2a3038"
_CACHE_SIZE = 600
_cache: OrderedDict[tuple[str, int, bool], QPixmap] = OrderedDict()


def label(text: str, role: str = "ui", status: str | None = None, *, wrap: bool = True) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    widget.setProperty("lattice", role)
    if status:
        widget.setProperty("status", status)
    return widget


def button(text: str, action: Callable[[], None] | None = None, *, variant: str | None = None, tip: str = "") -> QPushButton:
    widget = QPushButton(text)
    if action is not None:
        widget.clicked.connect(lambda _checked=False: action())
    if variant:
        widget.setProperty("variant", variant)
    if tip:
        widget.setToolTip(tip)
    return widget


def card(margins: tuple[int, int, int, int] = (14, 12, 14, 12), spacing: int = 8) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setProperty("lattice", "card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


def clear(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            clear(item.layout())


def face_pixmap(path: Path | str | None, size: int, *, round_: bool = False) -> QPixmap:
    """The crop at `path`, `size` pixels square with rounded corners (a circle with `round_`). A grey tile when there is no file."""
    key = (str(path or ""), int(size), bool(round_))
    found = _cache.get(key)
    if found is not None:
        _cache.move_to_end(key)
        return found
    source = QPixmap(str(path)) if path and Path(path).is_file() else QPixmap()
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    clip = QPainterPath()
    radius = size / 2 if round_ else max(4.0, size * 0.11)
    clip.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
    painter.setClipPath(clip)
    if source.isNull():
        painter.fillRect(0, 0, size, size, QColor(_PLACEHOLDER))
    else:
        scaled = source.scaled(QSize(size, size), Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap((size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled)
    painter.end()
    _cache[key] = out
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return out


class FaceView(QLabel):
    """One face picture. Clickable when a handler is connected; ringed when selected, struck through when taken out."""

    clicked = Signal()

    def __init__(self, path: Path | str | None, size: int, *, round_: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._path = path
        self._size = size
        self._round = round_
        self._ring: str | None = None
        self._out = False
        self.setFixedSize(size + 6, size + 6)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._draw()

    def set_ring(self, colour: str | None) -> None:
        if colour != self._ring:
            self._ring = colour
            self._draw()

    def set_out(self, out: bool) -> None:
        """Mark the face as taken out of what is about to be named: dimmed, with a line through it."""
        if out != self._out:
            self._out = out
            self._draw()

    @property
    def taken_out(self) -> bool:
        return self._out

    def _draw(self) -> None:
        size = self._size
        canvas = QPixmap(size + 6, size + 6)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._out:
            painter.setOpacity(0.3)
        painter.drawPixmap(3, 3, face_pixmap(self._path, size, round_=self._round))
        painter.setOpacity(1.0)
        radius = size / 2 if self._round else max(4.0, size * 0.11)
        if self._ring:
            painter.setPen(QPen(QColor(self._ring), 2.2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(1.5, 1.5, size + 3, size + 3), radius + 1.5, radius + 1.5)
        if self._out:
            painter.setPen(QPen(QColor("#d95926"), 2.4))
            painter.drawLine(8, size - 2, size - 2, 8)
        painter.end()
        self.setPixmap(canvas)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class FaceTile(QWidget):
    """A face with one line under it, as one thing to click: a tile of "Who is this?", a named person, a face of a person."""

    clicked = Signal()

    def __init__(
        self, path: Path | str | None, caption: str, *, size: int = 92, round_: bool = False, title: str = "", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.face = FaceView(path, size, round_=round_)
        self.face.clicked.connect(self.clicked.emit)
        layout.addWidget(self.face, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.title = None
        if title:
            self.title = label(title, "ui", wrap=False)
            self.title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            self.title.setStyleSheet("font-weight: 600;")
            layout.addWidget(self.title)
        self.caption = label(caption, "label", wrap=False)
        self.caption.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.caption)
        self.setFixedWidth(max(size + 6, 76 if title else size + 6))

    def set_selected(self, selected: bool) -> None:
        self.face.set_ring(ACCENT if selected else None)
        self.caption.setStyleSheet("color: #8fbcf5; font-weight: 600;" if selected else "")

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


def pile(paths: Sequence[Path | str | None], size: int, *, round_: bool = True, overlap: int = 10) -> QWidget:
    """A few faces overlapping in a row: "these and more"."""
    holder = QWidget()
    count = len(paths)
    holder.setFixedSize(max(size + 6, count * (size + 6) - max(0, count - 1) * overlap), size + 6)
    for index, path in enumerate(paths):
        view = FaceView(path, size, round_=round_, parent=holder)
        view.move(index * (size + 6 - overlap), 0)
        view.show()
    return holder


class ConfirmSheet(QFrame):
    """The count box: a question inside the window that names the number before face data is removed.

    It covers the page with a scrim and waits. The safe button has the
    focus, so Enter keeps; the red button repeats the count. Nothing here
    removes anything: `on_go` is called when the red button is pressed.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("people-confirm")
        self.setStyleSheet("QFrame#people-confirm { background: rgba(8, 10, 13, 168); }")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sheet = QFrame(self)
        self.sheet.setProperty("lattice", "sheet")
        self.sheet.setFixedWidth(540)
        outer.addWidget(self.sheet)
        layout = QVBoxLayout(self.sheet)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        header = QFrame(self.sheet)
        header.setProperty("lattice", "sheet-header")
        head = QHBoxLayout(header)
        head.setContentsMargins(20, 14, 20, 12)
        self.title = label("", "subhead", wrap=False)
        head.addWidget(self.title)
        layout.addWidget(header)

        body = QWidget(self.sheet)
        self._body = QVBoxLayout(body)
        self._body.setContentsMargins(20, 16, 20, 16)
        self._body.setSpacing(12)
        top = QHBoxLayout()
        top.setSpacing(14)
        numbers = QVBoxLayout()
        numbers.setSpacing(2)
        self.count = label("", "page-title", wrap=False)
        self.count.setStyleSheet("font-size: 26px; font-weight: 800;")
        self.sub = label("", "hint", wrap=False)
        numbers.addWidget(self.count)
        numbers.addWidget(self.sub)
        top.addLayout(numbers)
        top.addStretch(1)
        self._faces = QHBoxLayout()
        top.addLayout(self._faces)
        self.more = label("", "hint", wrap=False)
        top.addWidget(self.more)
        self._body.addLayout(top)
        self._rows = QGridLayout()
        self._rows.setHorizontalSpacing(14)
        self._rows.setVerticalSpacing(8)
        self._rows.setColumnStretch(1, 1)
        self._body.addLayout(self._rows)
        layout.addWidget(body)

        footer = QFrame(self.sheet)
        footer.setProperty("lattice", "sheet-footer")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(20, 12, 20, 12)
        foot.setSpacing(10)
        self.hint = label("", "hint")
        foot.addWidget(self.hint, 1)
        self.keep_button = button("Keep", self.close_sheet)
        self.go_button = button("Remove", self._go, variant="danger")
        foot.addWidget(self.keep_button)
        foot.addWidget(self.go_button)
        layout.addWidget(footer)
        self._on_go: Callable[[], None] | None = None
        self.hide()

    def ask(
        self,
        *,
        title: str,
        count: str,
        sub: str,
        faces: Sequence[Path | str | None],
        more: str,
        rows: Sequence[tuple[str, str]],
        hint: str,
        keep: str,
        go: str,
        on_go: Callable[[], None],
    ) -> None:
        self.title.setText(title)
        self.count.setText(count)
        self.sub.setText(sub)
        self.sub.setVisible(bool(sub))
        clear(self._faces)
        if faces:
            self._faces.addWidget(pile(list(faces), 44))
        self.more.setText(more)
        self.more.setVisible(bool(more))
        clear(self._rows)
        for index, (key, text) in enumerate(rows):
            name = label(key, "hint", wrap=False)
            name.setStyleSheet("font-weight: 700;")
            name.setAlignment(Qt.AlignmentFlag.AlignTop)
            self._rows.addWidget(name, index, 0)
            self._rows.addWidget(label(text, "ui"), index, 1)
        self.hint.setText(hint)
        self.keep_button.setText(keep)
        self.go_button.setText(go)
        self._on_go = on_go
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(0, 0, parent.width(), parent.height())
        self.show()
        self.raise_()
        self.keep_button.setDefault(True)
        self.keep_button.setFocus()

    def close_sheet(self) -> None:
        self._on_go = None
        self.hide()

    def _go(self) -> None:
        action, self._on_go = self._on_go, None
        self.hide()
        if action is not None:
            action()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt's name
        if event.key() == Qt.Key.Key_Escape:
            self.close_sheet()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt's name
        # A click on the scrim is not a click on the page under it.
        event.accept()

