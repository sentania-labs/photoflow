"""Events UI: a bounded queue, explicit counts, named albums and reversible decisions."""

import json
from dataclasses import asdict
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QPushButton

from photoflow.catalog import Catalog
from photoflow.events import Day, EventRequest, act, read_events
from photoflow.exit_codes import RunStatus
from photoflow.gui.engine import JobKind, JobResult
from photoflow.gui.tabs.suggestions import SuggestionsTab


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


class Controller(QObject):
    job_finished = Signal(object)

    def __init__(self):
        super().__init__()
        self.jobs = []

    def submit(self, job):
        self.jobs.append(job)
        return True


@pytest.fixture
def page(qapp, tmp_path):
    with Catalog(tmp_path / "catalog.sqlite") as c:
        for n in range(60):
            d = Day(
                (date(2026, 1, 1) + timedelta(days=n)).isoformat(),
                tuple(range(20 * n + 1, 20 * n + 21)),
            )
            c.conn.execute(
                "INSERT INTO event_days VALUES (?,?)", (d.day, json.dumps(asdict(d)))
            )
            c.conn.execute(
                "INSERT INTO event_occasions (key,days,reason,category,score) VALUES (?,?,'A big day','big',?)",
                (d.day, json.dumps([d.day]), n),
            )
        c.conn.execute("INSERT INTO event_settings VALUES ('ready','true')")
        act(None, c, EventRequest("tick"), now=1000)
        controller = Controller()
        tab = SuggestionsTab(controller, SimpleNamespace())
        tab.resize(1100, 750)
        tab.show()

        def answer():
            job = controller.jobs[-1]
            read = (
                read_events(None, c, job.suggest_query)
                if job.kind == JobKind.SUGGEST_LIST
                else act(None, c, job.suggest, now=1001)
            )
            controller.job_finished.emit(JobResult(job, RunStatus.OK, 0, payload=read))
            qapp.processEvents()

        answer()
        yield tab, controller, c, answer
        tab.close()
        tab.deleteLater()
        qapp.processEvents()


def test_queue_never_loads_the_raw_backlog_and_navigation_stays_available(page):
    tab, controller, _c, answer = page
    assert len(tab.view.occasions) == 14
    assert tab.to_name.text() == "To name (14)"
    assert "3075" not in tab.summary.text()
    assert not any("Accept all" in b.text() for b in tab.findChildren(QPushButton))
    before = len(controller.jobs)
    tab.request_refresh()
    tab.request_refresh()
    assert len(controller.jobs) == before + 1
    answer()
    assert len(controller.jobs) == before + 2


def test_name_is_counted_disabled_with_reason_and_undo_is_offered(page):
    tab, controller, c, answer = page
    o = tab.view.occasions[0]
    tab._open(o.key)
    answer()
    assert not tab.make.isEnabled() and tab.name_reason.text() == "Type a name first."
    assert "20 photos" in tab.make.text()
    tab.name.setText("Winter picnic")
    tab.make.click()
    request = controller.jobs[-1].suggest
    assert request.expected == o.ids and request.name == "Winter picnic"
    answer()
    answer()  # Read the newly selected Your events tab.
    assert c.album_by_name("Winter picnic", "event").count == 20
    assert tab.undo_button.isVisible() and "20 photos" in tab.message.text()
    tab.undo_button.click()
    answer()
    assert not c.albums("event")


def test_bulk_dismissal_says_count_does_not_confirm_and_can_be_undone(page):
    tab, controller, _c, answer = page
    button = next(
        b
        for b in tab.findChildren(QPushButton)
        if b.text().startswith("Set aside these")
    )
    assert button.text() == "Set aside these 14 occasions: 280 photos"
    button.click()
    assert not tab.sheet.isVisible()
    assert len(controller.jobs[-1].suggest.expected) == 280
    answer()
    assert tab.view.counts["dismissed"] == 14
    tab.undo_button.click()
    answer()
    assert len(tab.view.occasions) == 14


def test_calendar_opens_an_ordinary_day_and_removal_confirms_with_safe_default(page):
    tab, _controller, c, answer = page
    tab.show_view("calendar", month="2026-01")
    answer()
    assert len(tab.view.calendar) == 31
    tab._open("2026-01-01")
    answer()
    tab.name.setText("New year")
    tab.make.click()
    answer()
    answer()
    tab._open(tab.view.occasions[0].key)
    answer()
    o = tab.view.selected
    tab._remove(o)
    assert tab.sheet.isVisible() and tab.sheet.count.text() == "20 photos"
    assert tab.sheet.keep_button.isDefault()
    tab.sheet.keep_button.click()
    assert c.albums("event")


def test_splitting_a_named_event_runs_directly_and_can_be_undone(page):
    from photoflow.events import EventQuery

    tab, controller, c, answer = page
    ids = tuple(range(1, 41))
    act(
        None,
        c,
        EventRequest(
            "name",
            days=("2026-01-01", "2026-01-02"),
            expected=ids,
            name="Two days",
        ),
        now=1001,
    )
    saved = read_events(None, c, EventQuery("saved")).occasions[0]
    assert len(saved.days) == 2
    tab._split_saved(saved)
    assert not tab.sheet.isVisible()
    assert controller.jobs[-1].suggest.action == "split"
    answer()
    assert not c.albums("event")
    assert "2 days: 40 photos" in tab.message.text()
    tab.undo_button.click()
    answer()
    assert c.album_by_name("Two days", "event").count == 40


def test_see_all_filters_to_the_occasion_without_creating_an_album(page):
    tab, _controller, c, _answer = page
    occasion = tab.view.occasions[0]
    requested = []
    tab.photos_requested.connect(lambda filters, ids: requested.append((filters, ids)))
    tab._photos(occasion)
    filters, ids = requested[0]
    assert filters.active and filters.file_ids == frozenset(occasion.ids)
    assert filters.matches(SimpleNamespace(file_id=occasion.ids[0]))
    assert not filters.matches(SimpleNamespace(file_id=-1))
    assert not filters.without("file_ids").active
    assert ids == () and not c.albums("event")


def test_read_failure_does_not_retry_forever(page):
    tab, controller, _c, _answer = page
    tab.request_refresh()
    job = controller.jobs[-1]
    count = len(controller.jobs)
    controller.job_finished.emit(
        JobResult(job, RunStatus.CONFIG_ERROR, 1, "Cannot read this catalog")
    )
    assert len(controller.jobs) == count
    assert "Cannot read" in tab.message.text()


def test_preferences_can_save_after_leaving_a_naming_form(page, qapp):
    from PySide6.QtCore import QCoreApplication, QEvent

    tab, controller, _c, answer = page
    tab._open(tab.view.occasions[0].key)
    answer()
    tab._preferences()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    next(
        b
        for b in tab.detail_host.findChildren(QPushButton)
        if b.text() == "Save preferences"
    ).click()
    assert controller.jobs[-1].suggest.action == "settings"
    answer()
    assert "preferences saved" in tab.message.text()
