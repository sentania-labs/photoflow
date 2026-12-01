"""Events: a small queue of occasions, a calendar, and the owner's virtual albums."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from photoflow.browser import BrowserFilter
from photoflow.events import EventQuery, EventRequest, EventsView
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
from photoflow.gui.people_widgets import (
    ConfirmSheet,
    FaceView,
    button,
    card,
    clear,
    label,
)


class PhotoStrip(QPushButton):
    """Three cached photos spread across an occasion, with a keyboard-accessible button."""

    def __init__(self, paths, title, clicked):
        super().__init__()
        self.setAccessibleName(title)
        self.setToolTip(title)
        self.setProperty("variant", "ghost")
        self.clicked.connect(clicked)
        canvas = QPixmap(280, 130)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        boxes = ((0, 0, 185, 130), (188, 0, 92, 63), (188, 66, 92, 64))
        sample = (0, len(paths) // 2, len(paths) - 1) if paths else ()
        for i, box in zip(sample, boxes):
            picture = QPixmap(paths[i])
            if not picture.isNull():
                x, y, w, h = box
                scaled = picture.scaled(
                    w,
                    h,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                painter.drawPixmap(
                    x,
                    y,
                    scaled.copy(
                        (scaled.width() - w) // 2, (scaled.height() - h) // 2, w, h
                    ),
                )
        painter.end()
        self.setIcon(QIcon(canvas))
        self.setIconSize(QSize(280, 130))
        self.setMinimumHeight(134)


class SuggestionsTab(QWidget):
    photos_requested = Signal(object, object)

    def __init__(self, controller, config, context=None, parent=None):
        super().__init__(parent)
        self._controller, self._config = controller, config
        self.query = EventQuery()
        self.view = None
        self._pending = False
        self._refresh_again = False
        self._undo = None
        self._chosen_days = set()
        self._name_draft = ""
        self._loaded = False
        self._bootstrapping = False
        self._mutating = False
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(label("Events", "page-title"))
        header.addStretch()
        self.to_name = button("To name", lambda: self.show_view("queue"))
        self.saved = button("Your events", lambda: self.show_view("saved"))
        self.dismissed = button("Not events", lambda: self.show_view("dismissed"))
        for b in (self.to_name, self.saved, self.dismissed):
            header.addWidget(b)
        self.more = button("...", self._menu)
        self.more.setAccessibleName("Event preferences and actions")
        header.addWidget(self.more)
        layout.addLayout(header)
        self.summary = label("Looking for occasions...", "hint")
        layout.addWidget(self.summary)
        self.loading = QProgressBar()
        self.loading.setRange(0, 0)
        self.loading.setTextVisible(False)
        self.loading.setMaximumHeight(5)
        self.loading.setAccessibleName("Looking for occasions in the background")
        self.loading.setVisible(config is not None)
        layout.addWidget(self.loading)
        notice = QHBoxLayout()
        self.message = label("")
        notice.addWidget(self.message, 1)
        self.undo_button = button("Undo", self._on_undo)
        self.undo_button.hide()
        notice.addWidget(self.undo_button)
        layout.addLayout(notice)
        self.splitter = QSplitter()
        layout.addWidget(self.splitter, 1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.cards_host = QWidget()
        self.cards = QVBoxLayout(self.cards_host)
        self.scroll.setWidget(self.cards_host)
        self.splitter.addWidget(self.scroll)
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setWidgetResizable(True)
        self.detail_host = QWidget()
        self.detail = QVBoxLayout(self.detail_host)
        self.detail_scroll.setWidget(self.detail_host)
        self.detail_scroll.setMinimumWidth(320)
        self.splitter.addWidget(self.detail_scroll)
        self.splitter.setSizes([770, 350])
        self.busy_note = label("")
        layout.addWidget(self.busy_note)
        self.sheet = ConfirmSheet(self)
        self._overview()
        if config is None:
            self.summary.setText("Set up Whose photos and your folders in Settings.")
        self.timer = QTimer(self)
        self.timer.setInterval(60000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()
        if controller is not None:
            controller.job_finished.connect(self._on_job_finished)

    def showEvent(self, event):
        super().showEvent(event)
        self.request_refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.sheet.isVisible():
            self.sheet.setGeometry(self.rect())

    def reconfigure(self, config):
        self._config = config

    def clear(self):
        self._pending = False
        self._refresh_again = False
        self._mutating = False
        self._name_draft = ""
        self._chosen_days = set()
        self.message.clear()
        self.busy_note.clear()
        self.to_name.setText("To name")
        self.saved.setText("Your events")
        self.dismissed.setText("Not events")
        self.summary.setText("Looking for occasions...")
        self.loading.setVisible(self._config is not None)
        self.view = None
        self._loaded = False
        self._bootstrapping = False
        self._undo = None
        self.query = EventQuery()
        clear(self.cards)
        self._overview()
        self.undo_button.hide()

    def show_view(self, view, *, key="", month="", offset=0):
        self.query = EventQuery(view, key, month, offset)
        self._name_draft = ""
        self.request_refresh()

    def request_refresh(self):
        if self._controller is None or self._config is None:
            return
        if self._pending:
            self._refresh_again = True
            return
        if self._controller.submit(
            Job(JobKind.SUGGEST_LIST, EVERY_SOURCE, suggest_query=self.query)
        ):
            self._pending = True

    def _submit(self, request):
        if self._mutating or self._controller is None:
            return
        request = replace(request, query=self.query)
        if self._controller.submit(
            Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=request)
        ):
            self._mutating = True
            self.busy_note.setText(
                "Looking through photo dates and places. You can keep using PhotoFlow."
                if request.action == "look"
                else "Updating events. Photos and other pages remain available."
            )
            if request.action == "look":
                self.loading.show()
            self.undo_button.setEnabled(False)
            if getattr(self, "make", None) is not None:
                self.make.setEnabled(False)
                self.name_reason.setText("Updating this event.")

    def _tick(self):
        if (
            self.isVisible()
            and self.view
            and self.view.ready
            and not self._mutating
            and not self.query.key
        ):
            self._submit(EventRequest("tick"))

    def _on_job_finished(self, result):
        is_read = result.job.kind == JobKind.SUGGEST_LIST and isinstance(
            result.job.suggest_query, EventQuery
        )
        is_action = result.job.kind == JobKind.SUGGEST_ACTION and isinstance(
            result.job.suggest, EventRequest
        )
        if not (is_read or is_action):
            return
        if is_read:
            self._pending = False
        if is_action:
            self._mutating = False
            self.busy_note.setText("")
            self.undo_button.setEnabled(True)
        if (
            is_action
            and result.ok
            and result.job.suggest.action == "split"
            and result.job.suggest.query == self.query
        ):
            self.query = EventQuery("queue")
        if isinstance(result.payload, EventsView):
            if result.payload.query == self.query:
                self.render(result.payload)
            else:
                self.request_refresh()
            if is_action and result.payload.message:
                self.message.setText(result.payload.message)
                self._undo = result.payload.undo
                self.undo_button.setVisible(self._undo is not None)
            if not result.payload.ready and not self._bootstrapping:
                self._bootstrapping = True
                self._submit(EventRequest("look"))
        elif not result.ok:
            self.loading.hide()
            self.message.setText(
                result.message or "Events could not be updated. Try Look again now."
            )
            self._bootstrapping = False
            if is_action and result.job.suggest.action != "look":
                self.request_refresh()
        if self._refresh_again:
            self._refresh_again = False
            self.request_refresh()

    def render(self, view):
        self.view = view
        self._loaded = True
        self.loading.setVisible(not view.ready)
        self.to_name.setText(f"To name ({view.counts.get('waiting', 0)})")
        self.saved.setText(f"Your events ({view.counts.get('named', 0)})")
        self.dismissed.setText(f"Not events ({view.counts.get('dismissed', 0)})")
        self.summary.setText(
            "A few occasions at a time. More appear gradually as events are named or set aside."
        )
        fresh = sum(
            o.shown > view.settings.get("first_shown", float("inf"))
            for o in view.occasions
        )
        if fresh and view.query.view == "queue":
            self.summary.setText(
                f"{fresh} new {'occasion' if fresh == 1 else 'occasions'} in this queue. More appear gradually as events are named or set aside."
            )
        if not view.ready:
            self.summary.setText("Finding occasions in your photos...")
        clear(self.cards)
        if view.query.view == "calendar":
            self._calendar(view)
        else:
            if view.query.view == "dismissed":
                self.cards.addWidget(
                    label(
                        "Ordinary days are in Pick a day yourself. These are the occasions set aside.",
                        "hint",
                    )
                )
            grid = QGridLayout()
            grid.setSpacing(12)
            self.cards.addLayout(grid)
            occasions = view.occasions
            if view.query.view == "saved":
                occasions = tuple(
                    sorted(occasions, key=lambda o: o.days[0].day, reverse=True)
                )
            grid_row, column, year = 0, 0, None
            for occasion in occasions:
                if view.query.view == "saved" and occasion.days[0].day[:4] != year:
                    if column:
                        grid_row += 1
                    year = occasion.days[0].day[:4]
                    grid.addWidget(label(year, "section-title"), grid_row, 0, 1, 2)
                    grid_row += 1
                    column = 0
                tile, body = card()
                if (
                    occasion.shown > view.settings.get("first_shown", float("inf"))
                    and view.query.view == "queue"
                ):
                    body.addWidget(label("New", "badge"))
                pictures = [p for d in occasion.days for p in d.pictures]
                body.addWidget(
                    PhotoStrip(
                        pictures,
                        occasion.title,
                        lambda _checked=False, o=occasion: self._open(o.key),
                    )
                )
                title = button(
                    occasion.title,
                    lambda o=occasion: self._open(o.key),
                    variant="ghost",
                )
                title.setToolTip(occasion.title)
                body.addWidget(title)
                body.addWidget(
                    label(
                        f"{occasion.count:,} photos · {len(occasion.days)} days"
                        if len(occasion.days) > 1
                        else f"{occasion.count:,} photos"
                    )
                )
                place = next((d.place for d in occasion.days if d.place), "")
                if place:
                    body.addWidget(label(place, "hint"))
                body.addWidget(label(occasion.reason, "hint"))
                if view.query.view == "dismissed":
                    body.addWidget(
                        button(
                            f"Bring back: {occasion.count:,} photos",
                            lambda o=occasion: self._decision("restore", (o,)),
                        )
                    )
                grid.addWidget(tile, grid_row, column)
                column += 1
                if column == 2:
                    grid_row += 1
                    column = 0
            if not view.occasions:
                self.cards.addWidget(
                    label(
                        "No occasions here yet. Pick a day yourself to name an event.",
                        "hint",
                    )
                )
            if view.query.view == "queue" and view.occasions:
                ids = {i for o in view.occasions for i in o.ids}
                self.cards.addWidget(
                    button(
                        f"Set aside these {len(view.occasions)} occasions: {len(ids):,} photos",
                        lambda: self._decision("dismiss", view.occasions),
                    )
                )
            if view.query.view != "queue":
                nav = QHBoxLayout()
                if self.query.offset:
                    nav.addWidget(
                        button(
                            "Previous events",
                            lambda: self.show_view(
                                self.query.view, offset=max(0, self.query.offset - 24)
                            ),
                        )
                    )
                state = "named" if self.query.view == "saved" else "dismissed"
                if self.query.offset + len(view.occasions) < view.counts.get(state, 0):
                    nav.addWidget(
                        button(
                            "Next events",
                            lambda: self.show_view(
                                self.query.view, offset=self.query.offset + 24
                            ),
                        )
                    )
                self.cards.addLayout(nav)
        self.cards.addStretch()
        if view.selected:
            self._details(view.selected, view.neighbors)
        else:
            self._overview()

    def _open(self, key):
        self.query = replace(self.query, key=key)
        self._name_draft = ""
        self.request_refresh()

    def _overview(self):
        self.make = None
        clear(self.detail)
        self.detail.addWidget(label("PhotoFlow's picks", "section-title"))
        self.detail.addWidget(
            label(
                "Trips, holidays, big days and days with named people. These are guesses, ready to be named or set aside."
            )
        )
        self.detail.addWidget(
            label(
                "Naming an event makes an album. No photo is moved, copied, renamed or changed.",
                "hint",
            )
        )
        self.detail.addStretch()
        self.detail.addWidget(
            button(
                "Pick a day yourself",
                lambda: self.show_view(
                    "calendar", month=date.today().strftime("%Y-%m")
                ),
            )
        )

    def _calendar(self, view):
        month = view.query.month or date.today().strftime("%Y-%m")
        year, number = map(int, month.split("-"))
        first = date(year, number, 1)
        previous = first - timedelta(days=1)
        following = (first + timedelta(days=32)).replace(day=1)
        header = QHBoxLayout()
        header.addWidget(
            button(
                "Previous month",
                lambda: self.show_view("calendar", month=previous.strftime("%Y-%m")),
            )
        )
        months, years = QComboBox(), QComboBox()
        for m in range(1, 13):
            months.addItem(date(2000, m, 1).strftime("%B"), m)
        months.setCurrentIndex(number - 1)
        for y in sorted(
            set(view.settings.get("years", [])) | {str(year)}, reverse=True
        ):
            years.addItem(y, int(y))
        years.setCurrentIndex(years.findData(year))
        changed = lambda: self.show_view(
            "calendar", month=f"{years.currentData():04}-{months.currentData():02}"
        )
        months.currentIndexChanged.connect(changed)
        years.currentIndexChanged.connect(changed)
        header.addWidget(months, 1)
        header.addWidget(years)
        header.addWidget(
            button(
                "Next month",
                lambda: self.show_view("calendar", month=following.strftime("%Y-%m")),
            )
        )
        self.cards.addLayout(header)
        grid = QGridLayout()
        for n, weekday in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            grid.addWidget(label(weekday, "hint"), 0, n)
        by_day = {d.day: d for d in view.calendar}
        for n in range((following - first).days):
            day = first + timedelta(days=n)
            tile, body = card(margins=(3, 3, 3, 3), spacing=2)
            data = by_day.get(day.isoformat())
            if data:
                if data.pictures:
                    pic = FaceView(data.pictures[0], 42)
                    pic.clicked.connect(lambda d=day: self._open(d.isoformat()))
                    body.addWidget(pic)
                body.addWidget(
                    button(str(day.day), lambda d=day: self._open(d.isoformat()))
                )
                body.addWidget(label(f"{len(data.ids)} photos", "hint"))
            else:
                body.addWidget(label(str(day.day)))
                body.addWidget(label("No photos", "hint"))
            offset = n + first.weekday()
            grid.addWidget(tile, 1 + offset // 7, offset % 7)
        self.cards.addLayout(grid)
        if not view.calendar:
            self.cards.addWidget(label("No dated photos in this month.", "hint"))

    def _details(self, occasion, neighbors):
        self.make = None
        clear(self.detail)
        self.detail.addWidget(
            button(
                "Close details",
                lambda: self.show_view(
                    self.query.view, month=self.query.month, offset=self.query.offset
                ),
                variant="ghost",
            )
        )
        self.detail.addWidget(label(occasion.title, "section-title"))
        self.detail_count = label(f"{occasion.count:,} photos", "page-title")
        self.detail.addWidget(self.detail_count)
        self.detail.addWidget(label(occasion.reason, "hint"))
        place = next((d.place for d in occasion.days if d.place), "")
        if place:
            self.detail.addWidget(label(place))
        people = sorted({n for d in occasion.days for n in d.people})
        if people:
            self.detail.addWidget(label(", ".join(people) + " are in these photos."))
        videos = sum(d.videos for d in occasion.days)
        self.detail.addWidget(
            label(
                f"{occasion.count - videos:,} photos and {videos:,} videos. {occasion.days[0].start} to {occasion.days[-1].end}.",
                "hint",
            )
        )
        pictures = [p for d in occasion.days for p in d.pictures]
        grid = QGridLayout()
        sample = (
            sorted({round(i * (len(pictures) - 1) / 7) for i in range(8)})
            if pictures
            else ()
        )
        for n, i in enumerate(sample):
            grid.addWidget(FaceView(pictures[i], 58), n // 4, n % 4)
        self.detail.addLayout(grid)
        self.detail.addWidget(
            button(f"See all {occasion.count:,} photos", lambda: self._photos(occasion))
        )
        if len(occasion.days) > 1:
            for d in occasion.days:
                self.detail.addWidget(
                    label(
                        f"{date.fromisoformat(d.day):%d %B}: {len(d.ids):,} photos",
                        "hint",
                    )
                )
        if occasion.album:
            if len(occasion.days) > 1:
                self.detail.addWidget(
                    button(
                        f"Split back into {len(occasion.days)} days: {occasion.count:,} photos",
                        lambda: self._split_saved(occasion),
                    )
                )
            self.name = QLineEdit(occasion.name)
            self.detail.addWidget(self.name)
            self.detail.addWidget(
                button(
                    "Rename event",
                    lambda: self._submit(
                        EventRequest(
                            "rename",
                            keys=(occasion.key,),
                            expected=occasion.ids,
                            name=self.name.text(),
                        )
                    ),
                )
            )
            self.detail.addWidget(
                button(
                    f"Remove event: {occasion.count:,} photos stay",
                    lambda: self._remove(occasion),
                )
            )
            self.detail.addStretch()
            return
        if self.query.view == "dismissed":
            self.detail.addWidget(
                button(
                    f"Bring back: {occasion.count:,} photos",
                    lambda: self._decision("restore", (occasion,)),
                )
            )
            self.detail.addStretch()
            return
        self._chosen_days = {d.day for d in occasion.days}
        self._day_map = {d.day: d for d in (*neighbors, *occasion.days)}
        self.detail.addWidget(label("Days next to it", "section-title"))
        for day in neighbors:
            if day.day in self._chosen_days:
                continue
            check = QCheckBox(
                f"{date.fromisoformat(day.day):%d %B}: {len(day.ids):,} photos"
            )
            check.toggled.connect(
                lambda checked, d=day: self._choose_day(d.day, checked)
            )
            self.detail.addWidget(check)
        if len(occasion.days) > 1:
            self.detail.addWidget(
                button(
                    f"Split into {len(occasion.days)} days: {occasion.count:,} photos",
                    lambda: self._submit(
                        EventRequest(
                            "split", keys=(occasion.key,), expected=occasion.ids
                        )
                    ),
                )
            )
        self.name = QLineEdit(self._name_draft)
        if occasion.guess:
            self.detail.addWidget(
                label(f"PhotoFlow's guess at a name: {occasion.guess}", "hint")
            )
            self.detail.addWidget(
                button("Use this name", lambda: self.name.setText(occasion.guess))
            )
        self.name.setMaxLength(80)
        self.name.setPlaceholderText("Name this event")
        self.name.textChanged.connect(self._name_changed)
        self.detail.addWidget(self.name)
        self.make = button("", lambda: self._make(occasion), variant="primary")
        self.name.returnPressed.connect(
            lambda: self._make(occasion) if self.make.isEnabled() else None
        )
        self.detail.addWidget(self.make)
        self.name_reason = label("", "hint")
        self.detail.addWidget(self.name_reason)
        self.detail.addWidget(
            label(
                "Makes an album under Your events and on Photos. No photo is moved or changed. Undo is available.",
                "hint",
            )
        )
        if self.query.view != "calendar" or occasion.category != "day":
            self.detail.addWidget(
                button(
                    f"Not an event: {occasion.count:,} photos",
                    lambda: self._decision("dismiss", (occasion,)),
                )
            )
        self.detail.addStretch()
        self._name_changed(self.name.text())

    def _choose_day(self, day, checked):
        if checked:
            self._chosen_days.add(day)
        else:
            self._chosen_days.discard(day)
        self._name_changed(self.name.text())

    def _name_changed(self, text):
        self._name_draft = text
        ids = {i for d in self._chosen_days for i in self._day_map[d].ids}
        self.detail_count.setText(
            f"{len(ids):,} photos across {len(self._chosen_days)} days"
            if len(self._chosen_days) > 1
            else f"{len(ids):,} photos"
        )
        self.make.setText(
            f"Make one event: {len(self._chosen_days)} days, {len(ids):,} photos"
            if len(self._chosen_days) > 1
            else f"Make it an event: {len(ids):,} photos"
        )
        self.make.setEnabled(bool(text.strip()) and not self._mutating)
        self.name_reason.setText(
            "Updating this event."
            if self._mutating
            else ("" if text.strip() else "Type a name first.")
        )

    def _make(self, occasion):
        ids = tuple(
            sorted({i for d in self._chosen_days for i in self._day_map[d].ids})
        )
        self._submit(
            EventRequest(
                "name",
                keys=(occasion.key,),
                days=tuple(sorted(self._chosen_days)),
                expected=ids,
                name=self.name.text(),
            )
        )
        self.query = EventQuery("saved")

    def _decision(self, action, occasions):
        ids = tuple(sorted({i for o in occasions for i in o.ids}))
        self._submit(
            EventRequest(
                action,
                keys=tuple(k for o in occasions for k in (o.keys or (o.key,))),
                expected=ids,
            )
        )
        self.query = replace(self.query, key="")

    def _on_undo(self):
        if self._undo is not None:
            self._submit(EventRequest("undo", token=self._undo))
            self.query = replace(self.query, key="")

    def _photos(self, occasion):
        if occasion.album:
            self.photos_requested.emit(BrowserFilter(album=f"#{occasion.album}"), ())
        else:
            self.photos_requested.emit(
                BrowserFilter(file_ids=frozenset(occasion.ids)), ()
            )

    def _split_saved(self, occasion):
        self._submit(
            EventRequest("split", keys=(occasion.key,), expected=occasion.ids)
        )

    def _remove(self, occasion):
        self.sheet.ask(
            title=f"Remove {occasion.name}?",
            count=f"{occasion.count:,} photos",
            sub="The photos stay",
            faces=(),
            more="",
            rows=(
                ("Removes", "This album only"),
                ("Keeps", "Every photo"),
                ("Undo", "Available after removal"),
            ),
            hint="",
            keep="Keep event",
            go="Remove event",
            on_go=lambda: self._submit(
                EventRequest("remove", keys=(occasion.key,), expected=occasion.ids)
            ),
        )

    def _menu(self):
        menu = QMenu(self)
        menu.addAction("Look again now", lambda: self._submit(EventRequest("look")))
        menu.addAction("Event preferences", self._preferences)
        if self.view and self.query.view == "queue":
            for year in sorted(
                {o.days[0].day[:4] for o in self.view.occasions}, reverse=True
            ):
                occasions = tuple(
                    o for o in self.view.occasions if o.days[0].day.startswith(year)
                )
                count = len({i for o in occasions for i in o.ids})
                menu.addAction(
                    f"Done with {year}: set aside {len(occasions)} occasions, {count:,} photos",
                    lambda _checked=False, os=occasions: self._decision("dismiss", os),
                )
        menu.exec(self.more.mapToGlobal(self.more.rect().bottomLeft()))

    def _preferences(self):
        self.make = None
        if not self.view:
            return
        clear(self.detail)
        opts = self.view.settings
        self.detail.addWidget(label("Event preferences", "section-title"))
        self.detail.addWidget(label("Holidays"))
        holidays = QComboBox()
        holidays.addItem("United States", "US")
        holidays.addItem("No holiday picks", "none")
        holidays.setCurrentIndex(0 if opts.get("holidays") == "US" else 1)
        self.detail.addWidget(holidays)
        self.detail.addWidget(label("Big days"))
        sensitivity = QComboBox()
        for text, value in (
            ("Put forward fewer", 4),
            ("Usual", 3),
            ("Put forward more", 2),
        ):
            sensitivity.addItem(text, value)
        sensitivity.setCurrentIndex(sensitivity.findData(opts.get("sensitivity", 3)))
        self.detail.addWidget(sensitivity)
        home = opts.get("home")
        self.detail.addWidget(
            label(
                "Home is set from a day you chose."
                if home
                else "PhotoFlow guesses home for each year from up to three photo locations per day. Too few locations means no trip guesses.",
                "hint",
            )
        )
        from photoflow.places import nearby_town

        homes = {"Chosen home": home} if home else self.view.settings.get("homes", {})
        for year, position in sorted(homes.items(), reverse=True):
            town = nearby_town(*position)
            if town:
                self.detail.addWidget(
                    label(
                        f"{year}: {'near' if home else 'PhotoFlow guesses near'} {town}.",
                        "hint",
                    )
                )
        selected = self.view.selected
        chosen_home = selected.days[0].position if selected else None
        use_home = QCheckBox("Use this day's location as home")
        use_home.setEnabled(chosen_home is not None)
        self.detail.addWidget(use_home)
        if chosen_home is None:
            self.detail.addWidget(
                label("Open a day with a known location to set home.", "hint")
            )
        reset = QCheckBox("Guess home separately for each year")
        self.detail.addWidget(reset)
        self.detail.addWidget(
            button(
                "Save preferences",
                lambda: self._submit(
                    EventRequest(
                        "settings",
                        value=json.dumps(
                            {
                                "holidays": holidays.currentData(),
                                "sensitivity": sensitivity.currentData(),
                                "home": None
                                if reset.isChecked()
                                else (chosen_home if use_home.isChecked() else home),
                            }
                        ),
                    )
                ),
            )
        )
        self.detail.addWidget(
            label("Use Look again now after changing preferences.", "hint")
        )
        self.detail.addStretch()
