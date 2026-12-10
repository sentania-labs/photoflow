"""Sidebar shell, with existing workspaces reachable during the redesign.

Close still joins the worker after releasing any human prompt. Cooperative
Stop never interrupts the current asset's copy, verification or audit.
"""

from __future__ import annotations

from dataclasses import replace
from threading import Thread

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QScrollArea,
    QStyle,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from photoflow import __version__, releases
from photoflow.gui.dialogs import confirm_close, dialog_for, report_close_timeout
from photoflow.gui.engine import JobKind
from photoflow.gui.firstrun import default_config_path
from photoflow.gui import names
from photoflow.gui.home import Home, Spinner, button, label
from photoflow.gui.qt_bridge import PromptBridge, RunController
from photoflow.gui.tabs import LaunchContext, build_tabs
from photoflow.gui.theme import app_icon, follow_system
from photoflow.gui.welcome import FirstRun, first_run_stage

__all__ = ["MainWindow"]

#: How long close waits for the worker before giving up on a clean join.
#: Generous, because the thing it is waiting for is a download finishing at
#: its own natural boundary, and cutting that short is the outcome ruling Q3
#: exists to prevent. It is bounded rather than infinite so a wedged socket
#: read cannot leave an unkillable process behind.
CLOSE_TIMEOUT_SECONDS = 300.0


#: The old names for the parts of Settings, and the page of Settings that holds each.
SETTINGS_PAGES = {
    "config": "main",
    "folders": "main",
    "accounts": "main",
    "sources": "main",
    "schedule": "main",
    "book_year": "main",
    "bookyear": "main",
    "providers": "ai",
    "licenses": "about",
}
#: The parts of the Settings page that `tab_widgets` also lists by name. The page reconfigures them itself.
SETTINGS_PARTS = frozenset({"config", "accounts", "schedule", "book_year", "providers", "licenses"})


def doing_words(job) -> str:
    """What PhotoFlow is busy with, finishing "PhotoFlow is still ...", for the close boxes.

    The two stoppable phrases (`dialogs.STOPS_AFTER_THE_PHOTO`) are the only ones the boxes
    follow with "it will finish the photo it is on": those are the jobs `request_stop` reaches.
    """
    if job is None:
        return "working on your photos"
    if job.kind == JobKind.EXPORT:
        return "making your photo book folder"
    if job.kind in (JobKind.SYNC, JobKind.DOWNLOAD, JobKind.IMPORT_LOCAL):
        return "getting photos"
    if job.kind == JobKind.LAYOUT_ACTION:
        return "reorganizing your folders"
    if job.kind == JobKind.AUTH:
        return "signing in"
    return "working on your photos"


class _UpdateSignal(QObject):
    found = Signal(str)


class MainWindow(QMainWindow):
    def __init__(
        self,
        config,
        *,
        context: LaunchContext | None = None,
        check_sessions_on_launch: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle("PhotoFlow")
        self.setWindowIcon(app_icon())
        self.resize(1280, 800)
        self.setMinimumWidth(800)
        follow_system(QApplication.instance())

        self.config = config
        self.context = context or LaunchContext(config_path=default_config_path())
        names.load(config)

        self.bridge = PromptBridge(self)
        self.bridge.set_dialog_factory(lambda request: dialog_for(request, self))
        self.controller = RunController(config, self.bridge, self)
        self.controller.prepared.connect(self._on_prepared)
        # Coming back to the window (after copying files in with Explorer) looks at the library folder again.
        app = QApplication.instance()
        if app is not None:
            app.applicationStateChanged.connect(self._on_application_state)

        self.tabs = QTabWidget()
        self.tabs.tabBar().hide()
        self.groups = {
            # `welcome` is the first run's three steps, shown in Home's place until the first import runs.
            "Home": ["home", "welcome"],
            "Photos": ["browser", "dashboard", "suggestions", "people", "compare", "wrongfolder"],
            "Photo books": ["export"],
            "Settings": ["settings"],
        }
        self.tab_widgets: dict[str, object] = {}
        self._tab_order: list[str] = []
        for spec, widget in build_tabs(self.controller, config, self.context):
            # Legacy pages retain their own layout until their redesign step.
            # Scroll containers keep their old minimum widths out of the shell.
            if hasattr(widget, "set_main_window"):
                widget.set_main_window(self)
            if hasattr(widget, "navigate"):
                widget.navigate.connect(self._select_tab)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidget(widget)
            self.tabs.addTab(scroll, spec.title)
            self.tab_widgets[spec.key] = widget
            self._tab_order.append(spec.key)
        # Settings is one page; the parts other screens and tests reach by their old names
        # are its cards, so those names keep working without being tabs of their own.
        self.settings_page = self.tab_widgets["settings"]
        self.tab_widgets.update({
            "config": self.settings_page.places,
            "accounts": self.settings_page.people,
            "schedule": self.settings_page.night,
            "book_year": self.settings_page.book_year,
            "providers": self.settings_page.providers,
            "licenses": self.settings_page.licenses,
        })
        root = QWidget()
        root.setObjectName("lattice-root")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        sidebar = self.sidebar = QFrame()
        sidebar.setProperty("lattice", "sidebar")
        sidebar.setFixedWidth(170)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(12, 18, 12, 16)
        side.setSpacing(10)
        side.addWidget(label("PhotoFlow", "page-title"))
        side.addSpacing(18)
        self.navigation = {}
        icons = {
            "Home": QStyle.StandardPixmap.SP_DirHomeIcon,
            "Photos": QStyle.StandardPixmap.SP_FileDialogContentsView,
            "Photo books": QStyle.StandardPixmap.SP_DialogSaveButton,
            "Settings": QStyle.StandardPixmap.SP_FileDialogDetailedView,
        }
        for title in self.groups:
            control = button(title, lambda _=False, title=title: self._select_tab(self.groups[title][0]))
            control.setIcon(self.style().standardIcon(icons[title]))
            control.setStyleSheet("text-align: left;")
            control.setCheckable(True)
            control.setAutoExclusive(True)
            self.navigation[title] = control
        # Home, Photos and Photo books at the top; Settings alone at the bottom.
        for title in ("Home", "Photos", "Photo books"):
            side.addWidget(self.navigation[title])
        # While PhotoFlow is getting photos: a small spinner and the count, under the word Home.
        self.home_working = QWidget(self.navigation["Home"])
        self.home_working.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.navigation["Home"].installEventFilter(self)
        # A small count on Photos while some photos may be in the wrong folder.
        self.wrong_folder_count = 0
        self.photos_badge = label("", "badge", status="warn")
        self.photos_badge.setStyleSheet("padding: 1px 7px; border-radius: 10px; font-weight: 600;")
        self.photos_badge.setParent(self.navigation["Photos"])
        self.photos_badge.setWordWrap(False)
        self.photos_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.photos_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.photos_badge.hide()
        self.navigation["Photos"].installEventFilter(self)
        working_row = QHBoxLayout(self.home_working)
        working_row.setContentsMargins(0, 0, 0, 0)
        working_row.setSpacing(6)
        working_row.addWidget(Spinner(12))
        self.home_working_text = label("", "caption")
        self.home_working_text.setWordWrap(False)
        working_row.addWidget(self.home_working_text)
        working_row.addStretch()
        self.home_working.hide()
        side.addStretch()
        side.addWidget(self.navigation["Settings"])
        body.addWidget(sidebar)
        pages = QVBoxLayout()
        pages.setSpacing(0)
        self.subnav = QWidget()
        self.subnav_row = QHBoxLayout(self.subnav)
        self.subnav_row.setContentsMargins(24, 12, 24, 0)
        self.subnav_row.setSpacing(8)
        self.subnav_buttons = {}
        pages.addWidget(self.subnav)
        pages.addWidget(self.tabs, 1)
        body.addLayout(pages, 1)
        outer.addLayout(body, 1)
        self.home = Home(self.controller, config)
        self.home.refresh_catalog = self.tab_widgets["dashboard"].request_refresh
        self.home.navigate.connect(self._select_tab)
        self.home.review_requested.connect(self._open_review)
        self.home.context = self.context
        self.home.working_changed.connect(self._show_working)
        self.tabs.addTab(self.home, "Home")
        self.tab_widgets["home"] = self.home
        self._tab_order.append("home")
        from photoflow.gui.tabs.wrongfolder import WrongFolderPage

        self.wrongfolder = WrongFolderPage(self.controller, config, context=self.context)
        self.wrongfolder.navigate.connect(self._select_tab)
        self.wrongfolder.date_requested.connect(self._open_photo_dates)
        self.tabs.addTab(self.wrongfolder, "Wrong folder")
        self.tab_widgets["wrongfolder"] = self.wrongfolder
        self._tab_order.append("wrongfolder")
        self.home.wrong_folder_changed.connect(self._show_wrong_folder_count)

        from photoflow.gui.export import ExportView

        self.export = ExportView(self.controller, config, context=self.context)
        self.export.navigate.connect(self._select_tab)
        self.export.review_requested.connect(self._open_review)
        self.tabs.addTab(self.export, "Photo books")
        self.tab_widgets["export"] = self.export
        self._tab_order.append("export")
        # the documented contract: the first run (F1 to F3) lives in Home's slot. With
        # no settings file it starts at step 1; a loaded config resumes a
        # half-finished first run from the window state; a settings file
        # that exists but did not load keeps its own recovery screen.
        stage = first_run_stage(config, self.context.config_path)
        self.first_run_active = stage is not None
        self.first_run = FirstRun(self.controller, config, self.context, start_step=stage or 0)
        self.first_run.set_main_window(self)
        self.first_run.finished.connect(self._end_first_run)
        self.tabs.addTab(self.first_run, "Welcome")
        self.tab_widgets["welcome"] = self.first_run
        self._tab_order.append("welcome")
        self.home.first_run_active = self.first_run_active
        # Setup is the whole window: no sidebar until Start.
        self._show_chrome()
        self.setCentralWidget(root)

        # Slice 13: a Dashboard card can ask for the Browser with a filter.
        # Routed here, so neither tab knows the other.
        dashboard_tab = self.tab_widgets.get("dashboard")
        if dashboard_tab is not None and hasattr(dashboard_tab, "browser_requested"):
            dashboard_tab.browser_requested.connect(self.open_browser_with)
        if dashboard_tab is not None and hasattr(dashboard_tab, "browser_selection_requested"):
            dashboard_tab.browser_selection_requested.connect(self.open_browser_with)
        if dashboard_tab is not None and hasattr(dashboard_tab, "people_requested"):
            dashboard_tab.people_requested.connect(self.open_people)
        # Slice 18: the People page exists only while AI is on. Hidden, not
        # absent, so the registry stays a list and the self-test can show it.
        self.people_visible = bool(config is not None and getattr(getattr(config, "ai", None), "enabled", False))
        if "people" in self._tab_order:
            self.tabs.setTabVisible(self._tab_order.index("people"), self.people_visible)
        # Slice 20: the Suggestions card opens the Suggestions page.
        if dashboard_tab is not None and hasattr(dashboard_tab, "suggestions_requested"):
            dashboard_tab.suggestions_requested.connect(self.open_suggestions)
        events_tab = self.tab_widgets.get("suggestions")
        if events_tab is not None:
            events_tab.photos_requested.connect(self.open_browser_with)
        # Slice 21: the Compare page, from the Providers page ("Compare
        # models...") and the Browser's selection bar ("Compare models on
        # these"); hidden, with its entry points disabled, while AI is off,
        # because with [ai] enabled = false nothing can be compared.
        providers_tab = self.tab_widgets.get("providers")
        if providers_tab is not None and hasattr(providers_tab, "compare_requested"):
            providers_tab.compare_requested.connect(lambda: self.open_compare(None, ()))
            providers_tab.enabled_changed.connect(self._ai_enabled_changed)
        browser_tab = self.tab_widgets.get("browser")
        if browser_tab is not None:
            browser_tab.event_requested.connect(self.open_event)
        if browser_tab is not None and hasattr(browser_tab, "compare_requested"):
            browser_tab.compare_requested.connect(lambda ids: self.open_compare("caption", ids))
            browser_tab.sync_requested.connect(self.home.sync_now)
            browser_tab.sources_requested.connect(lambda: self._select_tab("accounts"))
            browser_tab.schedule_requested.connect(lambda: self._select_tab("schedule"))
        self.ai_enabled = bool(getattr(getattr(config, "ai", None), "enabled", False))
        if "compare" in self._tab_order:
            self.tabs.setTabVisible(self._tab_order.index("compare"), self.ai_enabled)

        # Land on the tab that can do something. With a config, that is Home.
        # With no settings file at all, Home's slot holds the first run's
        # steps. A settings file that exists but did not load lands on
        # Settings, which shows why and offers to start fresh. By
        # key rather than by index, so appending a tab to the registry cannot
        # silently change which one first launch opens on.
        self._select_tab("settings" if config is None and not self.first_run_active else "home")

        self._update_signal = _UpdateSignal(self)
        self._update_signal.found.connect(self._show_update)
        if config is None or config.check_for_updates:
            QTimer.singleShot(0, self._start_update_check)
        self._closing = False
        self._refresh_on_navigation = check_sessions_on_launch
        if check_sessions_on_launch and config is not None:
            # Queued rather than called inline so the window is painted before
            # the checks start. the documented contract wants the user to see the accounts
            # and their state settle, and a window that appears already busy
            # reads as a hang.
            QTimer.singleShot(0, self.check_sessions_on_launch)

    def _start_update_check(self) -> None:
        signal = self._update_signal

        def check() -> None:
            tag = releases.newer_release(__version__)
            if tag:
                try:
                    signal.found.emit(tag)
                except RuntimeError:
                    pass  # The window closed during the request.

        Thread(target=check, daemon=True, name="release-check").start()

    def _show_update(self, tag: str) -> None:
        self.settings_page.about.show_update(tag)

    def _ai_enabled_changed(self, enabled: bool) -> None:
        self._set_ai_visibility(enabled)
        if self.config is not None:
            self.config = replace(self.config, ai=replace(self.config.ai, enabled=enabled))
            people = self.tab_widgets.get("people")
            if people is not None:
                people._config = self.config

    def _set_ai_visibility(self, enabled: bool) -> None:
        self.ai_enabled = enabled
        self.people_visible = enabled
        browser = self.tab_widgets.get("browser")
        if browser is not None and hasattr(browser, "set_ai_enabled"):
            browser.set_ai_enabled(enabled)
        for key in ("people", "compare"):
            if key in self._tab_order:
                self.tabs.setTabVisible(self._tab_order.index(key), enabled)

    def _select_tab(self, key: str) -> None:
        page = None
        if key in SETTINGS_PAGES or key == "settings":
            # Settings is one page; the old names for its parts open it (or the page behind it that holds them).
            page = SETTINGS_PAGES.get(key, "main")
            key = "settings"
        if key in ("home", "welcome"):
            key = "welcome" if self.first_run_active else "home"
        # Every route passes here (Home's rows, buttons, the sub-tabs): with AI off there is no
        # People or Compare page, so a request for one lands on Photos instead.
        if key in ("people", "compare") and not getattr(self, "ai_enabled", False):
            key = "browser"
        if key not in self._tab_order:
            return
        group = next((name for name, keys in self.groups.items() if key in keys), None)
        titles = {
            "browser": "Photos",
            "suggestions": "Events",
            "dashboard": "Library health and review",
        }
        for name, control in self.navigation.items():
            control.setAutoExclusive(False)
            control.setChecked(name == group)
            control.setAutoExclusive(True)
        while self.subnav_row.count():
            item = self.subnav_row.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        self.subnav_buttons = {}
        keys = self.groups.get(group, [])
        for item in keys:
            # Photos only ever shows photos: no health page (its real problems are
            # to-dos on Home), and People and Compare only with AI on.
            if item in ("dashboard", "wrongfolder") or (item in ("people", "compare") and not self.ai_enabled):
                continue
            control = button(titles.get(item, item.capitalize()), lambda _=False, item=item: self._select_tab(item))
            control.setCheckable(True)
            control.setChecked(item == key)
            self.subnav_row.addWidget(control)
            self.subnav_buttons[item] = control
        self.subnav_row.addStretch()
        # Only Photos has pages to choose between; Settings is one page and needs no tab row.
        self.subnav.setVisible(group == "Photos" and len(self.subnav_buttons) > 1)
        self.tabs.setCurrentIndex(self._tab_order.index(key))
        widget = self.tab_widgets[key]
        if page is not None:
            widget.show_page(page)
        if getattr(self, "_refresh_on_navigation", False) and hasattr(widget, "request_refresh"):
            widget.request_refresh()

    def _show_chrome(self) -> None:
        """The sidebar is hidden while the first run is on screen, and comes back when it ends."""
        self.sidebar.setVisible(not self.first_run_active)

    def _end_first_run(self) -> None:
        """Start was accepted: the sidebar returns and Home takes its slot back, showing the chain's progress."""
        self.first_run_active = False
        self.home.first_run_active = False
        self._show_chrome()
        self._select_tab("home")
        # The library read queues behind the import, so Home says "Reading your
        # library..." under its progress bar until the chain is done.
        self.home.request_refresh()

    def eventFilter(self, watched, event):
        if watched is self.navigation.get("Home") and event.type() == QEvent.Type.Resize:
            self._place_working()
        if watched is self.navigation.get("Photos") and event.type() == QEvent.Type.Resize:
            self._place_badge()
        return super().eventFilter(watched, event)

    def _place_working(self):
        home = self.navigation["Home"]
        self.home_working.setGeometry(33, home.height() - 25, max(60, home.width() - 52), 18)

    def _show_working(self, working, text):
        """The spinner and count under Home, so work in progress shows from any page."""
        home = self.navigation["Home"]
        self.home_working_text.setText(text)
        self.home_working.setVisible(working)
        if working:
            home.setFixedHeight(54)
        else:
            home.setMinimumHeight(0)
            home.setMaximumHeight(16777215)
        self._place_working()
        home.setStyleSheet("QPushButton { text-align: left; padding-bottom: 18px; }" if working else "text-align: left;")

    def _show_wrong_folder_count(self, count) -> None:
        """The small count on Photos in the sidebar: photos that may be in the wrong folder. Gone at zero."""
        self.wrong_folder_count = int(count)
        self.photos_badge.setText(f"{count:,}")
        self.photos_badge.setVisible(count > 0)
        self._place_badge()

    def _place_badge(self) -> None:
        photos = self.navigation["Photos"]
        self.photos_badge.adjustSize()
        width = max(22, self.photos_badge.width() + 4)
        self.photos_badge.setGeometry(photos.width() - width - 10, (photos.height() - 20) // 2, width, 20)

    def _open_photo_dates(self, file_id) -> None:
        """"The date is wrong": the Photos screen with this one photo open, where its date can be changed."""
        from photoflow.browser import BrowserFilter

        self.open_browser_with(BrowserFilter(), select_ids=[int(file_id)])

    def _open_review(self, kind):
        if kind in ("wrongfolder", "wrongfolder-left"):
            self._select_tab("wrongfolder")
            (self.wrongfolder.open_left if kind == "wrongfolder-left" else self.wrongfolder.open_notice)()
            return
        if kind in ("dates", "variants", "verify") and "browser" in self.tab_widgets:
            self._select_tab("browser")
            self.tab_widgets["browser"].open_queue("missing" if kind == "verify" else kind)
            return
        self._select_tab("dashboard")
        dashboard = self.tab_widgets["dashboard"]
        {"dates": dashboard.open_needs_review, "variants": dashboard.open_variants,
         "verify": dashboard.open_verify_report}[kind]()

    def open_browser_with(self, browser_filter, select_ids=None) -> None:
        """Show the Browser tab narrowed to `browser_filter` (a `photoflow.browser.BrowserFilter`).

        With `select_ids` (slice 14), those files are selected once the
        filtered read lands, so the selection bar offers the batch actions.
        """
        browser_tab = self.tab_widgets.get("browser")
        if browser_tab is None:
            return
        self._select_tab("browser")
        browser_tab.set_filter(browser_filter, select_ids=select_ids)

    def open_event(self, album_id: int) -> None:
        self._select_tab("suggestions")
        self.tab_widgets["suggestions"].show_view("saved", key=f"album:{album_id}")

    def open_people(self) -> None:
        """Show the People tab (slice 18) and read it. Nothing happens while AI is off: the tab is hidden then."""
        people_tab = self.tab_widgets.get("people")
        if people_tab is None or not self.people_visible:
            return
        self._select_tab("people")
        people_tab.request_refresh()

    def open_suggestions(self) -> None:
        """Show Events and read its local occasion queue."""
        tab = self.tab_widgets.get("suggestions")
        if tab is None:
            return
        self._select_tab("suggestions")
        tab.request_refresh()

    def open_compare(self, task=None, ids=()) -> None:
        """Show the Compare page (slice 21) preset to `task` and `ids`, and read it. Nothing happens while AI is off."""
        tab = self.tab_widgets.get("compare")
        if tab is None or not self.ai_enabled:
            return
        self._select_tab("compare")
        browser = self.tab_widgets.get("browser")
        names = browser.names_for(ids) if browser is not None and hasattr(browser, "names_for") else ()
        tab.preset(task, ids, names)
        tab.request_refresh()

    def check_sessions_on_launch(self) -> None:
        """The non-prompting launch health check. Never asks Apple for a code.

        Also the Dashboard's first refresh. Both are queued jobs on the one
        worker, so the dashboard reads the catalog after the session checks
        and shows what they found. Gated by `check_sessions_on_launch` with
        the session checks, because both open the catalog and the audit log
        and the self-test must touch neither.
        """
        accounts_tab = self.tab_widgets.get("accounts")
        if accounts_tab is not None:
            accounts_tab.check_sessions()
        dashboard_tab = self.tab_widgets.get("dashboard")
        if dashboard_tab is not None:
            dashboard_tab.request_refresh()
        browser_tab = self.tab_widgets.get("browser")
        if browser_tab is not None:
            # After the dashboard read, so the first screen fills first; the
            # Browser's read is the one that starts the thumbnail pass.
            browser_tab.request_refresh()
        providers_tab = self.tab_widgets.get("providers")
        if providers_tab is not None:
            # Slice 17: last, a read of the profiles so the page is filled
            # when the owner opens it.
            providers_tab.request_refresh()
        people_tab = self.tab_widgets.get("people")
        if people_tab is not None and self.people_visible:
            # Slice 18: the people read, only while AI is on.
            people_tab.request_refresh()
        if self.config is not None:
            # the documented contract: getting photos ready starts here, at launch, on a thread of its
            # own. It does not wait for a check, and not for the Photos screen to be opened.
            self.controller.start_preparation()

    def _on_application_state(self, state) -> None:
        if state == Qt.ApplicationState.ApplicationActive and self.config is not None and self.controller.preparing:
            self.controller.wake_preparation()

    def _on_prepared(self) -> None:
        """A sweep of the background preparation changed something the screens show: read them again, once."""
        for key in ("dashboard", "browser", "wrongfolder"):
            widget = self.tab_widgets.get(key)
            if widget is not None and hasattr(widget, "request_refresh"):
                widget.request_refresh()
        people_tab = self.tab_widgets.get("people")
        if people_tab is not None and self.people_visible:
            people_tab.request_refresh()

    def reconfigure(self, new_config) -> None:
        """Apply configuration changes in place without restarting."""
        if self.controller.writing:
            def _check_done(*_) -> None:
                if not self.controller.writing:
                    try:
                        self.controller.job_finished.disconnect(_check_done)
                    except (RuntimeError, TypeError):
                        pass
                    try:
                        self.controller.idle_changed.disconnect(_check_done)
                    except (RuntimeError, TypeError):
                        pass
                    self._apply_reconfigure(new_config)

            self.controller.job_finished.connect(_check_done)
            self.controller.idle_changed.connect(_check_done)
            return
        self._apply_reconfigure(new_config)

    def _apply_reconfigure(self, new_config) -> None:
        catalog_changed = self.config is not None and self.config.catalog_path != new_config.catalog_path
        if catalog_changed:
            self._clear_catalog_views(new_config)
        self.config = new_config
        if catalog_changed:
            names.load(new_config)
        self._set_ai_visibility(new_config.ai.enabled)
        self.controller.reconfigure(new_config)
        if self._refresh_on_navigation and not self.controller.preparing:
            # The window opened with no settings yet (the first run): preparation starts with the first ones.
            self.controller.start_preparation()
        had_config = self.home.config is not None
        old_default = self.home.config.period.default if had_config else None
        self.home.config = new_config
        if self.home.period in (None, old_default) and new_config.period.default != self.home.period:
            # Settings, Advanced changed what a sync covers; Home's standing period follows unless the person picked another.
            self.home.period = None
        self.home.refresh_controls()
        if hasattr(self.home, "render") and getattr(self.home, "dashboard", None):
            self.home.render(self.home.dashboard)
        elif not had_config:
            # The no-config card ("Choose your folders...") is stale once settings exist.
            self.home._placeholder()
        for key, widget in self.tab_widgets.items():
            if key not in SETTINGS_PARTS and hasattr(widget, "reconfigure"):
                widget.reconfigure(new_config)

    def people_renamed(self) -> None:
        """A person was renamed: every screen that shows names draws them again."""
        self.settings_page.people._render_sources()
        self.home.refresh_view()
        self.first_run._render_accounts()
        browser = self.tab_widgets.get("browser")
        if browser is not None and hasattr(browser, "refresh_names"):
            browser.refresh_names()
        if browser is not None and hasattr(browser, "request_refresh"):
            browser.request_refresh()

    def _clear_catalog_views(self, config) -> None:
        from photoflow.browser import BrowserFilter, BrowserIndex
        from photoflow.thumbnails import thumbnails_root_for

        self.home.dashboard = None
        self.home.recent_index = None
        self.home.recent_ids = ()
        self.home._placeholder()
        dashboard = self.tab_widgets.get("dashboard")
        if dashboard is not None:
            dashboard.dashboard = None
            dashboard.model.replace(())
            dashboard.review_view.refresh()
            dashboard._render_placeholder()
        browser = self.tab_widgets.get("browser")
        if browser is not None:
            browser.inspector.clear()
            browser._pending_selection = None
            browser.set_filter(BrowserFilter(), requery=False)
            browser.render(BrowserIndex((), config.period.timezone, thumbnails_root_for(config)), start_pass=False)
            browser.index = None
        people = self.tab_widgets.get("people")
        if people is not None:
            people.clear()
        suggestions = self.tab_widgets.get("suggestions")
        if suggestions is not None:
            suggestions.clear()
        providers = self.tab_widgets.get("providers")
        if providers is not None:
            providers.status = None
            while providers._cards.count():
                item = providers._cards.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
            for combo in providers.routing_boxes.values():
                combo.blockSignals(True)
                combo.clear()
                combo.blockSignals(False)
            providers.index_summary.clear()
            providers.store_line.clear()
        compare = self.tab_widgets.get("compare")
        if compare is not None:
            compare.view = None
            compare._preset_ids = ()
            compare._shown_run = None
            compare.events.clear()
            compare.ids.clear()
            compare.profiles.clear()
            compare.runs.clear()
            compare.table.setRowCount(0)
            compare._render_placeholder()

    def refresh_after_catalog_switch(self) -> None:
        for key in ("dashboard", "browser", "providers", "people", "suggestions", "compare"):
            widget = self.tab_widgets.get(key)
            if widget is not None and hasattr(widget, "request_refresh"):
                widget.request_refresh()

    def closeEvent(self, event) -> None:
        if self._closing:
            event.accept()
            return

        job = self.controller.engine.current_job
        asked = job is not None and job.kind not in JobKind.BACKGROUND
        if asked and not confirm_close(self, doing_words(job)):
            # A thumbnail batch is short and the chain is abandoned by
            # close, so it is not worth a question.
            event.ignore()
            return

        self._closing = True
        if asked:
            # The box said PhotoFlow finishes the photo it is on: ask the running job (and any
            # waiting behind it) to stop there, so closing does not wait out a whole download.
            self.controller.engine.stop_for_close()
        else:
            # A background batch (thumbnails, the index) needs no question, but it must
            # not hold the close either: it stops after the photo it is on.
            self.controller.engine.stop_running_pass()
        # Bridge first, worker second. See the module docstring.
        if not self.controller.close(CLOSE_TIMEOUT_SECONDS):
            # The join timed out and the worker is still live. Accepting the
            # close here would end the Qt event loop with a daemon thread
            # mid-run, and interpreter shutdown would then be free to
            # interrupt it between installing a destination, recording the
            # catalog row, and writing the audit event. `confirm_close` told
            # the user the run has to finish; this is where that promise is
            # either kept or broken, and raising the timeout would only move
            # the same break further out.
            #
            # `_closing` goes back to False so a later close is a real
            # attempt rather than the unconditional accept at the top. The
            # engine stays shut: no new job can be queued, and the second
            # close re-joins the same worker.
            self._closing = False
            still_running = self.controller.engine.current_job
            report_close_timeout(self, doing_words(still_running))
            event.ignore()
            return

        event.accept()
