"The background preparation's threads, beside the engine's worker (decisions 051 and 054). No Qt."

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from photoflow import cli
from photoflow.pool import lower_thread_priority
from photoflow.prepare import (
    LANE_AI,
    LANE_LOCAL,
    STATE_PAUSED,
    STATE_WORKING,
    AiPreparation,
    Foreground,
    Preparation,
    Progress,
    _category,
)
from photoflow.stop import stopping_with

__all__ = ["AI_WAKE_SECONDS", "IDLE_SECONDS", "RETRY_SECONDS", "STOP_TIMEOUT_SECONDS", "Preparer", "Task"]

#: The fewest seconds between two wakes of the AI lane because the local lane made thumbnails: the lane looks again
#: for the photos that have a thumbnail now, not for every batch of sixteen.
AI_WAKE_SECONDS = 3.0
#: A little past the moment a hold runs out, so the look it brings finds the hold over.
HOLD_SLACK_SECONDS = 0.05

#: How often an idle preparer looks whether anything changed.
IDLE_SECONDS = 300.0
#: How long it waits before trying again after a sweep (or the catalog) failed.
RETRY_SECONDS = 60.0
#: How long `stop` waits for the thread: about one file, with room for a slow disk.
STOP_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class Task:
    """Something a person asked for that runs here, on the preparer's thread and connection, instead of on the window's worker.

    `run(preparation)` is called once, between two sweeps, with the
    `Preparation` (its `catalog`, `sink` and `credentials` are this
    thread's own); whatever it returns, or the exception it raised, goes to
    `done` on this thread. `stage` is the word Home's one line shows while
    it runs (a `home_status.PREPARING_WORDS` key). A second request with the
    same non-empty `key` while one is waiting or running is the same request
    and is taken as already made. `cancel()` makes the answer for a task
    that is dropped without running (the thread ending first). A task is never cut short
    by Pause (the person asked for it just now); closing the window and a
    move of PhotoFlow's records stop it like any other work, and a task
    still waiting then is dropped. `dropped()` is told when a task ran to its
    end on a thread already replaced, so its answer is discarded and whoever
    tracked the request can look again.
    """

    run: Callable[[Preparation], object]
    done: Callable[[object], None]
    stage: str = ""
    key: str = ""
    cancel: Callable[[], object] | None = None
    dropped: Callable[[], None] | None = None


class _Worker(threading.Thread):
    """One run of one lane's thread: its own connection, from `start` to `stop`."""

    def __init__(self, owner: "Preparer", config, *, paused: bool, lane: str = LANE_LOCAL) -> None:
        super().__init__(name="photoflow-preparer" if lane == LANE_LOCAL else "photoflow-preparer-ai", daemon=True)
        self.owner = owner
        self.config = config
        self.lane = lane
        self.cond = threading.Condition()
        #: Set by a pause or a stop: the sweep in hand ends after its file.
        self.stop_event = threading.Event()
        #: Set by a stop only. A thumbnail someone scrolled to is still made while paused, under this one.
        self.quit_event = threading.Event()
        self.quit = False
        self.paused = paused
        self.wake = True
        self.retry = True
        #: An AI setting or authorization changed: the AI lane forgets what it remembered of the provider.
        self.settings = False
        self.requests: list[int] = []
        self.tasks: deque[Task] = deque()
        #: The keys of the tasks waiting or running.
        self.task_keys: set[str] = set()
        self.sweeping = False
        if paused:
            self.stop_event.set()

    # -- called from other threads ----------------------------------------

    def signal(
        self,
        *,
        quit: bool = False,
        wake: bool = False,
        retry: bool = False,
        paused: bool | None = None,
        requests: Sequence[int] = (),
        settings: bool = False,
        task: Task | None = None,
    ) -> bool:
        """Tell the thread something. False only when a `task` came too late: the thread is already ending."""
        with self.cond:
            if task is not None:
                if self.quit:
                    return False
                if task.key and task.key in self.task_keys:
                    return True
                if task.key:
                    self.task_keys.add(task.key)
                self.tasks.append(task)
            if quit:
                self.quit = True
                self.quit_event.set()
            if paused is not None:
                self.paused = paused
            if wake:
                self.wake = True
                self.retry = self.retry or retry
            if settings:
                self.settings = True
            if requests:
                self.requests.extend(int(file_id) for file_id in requests)
            if self.quit or self.paused:
                self.stop_event.set()
            else:
                self.stop_event.clear()
            self.cond.notify_all()
        return True

    # -- what the loop asks ---------------------------------------------------

    def take_requests(self) -> tuple[int, ...]:
        with self.cond:
            taken, self.requests = tuple(self.requests), []
        return taken

    def take_rescan(self) -> bool | None:
        """A wake that arrived mid-sweep: the sweep looks from the newest file again rather than ending first."""
        with self.cond:
            if not self.wake:
                return None
            retry, self.wake, self.retry = self.retry, False, False
        return retry

    def take_settings(self) -> bool:
        """Whether an AI setting changed since this was last asked (the AI lane's loop asks at the start of every look)."""
        with self.cond:
            changed, self.settings = self.settings, False
        return changed

    def current(self) -> bool:
        return self.owner._workers.get(self.lane) is self

    def progress(self, progress: Progress) -> None:
        if self.current():
            self.owner._say_lane(self.lane, progress)

    def thumbnails(self, file_ids: tuple[int, ...]) -> None:
        if self.current() and file_ids:
            self.owner._on_thumbnails(file_ids)
            self.owner._thumbnails_made(len(file_ids))

    # -- the thread -----------------------------------------------------------

    def _build(self, catalog, sink):
        owner = self.owner
        common = dict(
            catalog=catalog, sink=sink, credentials=owner._credentials_for(self.config), foreground=owner._foreground,
            rescan=self.take_rescan, on_progress=self.progress,
        )
        if self.lane == LANE_AI:
            return owner._ai_preparation(
                self.config, local_idle=owner._local_idle, thumbnail_epoch=owner._thumbnail_epoch, settings=self.take_settings, **common
            )
        return owner._preparation(
            self.config, requests=self.take_requests, tasks=self.run_tasks, on_thumbnails=self.thumbnails, **common
        )

    def run(self) -> None:
        owner = self.owner
        # Below normal on Windows, like the helpers it starts: a click comes first.
        lower_thread_priority()
        while not self.quit:
            catalog = sink = preparation = None
            try:
                sink = owner._build_sink(self.config)
                catalog = owner._build_catalog(self.config)
                preparation = self._build(catalog, sink)
                with stopping_with(self.stop_event):
                    self._loop(preparation, sink)
            except Exception as exc:  # noqa: BLE001 - reported by category, never fatal to the window
                if sink is not None:
                    with contextlib.suppress(Exception):
                        sink.emit("prepare.failed", {"category": _category(exc), "lane": self.lane})
            finally:
                # The lane's request threads first (they hold no connection), then the connection and the log this thread opened.
                closer = getattr(preparation, "close", None)
                if callable(closer):
                    with contextlib.suppress(Exception):
                        closer()
                for closing in (catalog, sink):
                    if closing is not None:
                        with contextlib.suppress(Exception):
                            closing.close()
            # Something broke outside a pass (the catalog would not open, a sweep could not
            # begin). Wait, then start over with a fresh connection, unless asked to stop.
            with self.cond:
                if not self.quit:
                    self.cond.wait(owner._retry_seconds)
                    self.wake = self.retry = True
        self._cancel_tasks()
        self.progress(Progress())

    def _cancel_tasks(self) -> None:
        """Answer every request still waiting "not run": the thread is ending (close, a records move, a config change)."""
        with self.cond:
            waiting, self.tasks = list(self.tasks), deque()
            self.task_keys.clear()
        for task in waiting:
            # Not guarded by `current()`: `stop` has already let go of this thread, and the answer is still owed.
            if task.cancel is not None:
                with contextlib.suppress(Exception):
                    task.done(task.cancel())

    def run_tasks(self, preparation: Preparation) -> None:
        """Run every request waiting, one after the other. The sweep calls this between two pages of files, ahead of the rest of itself."""
        while True:
            with self.cond:
                if self.quit or not self.tasks:
                    return
                task = self.tasks.popleft()
            self._run_task(preparation, task)

    def _run_task(self, preparation: Preparation, task: Task) -> None:
        """One request, to its end, then the answer. Pause does not reach it; closing the window does."""
        if task.stage:
            self.progress(Progress(STATE_WORKING, task.stage, 0, 0))
        outcome: object
        try:
            with stopping_with(self.quit_event):
                outcome = task.run(preparation)
        except Exception as exc:  # noqa: BLE001 - handed to the asker, never fatal to the thread
            outcome = exc
        finally:
            with self.cond:
                self.task_keys.discard(task.key)
        # Home's line goes back to the sweep it interrupted (or to nothing, when there was none).
        self.progress(preparation.progress)
        if self.current():
            with contextlib.suppress(Exception):
                task.done(outcome)
        elif task.dropped is not None:
            with contextlib.suppress(Exception):
                task.dropped()

    def _loop(self, preparation: Preparation, sink) -> None:
        owner = self.owner
        while True:
            with self.cond:
                idle = False
                due = False
                while not self.quit and not self.requests and not self.tasks and (self.paused or not self.wake):
                    if self.paused:
                        self.cond.wait()
                        continue
                    # A wait the AI lane is serving out (a refusal, a run of failures) ends on its own: the wait for
                    # the next look is cut to the moment the earliest one runs out.
                    release = getattr(preparation, "hold_release_in", lambda: None)()
                    timeout = owner._idle_seconds if release is None else min(owner._idle_seconds, release + HOLD_SLACK_SECONDS)
                    if not self.cond.wait(timeout):
                        idle = True
                        due = release is not None and release + HOLD_SLACK_SECONDS <= owner._idle_seconds
                        break
                if self.quit:
                    return
                task = bool(self.tasks)
                paused = self.paused
                full, retry = (self.wake, self.retry) if not paused and not task else (False, False)
                if full:
                    self.wake = self.retry = False
                self.sweeping = True
            finished = True
            swept = False
            try:
                if task:
                    self.run_tasks(preparation)
                elif paused:
                    with stopping_with(self.quit_event):
                        preparation.serve()
                elif full:
                    swept = True
                    finished = preparation.sweep(retry=retry)
                elif idle:
                    # Files copied into the library folder by hand change nothing in the
                    # catalog, so the local lane's idle look walks the folder first (names,
                    # sizes and dates; nothing is read unless it is new or changed). The AI
                    # lane never walks it. A wait that ran out offers back what failed
                    # before it began: those files are in the pass's memory.
                    looked = preparation.look_at_library()
                    if due or looked or preparation.something_changed():
                        swept = True
                        finished = preparation.sweep(retry=due, scanned=True)
                    elif preparation.verify_due():
                        finished = preparation.sweep(retry=False, verify_only=True)
                else:
                    preparation.serve()
            finally:
                with self.cond:
                    self.sweeping = False
                    paused = self.paused and not self.quit
            if self.lane == LANE_AI:
                owner._ai_on = bool(getattr(preparation, "ai_on", lambda: False)())
            elif swept and self.current():
                # The local lane is between sweeps: the AI lane may cut the event candidates its thumbnails made possible.
                owner._wake_ai()
            if preparation.take_changed() and self.current():
                owner._on_changed()
            if paused:
                # Said whether the sweep was cut short or had just ended: the line stays, so Resume stays.
                self.progress(replace(preparation.progress, state=STATE_PAUSED))
            elif not finished or task:
                self.progress(Progress())


class Preparer:
    """Owns the background preparation's threads. Every method is safe to call from the UI thread and never blocks on work.

    `foreground()` answers `photoflow.prepare.Foreground`: what the
    engine's own worker is doing. The three callbacks fire on a lane's
    thread, like the engine's own; the Qt shim marshals them.
    `ai_preparation` is what the AI lane runs; None leaves the AI lane out
    (a test that puts a stand-in loop behind the local lane).
    """

    def __init__(
        self,
        *,
        foreground: Callable[[], Foreground] = Foreground,
        on_progress: Callable[[Progress], None] = lambda progress: None,
        on_thumbnails: Callable[[tuple[int, ...]], None] = lambda file_ids: None,
        on_changed: Callable[[], None] = lambda: None,
        build_catalog: Callable[..., object] | None = None,
        build_sink: Callable[..., object] | None = None,
        build_credentials: Callable[..., object] | None = None,
        preparation: Callable[..., Preparation] = Preparation,
        ai_preparation: Callable[..., AiPreparation] | None = AiPreparation,
        idle_seconds: float = IDLE_SECONDS,
        retry_seconds: float = RETRY_SECONDS,
        ai_wake_seconds: float = AI_WAKE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._foreground = foreground
        self._on_progress = on_progress
        self._on_thumbnails = on_thumbnails
        self._on_changed = on_changed
        self._build_catalog = build_catalog or cli.build_index
        self._build_sink = build_sink or cli.build_sink
        self._build_credentials = build_credentials or cli.build_credentials
        self._preparation = preparation
        self._ai_preparation = ai_preparation
        self._idle_seconds = idle_seconds
        self._retry_seconds = retry_seconds
        self._ai_wake_seconds = ai_wake_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._workers: dict[str, _Worker] = {}
        #: Threads that outlived a  and have not exited yet. Each still holds its own connection.
        self._left_behind: list[_Worker] = []
        self._paused = False
        self._progress = Progress()
        self._lane_progress = {LANE_LOCAL: Progress(), LANE_AI: Progress()}
        self._progress_lock = threading.Lock()
        #: Thumbnails the local lane has made while the window has been open, and whether the AI lane found AI on at its last look.
        self._made = 0
        self._ai_on = False
        self._ai_woken = -ai_wake_seconds

    def _credentials_for(self, config):
        try:
            return self._build_credentials(config)
        except Exception:  # noqa: BLE001 - no store is "no key": the passes that need one say so through the gate
            return None

    def _say(self, progress: Progress) -> None:
        self._progress = progress
        self._on_progress(progress)

    def _shown(self) -> Progress:
        """The one line Home shows: the local lane's pass while it has one, else the AI lane's; paused when the person paused."""
        local, ai = self._lane_progress[LANE_LOCAL], self._lane_progress[LANE_AI]
        if self._paused:
            return replace(next((found for found in (local, ai) if found.stage), Progress()), state=STATE_PAUSED)
        for found in (local, ai):
            if found.active:
                return found
        return Progress()

    def _say_lane(self, lane: str, progress: Progress) -> None:
        """A lane's own word on how far it is. Said on only when the line Home shows would change."""
        with self._progress_lock:
            self._lane_progress[lane] = progress
            shown = self._shown()
            if shown == self._progress:
                return
            self._say(shown)

    # -- what the lanes ask of each other --------------------------------------

    def _local_idle(self) -> bool:
        """The local lane is between sweeps (or there is none): the AI lane may cut event candidates from what it made."""
        worker = self._workers.get(LANE_LOCAL)
        # A sweep in hand, or one already asked for and not begun (the thread has just started, or was just woken).
        return worker is None or not (worker.sweeping or (worker.wake and not worker.paused))

    def _thumbnail_epoch(self) -> int:
        return self._made

    def _thumbnails_made(self, count: int) -> None:
        """The local lane made thumbnails: the AI lane looks again for photos it can start on, at most every few seconds."""
        self._made += count
        if not self._ai_on:
            return
        now = self._clock()
        if now - self._ai_woken >= self._ai_wake_seconds:
            self._ai_woken = now
            self._wake_ai()

    def _wake_ai(self, *, retry: bool = False) -> None:
        worker = self._workers.get(LANE_AI)
        if worker is not None:
            worker.signal(wake=True, retry=retry)

    # -- state ----------------------------------------------------------------

    @property
    def running(self) -> bool:
        """A thread has been started and not stopped (it may be paused or idle)."""
        return any(worker.is_alive() for worker in list(self._workers.values()))

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def progress(self) -> Progress:
        return self._progress

    # -- control ----------------------------------------------------------------

    def start(self, config) -> None:
        """Begin preparing for `config`. Does nothing while the threads are already running."""
        with self._lock:
            if self.running:
                return
            self._made = 0
            self._ai_on = False
            lanes = (LANE_LOCAL,) if self._ai_preparation is None else (LANE_LOCAL, LANE_AI)
            for lane in lanes:
                worker = _Worker(self, config, paused=self._paused, lane=lane)
                self._workers[lane] = worker
                worker.start()
        if self._paused:
            self._say(Progress(STATE_PAUSED))

    def request_stop(self) -> None:
        """Ask the threads to end after the file they are on, without waiting for them."""
        for worker in list(self._workers.values()):
            worker.signal(quit=True)

    def stop(self, timeout: float | None = STOP_TIMEOUT_SECONDS) -> bool:
        """End the threads and close their connections. True when no thread of this preparer holds a connection any more.

        That includes a thread an earlier `stop` gave up waiting for: it was
        told to end and will, but until it has, its connection to the
        catalog it was started on is still open and it may still write
        there. So a second `stop` does not answer True just because the
        threads started since then came back in time. Whatever is left of
        `timeout` is spent waiting for those as well.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            stopped = list(self._workers.values())
            for worker in stopped:
                worker.signal(quit=True)
            # Gone, or left to finish its file alone: their callbacks are dropped from here.
            self._workers = {}
            self._left_behind.extend(stopped)
            waiting = list(self._left_behind)
        for straggler in waiting:
            straggler.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._left_behind = [straggler for straggler in self._left_behind if straggler.is_alive()]
            gone = not self._left_behind
        if stopped:
            with self._progress_lock:
                self._lane_progress = {LANE_LOCAL: Progress(), LANE_AI: Progress()}
            self._say(Progress(STATE_PAUSED) if self._paused else Progress())
        return gone

    def wake(self, *, retry: bool = True) -> None:
        """Something changed: look again. `retry` offers the files that could not be done before."""
        for worker in list(self._workers.values()):
            worker.signal(wake=True, retry=retry)

    def settings_changed(self) -> None:
        """An AI setting or authorization changed: both lanes look again, and the AI lane forgets what it was waiting out."""
        for worker in list(self._workers.values()):
            worker.signal(wake=True, retry=True, settings=True)

    def pause(self) -> None:
        self._paused = True
        workers = list(self._workers.values())
        for worker in workers:
            worker.signal(paused=True)
        if not workers:
            self._say(Progress(STATE_PAUSED))
        elif not any(worker.sweeping for worker in workers):
            self._say(replace(self._progress, state=STATE_PAUSED))

    def resume(self) -> None:
        self._paused = False
        for worker in list(self._workers.values()):
            worker.signal(paused=False, wake=True, retry=True)
        with self._progress_lock:
            self._lane_progress = {LANE_LOCAL: Progress(), LANE_AI: Progress()}
        self._say(Progress())

    def request(self, task: Task) -> bool:
        """Run `task` on the local lane's thread, between two sweeps. False when nothing is running to take it."""
        worker = self._workers.get(LANE_LOCAL)
        if worker is None or not worker.is_alive():
            return False
        return worker.signal(task=task)

    def task_keys(self) -> frozenset[str]:
        """The keys of the requests waiting or running on the local lane right now the documented contract: what a button may collide with)."""
        worker = self._workers.get(LANE_LOCAL)
        if worker is None or not worker.is_alive():
            return frozenset()
        with worker.cond:
            return frozenset(worker.task_keys)

    def request_thumbnails(self, file_ids: Sequence[int]) -> bool:
        """Make these files' thumbnails ahead of everything else. False when nothing is running to make them."""
        worker = self._workers.get(LANE_LOCAL)
        if worker is None or not worker.is_alive():
            return False
        worker.signal(requests=file_ids)
        return True
