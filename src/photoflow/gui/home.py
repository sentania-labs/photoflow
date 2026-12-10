"""Home: one sentence about how your photos are, and the one button that fixes it.

What Home says is decided in `home_status.py` (from the catalog and the
engine's events) and `photoflow.icloud.plain` (the words for each stored
reason). This module draws it. Catalog reads stay on the worker.
"""
import io
import re
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLabel, QLayout, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from photoflow.dashboard import format_when
from photoflow.gui import collisions, home_status
from photoflow.gui.collisions import plain_job
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind, Work
from photoflow.gui.home_status import Do, HomeView, Message, Working, build_view
from photoflow.gui.cards import avatar
from photoflow.gui.names import YOU, person_name
from photoflow.gui.period_picker import PeriodPicker
from photoflow.icloud.plain import Tone
from photoflow.sync import total_steps
from photoflow.thumbnails import ThumbnailCache

RUN_KINDS = (JobKind.SYNC, JobKind.DOWNLOAD, JobKind.IMPORT_LOCAL)

#: Used by the first run's progress words.
STEP_NAMES = {"download": "Download", "import-local": "Import", "dates": "Read dates", "place": "Organize"}

#: The steps that get photos. Everything after them is putting photos in folders.
GETTING_STEPS = ("download", "import-local")
#: Per-photo events that say a step is alive, and which field names the person.
ITEM_EVENTS = {"asset.downloaded": "account", "local.item": "source"}


def plural(count, one, many):
    return f"{count} {one if count == 1 else many}"


def period_words(spec):
    match = re.fullmatch(r"book-year:(\d{4})", spec or "")
    if match:
        return f"book year {match.group(1)}"
    if spec == "since-last-sync":
        return "everything since the last sync"
    if spec == "all":
        return "everything"
    days = re.fullmatch(r"range:(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})", spec or "")
    if days:
        first, last = (date.fromisoformat(day) for day in days.groups())
        return f"{first:%b} {first.day}, {first.year} to {last:%b} {last.day}, {last.year}"
    return (spec or "").replace("-", " ")


def spoken(moment, now):
    days = (moment.date() - now.date()).days
    clock = moment.strftime("%H:%M")
    if days == 0:
        return f"today {clock}"
    if days == 1:
        return f"tomorrow {clock}"
    if days == -1:
        return f"yesterday {clock}"
    text = f"{moment:%b} {moment.day}"
    return text if moment.year == now.year else f"{text}, {moment.year}"


def when_spoken(stamp, timezone):
    if not stamp:
        return "never"
    zone = ZoneInfo(timezone)
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return format_when(stamp, timezone)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return spoken(moment.astimezone(zone), datetime.now(zone))


def mask_apple_id(apple_id):
    name, _, domain = apple_id.partition("@")
    return f"{name[:2]}•••••@{domain}" if domain else apple_id


#: Which of Home's buttons start work, and what that work must not collide with the documented contract.
#: A button that is not here only opens a page, stops a check or reads Home again, so it is never greyed.
BUTTON_ACTIONS = {
    home_status.CHECK: collisions.CHECK,
    home_status.SIGN_IN: collisions.SIGN_IN,
    home_status.REPAIR: collisions.REPAIR,
}
#: Everything those buttons need left alone. Work that holds none of it is not Home's business:
#: it takes over nothing here and greys nothing here.
HOME_NEEDS = frozenset().union(*(collisions.NEEDS[action] for action in BUTTON_ACTIONS.values()))


def label(text, role="body", status=None):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setProperty("lattice", role)
    if status:
        widget.setProperty("status", status)
    return widget


def button(text, action, primary=False):
    widget = QPushButton(text)
    widget.clicked.connect(action)
    if primary:
        widget.setProperty("variant", "primary")
    return widget


def clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().hide()
            item.widget().deleteLater()
        elif item.layout():
            clear(item.layout())


def card(title):
    frame = QFrame()
    frame.setProperty("lattice", "card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 14, 18, 14)
    layout.setSpacing(10)
    layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
    layout.addWidget(label(title.upper(), "section-label"))
    return frame, layout


# ----------------------------------------------------------------------
# Small painted pieces: the colours follow the theme, so they are drawn, not styled
# ----------------------------------------------------------------------

#: (accent, tint) per tone, light then dark. Calm colours: green up to date, blue working,
#: amber your turn, grey waiting on someone else, red only when this computer is blocked.
TONE_COLORS = {
    False: {
        Tone.GOOD: ("#1a7f4b", "#e6f4ec"), Tone.WORKING: ("#1f5fbf", "#e8f0fc"),
        Tone.YOUR_TURN: ("#b07a00", "#fdf3d8"), Tone.WAIT: ("#5a6676", "#eef1f5"),
        Tone.BLOCKED: ("#b3261e", "#fbe9e7"),
    },
    True: {
        Tone.GOOD: ("#199e70", "#1d3a33"), Tone.WORKING: ("#3987e5", "#1f3350"),
        Tone.YOUR_TURN: ("#e0a400", "#3a3220"), Tone.WAIT: ("#b7bfca", "#2a3038"),
        Tone.BLOCKED: ("#ef7a6a", "#3d2623"),
    },
}
AVATARS = ("#7c3aed", "#db2777", "#0d9488", "#ea580c", "#2563eb", "#65a30d")


def is_dark(widget):
    return widget.palette().color(QPalette.ColorRole.Window).lightness() < 128


def tone_colors(widget, tone):
    accent, tint = TONE_COLORS[is_dark(widget)][tone]
    return QColor(accent), QColor(tint)


def _stroke(painter, color, width):
    pen = QPen(color, width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)


def paint_glyph(painter, kind, box, color):
    """A small line drawing inside `box` (a QRectF): check, person, cloud, bang, moon, calendar, files."""
    w, h = box.width(), box.height()
    x, y = box.x(), box.y()

    def at(fx, fy):
        return QPointF(x + fx * w, y + fy * h)

    _stroke(painter, color, max(1.6, w / 11))
    if kind == "check":
        path = QPainterPath(at(0.12, 0.54))
        path.lineTo(at(0.4, 0.8))
        path.lineTo(at(0.88, 0.22))
        painter.drawPath(path)
    elif kind == "person":
        painter.drawEllipse(QRectF(x + 0.33 * w, y + 0.1 * h, 0.34 * w, 0.34 * h))
        path = QPainterPath(at(0.14, 0.92))
        path.cubicTo(at(0.14, 0.58), at(0.86, 0.58), at(0.86, 0.92))
        painter.drawPath(path)
    elif kind == "cloud":
        path = QPainterPath(at(0.28, 0.78))
        path.cubicTo(at(0.04, 0.78), at(0.04, 0.46), at(0.28, 0.46))
        path.cubicTo(at(0.3, 0.16), at(0.74, 0.16), at(0.76, 0.46))
        path.cubicTo(at(0.98, 0.46), at(0.98, 0.78), at(0.76, 0.78))
        path.closeSubpath()
        painter.drawPath(path)
    elif kind == "bang":
        painter.drawLine(at(0.5, 0.16), at(0.5, 0.58))
        painter.setBrush(color)
        painter.drawEllipse(at(0.5, 0.82), w * 0.04, h * 0.04)
    elif kind == "moon":
        path = QPainterPath(at(0.62, 0.14))
        path.cubicTo(at(0.2, 0.18), at(0.12, 0.74), at(0.5, 0.86))
        path.cubicTo(at(0.7, 0.9), at(0.86, 0.8), at(0.9, 0.7))
        path.cubicTo(at(0.58, 0.72), at(0.5, 0.36), at(0.62, 0.14))
        painter.drawPath(path)
    elif kind == "calendar":
        painter.drawRoundedRect(QRectF(x + 0.14 * w, y + 0.2 * h, 0.72 * w, 0.66 * h), 2, 2)
        painter.drawLine(at(0.14, 0.42), at(0.86, 0.42))
        painter.drawLine(at(0.34, 0.12), at(0.34, 0.28))
        painter.drawLine(at(0.66, 0.12), at(0.66, 0.28))
    elif kind == "files":
        painter.drawRoundedRect(QRectF(x + 0.16 * w, y + 0.2 * h, 0.68 * w, 0.62 * h), 2, 2)
        painter.drawLine(at(0.5, 0.42), at(0.5, 0.64))
    elif kind == "folder":
        path = QPainterPath(at(0.12, 0.8))
        path.lineTo(at(0.12, 0.24))
        path.lineTo(at(0.4, 0.24))
        path.lineTo(at(0.5, 0.38))
        path.lineTo(at(0.88, 0.38))
        path.lineTo(at(0.88, 0.8))
        path.closeSubpath()
        painter.drawPath(path)


class Spinner(QWidget):
    """A small arc that turns while it is shown. Its timer stops when it is hidden."""

    def __init__(self, size=16, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.angle = 0
        self.timer = QTimer(self)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self._turn)

    def _turn(self):
        self.angle = (self.angle + 30) % 360
        self.update()

    def showEvent(self, event):
        self.timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        accent, tint = tone_colors(self, Tone.WORKING)
        width = max(1.6, self.width() / 8)
        inset = width
        box = QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        painter.setPen(QPen(tint.darker(112) if not is_dark(self) else tint.lighter(150), width))
        painter.drawEllipse(box)
        pen = QPen(accent, width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(box, -self.angle * 16, 100 * 16)


class StatusIcon(QWidget):
    """The round mark at the left of a message: a tinted disc and one line drawing, or a spinner."""

    def __init__(self, size=58, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.tone, self.glyph = Tone.GOOD, "check"
        self.spinner = Spinner(size // 2, self)
        self.spinner.move((size - size // 2) // 2, (size - size // 2) // 2)
        self.spinner.hide()

    def show_tone(self, tone, glyph):
        self.tone, self.glyph = tone, glyph
        self.spinner.setVisible(glyph == "spinner")
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        accent, tint = tone_colors(self, self.tone)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(tint)
        painter.drawEllipse(self.rect())
        if self.glyph != "spinner":
            side = self.width() * 0.44
            paint_glyph(painter, self.glyph, QRectF((self.width() - side) / 2, (self.height() - side) / 2, side, side), accent)


class Dot(QWidget):
    """A small dot in a tone's colour, or a ring (waiting), or a tick (done)."""

    def __init__(self, tone=Tone.WAIT, kind="dot", parent=None):
        super().__init__(parent)
        self.setFixedSize(14, 14)
        self.tone, self.kind = tone, kind

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        accent, _ = tone_colors(self, self.tone)
        if self.kind == "check":
            paint_glyph(painter, "check", QRectF(2, 2, 10, 10), accent)
        elif self.kind == "ring":
            _stroke(painter, accent, 1.4)
            painter.drawEllipse(QRectF(2.5, 2.5, 9, 9))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawEllipse(QRectF(3, 3, 8, 8))


class Avatar(QWidget):
    """A coloured disc with the first letter of a name."""

    def __init__(self, name, index, parent=None):
        super().__init__(parent)
        self.setFixedSize(32, 32)
        self.letter, self.color = (name[:1] or "?").upper(), QColor(AVATARS[index % len(AVATARS)])

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.color)
        painter.drawEllipse(self.rect())
        painter.setPen(QColor("#ffffff"))
        font = QFont(self.font())
        font.setBold(True)
        font.setPixelSize(14)
        painter.setFont(font)
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.letter)


class Thumb(QWidget):
    """One photo, rounded. A grey tile stands in until its picture is ready."""

    clicked = Signal()

    def __init__(self, name, pixmap, parent=None):
        super().__init__(parent)
        self.pixmap = pixmap
        self.setToolTip(name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event):
        self.clicked.emit()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 8, 8)
        painter.setClipPath(path)
        if self.pixmap is None or self.pixmap.isNull():
            painter.fillRect(self.rect(), self.palette().color(QPalette.ColorRole.Midlight))
            return
        scaled = self.pixmap.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap((self.width() - scaled.width()) // 2, (self.height() - scaled.height()) // 2, scaled)


class ThumbGrid(QWidget):
    """Up to two rows of photos, as many across as fit."""

    TILE_W, TILE_H, GAP = 108, 80, 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self.thumbs = []
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self.TILE_H)

    def fill(self, thumbs):
        for old in self.thumbs:
            old.hide()
            old.deleteLater()
        self.thumbs = list(thumbs)
        for thumb in self.thumbs:
            thumb.setParent(self)
            thumb.resize(self.TILE_W, self.TILE_H)
        self.relayout()

    def columns(self):
        return max(2, (max(self.width(), 1) + self.GAP) // (self.TILE_W + self.GAP))

    def relayout(self):
        cols = self.columns()
        shown = min(len(self.thumbs), cols * 2)
        for index, thumb in enumerate(self.thumbs):
            thumb.move((index % cols) * (self.TILE_W + self.GAP), (index // cols) * (self.TILE_H + self.GAP))
            thumb.setVisible(index < shown)
        rows = max(1, (shown - 1) // cols + 1) if shown else 1
        height = rows * self.TILE_H + (rows - 1) * self.GAP
        if height != self.height():
            self.setFixedHeight(height)

    def resizeEvent(self, event):
        self.relayout()
        super().resizeEvent(event)


def people_line(config) -> str:
    """"From you and Nora. Photos you already have are skipped." The people whose photos a check gets."""
    shown = [person_name(account.name) for account in config.accounts] if config else []
    shown = ["you" if name == YOU else name for name in shown]
    skipped = "Photos you already have are skipped."
    if not shown:
        return skipped
    joined = shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]
    return f"From {joined}. {skipped}"


class EarlierPhotos(QDialog):
    """"Get earlier photos...": a sheet of three choices (a photo book year, two dates, everything)."""

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Get photos from an earlier time")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(12)
        layout.addWidget(label("Get photos from an earlier time", "subhead"))
        self.picker = PeriodPicker(config)
        layout.addWidget(self.picker)
        who = QHBoxLayout()
        who.setSpacing(6)
        for index, account in enumerate(config.accounts if config else ()):
            who.addWidget(avatar(person_name(account.name), index, 24))
        self.whose = label(people_line(config), "muted")
        who.addWidget(self.whose, 1)
        layout.addLayout(who)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button("Cancel", self.reject))
        self.get = button("Get photos", self.accept, True)
        row.addWidget(self.get)
        layout.addLayout(row)
        self.picker.changed.connect(self._enable)
        self._enable()

    def _enable(self):
        self.get.setEnabled(self.picker.spec() is not None)


class _NightlyInstall(threading.Thread):
    """Install the nightly Task Scheduler task off the window thread."""

    def __init__(self, config_path, log_dir, report):
        super().__init__(name="photoflow-nightly", daemon=True)
        self.config_path, self.log_dir, self.report = config_path, log_dir, report

    def run(self):
        from photoflow.schedule import ScheduleError, build_definition, install_task

        out = io.StringIO()
        try:
            definition = build_definition(config_path=self.config_path, log_dir=self.log_dir)
            self.report(install_task(definition, stream=out) == 0, out.getvalue().strip())
        except (ScheduleError, OSError) as exc:
            self.report(False, str(exc))


# ----------------------------------------------------------------------
# Home
# ----------------------------------------------------------------------


class Home(QWidget):
    navigate = Signal(str)
    review_requested = Signal(str)
    log_updated = Signal(str)
    #: (working, the words under Home in the sidebar): "212 new" while photos arrive, "Working" otherwise.
    working_changed = Signal(bool, str)
    #: How many photos may be in the wrong folder, each time a catalog read lands: the badge on Photos.
    wrong_folder_changed = Signal(int)
    _nightly_result = Signal(bool, str)

    def __init__(self, controller, config):
        super().__init__()
        self.controller, self.config = controller, config
        self.dashboard = None
        self.view = None
        self.period = config.period.default if config else None
        self.context = None
        self.pending = False
        self.running = None
        self.foreground = None
        self.signed_in = {}
        self.problem = None
        self.refresh_catalog = None
        self.completed = 0
        self.total = 0
        self.stopping = False
        self._idle = True
        self.current_step = None
        self.person = ""
        self.arrived = {}
        self.finished_people = []
        self.ended = {}
        self.log_lines = []
        self.recent_index = None
        self.recent_ids = ()
        self.nightly_note = ""
        self.prepare_line = None
        self.apple_open = False
        self._installing = False
        self._drawn = {}
        self._pixmaps = {}
        self.row_buttons = {}
        #: Set by the window while the first run the documented contract sits in Home's slot.
        self.first_run_active = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(34, 28, 34, 20)
        outer.setSpacing(14)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.viewport().setAutoFillBackground(False)
        self.content = QWidget()
        self.content.setObjectName("home-content")
        self.content.setStyleSheet("QWidget#home-content { background: transparent; }")
        body = QVBoxLayout(self.content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(14)
        scroll.setWidget(self.content)
        outer.addWidget(scroll, 1)

        # -- the one message
        self.status = QFrame()
        self.status.setProperty("lattice", "card")
        card_layout = QVBoxLayout(self.status)
        card_layout.setContentsMargins(26, 24, 26, 22)
        card_layout.setSpacing(14)
        top = QHBoxLayout()
        top.setSpacing(20)
        self.icon = StatusIcon()
        top.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        words = QVBoxLayout()
        words.setSpacing(6)
        self.headline = label("", "body")
        self.headline.setStyleSheet("font-size: 21px; font-weight: 700;")
        words.addWidget(self.headline)
        self.detail = label("", "muted")
        self.detail.setStyleSheet("font-size: 14px;")
        words.addWidget(self.detail)
        self.apple_toggle = QPushButton("What Apple said")
        self.apple_toggle.setFlat(True)
        self.apple_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apple_toggle.setStyleSheet("QPushButton { border: none; background: transparent; color: palette(link); text-align: left; padding: 2px 0; }")
        self.apple_toggle.clicked.connect(self.toggle_apple)
        words.addWidget(self.apple_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.apple_lines = label("", "muted")
        self.apple_lines.hide()
        words.addWidget(self.apple_lines)
        top.addLayout(words, 1)
        self.status_button = QPushButton()
        self.status_button.clicked.connect(self.press_status)
        top.addWidget(self.status_button, 0, Qt.AlignmentFlag.AlignTop)
        card_layout.addLayout(top)
        self.work = QWidget()
        work = QVBoxLayout(self.work)
        work.setContentsMargins(78, 0, 0, 0)
        work.setSpacing(10)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        work.addWidget(self.progress)
        stages = QHBoxLayout()
        stages.setSpacing(8)
        self.one_spin, self.one_done = Spinner(14), Dot(Tone.GOOD, "check")
        self.two_ring, self.two_spin = Dot(Tone.WAIT, "ring"), Spinner(14)
        self.stage_one, self.stage_two = label("Getting new photos", "ui"), label("Putting them in folders", "ui")
        for widget in (self.stage_one, self.stage_two):
            widget.setWordWrap(False)
        for widget in (self.one_spin, self.one_done, self.stage_one):
            stages.addWidget(widget)
        stages.addSpacing(18)
        for widget in (self.two_ring, self.two_spin, self.stage_two):
            stages.addWidget(widget)
        stages.addStretch()
        work.addLayout(stages)
        self.work.hide()
        card_layout.addWidget(self.work)
        body.addWidget(self.status)

        # -- why a button is grey: one plain line, shown only while one is (see `refresh_controls`).
        self.busy_note = label("", "muted")
        self.busy_note.hide()
        body.addWidget(self.busy_note)

        # -- the background preparation's one line the documented contract: words, a small bar, Pause or Resume.
        # It is not one of `action_buttons`, so nothing that greys them ever greys it, and it stays
        # on screen through a check, under the check's own status.
        self.prepare = QFrame()
        self.prepare.setProperty("lattice", "card")
        prepare = QHBoxLayout(self.prepare)
        prepare.setContentsMargins(18, 10, 18, 10)
        prepare.setSpacing(14)
        self.prepare_text = label("", "muted")
        self.prepare_text.setWordWrap(False)
        prepare.addWidget(self.prepare_text, 1)
        self.prepare_bar = QProgressBar()
        self.prepare_bar.setTextVisible(False)
        self.prepare_bar.setFixedHeight(6)
        self.prepare_bar.setFixedWidth(180)
        prepare.addWidget(self.prepare_bar)
        self.prepare_button = QPushButton("Pause")
        self.prepare_button.clicked.connect(self.toggle_preparation)
        prepare.addWidget(self.prepare_button)
        self.prepare.hide()
        body.addWidget(self.prepare)

        self.also_host = QVBoxLayout()
        self.also_host.setSpacing(10)
        body.addLayout(self.also_host)
        self.nightly_host = QVBoxLayout()
        body.addLayout(self.nightly_host)
        self.top_slot = QVBoxLayout()
        body.addLayout(self.top_slot)
        self.tiles_host = QVBoxLayout()
        self.tiles_host.setSpacing(10)
        body.addLayout(self.tiles_host)
        self.bottom_slot = QVBoxLayout()
        body.addLayout(self.bottom_slot)
        body.addStretch(1)

        self.photos = QWidget()
        photos = QVBoxLayout(self.photos)
        photos.setContentsMargins(0, 2, 0, 0)
        photos.setSpacing(10)
        head = QHBoxLayout()
        self.photos_title = label("", "subhead")
        head.addWidget(self.photos_title, 1)
        self.see_all = QPushButton("See all in Photos  ›")
        self.see_all.setFlat(True)
        self.see_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.see_all.setStyleSheet("QPushButton { border: none; background: transparent; color: palette(link); padding: 2px 0; }")
        self.see_all.clicked.connect(lambda: self.navigate.emit("browser"))
        head.addWidget(self.see_all)
        photos.addLayout(head)
        self.grid = ThumbGrid()
        photos.addWidget(self.grid)
        self.photos.hide()

        # -- the footer: how many photos and where, the next check, one button
        rule = QFrame()
        rule.setFrameShape(QFrame.Shape.HLine)
        rule.setFrameShadow(QFrame.Shadow.Plain)
        rule.setStyleSheet("color: palette(mid);")
        outer.addWidget(rule)
        footer = QHBoxLayout()
        footer.setSpacing(16)
        self.footer_text = label("", "muted")
        footer.addWidget(self.footer_text, 1)
        self.next_check = label("", "muted")
        self.next_check.setWordWrap(False)
        footer.addWidget(self.next_check)
        self.import_more = QPushButton("Get earlier photos...")
        self.import_more.clicked.connect(self.import_more_now)
        self.import_more.setEnabled(config is not None)
        footer.addWidget(self.import_more)
        outer.addLayout(footer)

        self.refresh_view()
        controller.job_finished.connect(self.on_finished)
        controller.job_started.connect(self.on_started)
        controller.audit_event.connect(self.on_audit)
        controller.line_logged.connect(self.log)
        controller.idle_changed.connect(self.on_idle)
        # the documented contract. A stand-in controller without these signals simply has no preparation to show.
        for signal, slot in (
            ("work_changed", self.refresh_controls),
            ("preparation_changed", self.on_preparation),
            ("thumbnails_ready", self.on_thumbnails),
            ("prepared", self.request_refresh),
        ):
            if hasattr(controller, signal):
                getattr(controller, signal).connect(slot)
        self._nightly_result.connect(self._on_nightly_result)
        self.on_preparation(getattr(controller, "preparation", None))

    # -- what other parts of the window ask of Home ----------------------------

    @property
    def failed_read(self):
        return self.problem is not None

    @property
    def action_buttons(self):
        return [control for controls in self.row_buttons.values() for control in controls]

    def _placeholder(self):
        """Back to "nothing read yet": the catalog changed under Home."""
        self.dashboard = None
        self.recent_index = None
        self.recent_ids = ()
        self._drawn = {}
        self.refresh_view()

    def request_refresh(self):
        if self.config is not None and not self.pending:
            if self.refresh_catalog is not None:
                self.refresh_catalog()
            else:
                self.pending = self.controller.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))

    # -- what the buttons do -----------------------------------------------------

    def sync_now(self):
        """Check now: the whole chain, for the period Home stands on."""
        if self.config and not self.failed_read and self.running is None:
            self.controller.submit(Job(JobKind.SYNC, EVERY_SOURCE, period=self.period))

    def import_more_now(self):
        """"Get earlier photos...": pick a book year, dates or everything, then get just those."""
        if not self.config or self.failed_read or self.running is not None:
            return
        dialog = EarlierPhotos(self.config, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        spec = dialog.picker.spec()
        if spec is not None:
            self.controller.submit(Job(JobKind.SYNC, EVERY_SOURCE, period=spec))

    def press(self, do):
        kind = do.kind
        if kind == home_status.CHECK:
            self.sync_now()
        elif kind == home_status.SIGN_IN:
            self.controller.submit(Job(JobKind.AUTH, do.arg))
        elif kind == home_status.STOP:
            self.request_stop()
        elif kind == home_status.DATES:
            self.review_requested.emit("dates")
        elif kind == home_status.REPAIR:
            for name in (do.arg or "").split(","):
                if name:
                    self.controller.submit(Job(JobKind.VERIFY, name, repair=True))
        elif kind == home_status.REVIEW_FILES:
            self.review_requested.emit("verify")
        elif kind == home_status.WRONG_FOLDER:
            self.review_requested.emit("wrongfolder")
        elif kind == home_status.SEE_LEFT:
            self.review_requested.emit("wrongfolder-left")
        elif kind == home_status.VIDEOS_FOUND:
            self.show_found_videos()
        elif kind in (home_status.CHOOSE_FOLDER, home_status.SETTINGS):
            self.navigate.emit("config")
        elif kind == home_status.TURN_ON:
            self.turn_on_nightly()
        elif kind == home_status.REFRESH:
            self.request_refresh()

    def show_found_videos(self):
        """Home's row about videos the folder scan moved: ask the worker which, then show them (`_on_found_videos`)."""
        from photoflow.gui.library_model import VideosRequest

        root = getattr(self.config, "videos_root", None)
        self._found_videos_asked = True
        self.controller.submit(Job(JobKind.VIDEOS_STATE, EVERY_SOURCE, videos=VideosRequest(
            root=str(root) if root is not None else None,
            clips_with_photo=bool(getattr(self.config, "live_clips_with_photo", True)),
        )))

    def _on_found_videos(self, result):
        from photoflow.gui.library_model import PUT_BACK, SEEN, VideosRequest
        from photoflow.gui.tabs import removed as removed_ui

        found = tuple(getattr(result.payload, "found", ()) or ())
        if not found:
            return
        dialog = removed_ui.FoundVideosDialog(found, str(getattr(self.config, "videos_root", "") or ""), parent=self)
        removed_ui.ask(dialog)
        ids = tuple(file_id for file_id, _name in found)
        # Either answer is the owner having seen the notice; closing the window by its corner is not.
        if dialog.put_back:
            self.controller.submit(Job(JobKind.VIDEOS_ACTION, EVERY_SOURCE, videos=VideosRequest(action=PUT_BACK, ids=ids)))
        elif dialog.result() == dialog.DialogCode.Accepted:
            self.controller.submit(Job(JobKind.VIDEOS_ACTION, EVERY_SOURCE, videos=VideosRequest(action=SEEN, ids=ids)))

    def press_status(self):
        if self.view is not None and self.view.message.button is not None:
            self.press(self.view.message.button)

    def toggle_apple(self):
        self.apple_open = not self.apple_open
        self.refresh_view()

    def request_stop(self):
        if self.controller.engine.request_stop():
            self.stopping = True
            self.refresh_view()

    # -- turning the nightly check on ------------------------------------------------

    def _config_path(self):
        path = getattr(self.context, "config_path", None)
        if path is None:
            from photoflow.runtime import default_config_path

            path = default_config_path()
        return Path(path)

    def turn_on_nightly(self):
        if self.config is None or self._installing:
            return
        self._installing = True
        self.nightly_note = "Turning on nightly checks..."
        self.refresh_view()
        _NightlyInstall(self._config_path(), Path(self.config.audit_log_dir), self._nightly_result.emit).start()

    def _on_nightly_result(self, ok, note):
        self._installing = False
        if ok:
            self.nightly_note = ""
        else:
            self.nightly_note = "That didn't work on this computer. Try again, or ask whoever helps you with PhotoFlow."
            self.log(f"The nightly check could not be turned on: {note}")
        self.refresh_view()
        if ok:
            self.request_refresh()

    # -- the background preparation the documented contract --------------------------------------

    def on_preparation(self, progress):
        """How far the background preparation is. Drawn on its own: it never touches the buttons above."""
        line = self.prepare_line = home_status.prepare_line(progress)
        self.prepare.setVisible(line is not None)
        if line is None:
            return
        self.prepare_text.setText(line.text)
        self.prepare_button.setText(line.button)
        if line.fraction is None:
            # Nothing to count (the book years, a pause before the first look): no bar rather than a busy one.
            self.prepare_bar.setVisible(False)
        else:
            self.prepare_bar.setVisible(True)
            self.prepare_bar.setRange(0, 1000)
            self.prepare_bar.setValue(int(line.fraction * 1000))

    def toggle_preparation(self):
        line = self.prepare_line
        if line is None:
            return
        if line.paused:
            self.controller.resume_preparation()
        else:
            self.controller.pause_preparation()

    def on_thumbnails(self, file_ids):
        """Thumbnails were just made: redraw the newest photos when one of them is among these."""
        if self.recent_index and self.dashboard and not self.failed_read and set(file_ids or ()) & set(self.recent_ids):
            self._pixmaps.clear()
            self._drawn.pop("photos", None)
            self.refresh_view()

    # -- idle and controls ---------------------------------------------------------------

    def on_idle(self, idle):
        self._idle = idle
        self.refresh_controls()

    def known_work(self):
        """What is running or waiting: the engine's word, and a job Home was told started that the engine no longer names."""
        asked = getattr(self.controller, "work", None)
        work = list(asked()) if callable(asked) else []
        for job in (self.foreground, self.running):
            if job is not None and not any(item.job is job for item in work):
                work.insert(0, Work(job))
        return work

    def blocked(self, kind, work=None):
        """Why the button of this kind (a `home_status` button kind) is greyed, in one line; "" when it is free.

        Only work that collides with what the button does greys it
        (`photoflow.gui.collisions`): a check, a date being saved or a
        photo book being made for Check now, a sign-in for Sign in.
        Updating people or asking the AI service greys nothing here, and a
        button that only opens a page is never greyed.
        """
        action = BUTTON_ACTIONS.get(kind)
        found = collisions.blocker(action, self.known_work() if work is None else work) if action else None
        return "" if found is None else home_status.busy_line(plain_job(found.job), waiting=found.waiting)

    def refresh_controls(self):
        if self.config is not None and self.period is None:
            self.period = self.config.period.default
        work = self.known_work()
        check = self.blocked(home_status.CHECK, work)
        reasons = [check] if self.config is not None else []
        self.import_more.setEnabled(not check and self.config is not None and not self.failed_read)
        self.import_more.setToolTip(check)
        # Its place is taken by the progress of a check, or of work it would collide with.
        self.import_more.setVisible(self.running is None and not (self.foreground is not None and check))
        for control in self.action_buttons:
            why = self.blocked(control.property("do_kind"), work)
            reasons.append(why)
            control.setEnabled(not why and not self.failed_read)
            control.setToolTip(why)
        if self.view is not None and self.view.message.button is not None:
            why = self.blocked(self.view.message.button.kind, work)
            reasons.append(why)
            self.status_button.setEnabled(not why)
            self.status_button.setToolTip(why)
        # A greyed button always says why: what is going on, in one line.
        reason = next((why for why in reasons if why), "")
        self.busy_note.setText(reason)
        self.busy_note.setVisible(bool(reason))

    def needs_sign_in(self, source):
        if not source.needs_sign_in:
            return False
        return self.signed_in.get(source.name) != (source.last_run.id if source.last_run else None)

    # -- the engine's news -------------------------------------------------------------------

    def on_started(self, job):
        if job.kind not in RUN_KINDS:
            # Home's status says "working" only for work its own buttons collide with (a date being
            # saved, a sign-in, a photo book). Updating people or asking the AI service leaves it be.
            if job.kind not in JobKind.LEAVES_HOME_ALONE and collisions.holds(job) & HOME_NEEDS:
                self.foreground = job
                self.refresh_view()
            return
        self.running = job
        self.completed = 0
        self.total = 0
        self.current_step = None
        self.person = job.account if job.kind != JobKind.SYNC else ""
        self.arrived = {}
        self.finished_people = []
        self.ended = {}
        self.stopping = False
        if job.kind == JobKind.SYNC and self.config is not None:
            # The chain's own count of work units, only to move the bar; it is never shown as a number.
            self.total = total_steps(self.config)
        self.refresh_view()

    def on_audit(self, event, fields):
        if not self.running:
            return
        if event in ITEM_EVENTS:
            who = str(fields.get(ITEM_EVENTS[event], "") or self.person)
            self.arrived[who] = self.arrived.get(who, 0) + 1
            self.refresh_view()
            return
        if event == "sync.started":
            self.total = int(fields.get("total_steps", self.total))
        elif event == "sync.step_started":
            self.current_step = fields["step"]
            self.person = str(fields["source"]) if fields["step"] in GETTING_STEPS else ""
        elif event == "sync.step":
            self.completed += 1
            if fields["step"] in GETTING_STEPS:
                if fields["outcome"] != "skipped":
                    self.signed_in.pop(fields["source"], None)
                if fields["outcome"] == "ok" and fields["source"] not in self.finished_people:
                    self.finished_people.append(str(fields["source"]))
                elif fields["outcome"] in ("failed", "crashed", "needs_sign_in"):
                    counts = fields.get("counts") if isinstance(fields.get("counts"), dict) else {}
                    self.ended[str(fields["source"])] = (
                        str(fields["outcome"]), str(fields.get("message") or ""), int(counts.get("failed") or 0),
                    )
        else:
            return
        self.refresh_view()

    def on_finished(self, result):
        job = result.job
        if job.kind == JobKind.BROWSER and result.ok and job.filter is None:
            self.recent_index = result.payload
            self.refresh_view()
        if job.kind == JobKind.THUMBNAILS:
            self.on_thumbnails(getattr(result.payload, "file_ids", ()))
        if job.kind == JobKind.VIDEOS_STATE and getattr(self, "_found_videos_asked", False):
            self._found_videos_asked = False
            self._on_found_videos(result)
        if job.kind == JobKind.DASHBOARD:
            self.pending = False
            if result.ok and result.payload is not None:
                self.problem = None
                self.dashboard = result.payload
                self.wrong_folder_changed.emit(int(getattr(result.payload, "wrong_folder", 0) or 0))
            else:
                self.problem = result.message or "unreadable"
                self.log(result.message)
            self.refresh_view()
            return
        if job.kind in JobKind.LEAVES_HOME_ALONE:
            return
        if job.kind == JobKind.AUTH and result.ok:
            known = next((item for item in self.dashboard.sources if item.name == job.account), None) if self.dashboard else None
            if known is not None and known.last_run is not None:
                self.signed_in[known.name] = known.last_run.id
        elif job.kind in (JobKind.DOWNLOAD, JobKind.IMPORT_LOCAL):
            self.signed_in.pop(job.account, None)
        if self.foreground == job:
            self.foreground = None
            self.log(result.message)
        if self.running == job:
            self.running = None
            self.stopping = False
            self.log(result.message)
        self.refresh_view()
        self.request_refresh()

    # -- what is on screen -------------------------------------------------------------------

    def working_state(self):
        if self.running is not None:
            single = self.running.kind != JobKind.SYNC
            return Working(
                stage="photos" if self.current_step in (None, *GETTING_STEPS) else "folders",
                person=self.person, arrived=dict(self.arrived), finished=tuple(self.finished_people),
                ended=dict(self.ended),
                fraction=None if single or not self.total else min(1.0, self.completed / self.total),
                stopping=self.stopping,
            )
        if self.foreground is not None:
            return Working(words=plain_job(self.foreground), stoppable=False)
        return None

    def current_view(self, working):
        if self.config is None:
            return HomeView(Message(
                Tone.WAIT, "PhotoFlow isn't ready yet", "Choose your photos folder in Settings to get started.",
                Do("Open Settings", home_status.SETTINGS)))
        if self.dashboard is None:
            if self.problem is not None:
                return HomeView(home_status.catalog_problem(self.problem))
            if working is not None:
                return HomeView(home_status.working_message(working, []), working=True)
            return HomeView(Message(Tone.WAIT, "Looking at your photos...", ""))
        return build_view(
            self.dashboard, self.config,
            signed_in_since=lambda source: not self.needs_sign_in(source),
            problem=self.problem, working=working, nightly_note=self.nightly_note,
        )

    def refresh_view(self):
        working = self.working_state()
        view = self.view = self.current_view(working)
        self.draw_status(view, working)
        self.draw_rows(self.also_host, "also", view.also)
        self.draw_rows(self.nightly_host, "nightly", (view.nightly,) if view.nightly else ())
        self.draw_tiles(view)
        self.draw_photos(view)
        self.footer_text.setText(view.footer)
        self.footer_text.setVisible(bool(view.footer))
        self.next_check.setText(view.next_check)
        self.next_check.setVisible(bool(view.next_check) and not view.working)
        self.refresh_controls()
        total = sum(self.arrived.values())
        self.working_changed.emit(view.working, f"{total:,} new" if total and self.running is not None else "Working")

    def draw_status(self, view, working):
        message = view.message
        glyphs = {Tone.GOOD: "check", Tone.WORKING: "spinner", Tone.WAIT: "cloud", Tone.BLOCKED: "bang"}
        self.icon.show_tone(message.tone, glyphs.get(message.tone, "person"))
        self.headline.setText(message.headline)
        self.detail.setText(message.detail)
        self.detail.setVisible(bool(message.detail))
        has_apple = bool(message.apple_said)
        self.apple_toggle.setVisible(has_apple)
        self.apple_toggle.setText(("▾  " if self.apple_open else "▸  ") + "What Apple said")
        self.apple_lines.setText("\n".join(message.apple_said))
        self.apple_lines.setVisible(has_apple and self.apple_open)
        button = message.button
        self.status_button.setVisible(button is not None)
        if button is not None:
            self.status_button.setText(button.label)
            primary = button.kind in (home_status.SIGN_IN, home_status.CHOOSE_FOLDER)
            self.status_button.setProperty("variant", "primary" if primary else None)
            self.status_button.style().unpolish(self.status_button)
            self.status_button.style().polish(self.status_button)
        steps = working is not None and not working.words
        self.work.setVisible(steps)
        if steps:
            if working.fraction is None:
                self.progress.setRange(0, 0)
            else:
                self.progress.setRange(0, 1000)
                self.progress.setValue(int(working.fraction * 1000))
            folders = working.stage == "folders"
            self.one_spin.setVisible(not folders)
            self.one_done.setVisible(folders)
            self.two_ring.setVisible(not folders)
            self.two_spin.setVisible(folders)
            self.stage_one.setStyleSheet("" if folders else "font-weight: 700;")
            self.stage_two.setStyleSheet("font-weight: 700;" if folders else "")

    def draw_rows(self, host, key, rows):
        signature = tuple((row.title, row.detail, row.button, row.tone) for row in rows)
        if self._drawn.get(key) == signature:
            return
        self._drawn[key] = signature
        clear(host)
        self.row_buttons[key] = []
        for row in rows:
            frame = QFrame()
            frame.setProperty("lattice", "card")
            line = QHBoxLayout(frame)
            line.setContentsMargins(18, 12, 18, 12)
            line.setSpacing(14)
            mark = StatusIcon(38)
            mark.show_tone(row.tone, row.icon)
            line.addWidget(mark)
            words = QVBoxLayout()
            words.setSpacing(2)
            words.addWidget(label(row.title, "subhead"))
            words.addWidget(label(row.detail, "muted"))
            line.addLayout(words, 1)
            if row.button is not None:
                control = QPushButton(row.button.label)
                control.setProperty("do_kind", row.button.kind)
                if row.button.kind == home_status.TURN_ON:
                    control.setProperty("variant", "primary")
                else:
                    self.row_buttons[key].append(control)
                control.clicked.connect(lambda _=False, do=row.button: self.press(do))
                line.addWidget(control)
            host.addWidget(frame)

    def draw_tiles(self, view):
        signature = tuple((tile.name, tile.text, tile.tone) for tile in view.tiles)
        if self._drawn.get("tiles") == signature:
            return
        self._drawn["tiles"] = signature
        clear(self.tiles_host)
        if not view.tiles:
            return
        self.tiles_host.addWidget(label("Whose photos", "subhead"))
        row = QHBoxLayout()
        row.setSpacing(12)
        for index, tile in enumerate(view.tiles):
            frame = QFrame()
            frame.setProperty("lattice", "card")
            line = QHBoxLayout(frame)
            line.setContentsMargins(12, 10, 18, 10)
            line.setSpacing(12)
            line.addWidget(Avatar(tile.name, index))
            words = QVBoxLayout()
            words.setSpacing(1)
            name = label(tile.name, "subhead")
            name.setWordWrap(False)
            words.addWidget(name)
            status = QHBoxLayout()
            status.setSpacing(4)
            status.addWidget(Dot(tile.tone))
            text = label(tile.text, "muted")
            text.setWordWrap(False)
            status.addWidget(text)
            words.addLayout(status)
            line.addLayout(words)
            row.addWidget(frame)
        row.addStretch()
        self.tiles_host.addLayout(row)

    def draw_photos(self, view):
        items = self.recent_index.items if self.recent_index else ()
        fresh = view.photos_title in ("New this week", "Arriving now")
        count = min(14, max(1, view.photos_count)) if fresh and view.photos_count else 14 if fresh else 7
        shown = sorted(items, key=lambda item: item.file_id, reverse=True)[:count] if view.photos_title else []
        self.recent_ids = tuple(item.file_id for item in shown)
        signature = (view.photos_title, view.photos_below, self.recent_ids)
        if self._drawn.get("photos") == signature:
            return
        self._drawn["photos"] = signature
        for slot in (self.top_slot, self.bottom_slot):
            while slot.count():
                slot.takeAt(0)
        if not shown:
            self.photos.hide()
            return
        (self.bottom_slot if view.photos_below else self.top_slot).addWidget(self.photos)
        self.photos_title.setText(view.photos_title)
        cache = ThumbnailCache(self.recent_index.thumbnails_root)
        thumbs = []
        for item in shown:
            thumb = Thumb(item.name, self._pixmap(cache, item))
            thumb.clicked.connect(lambda: self.navigate.emit("browser"))
            thumbs.append(thumb)
        self.grid.fill(thumbs)
        self.photos.show()

    def _pixmap(self, cache, item):
        key = (item.file_id, item.sha256)
        if key not in self._pixmaps:
            lookup = cache.lookup(item.file_id, item.sha256)
            pixmap = QPixmap(str(lookup.path)) if lookup.ready and lookup.path else None
            self._pixmaps[key] = pixmap if pixmap is not None and not pixmap.isNull() else None
        return self._pixmaps[key]

    def render(self, dashboard):
        """Show a catalog read."""
        self.dashboard = dashboard
        self.problem = None
        self.wrong_folder_changed.emit(int(getattr(dashboard, "wrong_folder", 0) or 0))
        self.refresh_view()

    def log(self, line):
        if line:
            self.log_lines.append(line)
            self.log_updated.emit(line)
            self.log_lines = self.log_lines[-2000:]
