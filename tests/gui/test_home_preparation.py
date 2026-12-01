"Home's one line about the background preparation, and the window's side of it the documented contract."
import os
import re

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtWidgets import QPushButton

from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.app import build_offline_config
from photoflow.gui.engine import Job, JobKind, JobResult
from photoflow.gui.home_status import PREPARING_WORDS, busy_line, prepare_line
from photoflow.gui.main_window import MainWindow
from photoflow.prepare import STAGE_SUGGEST, STAGES, STATE_PAUSED, STATE_WORKING, Progress
from test_preparer import SpyPreparer
from test_qt_layer import _browser_index, _dashboard, _window_collecting_jobs, pump_until, qapp  # noqa: F401

#: The words Home never uses (the redesign report's vocabulary table), as `test_home_plain` checks them.
BANNED = re.compile(
    r"\b(sync\w*|source\w*|steps?|runs?|running|sessions?|workers?|catalog|staging|thumbnails?|classif\w*|variants?|index\w*|verify\w*|hash\w*)\b",
    re.IGNORECASE,
)


# ----------------------------------------------------------------------
# The words
# ----------------------------------------------------------------------


def test_the_line_says_the_pass_and_the_count_in_plain_words() -> None:
    line = prepare_line(Progress(STATE_WORKING, "thumbnails", 12400, 31000))
    assert line.text == "Getting your photos ready: pictures, 12,400 of 31,000"
    assert line.button == "Pause" and not line.paused and line.fraction == pytest.approx(0.4)
    assert prepare_line(Progress(STATE_WORKING, "classify", 3, 10)).text == "Getting your photos ready: screenshots and documents, 3 of 10"
    assert prepare_line(Progress(STATE_WORKING, "variants", 3, 10)).text == "Getting your photos ready: look-alikes, 3 of 10"
    assert prepare_line(Progress(STATE_WORKING, "faces", 3, 10)).text == "Getting your photos ready: faces, 3 of 10"
    assert prepare_line(Progress(STATE_WORKING, "index", 3, 10)).text == "Getting your photos ready: search words, 3 of 10"
    books = prepare_line(Progress(STATE_WORKING, "albums", 0, 0))
    assert books.text == "Getting your photos ready: book years" and books.fraction is None, "nothing to count: no bar"
    check = prepare_line(Progress(STATE_WORKING, "verify", 400, 31000))
    assert check.text == "Making sure every photo is still in its place: 400 of 31,000"


def test_a_pause_keeps_the_line_and_offers_resume_and_idle_says_nothing() -> None:
    paused = prepare_line(Progress(STATE_PAUSED, "thumbnails", 12400, 31000))
    assert paused.text == "Getting your photos ready is paused: pictures, 12,400 of 31,000"
    assert paused.button == "Resume" and paused.paused
    assert prepare_line(Progress(STATE_PAUSED)).text == "Getting your photos ready is paused."
    assert prepare_line(Progress(STATE_PAUSED, "verify", 1, 2)).text == "Paused. Making sure every photo is still in its place: 1 of 2"
    assert prepare_line(Progress()) is None and prepare_line(None) is None
    assert prepare_line(Progress(STATE_WORKING, "", 0, 0)) is None


def test_every_pass_has_words_and_none_of_them_is_a_term_from_inside_the_program() -> None:
    for stage in STAGES:
        for state in (STATE_WORKING, STATE_PAUSED):
            text = prepare_line(Progress(state, stage, 1200, 3400)).text
            assert not BANNED.search(text), text
            assert "/" not in text and "\\" not in text, "never a path"
    assert set(PREPARING_WORDS) == (set(STAGES) | {STAGE_SUGGEST}) - {"verify"}, "a pass added later needs its words here too"
    event_ideas = prepare_line(Progress(STATE_WORKING, STAGE_SUGGEST, 0, 0))
    assert event_ideas.text == "Getting your photos ready: event ideas" and event_ideas.fraction is None
    assert not BANNED.search(event_ideas.text)


# ----------------------------------------------------------------------
# On Home
# ----------------------------------------------------------------------


def _home(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    spy = SpyPreparer()
    window.controller.engine.preparer = spy
    window.show()
    window.home.render(_dashboard())
    window.home.on_idle(True)
    qapp.processEvents()
    return window, spy


def test_home_shows_the_line_while_photos_are_prepared_and_hides_it_when_there_is_nothing_to_say(qapp) -> None:
    window, _spy = _home(qapp)
    try:
        home = window.home
        assert home.prepare.isHidden(), "nothing to say yet"
        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "thumbnails", 12400, 31000))
        qapp.processEvents()
        assert home.prepare.isVisibleTo(home)
        assert home.prepare_text.text() == "Getting your photos ready: pictures, 12,400 of 31,000"
        assert home.prepare_bar.isVisibleTo(home) and home.prepare_bar.value() == 400 and home.prepare_bar.maximum() == 1000
        assert home.prepare_button.text() == "Pause" and home.prepare_button.isEnabled()
        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "albums", 0, 0))
        qapp.processEvents()
        assert home.prepare_text.text() == "Getting your photos ready: book years" and not home.prepare_bar.isVisibleTo(home)
        window.controller.preparation_changed.emit(Progress())
        qapp.processEvents()
        assert home.prepare.isHidden()
    finally:
        window.close()


def test_preparation_never_greys_a_button_on_home(qapp) -> None:
    """The owner's report: Home's buttons went grey with no word on why while work ran. Preparation is not that work."""
    window, _spy = _home(qapp)
    try:
        home = window.home
        before = {button.text(): button.isEnabled() for button in home.findChildren(QPushButton) if button.isVisibleTo(home)}
        assert before["Check now"] is True and home.import_more.isEnabled()
        for progress in (
            Progress(STATE_WORKING, "thumbnails", 1, 31000),
            Progress(STATE_WORKING, "faces", 500, 31000),
            Progress(STATE_WORKING, "verify", 500, 31000),
            Progress(STATE_PAUSED, "faces", 500, 31000),
        ):
            window.controller.preparation_changed.emit(progress)
            qapp.processEvents()
            after = {button.text(): button.isEnabled() for button in home.findChildren(QPushButton) if button.isVisibleTo(home)}
            assert all(after[text] == enabled for text, enabled in before.items()), progress
            assert home.status_button.isEnabled() and home.import_more.isEnabled()
        # Thumbnails landing from the preparation do not start a job, flip idle or touch a button either.
        window.controller.thumbnails_ready.emit((1, 2, 3))
        qapp.processEvents()
        assert home.status_button.isEnabled() and home.running is None and home.foreground is None
    finally:
        window.close()


def test_the_line_stays_through_a_check_and_its_button_is_never_greyed_by_the_check(qapp) -> None:
    window, _spy = _home(qapp)
    try:
        home = window.home
        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "thumbnails", 10, 500))
        job = Job(JobKind.SYNC, "*")
        home.on_started(job)
        home.on_idle(False)
        home.on_audit("sync.started", {"total_steps": 9})
        home.on_audit("sync.step_started", {"step": "download", "source": "personal"})
        qapp.processEvents()
        # The check has its own status and bar; the preparation's line sits under it with its own.
        assert home.work.isVisibleTo(home) and home.prepare.isVisibleTo(home)
        assert home.prepare_text.text() == "Getting your photos ready: pictures, 10 of 500"
        assert home.prepare_button.isEnabled() and not home.import_more.isVisible()
        assert home.total == 9
        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "thumbnails", 26, 500))
        qapp.processEvents()
        assert home.prepare_text.text() == "Getting your photos ready: pictures, 26 of 500", "it moves while the check runs"
        home.on_finished(JobResult(job, RunStatus.OK, ExitCode.OK))
        home.on_idle(True)
        qapp.processEvents()
        assert home.prepare.isVisibleTo(home)
    finally:
        window.close()


def test_a_check_counts_its_four_kinds_of_step_and_nothing_after_filing(qapp) -> None:
    window, _spy = _home(qapp)
    try:
        home = window.home
        config = window.config
        home.on_started(Job(JobKind.SYNC, "*"))
        sources = len(config.source_names())
        assert home.total == len(config.accounts) + len(config.local_sources) + 2 * sources
        home.on_audit("sync.step_started", {"step": "place", "source": config.source_names()[0]})
        assert home.working_state().stage == "folders", "dating and filing are still 'putting them in folders'"
    finally:
        window.close()


def test_pause_and_resume_are_the_lines_own_button(qapp) -> None:
    window, spy = _home(qapp)
    try:
        home = window.home
        home.toggle_preparation()
        assert spy.calls == [], "no line, nothing to pause"
        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "thumbnails", 10, 500))
        qapp.processEvents()
        home.prepare_button.click()
        assert spy.calls == [("pause",)]
        window.controller.preparation_changed.emit(Progress(STATE_PAUSED, "thumbnails", 10, 500))
        qapp.processEvents()
        assert home.prepare_button.text() == "Resume"
        assert home.prepare_text.text() == "Getting your photos ready is paused: pictures, 10 of 500"
        home.prepare_button.click()
        assert spy.calls == [("pause",), ("resume",)]
    finally:
        window.close()


# ----------------------------------------------------------------------
# The window's side
# ----------------------------------------------------------------------


def test_the_window_starts_the_preparation_at_launch_and_not_before(qapp) -> None:
    window, _submitted = _window_collecting_jobs(qapp)
    spy = SpyPreparer()
    window.controller.engine.preparer = spy
    try:
        qapp.processEvents()
        assert spy.calls == [] and not window.controller.preparing, "a window built without its launch checks prepares nothing"
        window.check_sessions_on_launch()
        assert spy.names() == ["start"] and spy.calls[0][1] is window.config
        assert window.controller.preparing
    finally:
        window.close()
    assert "stop" in spy.names(), "closing the window ends it"


def test_the_photos_screen_starts_no_pass_of_its_own_while_the_preparation_runs(qapp, tmp_path) -> None:
    window, submitted = _window_collecting_jobs(qapp)
    spy = SpyPreparer()
    window.controller.engine.preparer = spy
    try:
        window.controller.start_preparation()
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 60, with_pictures=0)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.show()
        tab.render(index)
        qapp.processEvents()
        tab.grid.viewport().repaint()
        assert pump_until(qapp, lambda: any(call[0] == "thumbnails" for call in spy.calls))
        in_view = [cell.item.file_id for cell in tab.grid.visible_cells()]
        asked = [call[1] for call in spy.calls if call[0] == "thumbnails"]
        assert asked == [tuple(in_view)], "the cells in view go to the preparation, in paint order"
        assert [job for job in submitted if job.kind in (JobKind.THUMBNAILS, JobKind.INDEX)] == [], "and the worker is asked for nothing"

        # The preparation made two of them: those cells are repainted, with no job involved.
        window.controller.thumbnails_ready.emit(tuple(in_view[:2]))
        qapp.processEvents()
        assert tab.grid.requests_pending() == len(in_view) - 2

        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "thumbnails", 40, 60))
        qapp.processEvents()
        assert tab.progress_note.text() == "Making thumbnails, 20 left. You can keep browsing."
        window.controller.preparation_changed.emit(Progress(STATE_WORKING, "faces", 1, 60))
        qapp.processEvents()
        assert tab.progress_note.text() == ""
    finally:
        window.close()


def test_without_a_running_preparation_the_photos_screen_asks_the_worker_as_before(qapp, tmp_path) -> None:
    window, submitted = _window_collecting_jobs(qapp)
    spy = SpyPreparer()
    window.controller.engine.preparer = spy
    try:
        tab = window.tab_widgets["browser"]
        index, _cache = _browser_index(tmp_path, 60, with_pictures=0)
        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        window.show()
        tab.render(index)
        qapp.processEvents()
        tab.grid.viewport().repaint()
        assert pump_until(qapp, lambda: any(job.file_ids for job in submitted if job.kind == JobKind.THUMBNAILS))
        assert not any(call[0] == "thumbnails" for call in spy.calls)
    finally:
        window.close()


def test_a_sweep_that_changed_what_the_screens_show_reads_them_again_once(qapp) -> None:
    window, submitted = _window_collecting_jobs(qapp)
    try:
        qapp.processEvents()
        assert submitted == []
        window.controller.prepared.emit()
        qapp.processEvents()
        kinds = [job.kind for job in submitted]
        assert kinds.count(JobKind.DASHBOARD) == 1 and kinds.count(JobKind.BROWSER) == 1
        window.controller.prepared.emit()
        qapp.processEvents()
        assert [job.kind for job in submitted].count(JobKind.BROWSER) == 1, "coalesced while the first read is still out"
    finally:
        window.close()


# ----------------------------------------------------------------------
# A grey button says why
# ----------------------------------------------------------------------


def test_the_line_under_a_grey_button_says_what_is_going_on_in_plain_words() -> None:
    assert busy_line("Saving a photo's date") == "Saving a photo's date right now. The buttons here come back when it is done."
    assert busy_line("") == "PhotoFlow is finishing something. The buttons here come back when it is done."
    for words in ("Checking for new photos", "Getting new photos", "Signing in You", "Making the photo book folder", "Updating photos", ""):
        text = busy_line(words)
        assert not BANNED.search(text), text
        assert "/" not in text and "\\" not in text


def test_a_grey_button_always_has_its_line_and_a_live_one_has_none(qapp) -> None:
    window, _spy = _home(qapp)
    try:
        home = window.home
        assert home.busy_note.isHidden() and home.status_button.isEnabled(), "nothing going on, nothing to explain"

        # A check: the buttons grey, the line says so.
        job = Job(JobKind.SYNC, "*")
        home.on_started(job)
        home.on_idle(False)
        qapp.processEvents()
        assert home.view.message.button is not None and home.view.message.button.kind == "stop"
        assert home.status_button.isVisibleTo(home) and home.status_button.text() == "Stop" and home.status_button.isEnabled()
        assert not home.import_more.isEnabled() and not any(control.isEnabled() for control in home.action_buttons)
        assert home.busy_note.isVisibleTo(home)
        assert home.busy_note.text() == "Checking for new photos right now. The buttons here come back when it is done."
        home.on_finished(JobResult(job, RunStatus.OK, ExitCode.OK))
        home.on_idle(True)
        qapp.processEvents()
        assert home.busy_note.isHidden()

        # A change to one photo: its own words.
        edit = Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2026-01-01")
        home.on_started(edit)
        home.on_idle(False)
        qapp.processEvents()
        assert home.busy_note.text() == "Saving a photo's date right now. The buttons here come back when it is done."
        assert not home.import_more.isEnabled()
        home.on_finished(JobResult(edit, RunStatus.OK, ExitCode.OK))
        home.on_idle(True)
        qapp.processEvents()
        assert home.busy_note.isHidden() and home.import_more.isEnabled()

        # Work Home was never told had started, but the engine names: still a line, never silence.
        engine = window.controller.engine
        engine._current = Job(JobKind.EXPORT, "*", export=object())
        home.on_idle(False)
        qapp.processEvents()
        assert home.busy_note.text() == "Making the photo book folder right now. The buttons here come back when it is done."
        assert not home.import_more.isEnabled()
        engine._current = None
        home.on_idle(True)
        qapp.processEvents()
        assert home.busy_note.isHidden() and home.import_more.isEnabled()
    finally:
        window.controller.engine._current = None
        window.close()


def test_work_that_has_nothing_to_do_with_a_check_greys_nothing_on_home(qapp) -> None:
    """the documented contract: updating people or asking the AI service is not Home's business, and a button that opens a page never greys."""
    from photoflow.gui.people_model import PeopleRequest

    window, _spy = _home(qapp)
    try:
        home = window.home
        before = {button.text(): button.isEnabled() for button in home.findChildren(QPushButton) if button.isVisibleTo(home)}
        assert before["Check now"] is True and home.import_more.isEnabled()
        for job in (
            Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("name", face_id=1, name="Alice", expect=1)),
            Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("download-models")),
            Job(JobKind.COMPARE_ACTION, "*", compare=object()),
            Job(JobKind.AI_ACTION, "*", ai=object()),
        ):
            home.on_started(job)
            home.on_idle(False)
            qapp.processEvents()
            after = {button.text(): button.isEnabled() for button in home.findChildren(QPushButton) if button.isVisibleTo(home)}
            assert all(after.get(text) == enabled for text, enabled in before.items()), job.label
            assert home.busy_note.isHidden() and home.import_more.isEnabled() and home.import_more.isVisibleTo(home), job.label
            home.on_finished(JobResult(job, RunStatus.OK, ExitCode.OK))
            home.on_idle(True)

        # A check that is waiting its turn behind one of those greys Check now, and the line says it has not started.
        engine = window.controller.engine
        waiting = Job(JobKind.SYNC, "*")
        engine._current = Job(JobKind.COMPARE_ACTION, "*", compare=object())
        engine._asked = [engine._current, waiting]
        home.refresh_controls()
        assert not home.status_button.isEnabled() and not home.import_more.isEnabled()
        assert home.busy_note.text() == "Checking for new photos is waiting its turn. The buttons here come back when it is done."
        assert home.status_button.toolTip() == home.busy_note.text()
        engine._current, engine._asked = None, []
        home.refresh_controls()
        assert home.status_button.isEnabled() and home.busy_note.isHidden() and home.status_button.toolTip() == ""
    finally:
        window.controller.engine._current, window.controller.engine._asked = None, []
        window.close()


def test_a_read_for_a_tab_and_a_quick_forget_start_nothing_on_home(qapp) -> None:
    window, _spy = _home(qapp)
    try:
        home = window.home
        for kind in (JobKind.BROWSER, JobKind.PEOPLE, JobKind.SUGGEST_LIST, JobKind.COMPARE_READ, JobKind.AUTH_STATUS, JobKind.INDEX_FORGET):
            job = Job(kind, "*")
            home.on_started(job)
            assert home.foreground is None and home.running is None, kind
            home.on_finished(JobResult(job, RunStatus.OK, ExitCode.OK))
        assert home.busy_note.isHidden() and home.status_button.isEnabled() and home.import_more.isEnabled()
    finally:
        window.close()
