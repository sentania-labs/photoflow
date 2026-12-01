"The background preparation's thread and the engine's hold on it the documented contract. No Qt."

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from photoflow import catalog as catalog_module
from photoflow.catalog import PREPARE_ACCOUNT, Catalog
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.cli import ConfigError
from photoflow.gui.engine import EVERY_SOURCE, EngineCallbacks, Job, JobKind, JobResult, RunEngine
from photoflow.gui.preparer import Preparer, Task
from photoflow.gui.prompts import PromptBroker
from photoflow.prepare import STATE_PAUSED, STATE_WORKING, Foreground, Progress
from photoflow.stop import stop_requested
from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for
from prepare_helpers import RecordingSink, library, make_config

TIMEOUT = 10.0


def wait_for(condition, timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())


class Closable:
    def __init__(self, log: list[str], name: str) -> None:
        self._log, self._name = log, name
        self.thread = threading.current_thread().name
        self.events: list[tuple[str, dict]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def close(self) -> None:
        self._log.append(f"closed {self._name} on {threading.current_thread().name}")


class FakeLoop:
    """Stands in for `Preparation`: records what the thread asks of it, and can be told to take its time."""

    made: list["FakeLoop"] = []

    def __init__(self, config, *, catalog, sink, credentials, foreground, requests, rescan, on_progress, on_thumbnails, tasks=None):
        self.config, self.catalog, self.sink = config, catalog, sink
        self.requests, self.rescan, self.on_progress, self.on_thumbnails = requests, rescan, on_progress, on_thumbnails
        self.tasks = tasks
        self.calls: list[tuple] = []
        self.progress = Progress()
        self.changed = False
        self.something = False
        self.due = False
        #: What the idle look at the library folder answers: a photo copied in by hand, say.
        self.library = False
        self.looked = 0
        self.scanned: list[bool] = []
        #: While set, a sweep stays "in a file" until a stop request reaches it.
        self.busy = threading.Event()
        self.in_sweep = threading.Event()
        self.fail: BaseException | None = None
        self.thread = threading.current_thread().name
        FakeLoop.made.append(self)

    def look_at_library(self) -> bool:
        self.looked += 1
        return self.library

    def sweep(self, *, retry=True, verify_only=False, scanned=False) -> bool:
        self.calls.append(("sweep", retry, verify_only))
        self.scanned.append(scanned)
        if self.fail is not None:
            raise self.fail
        self.progress = Progress(STATE_WORKING, "thumbnails", 1, 9)
        self.on_progress(self.progress)
        self.in_sweep.set()
        while self.busy.is_set():
            if stop_requested():
                return False
            if self.tasks is not None:
                self.tasks(self)  # the real loop does this between two pages of files
            time.sleep(0.005)
        self.in_sweep.clear()
        self.progress = Progress()
        self.on_progress(self.progress)
        return True

    def serve(self) -> None:
        asked = tuple(self.requests())
        self.calls.append(("serve", asked, stop_requested()))
        self.on_thumbnails(asked)

    def something_changed(self) -> bool:
        return self.something

    def verify_due(self) -> bool:
        return self.due

    def take_changed(self) -> bool:
        changed, self.changed = self.changed, False
        return changed


@pytest.fixture
def harness(tmp_path):
    FakeLoop.made = []
    log: list[str] = []
    said: list[Progress] = []
    thumbs: list[tuple[int, ...]] = []
    changed: list[int] = []
    preparer = Preparer(
        on_progress=said.append,
        on_thumbnails=thumbs.append,
        on_changed=lambda: changed.append(1),
        build_catalog=lambda config: Closable(log, "catalog"),
        build_sink=lambda config: Closable(log, "sink"),
        build_credentials=lambda config: None,
        preparation=FakeLoop,
        ai_preparation=None,
        idle_seconds=3600,
        retry_seconds=0.05,
    )

    class Harness:
        pass

    h = Harness()
    h.preparer, h.log, h.said, h.thumbs, h.changed = preparer, log, said, thumbs, changed
    h.config = make_config(tmp_path)
    h.loop = lambda: FakeLoop.made[-1]
    yield h
    preparer.stop(TIMEOUT)


# ----------------------------------------------------------------------
# Start, wake, idle
# ----------------------------------------------------------------------


def test_nothing_runs_until_it_is_started_and_starting_sweeps_at_once(harness) -> None:
    preparer = harness.preparer
    assert not preparer.running and FakeLoop.made == []
    assert preparer.request_thumbnails([1]) is False, "nothing is running to make them"
    preparer.wake()
    preparer.pause()
    preparer.resume()
    assert not preparer.running and FakeLoop.made == [], "none of that starts a thread"

    preparer.start(harness.config)

    assert wait_for(lambda: FakeLoop.made and harness.loop().calls == [("sweep", True, False)])
    assert preparer.running
    loop = harness.loop()
    assert loop.thread == "photoflow-preparer" and loop.catalog.thread == "photoflow-preparer", "its connection is opened on its own thread"
    assert loop.config is harness.config
    preparer.start(harness.config)
    time.sleep(0.05)
    assert len(FakeLoop.made) == 1, "a second start while one is running does nothing"


def test_a_wake_brings_a_fresh_sweep_and_a_wake_mid_sweep_is_handed_to_the_sweep_in_hand(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: FakeLoop.made and len(harness.loop().calls) == 1)
    loop = harness.loop()

    preparer.wake(retry=True)
    assert wait_for(lambda: loop.calls == [("sweep", True, False), ("sweep", True, False)])

    loop.busy.set()
    preparer.wake(retry=False)
    assert wait_for(loop.in_sweep.is_set)
    preparer.wake(retry=True)
    assert wait_for(lambda: loop.rescan() is True), "the sweep in hand is told to look from the newest photo again"
    assert loop.rescan() is None, "and told once"
    loop.busy.clear()
    assert wait_for(lambda: not loop.in_sweep.is_set())
    time.sleep(0.05)
    assert len(loop.calls) == 3, "the wake was taken by that sweep: no extra one follows it"


def test_the_idle_look_walks_the_library_folder_and_a_photo_copied_in_brings_a_sweep(tmp_path) -> None:
    """Files copied in by hand change nothing in the catalog, so the idle look has to look at the folder itself."""
    FakeLoop.made = []
    preparer = Preparer(
        build_catalog=lambda config: Closable([], "catalog"), build_sink=lambda config: Closable([], "sink"),
        build_credentials=lambda config: None, preparation=FakeLoop, idle_seconds=0.03,
    )
    try:
        preparer.start(make_config(tmp_path))
        assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
        loop = FakeLoop.made[-1]
        assert wait_for(lambda: loop.looked >= 3), "the folder is looked at on every idle look"
        assert loop.calls == [("sweep", True, False)] and loop.scanned == [False], "nothing new in it: no sweep"
        loop.library = True
        assert wait_for(lambda: ("sweep", False, False) in loop.calls), "a photo was copied in: a sweep follows"
        assert loop.scanned[-1] is True, "that sweep does not walk the folder a second time"
    finally:
        preparer.stop()


def test_the_idle_look_sweeps_only_when_something_changed_or_files_are_due_their_check(tmp_path) -> None:
    FakeLoop.made = []
    preparer = Preparer(
        build_catalog=lambda config: Closable([], "catalog"), build_sink=lambda config: Closable([], "sink"),
        build_credentials=lambda config: None, preparation=FakeLoop, ai_preparation=None, idle_seconds=0.03,
    )
    try:
        preparer.start(make_config(tmp_path))
        assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
        loop = FakeLoop.made[-1]
        time.sleep(0.2)
        assert loop.calls == [("sweep", True, False)], "several idle looks, nothing changed, nothing done"
        loop.something = True
        assert wait_for(lambda: ("sweep", False, False) in loop.calls), "another connection wrote: a sweep that keeps the deferred files deferred"
        loop.something = False
        count = len(loop.calls)
        loop.due = True
        assert wait_for(lambda: ("sweep", False, True) in loop.calls[count:]), "only the slow check is due: only that pass runs"
    finally:
        assert preparer.stop(TIMEOUT)


def test_a_sweep_that_changed_what_the_screens_show_says_so_once(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: FakeLoop.made and len(harness.loop().calls) == 1)
    assert harness.changed == []
    harness.loop().changed = True
    preparer.wake()
    assert wait_for(lambda: harness.changed == [1])
    preparer.wake()
    assert wait_for(lambda: len(harness.loop().calls) == 3)
    assert harness.changed == [1]


# ----------------------------------------------------------------------
# Pause, resume, a thumbnail someone scrolled to
# ----------------------------------------------------------------------


def test_pause_reaches_the_sweep_in_hand_through_the_stop_signal_and_resume_sweeps_again(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: bool(FakeLoop.made))
    loop = harness.loop()
    assert wait_for(lambda: len(loop.calls) == 1 and not loop.in_sweep.is_set())
    loop.busy.set()
    preparer.wake()
    assert wait_for(loop.in_sweep.is_set)

    began = time.monotonic()
    preparer.pause()
    assert wait_for(lambda: harness.said and harness.said[-1].state == STATE_PAUSED)
    assert time.monotonic() - began < 2.0, "within about one file"
    assert harness.said[-1] == Progress(STATE_PAUSED, "thumbnails", 1, 9), "the line keeps how far it had got"
    assert preparer.paused and preparer.running, "paused is not stopped: the thread and its connection stay"
    assert harness.log == []
    calls = len(loop.calls)
    preparer.wake()
    time.sleep(0.1)
    assert len(loop.calls) == calls, "a wake does not end a pause"

    loop.busy.clear()
    preparer.resume()
    assert wait_for(lambda: len(loop.calls) == calls + 1 and loop.calls[-1] == ("sweep", True, False))
    assert not preparer.paused
    assert wait_for(lambda: harness.said[-1] == Progress())


def test_a_pause_while_idle_still_shows_the_line_so_it_can_be_resumed(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: FakeLoop.made and len(harness.loop().calls) == 1 and harness.said and harness.said[-1] == Progress())
    preparer.pause()
    assert harness.said[-1].state == STATE_PAUSED and harness.said[-1].active
    assert preparer.progress.state == STATE_PAUSED
    # Paused survives a restart for a config change: the new thread starts paused and says so.
    assert preparer.stop(TIMEOUT)
    preparer.start(harness.config)
    assert wait_for(lambda: len(FakeLoop.made) == 2)
    time.sleep(0.1)
    assert harness.loop().calls == [] and harness.said[-1].state == STATE_PAUSED


def test_a_thumbnail_someone_scrolled_to_is_made_while_idle_and_even_while_paused(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: FakeLoop.made and len(harness.loop().calls) == 1)
    loop = harness.loop()

    assert preparer.request_thumbnails([7, 8]) is True
    assert wait_for(lambda: harness.thumbs == [(7, 8)])
    assert loop.calls[-1] == ("serve", (7, 8), False)

    preparer.pause()
    assert preparer.request_thumbnails([9]) is True
    assert wait_for(lambda: harness.thumbs == [(7, 8), (9,)])
    assert loop.calls[-1] == ("serve", (9,), False), "paused holds the sweep, not the cell someone is looking at"
    assert harness.said[-1].state == STATE_PAUSED


# ----------------------------------------------------------------------
# Stop, and what it closes
# ----------------------------------------------------------------------


def test_stop_ends_the_sweep_in_hand_closes_the_connection_on_its_own_thread_and_start_begins_anew(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: bool(FakeLoop.made))
    first = harness.loop()
    assert wait_for(lambda: len(first.calls) == 1 and not first.in_sweep.is_set())
    first.busy.set()
    preparer.wake()
    assert wait_for(first.in_sweep.is_set)

    began = time.monotonic()
    assert preparer.stop(TIMEOUT) is True
    assert time.monotonic() - began < 2.0
    assert not preparer.running
    assert harness.log == ["closed catalog on photoflow-preparer", "closed sink on photoflow-preparer"]
    assert harness.said[-1] == Progress(), "nothing left on Home's line"
    assert preparer.stop(TIMEOUT) is True, "stopping twice is fine"
    assert preparer.request_thumbnails([1]) is False

    other = replace(harness.config, catalog_path=harness.config.catalog_path.with_name("other.sqlite"))
    preparer.start(other)
    assert wait_for(lambda: len(FakeLoop.made) == 2 and harness.loop().calls == [("sweep", True, False)])
    assert harness.loop().config is other and harness.loop() is not first


def test_request_stop_does_not_wait_and_a_thread_that_will_not_come_back_is_left_behind_silently(harness) -> None:
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: bool(FakeLoop.made))
    loop = harness.loop()
    assert wait_for(lambda: len(loop.calls) == 1 and not loop.in_sweep.is_set())
    release = threading.Event()
    real_sweep = loop.sweep

    def stuck(**kw):
        # A provider request that does not return: no stop check until it does.
        loop.calls.append(("stuck",))
        loop.on_progress(Progress(STATE_WORKING, "index", 0, 1))
        release.wait(TIMEOUT)
        loop.on_progress(Progress(STATE_WORKING, "index", 1, 1))
        return False

    loop.sweep = stuck
    preparer.wake()
    assert wait_for(lambda: ("stuck",) in loop.calls)

    began = time.monotonic()
    preparer.request_stop()
    assert time.monotonic() - began < 0.5
    assert preparer.stop(0.1) is False, "it has not come back, and stop says so"
    assert not preparer.running, "but it is no longer the preparer's thread"
    said = len(harness.said)
    release.set()
    assert wait_for(lambda: harness.log == ["closed catalog on photoflow-preparer", "closed sink on photoflow-preparer"])
    assert len(harness.said) == said, "what it says after being left behind goes nowhere"
    loop.sweep = real_sweep


def test_a_thread_left_behind_keeps_stop_answering_no_until_its_connection_is_closed(harness) -> None:
    """The external review's case: a second attempt to move the records must not go through past a forgotten thread.

    A provider request outlasts the stop timeout, so the thread is left to
    finish alone, still holding its connection to the catalog it was
    started on. A thread started since then stops in time. `stop` still
    answers False: the first one could yet write to the old catalog.
    """
    preparer = harness.preparer
    preparer.start(harness.config)
    assert wait_for(lambda: bool(FakeLoop.made))
    first = harness.loop()
    assert wait_for(lambda: len(first.calls) == 1 and not first.in_sweep.is_set())
    release = threading.Event()

    def stuck(**kw):
        first.calls.append(("stuck",))
        release.wait(TIMEOUT)
        return False

    first.sweep = stuck
    preparer.wake()
    assert wait_for(lambda: ("stuck",) in first.calls)
    assert preparer.stop(0.1) is False

    # What the engine does when the hold fails: prepare again. Then the person tries the move a second time.
    preparer.start(harness.config)
    assert wait_for(lambda: len(FakeLoop.made) == 2 and harness.loop().calls == [("sweep", True, False)])
    assert preparer.stop(0.3) is False, "the new thread came back, the old one still has the old catalog open"
    assert harness.log == ["closed catalog on photoflow-preparer", "closed sink on photoflow-preparer"], "only the new one has closed"
    assert not preparer.running
    assert preparer.stop(0.1) is False, "and asking again with nothing running changes nothing"

    release.set()
    assert preparer.stop(TIMEOUT) is True, "once it has ended and closed its connection, the answer is yes"
    assert harness.log == ["closed catalog on photoflow-preparer", "closed sink on photoflow-preparer"] * 2


def test_the_engine_refuses_the_records_move_while_a_left_behind_thread_holds_the_old_catalog(tmp_path) -> None:
    """The same case through the engine: the second `begin_catalog_switch` is refused too, then allowed once it is safe."""
    FakeLoop.made = []
    log: list[str] = []
    preparer = Preparer(
        build_catalog=lambda config: Closable(log, "catalog"), build_sink=lambda config: Closable(log, "sink"),
        build_credentials=lambda config: None, preparation=FakeLoop, idle_seconds=3600,
    )
    engine = RunEngine(make_config(tmp_path), PromptBroker(lambda request: None), EngineCallbacks(), preparer=preparer)
    real_stop = preparer.stop
    preparer.stop = lambda timeout=0.2: real_stop(0.2)
    release = threading.Event()
    try:
        engine.start_preparation()
        assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[0].calls) == 1 and not FakeLoop.made[0].in_sweep.is_set())
        first = FakeLoop.made[0]

        def stuck(**kw):
            first.calls.append(("stuck",))
            release.wait(TIMEOUT)
            return False

        first.sweep = stuck
        preparer.wake()
        assert wait_for(lambda: ("stuck",) in first.calls)

        assert engine.begin_catalog_switch() is False
        assert wait_for(lambda: len(FakeLoop.made) == 2), "refused, and preparing again"
        assert engine.begin_catalog_switch() is False, "the second attempt is refused as well: the first thread is still out there"
        assert engine.catalog_switch_wait().startswith("Photo preparation is pausing")

        release.set()
        assert wait_for(lambda: log.count("closed catalog on photoflow-preparer") >= 1)
        assert wait_for(lambda: engine.begin_catalog_switch() is True), "allowed once every connection is closed"
        engine.end_catalog_switch()
    finally:
        release.set()
        preparer.stop = real_stop
        assert engine.close(TIMEOUT)


def test_a_loop_that_breaks_is_reported_by_category_and_started_again_with_a_fresh_connection(harness) -> None:
    preparer = harness.preparer
    secret = "C:/Example/someone/private/photoflow.sqlite is malformed"
    broken = {"left": 1}
    real = FakeLoop.sweep

    def sweep(self, **kw):
        if broken["left"]:
            broken["left"] -= 1
            self.fail = RuntimeError(secret)
        else:
            self.fail = None
        return real(self, **kw)

    FakeLoop.sweep = sweep
    try:
        preparer.start(harness.config)
        assert wait_for(lambda: len(FakeLoop.made) == 2 and FakeLoop.made[1].calls == [("sweep", True, False)])
    finally:
        FakeLoop.sweep = real
    first = FakeLoop.made[0]
    assert first.sink.events == [("prepare.failed", {"category": "error", "lane": "local"})], "a fixed word, not the exception's text"
    assert secret not in repr(first.sink.events)
    assert harness.log[:2] == ["closed catalog on photoflow-preparer", "closed sink on photoflow-preparer"]
    assert preparer.running


def test_a_catalog_that_will_not_open_is_tried_again_and_stop_still_returns(tmp_path) -> None:
    attempts: list[int] = []

    def no_catalog(config):
        attempts.append(1)
        raise OSError("the drive is not there")

    preparer = Preparer(build_catalog=no_catalog, build_sink=lambda config: Closable([], "sink"), preparation=FakeLoop, ai_preparation=None, retry_seconds=0.02)
    preparer.start(make_config(tmp_path))
    assert wait_for(lambda: len(attempts) >= 3)
    assert preparer.stop(TIMEOUT) is True


# ----------------------------------------------------------------------
# The engine's hold on it
# ----------------------------------------------------------------------


class SpyPreparer:
    """Records what the engine asks of its preparer."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.running = False
        self.paused = False
        self.stops = True
        self.progress = Progress()

    def start(self, config) -> None:
        self.calls.append(("start", config))
        self.running = True

    def stop(self, timeout=None) -> bool:
        self.calls.append(("stop",))
        if self.stops:
            self.running = False
        return self.stops

    def request_stop(self) -> None:
        self.calls.append(("request_stop",))

    def wake(self, *, retry=True) -> None:
        self.calls.append(("wake", retry))

    def settings_changed(self) -> None:
        self.calls.append(("settings_changed",))

    def pause(self) -> None:
        self.calls.append(("pause",))

    def resume(self) -> None:
        self.calls.append(("resume",))

    def request_thumbnails(self, file_ids) -> bool:
        self.calls.append(("thumbnails", tuple(file_ids)))
        return self.running

    def request(self, task) -> bool:
        self.calls.append(("task", task))
        return self.running

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


def engine_config(tmp_path):
    return make_config(tmp_path)


def make_engine(tmp_path, spy, **kw):
    finished: list[JobResult] = []
    idle: list[bool] = []
    engine = RunEngine(
        engine_config(tmp_path),
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.append, on_idle_changed=idle.append),
        preparer=spy,
        **kw,
    )
    return engine, finished, idle


def test_the_engine_starts_no_preparation_by_itself_and_starts_it_once_when_the_window_asks(tmp_path) -> None:
    spy = SpyPreparer()
    engine, _finished, _idle = make_engine(tmp_path, spy)
    try:
        assert spy.calls == [] and not engine.preparing
        engine.start_preparation()
        assert spy.calls == [("start", engine._config)] and engine.preparing
        engine.pause_preparation()
        engine.resume_preparation()
        assert engine.request_thumbnails([3, 4]) is True
        assert spy.calls[1:] == [("pause",), ("resume",), ("thumbnails", (3, 4))]
    finally:
        engine.close(TIMEOUT)


def test_a_job_ending_in_any_state_wakes_the_preparation_and_a_read_does_not(tmp_path) -> None:
    spy = SpyPreparer()

    class FakeReport:
        def __init__(self, status, exit_code, message):
            self.status, self.exit_code, self.message = status, exit_code, message

    engine, finished, _idle = make_engine(
        tmp_path, spy,
        run_download=lambda *a, **k: FakeReport(RunStatus.INCOMPLETE, ExitCode.INCOMPLETE, "the walk stopped short"),
        run_organize=lambda *a, **k: None,
        build_dashboard=lambda *a, **k: object(),
        run_auth=lambda *a, **k: RunStatus.OK,
    )
    try:
        engine.start_preparation()
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        engine.submit(Job(JobKind.AUTH_STATUS, "personal"))
        assert wait_for(lambda: len(finished) == 2)
        assert ("wake", True) not in spy.calls, "a read and a session check leave nothing to prepare"
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        assert wait_for(lambda: len(finished) == 3)
        assert finished[-1].status is RunStatus.INCOMPLETE
        assert wait_for(lambda: spy.calls[-1] == ("wake", True)), "a download that did not finish still wakes it: what did arrive is prepared"
    finally:
        engine.close(TIMEOUT)


def test_an_ai_setting_or_authorization_changing_tells_the_ai_lane_and_any_other_job_just_wakes_it(tmp_path) -> None:
    """the documented contract: the AI lane forgets a refusal it was waiting out when an AI action ends, in whatever state."""
    from photoflow.gui.providers_model import AiRequest
    from photoflow.providers import AiStatus

    spy = SpyPreparer()
    sentinel = AiStatus(enabled=False, credential_store="fake", credential_fallback=False, profiles=(), choices=(), authorizations=())
    outcomes = iter([RunStatus.OK, RunStatus.CONFIG_ERROR])
    engine, finished, _idle = make_engine(
        tmp_path, spy, run_ai=lambda config, **kw: next(outcomes), build_ai_status=lambda **kw: sentinel,
        build_credentials=lambda config: "the-store",
    )
    try:
        engine.start_preparation()
        spy.calls.clear()
        engine.submit(Job(JobKind.AI_ACTION, "*", ai=AiRequest("authorize", "oai", kind="thumbnail")))
        assert wait_for(lambda: len(finished) == 1)
        assert wait_for(lambda: ("settings_changed",) in spy.calls)
        assert ("wake", True) not in spy.calls, "told, not merely woken"
        spy.calls.clear()
        engine.submit(Job(JobKind.AI_ACTION, "*", ai=AiRequest("revoke", "oai", kind="thumbnail")))
        assert wait_for(lambda: len(finished) == 2)
        assert not finished[-1].ok
        assert wait_for(lambda: ("settings_changed",) in spy.calls), "a refused change is still a change to look at again"
        spy.calls.clear()
        engine.submit(Job(JobKind.AI_STATUS, "*"))
        assert wait_for(lambda: len(finished) == 3)
        assert spy.calls == [], "reading the status asks nothing of the lanes"
    finally:
        engine.close(TIMEOUT)


def test_the_engine_tells_the_preparation_what_its_worker_is_doing(tmp_path) -> None:
    spy = SpyPreparer()
    engine, _finished, _idle = make_engine(tmp_path, spy)
    try:
        assert engine._foreground() == Foreground()
        for kind, expected in (
            (Job(JobKind.SYNC, EVERY_SOURCE), Foreground(checking=True, busy=True)),
            (Job(JobKind.DOWNLOAD, "personal"), Foreground(checking=True, busy=True)),
            (Job(JobKind.IMPORT_LOCAL, "exports"), Foreground(checking=True, busy=True)),
            (Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2026-01-01"), Foreground(moving=True, busy=True)),
            (Job(JobKind.VERIFY, "personal"), Foreground(verifying=True, busy=True)),
            (Job(JobKind.VERIFY, "personal", repair=True), Foreground(moving=True, verifying=True, busy=True)),
            # A read someone is waiting on is a click being served: the helpers give way for it too.
            (Job(JobKind.DASHBOARD, EVERY_SOURCE), Foreground(busy=True)),
            # A background batch is not anyone waiting.
            (Job(JobKind.THUMBNAILS, EVERY_SOURCE), Foreground()),
        ):
            with engine._lock:
                engine._current = kind
            assert engine._foreground() == expected, kind.kind
        with engine._lock:
            engine._current = None
    finally:
        engine.close(TIMEOUT)


def test_a_config_change_stops_the_preparation_and_starts_it_on_the_new_config(tmp_path) -> None:
    spy = SpyPreparer()
    engine, _finished, _idle = make_engine(tmp_path, spy)
    try:
        other = replace(engine._config, catalog_path=tmp_path / "other" / "catalog.sqlite")
        engine.reconfigure(other)
        assert spy.calls == [], "not started, so nothing to restart"
        engine.start_preparation()
        spy.calls.clear()
        engine.reconfigure(other)
        assert spy.calls == [("stop",), ("start", other)], "stopped, its connection closed, then started on the new one"
    finally:
        engine.close(TIMEOUT)


def test_moving_the_records_waits_for_the_preparations_connection_to_close_and_restarts_it_after(tmp_path) -> None:
    spy = SpyPreparer()
    engine, _finished, _idle = make_engine(tmp_path, spy)
    try:
        engine.start_preparation()
        spy.calls.clear()

        assert engine.begin_catalog_switch() is True
        assert spy.calls == [("stop",)] and not spy.running, "stopped before a record moves"
        moved = replace(engine._config, catalog_path=tmp_path / "moved" / "catalog.sqlite")
        engine.reconfigure(moved)
        assert spy.calls == [("stop",)], "held: the config change inside the switch does not restart it early"
        engine.end_catalog_switch()
        assert spy.calls == [("stop",), ("start", moved)], "restarted on the records' new place"

        # A preparation that has not come back holds the move back, in words that say so, and is running again.
        spy.calls.clear()
        spy.stops = False
        assert engine.begin_catalog_switch() is False
        assert engine.catalog_switch_wait() == "Photo preparation is pausing so PhotoFlow's records can move. Try again in a moment."
        assert spy.names() == ["stop", "start"]
        assert engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE)) is True, "the switch was not left reserved"
    finally:
        spy.stops = True
        engine.close(TIMEOUT)


def test_closing_tells_the_preparation_first_and_joins_it_last(tmp_path) -> None:
    spy = SpyPreparer()
    engine, _finished, _idle = make_engine(tmp_path, spy)
    engine.start_preparation()
    spy.calls.clear()
    engine.stop_for_close()
    assert spy.calls == [("request_stop",)]
    assert engine.close(TIMEOUT) is True
    assert spy.names() == ["request_stop", "request_stop", "stop"]
    spy.calls.clear()
    engine.start_preparation()
    engine.release_preparation()
    assert spy.calls == [], "a closed engine starts nothing"


def test_preparation_work_is_never_a_job_and_never_changes_the_engines_idle_state(tmp_path, monkeypatch) -> None:
    """The real thread and the real loop, beside an engine: thumbnails get made and the engine never left idle."""
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda path: True)
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copies = library(catalog, config, 4)
    started: list[Job] = []
    idle: list[bool] = []
    said: list[Progress] = []
    made: list[int] = []
    engine = RunEngine(
        config, PromptBroker(lambda request: None),
        EngineCallbacks(on_job_started=started.append, on_idle_changed=idle.append, on_preparation=said.append, on_thumbnails=made.extend),
    )
    try:
        engine.start_preparation()
        cache = ThumbnailCache(thumbnails_root_for(config))
        assert wait_for(lambda: all(cache.has(copy.id, copy.sha256) for copy in copies) and said and said[-1] == Progress(), timeout=30)
        assert sorted(made) == sorted(copy.id for copy in copies)
        assert started == [] and idle == [] and engine.pending() == 0 and not engine.busy, "no job, no idle flip, nothing queued"
        assert {progress.stage for progress in said} >= {"thumbnails", "classify", "variants"}
        assert engine.hold_preparation() is True
        assert not Path(str(config.catalog_path) + "-wal").exists(), "its connection is closed: no log is left beside the records"
        with Catalog(config.catalog_path) as catalog:
            assert [row.status for row in catalog.runs_for(PREPARE_ACCOUNT, "thumbnails")] == ["complete"]
        engine.release_preparation()
        assert wait_for(lambda: engine.preparer.running)
    finally:
        assert engine.close(TIMEOUT)
    assert not engine.preparer.running


def test_a_config_change_reconnects_the_preparation_to_the_new_catalog(tmp_path, monkeypatch) -> None:
    """The report's "config-change reconnect": the old connection is closed, the new catalog is the one prepared."""
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda path: True)
    first = make_config(tmp_path / "one")
    second = make_config(tmp_path / "two")
    with Catalog(first.catalog_path) as catalog:
        library(catalog, first, 2)
    with Catalog(second.catalog_path) as catalog:
        later = library(catalog, second, 3)
    preparer = Preparer(build_sink=lambda config: RecordingSink())
    try:
        preparer.start(first)
        assert wait_for(lambda: Path(str(first.catalog_path) + "-wal").exists())
        assert wait_for(lambda: ThumbnailCache(thumbnails_root_for(first)).index() != {}, timeout=30)

        assert preparer.stop(TIMEOUT) is True
        assert not Path(str(first.catalog_path) + "-wal").exists(), "the old connection is closed before anything else happens"
        preparer.start(second)

        cache = ThumbnailCache(thumbnails_root_for(second))
        assert wait_for(lambda: all(cache.has(copy.id, copy.sha256) for copy in later), timeout=30)
        assert wait_for(lambda: preparer.progress == Progress(), timeout=30)
    finally:
        assert preparer.stop(TIMEOUT)
    with Catalog(second.catalog_path) as catalog:
        assert [row.status for row in catalog.runs_for(PREPARE_ACCOUNT, "thumbnails")] == ["complete"]


def test_a_job_waiting_in_the_queue_is_someone_waiting_too(tmp_path) -> None:
    spy = SpyPreparer()
    engine, _finished, _idle = make_engine(tmp_path, spy)
    gate = threading.Event()
    try:
        engine._run_auth = lambda *a, **k: (gate.wait(5), RunStatus.OK)[1]
        engine.submit(Job(JobKind.AUTH, "personal"))
        assert wait_for(lambda: engine.busy)
        assert engine._foreground().busy
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        assert engine._foreground().busy
        gate.set()
        assert wait_for(lambda: not engine.busy and engine.pending() == 0)
        assert engine._foreground() == Foreground()
    finally:
        gate.set()
        engine.close(TIMEOUT)


# ----------------------------------------------------------------------
# Things a person asks the preparation for (find faces, find event ideas)
# ----------------------------------------------------------------------


def people_scan() -> Job:
    from photoflow.gui.people_model import PeopleRequest

    return Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=PeopleRequest("scan"))


def suggest(action: str) -> Job:
    from photoflow.gui.suggestions_model import SuggestRequest

    return Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=SuggestRequest(action))


def test_find_faces_and_find_event_ideas_go_to_the_preparation_and_grey_nothing(tmp_path) -> None:
    spy = SpyPreparer()
    runs: list[dict] = []
    engine, finished, idle = make_engine(
        tmp_path, spy,
        run_suggest=lambda config, **kw: runs.append(kw) or RunStatus.OK,
        build_suggestions=lambda config, index: "the refreshed list",
    )
    try:
        engine.start_preparation()
        spy.running = True
        assert engine.submit(people_scan()) is True
        assert engine.submit(suggest("run")) is True
        assert spy.names()[1:] == ["task", "task"]
        faces_task, task = spy.calls[-2][1], spy.calls[-1][1]
        assert faces_task.stage == "faces" and faces_task.key == "faces"
        assert task.stage == "suggest" and task.key == "suggest"
        assert engine.pending() == 0 and not engine.busy and idle == [], "nothing was queued for the window's worker"

        # The task, run by the preparation's thread with that thread's own connection.
        preparation = type("Prep", (), {})()
        preparation.catalog, preparation.sink, preparation.credentials = "its catalog", "its sink", "its keys"
        preparation.effective_config = lambda: "its config"
        result = task.run(preparation)
        assert result.ok and result.payload == "the refreshed list" and result.job == suggest("run")
        assert runs[0]["index"] == "its catalog" and runs[0]["sink"] == "its sink" and runs[0]["credentials"] == "its keys"
        assert runs[0]["action"] == "run" and runs[0]["via"] == "page"
        task.done(result)
        assert finished == [result], "the page that asked hears the answer like any job's"
    finally:
        engine.close(TIMEOUT)


def test_the_other_people_and_suggestion_actions_and_a_preparation_that_is_not_running_stay_jobs(tmp_path) -> None:
    from photoflow.gui.people_model import PeopleRequest

    spy = SpyPreparer()
    engine, finished, _idle = make_engine(
        tmp_path, spy,
        run_suggest=lambda config, **kw: RunStatus.OK,
        build_suggestions=lambda config, index: "list",
        build_people=lambda config, index: "view",
        run_faces=lambda *a, **k: RunStatus.OK,
        run_people=lambda *a, **k: RunStatus.OK,
        build_dashboard=lambda *a, **k: object(),
    )
    try:
        # Window has not started the preparation: a job, as before.
        assert engine.submit(suggest("run")) is True
        assert wait_for(lambda: len(finished) == 1)
        engine.start_preparation()
        spy.running = True
        # "Scan everything again" and a change to a person stay jobs. (The model download is handed
        # over since the documented contract: tests/gui/test_collisions.py.)
        for job in (
            Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=PeopleRequest("refresh")),
            Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=PeopleRequest("name", person="1", name="Alice")),
        ):
            assert engine.submit(job) is True
        assert wait_for(lambda: len(finished) == 3)
        assert not [call for call in spy.calls if call[0] == "task"], "none of those was handed over"
        # The preparation says it cannot take it (not running): the job is queued instead.
        spy.running = False
        assert engine.submit(suggest("run")) is True
        assert wait_for(lambda: len(finished) == 4)
    finally:
        engine.close(TIMEOUT)


def test_a_request_that_breaks_comes_back_as_a_failed_job_and_not_an_exception(tmp_path) -> None:
    spy = SpyPreparer()

    def broken(config, **kw):
        raise RuntimeError("the model said no")

    engine, _finished, _idle = make_engine(tmp_path, spy, run_suggest=broken, build_suggestions=lambda config, index: "list")
    try:
        engine.start_preparation()
        spy.running = True
        engine.submit(suggest("run"))
        preparation = type("Prep", (), {})()
        preparation.catalog, preparation.sink, preparation.credentials = None, None, None
        preparation.effective_config = lambda: "config"
        result = spy.calls[-1][1].run(preparation)
        assert not result.ok and "failed" in result.message
    finally:
        engine.close(TIMEOUT)


class TaskLoop(FakeLoop):
    """A stand-in loop with the bits a request touches."""

    credentials = "keys"

    def effective_config(self):
        return self.config


@pytest.fixture
def tasks(tmp_path):
    FakeLoop.made = []
    said: list[Progress] = []
    preparer = Preparer(
        on_progress=said.append,
        build_catalog=lambda config: Closable([], "catalog"),
        build_sink=lambda config: Closable([], "sink"),
        build_credentials=lambda config: None,
        preparation=TaskLoop,
        idle_seconds=3600,
        retry_seconds=0.05,
    )

    class Bits:
        pass

    bits = Bits()
    bits.preparer, bits.said, bits.config = preparer, said, make_config(tmp_path)
    yield bits
    preparer.stop(TIMEOUT)


def test_a_request_runs_on_the_preparations_thread_with_its_own_connection_and_the_answer_comes_back_there(tasks) -> None:
    preparer = tasks.preparer
    assert preparer.request(Task(run=lambda prep: 1, done=lambda outcome: None)) is False, "nothing is running to take it"
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    answers: list[tuple[object, str, str]] = []

    def run(prep):
        return (prep.catalog.thread, threading.current_thread().name)

    def done(outcome):
        answers.append((outcome, threading.current_thread().name, ""))

    assert preparer.request(Task(run=run, done=done, stage="suggest")) is True
    assert wait_for(lambda: bool(answers))
    outcome, answered_on, _ = answers[0]
    assert outcome == ("photoflow-preparer", "photoflow-preparer")
    assert answered_on == "photoflow-preparer"
    assert Progress(STATE_WORKING, "suggest", 0, 0) in tasks.said, "Home's line says what it is doing"
    assert wait_for(lambda: tasks.said[-1] == Progress()), "and goes quiet again"


def test_a_request_that_raises_is_handed_to_the_asker_and_the_thread_goes_on(tasks) -> None:
    preparer = tasks.preparer
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    answers: list[object] = []

    def run(prep):
        raise ValueError("no")

    preparer.request(Task(run=run, done=answers.append))
    assert wait_for(lambda: bool(answers))
    assert isinstance(answers[0], ValueError)
    preparer.wake()
    assert wait_for(lambda: len(FakeLoop.made[-1].calls) == 2), "the thread is still sweeping"


def test_asking_twice_for_the_same_thing_is_one_request_and_pause_does_not_cut_it_short(tasks) -> None:
    preparer = tasks.preparer
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    started, release = threading.Event(), threading.Event()
    seen: list[bool] = []
    answers: list[object] = []

    def run(prep):
        started.set()
        release.wait(5)
        seen.append(stop_requested())
        return "done"

    task = Task(run=run, done=answers.append, key="suggest")
    assert preparer.request(task) is True
    assert started.wait(5)
    preparer.pause()
    assert preparer.request(task) is True, "the same request while one is running is already taken"
    release.set()
    assert wait_for(lambda: answers == ["done"])
    time.sleep(0.1)
    assert answers == ["done"] and seen == [False], "once, and Pause did not reach it"
    preparer.resume()


def test_a_request_finishing_on_a_replaced_thread_drops_its_answer_but_says_it_is_over(tasks) -> None:
    preparer = tasks.preparer
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    started, release = threading.Event(), threading.Event()
    answers: list[object] = []
    dropped: list[int] = []

    def run(prep):
        started.set()
        release.wait(5)
        return "late"

    preparer.request(Task(run=run, done=answers.append, key="faces", dropped=lambda: dropped.append(1)))
    assert started.wait(5)
    preparer.stop(0.05)
    assert preparer.task_keys() == frozenset(), "the replaced thread no longer names it"
    release.set()
    assert wait_for(lambda: dropped == [1]), "nothing else would tell the pages to look again"
    assert answers == [], "the answer itself belongs to a thread that is gone"


def test_closing_stops_a_request_in_hand_and_drops_the_ones_waiting(tasks) -> None:
    preparer = tasks.preparer
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    started = threading.Event()
    seen: list[bool] = []
    waiting: list[object] = []

    def run(prep):
        started.set()
        deadline = time.monotonic() + 5
        while not stop_requested() and time.monotonic() < deadline:
            time.sleep(0.005)
        seen.append(stop_requested())
        return "stopped"

    preparer.request(Task(run=run, done=lambda outcome: None))
    assert started.wait(5)
    preparer.request(Task(run=lambda prep: waiting.append(1), done=lambda outcome: None))
    assert preparer.stop(TIMEOUT)
    assert seen == [True] and waiting == [], "the one in hand was told to stop; the one waiting never ran"
    assert preparer.request(Task(run=lambda prep: 1, done=lambda outcome: None)) is False


def test_find_faces_answers_like_the_job_it_replaced_and_leaves_the_persons_pause_alone(tmp_path) -> None:
    spy = SpyPreparer()
    calls: list[dict] = []
    reasons = {"raise": None}

    def run_faces(config, **kw):
        calls.append(kw)
        if reasons["raise"]:
            raise ConfigError(reasons["raise"])
        return RunStatus.OK

    engine, finished, idle = make_engine(tmp_path, spy, run_faces=run_faces, build_people=lambda config, index: "the refreshed view")
    prep = type("Prep", (), {})()
    prep.catalog, prep.sink, prep.credentials = "its catalog", "its sink", "its keys"
    prep.effective_config = lambda: "its config"
    try:
        engine.start_preparation()
        spy.running = True
        engine.submit(people_scan())
        task = spy.calls[-1][1]

        spy.paused = True
        result = task.run(prep)
        assert not result.ok and "paused" in result.message and "Resume" in result.message
        assert calls == [], "nothing was scanned, and nothing was resumed"
        assert "resume" not in spy.names()

        spy.paused = False
        result = task.run(prep)
        assert result.ok and result.payload == "the refreshed view", "the People page gets its refreshed view"
        assert calls[0]["action"] is None and calls[0]["refresh"] is False
        assert calls[0]["index"] == "its catalog" and calls[0]["credentials"] == "its keys"

        reasons["raise"] = "AI is off ([ai] enabled = false); no face pass runs"
        result = task.run(prep)
        assert not result.ok and result.message == "faces failed: AI is off ([ai] enabled = false); no face pass runs", (
            "the same plain reason the job gave"
        )
        task.done(result)
        assert finished == [result]
        assert idle == []
    finally:
        engine.close(TIMEOUT)


def test_a_request_is_taken_between_two_pages_of_a_sweep_not_after_the_whole_of_it(tasks) -> None:
    preparer = tasks.preparer
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    loop = FakeLoop.made[-1]
    loop.busy.set()
    preparer.wake()
    assert wait_for(loop.in_sweep.is_set)
    answers: list[object] = []
    ran_in_sweep: list[bool] = []

    def run(prep):
        ran_in_sweep.append(loop.in_sweep.is_set())
        return "done"

    preparer.request(Task(run=run, done=answers.append, stage="suggest"))
    assert wait_for(lambda: answers == ["done"]), "answered while the sweep was still going"
    assert ran_in_sweep == [True]
    assert wait_for(lambda: tasks.said[-1] == Progress(STATE_WORKING, "thumbnails", 1, 9)), "Home's line goes back to the sweep it interrupted"
    loop.busy.clear()


def test_a_request_still_waiting_when_the_thread_ends_is_answered_not_run(tasks) -> None:
    preparer = tasks.preparer
    preparer.start(tasks.config)
    assert wait_for(lambda: FakeLoop.made and len(FakeLoop.made[-1].calls) == 1)
    started = threading.Event()
    answers: list[object] = []

    def hold(prep):
        started.set()
        deadline = time.monotonic() + 5
        while not stop_requested() and time.monotonic() < deadline:
            time.sleep(0.005)
        return "stopped"

    preparer.request(Task(run=hold, done=lambda outcome: None))
    assert started.wait(5)
    ran: list[int] = []
    preparer.request(Task(run=lambda prep: ran.append(1), done=answers.append, key="later", cancel=lambda: "not run"))
    assert preparer.stop(TIMEOUT)
    assert ran == [] and answers == ["not run"], "the person is told, not left waiting"


def test_forget_waits_behind_a_run_that_is_waiting_on_a_provider_so_its_late_answer_cannot_bring_the_suggestions_back(tmp_path) -> None:
    """Codex review, P2: Forget ran on the window's worker while a background Run was mid-request."""
    FakeLoop.made = []
    order: list[str] = []
    in_run, let_go = threading.Event(), threading.Event()
    finished: list[JobResult] = []

    def run_suggest(config, *, action, **kw):
        if action == "run":
            in_run.set()
            let_go.wait(5)  # the provider has not answered yet
        order.append(action)
        return RunStatus.OK

    preparer = Preparer(
        build_catalog=lambda config: Closable([], "catalog"),
        build_sink=lambda config: Closable([], "sink"),
        build_credentials=lambda config: None,
        preparation=TaskLoop,
        idle_seconds=3600,
    )
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.append),
        preparer=preparer,
        run_suggest=run_suggest,
        build_suggestions=lambda config, index: "list",
    )
    try:
        engine.start_preparation()
        assert wait_for(lambda: bool(FakeLoop.made))
        assert engine.submit(suggest("run")) and in_run.wait(5)
        assert engine.submit(suggest("forget")) is True
        time.sleep(0.2)
        assert order == [], "Forget did not run while the Run was waiting for the provider"
        let_go.set()
        assert wait_for(lambda: len(finished) == 2)
        assert order == ["run", "forget"], "Forget came after the Run's late answer, so nothing comes back"
        assert [result.job.suggest.action for result in finished] == ["run", "forget"]
        assert engine.busy is False
    finally:
        let_go.set()
        engine.close(TIMEOUT)
