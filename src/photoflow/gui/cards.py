"""The small pieces the one-page Settings is drawn from: cards, rows, a switch, pills and link buttons.

Nothing here knows about the config or the engine. Colours come from the
application palette (which the light and dark themes both set), so the same
widgets read correctly in either theme without a rule in the stylesheet.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

__all__ = [
    "AVATAR_COLORS",
    "Card",
    "ElidedLabel",
    "Glyph",
    "NavRow",
    "Row",
    "Toggle",
    "avatar",
    "link_button",
    "muted",
    "pill",
    "repolish",
    "section",
    "set_pill",
    "title_label",
]

#: One colour per person, in the order people are listed. White initials read on all of them.
AVATAR_COLORS = ("#7c3aed", "#db2777", "#0d9488", "#d97706", "#2563eb", "#4d7c0f")

_LINK_STYLE = (
    "QPushButton { border: none; background: transparent; color: palette(link); padding: 4px 6px; }"
    "QPushButton:hover { text-decoration: underline; background: transparent; }"
    "QPushButton:disabled { color: palette(placeholder-text); background: transparent; border: none; }"
)


class ElidedLabel(QLabel):
    """A one-line label that shortens the middle of a long path instead of widening its row."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:
        self._full = text
        self.setToolTip(text)
        super().setText(text)
        self.updateGeometry()

    def text(self) -> str:
        return self._full

    def minimumSizeHint(self) -> QSize:
        return QSize(40, QFontMetrics(self.font()).height() + 2)

    def sizeHint(self) -> QSize:
        metrics = QFontMetrics(self.font())
        return QSize(metrics.horizontalAdvance(self._full) + 4, metrics.height() + 2)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        metrics = QFontMetrics(self.font())
        shown = metrics.elidedText(self._full, Qt.TextElideMode.ElideMiddle, self.width())
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, shown)


def repolish(widget: QWidget) -> None:
    """Re-read the stylesheet after a property such as `status` changed."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def muted(text: str = "", *, size: float = 11.5) -> QLabel:
    widget = QLabel(text)
    widget.setProperty("lattice", "muted")
    widget.setWordWrap(True)
    widget.setStyleSheet(f"font-size: {size}px;")
    return widget


def title_label(text: str, *, size: float = 13) -> QLabel:
    widget = QLabel(text)
    widget.setStyleSheet(f"font-size: {size}px; font-weight: 600;")
    return widget


def section(text: str) -> QLabel:
    """A group heading above a card."""
    widget = QLabel(text)
    widget.setStyleSheet("font-size: 14px; font-weight: 650;")
    return widget


def link_button(text: str) -> QPushButton:
    """A button that reads as a blue link, for the quiet actions (Remove, Add a folder)."""
    widget = QPushButton(text)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.setFlat(True)
    widget.setStyleSheet(_LINK_STYLE)
    return widget


def pill(text: str = "", status: str | None = None) -> QLabel:
    """A small rounded status tag. `status` is ok, warn, bad, info or None (grey)."""
    widget = QLabel(text)
    widget.setProperty("lattice", "pill")
    widget.setProperty("status", status)
    widget.setStyleSheet("border-radius: 10px; padding: 3px 10px; font-size: 11.5px;")
    widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
    widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return widget


def set_pill(widget: QLabel, text: str, status: str | None) -> None:
    widget.setText(text)
    widget.setProperty("status", status if status in ("ok", "warn", "bad", "info") else None)
    repolish(widget)


def avatar(name: str, index: int = 0, size: int = 32) -> QLabel:
    """A coloured circle holding the first letter of a person's name."""
    widget = QLabel((name[:1] or "?").upper())
    widget.setFixedSize(size, size)
    widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
    widget.setStyleSheet(
        f"background: {AVATAR_COLORS[index % len(AVATAR_COLORS)]}; color: #ffffff; "
        f"font-weight: 700; font-size: {size * 0.42:.0f}px; border-radius: {size // 2}px;"
    )
    return widget


class Toggle(QCheckBox):
    """An on/off switch. It is a checkbox underneath, so it toggles, focuses and is read out like one."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(QSize(42, 24))

    def sizeHint(self) -> QSize:
        return QSize(42, 24)

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = self.palette()
        on = self.isChecked()
        track = QColor(palette.highlight().color() if on else palette.mid().color())
        if on and not self.isEnabled():
            track = QColor(palette.mid().color())
        if not self.isEnabled():
            track.setAlphaF(0.55)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(QRectF(1, 2, 40, 20), 10, 10)
        knob = QColor("#ffffff")
        if not self.isEnabled():
            knob.setAlphaF(0.8)
        painter.setBrush(knob)
        painter.drawEllipse(QPointF(31 if on else 11, 12), 8, 8)
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(palette.highlight().color(), 1.5))
            painter.drawRoundedRect(QRectF(0.75, 1.75, 40.5, 20.5), 10.5, 10.5)


class Row(QWidget):
    """One line in a card: a title with a muted line under it on the left, controls on the right."""

    def __init__(
        self, title: str, sub: str = "", *controls: QWidget, parent: QWidget | None = None, elide: bool = False
    ) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)
        text = QVBoxLayout()
        text.setSpacing(2)
        self.title = title_label(title)
        self.title.setWordWrap(True)
        text.addWidget(self.title)
        if elide:
            self.sub = ElidedLabel(sub)
            self.sub.setProperty("lattice", "muted")
            self.sub.setStyleSheet("font-size: 11.5px;")
        else:
            self.sub = muted(sub)
        self.sub.setVisible(elide or bool(sub))
        text.addWidget(self.sub)
        layout.addLayout(text, 1)
        self.controls = QHBoxLayout()
        self.controls.setSpacing(8)
        for widget in controls:
            self.controls.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(self.controls)

    def set_sub(self, text: str, status: str | None = None) -> None:
        self.sub.setText(text)
        self.sub.setVisible(bool(text) or isinstance(self.sub, ElidedLabel))
        self.sub.setProperty("lattice", "hint" if status == "bad" else "muted")
        self.sub.setProperty("status", status)
        repolish(self.sub)


class Card(QFrame):
    """A bordered group of rows with a hairline between them."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("lattice", "card")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._count = 0

    def add(self, widget: QWidget, *, divider: bool = True) -> QWidget:
        if self._count and divider:
            rule = QFrame()
            rule.setFixedHeight(1)
            rule.setStyleSheet("background: palette(mid); border: none; margin-left: 16px; margin-right: 16px;")
            self._layout.addWidget(rule)
        self._layout.addWidget(widget)
        self._count += 1
        return widget

    def clear(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        self._count = 0


class Glyph(QWidget):
    """A 20 px line icon drawn in the text colour: `sliders`, `help` or `info`."""

    def __init__(self, kind: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(20, 20)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = self.palette().windowText().color()
        color.setAlphaF(0.7)
        painter.setPen(QPen(color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if self.kind == "sliders":
            painter.drawLine(QPointF(3, 6), QPointF(17, 6))
            painter.drawLine(QPointF(3, 14), QPointF(17, 14))
            painter.setBrush(self.palette().window())
            painter.drawEllipse(QPointF(7, 6), 2.2, 2.2)
            painter.drawEllipse(QPointF(13, 14), 2.2, 2.2)
            return
        painter.drawEllipse(QRectF(2, 2, 16, 16))
        if self.kind == "help":
            painter.drawText(QRectF(2, 1.5, 16, 16), Qt.AlignmentFlag.AlignCenter, "?")
        else:
            painter.drawLine(QPointF(10, 9), QPointF(10, 14))
            painter.drawPoint(QPointF(10, 6.2))


class NavRow(QFrame):
    """A row that opens another page: icon, title, a muted line, and a chevron."""

    clicked = Signal()

    def __init__(self, kind: str, title: str, sub: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)
        layout.addWidget(Glyph(kind), 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(2)
        self.title = title_label(title)
        self.sub = muted(sub)
        text.addWidget(self.title)
        text.addWidget(self.sub)
        layout.addLayout(text, 1)
        chevron = QLabel("›")
        chevron.setStyleSheet("font-size: 20px;")
        chevron.setProperty("lattice", "muted")
        layout.addWidget(chevron)
        for child in self.findChildren(QLabel):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            return
        super().keyPressEvent(event)
