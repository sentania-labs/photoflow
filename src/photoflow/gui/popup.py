"""Where a hand-placed popup goes so that all of it can be seen and reached.

Qt places a `QMenu` and a combo box's list inside the screen on its own. A
panel that the code opens itself (the Photos page's Filter panel is one) is
only put where it is told, and it was told "at the button's left edge, below
it". On a maximised window the button sits at the far right of the screen, so
most of the panel ended up past the screen's edge.

`place_popup` is the pure rule (rectangles in, a rectangle out, so it can be
tested with any screen size and any screen position). `show_popup_for` applies
it with the screen the button is really on, not the primary screen. Sizes and
positions here are Qt's device-independent ones, so Windows display scaling
(125 and 150 percent) is already taken into account by `availableGeometry`.
"""

from __future__ import annotations

from PySide6.QtCore import QMargins, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QGuiApplication, QScreen
from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

__all__ = ["place_popup", "screen_room_for", "scrollable_panel", "show_popup_for"]


def place_popup(size: QSize, anchor: QRect, available: QRect, gap: int = 0) -> QRect:
    """The rectangle a popup of `size` should take, opened from `anchor` inside `available`.

    Preference order, left to right: the popup's left edge on the anchor's
    left edge; failing that, its right edge on the anchor's right edge (open
    leftwards); failing that, as far right as the screen allows. Top to bottom:
    below the anchor; failing that, above it; failing that, kept inside the
    screen even if it then covers the anchor. A popup bigger than the screen is
    cut down to the screen's size (the caller scrolls its contents), so no
    part of the result is ever outside `available`.
    """
    width = max(1, min(size.width(), available.width()))
    height = max(1, min(size.height(), available.height()))
    right_limit = available.x() + available.width()
    bottom_limit = available.y() + available.height()

    x = anchor.x()
    if x + width > right_limit:
        x = anchor.x() + anchor.width() - width
    x = max(available.x(), min(x, right_limit - width))

    below = anchor.y() + anchor.height() + gap
    above = anchor.y() - gap - height
    if below + height <= bottom_limit:
        y = below
    elif above >= available.y():
        y = above
    else:
        y = max(available.y(), min(below, bottom_limit - height))
    return QRect(x, y, width, height)


def screen_room_for(widget: QWidget) -> QRect:
    """The usable area (taskbar excluded) of the screen `widget` is on.

    The screen is the one the widget's window is on, when the widget is
    really on it, so a window on a second monitor gets that monitor's size and
    position. A widget that sits on the other monitor of a window straddling
    two is found by where it is. The primary screen is the last resort.
    """
    centre = widget.mapToGlobal(widget.rect().center())
    handle = widget.window().windowHandle()
    screen: QScreen | None = handle.screen() if handle is not None else None
    if screen is None or not screen.geometry().contains(centre):
        screen = QGuiApplication.screenAt(centre) or screen or QGuiApplication.primaryScreen()
    return screen.availableGeometry()


class _FitScrollArea(QScrollArea):
    """A scroll area that asks for its content's whole size.

    Qt's own `AdjustToContents` still caps the hint at a few dozen lines of
    text, which cut this panel short on a screen with plenty of room.
    """

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        content = self.widget()
        if content is None:
            return super().sizeHint()
        edge = 2 * self.frameWidth()
        return content.sizeHint() + QSize(edge, edge)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        return QSize(120, 80)


def scrollable_panel(popup: QWidget, content: QWidget) -> QScrollArea:
    """Put `content` in `popup` inside a scroll area that asks for all of it.

    On a roomy screen nothing scrolls; when `place_popup` has to cut the popup
    down to a small screen, the contents scroll instead of being clipped.
    """
    area = _FitScrollArea(popup)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    area.setWidget(content)
    layout = QVBoxLayout(popup)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(area)
    return area


def show_popup_for(popup: QWidget, anchor: QWidget, gap: int = 0) -> QRect:
    """Open `popup` under `anchor`, wholly inside the anchor's screen. Returns where it went.

    A popup the system draws a border around (some platforms do, some do not)
    is placed by its outer edge, so the border is on the screen too.
    """
    available = screen_room_for(anchor)
    popup.setMaximumSize(available.size())
    # Show it before measuring: the style sheet changes sizes when a widget is first shown, and a
    # measurement taken earlier is too small. Nothing is painted until the event loop runs again.
    popup.show()
    for widget in (popup, *popup.findChildren(QWidget)):
        widget.updateGeometry()  # drops the size each layout remembered before the style applied
        if widget.layout() is not None:
            widget.layout().invalidate()
    popup.adjustSize()
    size = popup.sizeHint().expandedTo(popup.minimumSizeHint())
    button = QRect(anchor.mapToGlobal(QPoint(0, 0)), anchor.size())
    popup.setGeometry(place_popup(size, button, available, gap))
    inner, outer = popup.geometry(), popup.frameGeometry()
    border = QMargins(inner.left() - outer.left(), inner.top() - outer.top(), outer.right() - inner.right(), outer.bottom() - inner.bottom())
    if not border.isNull():
        spot = place_popup(size + QSize(border.left() + border.right(), border.top() + border.bottom()), button, available, gap)
        popup.setGeometry(spot.marginsRemoved(border))
    return popup.frameGeometry()
