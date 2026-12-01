'The two lanes of the background preparation the documented contract. No Qt.'

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from photoflow import catalog as catalog_module
from photoflow import prepare, thumbnails
from photoflow.catalog import Catalog
from photoflow.gui.preparer import LANE_AI, LANE_LOCAL, Preparer
from photoflow.prepare import STATE_PAUSED, STATE_WORKING, AiPreparation, Progress
from photoflow.providers import AiConfig, grant_authorization
from photoflow.stop import stop_requested
from prepare_helpers import RecordingSink, ScriptedProvider, ai_profile, dated, library, make_config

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


class Loop:
    """A stand-in lane loop: records its sweeps and can be told to take its time."""

    def __init__(self, config, *, catalog, sink, credentials, foreground, rescan, on_progress, **extra) -> None:
        self.config, self.catalog, self.sink = config, catalog, sink
        self.rescan, self.on_progress = rescan, on_progress
        self.extra = extra
        self.calls: list[tuple] = []
        self.progress = Progress()
        self.busy = threading.Event()
        self.in_sweep = threading.Event()
        self.fail: BaseException | None = None
        self.closed = False
        self.thread = threading.current_thread().name

    def sweep(self, *, retry=True, verify_only=False) -> bool:
        self.calls.append(("sweep", retry))
        if self.fail is not None:
            raise self.fail
        self.in_sweep.set()
        while self.busy.is_set():
            if stop_requested():
                return False
            time.sleep(0.005)
        self.in_sweep.clear()
        return True

    def serve(self) -> None:
        self.calls.append(("serve",))

    def something_changed(self) -> bool:
        return False

    def verify_due(self) -> bool:
        return False

    def take_changed(self) -> bool:
        return False

    def close(self) -> None:
        self.closed = True


class LocalLoop(Loop):
    made: list["LocalLoop"] = []

    def __init__(self, config, *, requests, on_thumbnails, **kw) -> None:
        super().__init__(config, **kw)
        self.requests, self.on_thumbnails = requests, on_thumbnails
        LocalLoop.made.append(self)

    def serve(self) -> None:
        asked = tuple(self.requests())
        self.calls.append(("serve", asked))
        self.on_thumbnails(asked)


class AiLoop(Loop):
    made: list["AiLoop"] = []
    on = True

    def __init__(self, config, **kw) -> None:
        super().__init__(config, **kw)
        self.local_idle = kw["local_idle"]
        self.thumbnail_epoch = kw["thumbnail_epoch"]
        self.settings = kw["settings"]
        self.settings_seen: list[bool] = []
        AiLoop.made.append(self)

    def sweep(self, *, retry=True, verify_only=False) -> bool:
        self.settings_seen.append(self.settings())
        return super().sweep(retry=retry)

    def ai_on(self) -> bool:
        return AiLoop.on


@pytest.fixture
def harness(tmp_path):
    LocalLoop.made, AiLoop.made = [], []
    AiLoop.on = True
    log: list[str] = []
    said: list[Progress] = []
    thumbs: list[tuple[int, ...]] = []
    now = {"t": 100.0}
    preparer = Preparer(
        on_progress=said.append,
        on_thumbnails=thumbs.append,
        build_catalog=lambda config: Closable(log, "catalog"),
        build_sink=lambda config: Closable(log, "sink"),
        build_credentials=lambda config: None,
        preparation=LocalLoop,
        ai_preparation=AiLoop,
        idle_seconds=3600,
        retry_seconds=0.05,
        ai_wake_seconds=5.0,
        clock=lambda: now["t"],
    )

    class Harness:
        pass

    h = Harness()
    h.preparer, h.log, h.said, h.thumbs, h.now = preparer, log, said, thumbs, now
    h.config = make_config(tmp_path)
    h.local = lambda: LocalLoop.made[-1]
    h.ai = lambda: AiLoop.made[-1]
    yield h
    preparer.stop(TIMEOUT)


def quiet(*loops: Loop, for_seconds: float = 0.15) -> None:
    """Wait until none of these loops has swept for a moment: the wakes the start itself caused are over."""
    last, since = None, time.monotonic()
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        now = tuple(len(loop.calls) for loop in loops)
        if now != last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= for_seconds:
            return
        time.sleep(0.01)


def started(h) -> None:
    h.preparer.start(h.config)
    assert wait_for(lambda: LocalLoop.made and AiLoop.made and h.local().calls and h.ai().calls)
    quiet(h.local(), h.ai())


# ----------------------------------------------------------------------
# Two threads, two connections, neither shared
# ----------------------------------------------------------------------


def test_each_lane_has_a_thread_a_catalog_and_an_audit_handle_of_its_own_and_closes_them_there(harness) -> None:
    started(harness)
    local, ai = harness.local(), harness.ai()
    assert (local.thread, ai.thread) == ("photoflow-preparer", "photoflow-preparer-ai")
    assert local.catalog is not ai.catalog and local.sink is not ai.sink, "nothing is shared"
    assert local.catalog.thread == "photoflow-preparer" and ai.catalog.thread == "photoflow-preparer-ai", "each connection is opened by its own thread"
    assert harness.preparer.stop(TIMEOUT) is True
    assert not harness.preparer.running
    assert sorted(harness.log) == sorted(
        f"closed {what} on {thread}" for thread in ("photoflow-preparer", "photoflow-preparer-ai") for what in ("catalog", "sink")
    ), "closed by the thread that opened it, never by the other's"
    assert ai.closed and local.closed, "and each lane's own helpers are closed with it"


def test_a_lane_that_breaks_is_said_in_a_fixed_word_with_its_lane_and_the_other_goes_on(harness) -> None:
    started(harness)
    secret = "/private/path/the exception names"
    harness.ai().fail = RuntimeError(secret)
    harness.preparer.wake()
    assert wait_for(lambda: len(AiLoop.made) == 2), "the AI lane started over with a fresh connection"
    first = AiLoop.made[0]
    assert first.sink.events == [("prepare.failed", {"category": "error", "lane": "ai"})]
    assert secret not in repr(first.sink.events)
    assert LocalLoop.made[0].calls[-1] == ("sweep", True) and len(LocalLoop.made) == 1, "the local lane never noticed"


def test_stop_ends_both_lanes_and_start_begins_both_anew(harness) -> None:
    started(harness)
    harness.preparer.stop(TIMEOUT)
    harness.preparer.start(harness.config)
    assert wait_for(lambda: len(LocalLoop.made) == 2 and len(AiLoop.made) == 2)
    assert harness.preparer.running


# ----------------------------------------------------------------------
# What the lanes tell each other
# ----------------------------------------------------------------------


def test_what_the_ai_lane_is_told_of_the_local_lane(harness) -> None:
    started(harness)
    local, ai = harness.local(), harness.ai()
    assert ai.local_idle() is True and ai.thumbnail_epoch() == 0
    local.busy.set()
    harness.preparer.wake()
    assert wait_for(local.in_sweep.is_set)
    assert ai.local_idle() is False, "the local lane is mid-sweep"
    local.on_thumbnails((1, 2, 3))
    assert ai.thumbnail_epoch() == 3
    local.busy.clear()
    assert wait_for(lambda: ai.local_idle())


def test_thumbnails_made_wake_the_ai_lane_at_most_every_few_seconds_and_only_when_ai_is_on(harness) -> None:
    started(harness)
    local, ai = harness.local(), harness.ai()
    assert wait_for(lambda: harness.preparer._ai_on), "the AI lane found AI on at its first look"
    calls = len(ai.calls)
    local.on_thumbnails((1,))
    assert wait_for(lambda: len(ai.calls) == calls + 1), "the first batch wakes it"
    local.on_thumbnails((2,))
    local.on_thumbnails((3,))
    time.sleep(0.1)
    assert len(ai.calls) == calls + 1, "the next ones, a moment later, do not"
    harness.now["t"] += 6
    local.on_thumbnails((4,))
    assert wait_for(lambda: len(ai.calls) == calls + 2), "and again once the few seconds are up"
    # With AI off nothing wakes it for thumbnails at all.
    AiLoop.on = False
    harness.preparer.wake()
    assert wait_for(lambda: not harness.preparer._ai_on)
    quiet(local, ai)
    calls = len(ai.calls)
    harness.now["t"] += 60
    local.on_thumbnails((5,))
    time.sleep(0.1)
    assert len(ai.calls) == calls


def test_a_local_sweep_that_ends_wakes_the_ai_lane_so_it_can_cut_what_the_thumbnails_made_possible(harness) -> None:
    started(harness)
    ai = harness.ai()
    calls = len(ai.calls)
    harness.preparer.wake()
    assert wait_for(lambda: len(ai.calls) >= calls + 1)
    ended = len(ai.calls)
    harness.preparer._workers[LANE_LOCAL].signal(wake=True, retry=False)
    assert wait_for(lambda: len(ai.calls) > ended), "its sweep ended; the AI lane looked again"


def test_an_ai_setting_changing_reaches_both_lanes_and_the_ai_lane_is_told_once(harness) -> None:
    started(harness)
    local, ai = harness.local(), harness.ai()
    local_calls = len(local.calls)
    assert ai.settings_seen and not any(ai.settings_seen), "nothing had changed before"
    harness.preparer.settings_changed()
    assert wait_for(lambda: True in ai.settings_seen), "the sweep it woke asked and was told"
    assert wait_for(lambda: len(local.calls) > local_calls), "the local lane looked again too"
    told = ai.settings_seen.index(True)
    assert ai.calls[told] == ("sweep", True), "and it offers back what could not be done before"
    assert ai.settings_seen.count(True) == 1
    sweeps = len(ai.calls)
    harness.preparer.wake()
    assert wait_for(lambda: len(ai.calls) > sweeps)
    assert ai.settings_seen.count(True) == 1 and ai.settings_seen[-1] is False, "told once, not on every look"


def test_a_check_ending_wakes_both_lanes(harness) -> None:
    started(harness)
    local, ai = harness.local(), harness.ai()
    counts = (len(local.calls), len(ai.calls))
    harness.preparer.wake(retry=True)
    assert wait_for(lambda: len(local.calls) > counts[0] and len(ai.calls) > counts[1])


def test_a_thumbnail_someone_scrolled_to_goes_to_the_local_lane_only(harness) -> None:
    started(harness)
    assert harness.preparer.request_thumbnails([7, 8]) is True
    assert wait_for(lambda: ("serve", (7, 8)) in harness.local().calls or harness.thumbs)
    assert not [call for call in harness.ai().calls if call[0] == "serve" and len(call) > 1]


# ----------------------------------------------------------------------
# One line on Home
# ----------------------------------------------------------------------


def test_one_line_is_shown_the_local_lanes_while_it_has_one_else_the_ai_lanes(harness) -> None:
    started(harness)
    preparer = harness.preparer
    local, ai = harness.local(), harness.ai()
    ai.on_progress(Progress(STATE_WORKING, "index", 3, 40))
    assert preparer.progress == Progress(STATE_WORKING, "index", 3, 40)
    local.on_progress(Progress(STATE_WORKING, "thumbnails", 12, 90))
    assert preparer.progress == Progress(STATE_WORKING, "thumbnails", 12, 90), "the local lane's while it has one"
    ai.on_progress(Progress(STATE_WORKING, "index", 9, 40))
    assert preparer.progress.stage == "thumbnails"
    local.on_progress(Progress())
    assert preparer.progress == Progress(STATE_WORKING, "index", 9, 40), "and the AI lane's when it does not"
    before = len(harness.said)
    ai.on_progress(Progress(STATE_WORKING, "index", 9, 40))
    assert len(harness.said) == before, "a word that changes nothing on Home is not said again"
    ai.on_progress(Progress())
    assert preparer.progress == Progress()


def test_pausing_pauses_both_lanes_and_the_line_keeps_the_pass_in_hand(harness) -> None:
    started(harness)
    preparer = harness.preparer
    harness.ai().on_progress(Progress(STATE_WORKING, "index", 3, 40))
    preparer.pause()
    assert wait_for(lambda: preparer.progress.state == STATE_PAUSED)
    assert preparer.progress == Progress(STATE_PAUSED, "index", 3, 40)
    assert preparer._workers[LANE_LOCAL].paused and preparer._workers[LANE_AI].paused
    preparer.resume()
    assert preparer.progress == Progress()
    assert wait_for(lambda: not preparer._workers[LANE_AI].paused)


def test_a_preparer_with_no_ai_lane_is_the_local_lane_alone(tmp_path) -> None:
    LocalLoop.made = []
    preparer = Preparer(
        build_catalog=lambda config: Closable([], "catalog"), build_sink=lambda config: Closable([], "sink"),
        build_credentials=lambda config: None, preparation=LocalLoop, ai_preparation=None,
    )
    try:
        preparer.start(make_config(tmp_path))
        assert wait_for(lambda: LocalLoop.made and LocalLoop.made[0].calls)
        assert list(preparer._workers) == [LANE_LOCAL]
        preparer.settings_changed()
        preparer.wake()
    finally:
        assert preparer.stop(TIMEOUT)


# ----------------------------------------------------------------------
# The real loops, side by side
# ----------------------------------------------------------------------


def test_the_ai_lane_starts_on_photos_while_the_local_lane_is_still_making_thumbnails(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda path: True)
    monkeypatch.setattr(prepare, "SLICE_THUMBNAILS", 2)
    monkeypatch.setattr(prepare._Thumbnails, "slice", 2)
    config = make_config(tmp_path, ai=True)
    with Catalog(config.catalog_path) as catalog:
        copies = dated(catalog, config, 8)
        ai_profile(catalog, RecordingSink())
    provider = ScriptedProvider()
    cache = thumbnails.ThumbnailCache(thumbnails.thumbnails_root_for(config))
    at_first_caption: list[int] = []
    real = ScriptedProvider.__call__

    def watching(self, request, timeout):
        if not at_first_caption and request.full_url.endswith("/chat/completions"):
            at_first_caption.append(sum(1 for copy in copies if cache.has(copy.id, copy.sha256)))
        return real(self, request, timeout)

    monkeypatch.setattr(ScriptedProvider, "__call__", watching)
    real_page = thumbnails.prepare_page

    def slow_page(*args, **kw):
        time.sleep(0.15)
        return real_page(*args, **kw)

    monkeypatch.setattr(thumbnails, "prepare_page", slow_page)
    sink = RecordingSink()
    preparer = Preparer(
        build_sink=lambda config: sink,
        ai_preparation=lambda config, **kw: AiPreparation(config, opener=provider, **kw),
        ai_wake_seconds=0.0,
    )
    try:
        preparer.start(config)
        assert wait_for(lambda: len(provider.requests) > 0, timeout=30)
        assert wait_for(lambda: all(cache.has(copy.id, copy.sha256) for copy in copies), timeout=30)
        assert wait_for(lambda: provider.kinds().count("caption") == 8, timeout=30)
        assert at_first_caption and at_first_caption[0] < 8, (
            f"the first caption was asked for when {at_first_caption[0]} of 8 thumbnails existed: the lane did not wait for the local lane to finish"
        )
        assert wait_for(lambda: preparer.progress == Progress(), timeout=30)
    finally:
        assert preparer.stop(TIMEOUT)
    with Catalog(config.catalog_path) as catalog:
        assert len(catalog.ai_captions()) == 8 and len(catalog.ai_embeddings()) == 8
        found = catalog.runs_for("library", "index")
        assert found and {row.status for row in found} == {"complete"}, "one row for each sweep that had work, every one closed"
        assert sum(row.counts["captioned"] for row in found) == 8, "and between them every photo was captioned once"


def test_an_authorization_granted_while_the_window_is_open_is_noticed_without_a_restart(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda path: True)
    config = make_config(tmp_path, ai=True)
    config = replace(config, ai=AiConfig(enabled=True, preferred={"caption": "spark", "embed": "spark", "suggest": "spark"}))
    with Catalog(config.catalog_path) as catalog:
        library(catalog, config, 3)
        profile = ai_profile(catalog, RecordingSink(), cloud=True)
    provider = ScriptedProvider()
    sink = RecordingSink()
    preparer = Preparer(
        build_sink=lambda config: sink,
        ai_preparation=lambda config, **kw: AiPreparation(config, opener=provider, **kw),
        ai_wake_seconds=0.0,
    )
    try:
        preparer.start(config)
        assert wait_for(lambda: len(sink.of("index.refused")) == 2, timeout=30), "refused, said once, nothing sent"
        assert provider.requests == []
        time.sleep(0.2)
        preparer.wake(retry=True)
        time.sleep(0.2)
        assert len(sink.of("index.refused")) == 2, "a check ending does not ask a refused gate again"
        with Catalog(config.catalog_path) as catalog:
            grant_authorization(profile, "thumbnail", via="test", catalog=catalog, sink=RecordingSink())
            grant_authorization(profile, "metadata", via="test", catalog=catalog, sink=RecordingSink())
        preparer.settings_changed()
        assert wait_for(lambda: provider.kinds().count("caption") == 3, timeout=30), "the authorization change woke the lane"
    finally:
        assert preparer.stop(TIMEOUT)
    assert Path(config.catalog_path).exists()


def test_a_hold_the_ai_lane_is_serving_out_ends_on_its_own_with_no_wake_and_no_sweep_called_by_hand(tmp_path, monkeypatch) -> None:
    """Review: the five and thirty minute waits were minimums. The idle wait is cut to the moment the earliest hold runs out."""
    monkeypatch.setattr(catalog_module, "wal_is_safe", lambda path: True)
    monkeypatch.setattr(prepare, "AI_FAILED_SECONDS", 1.0)
    config = make_config(tmp_path, ai=True)
    with Catalog(config.catalog_path) as catalog:
        dated(catalog, config, 6, make_thumbnails=True)
        ai_profile(catalog, RecordingSink())
    provider = ScriptedProvider(status=503, error_text="busy")
    preparer = Preparer(
        build_sink=lambda config: RecordingSink(),
        ai_preparation=lambda config, **kw: AiPreparation(config, opener=provider, **kw),
        ai_wake_seconds=1000.0,
        idle_seconds=3600.0,
    )
    try:
        preparer.start(config)
        assert wait_for(lambda: provider.kinds().count("caption") >= 3, timeout=30), "the provider is failing: the lane backs off"
        time.sleep(0.4)
        sent = len(provider.requests)
        provider.status = 200
        assert len(provider.requests) == sent, "left alone while the wait runs"
        assert wait_for(lambda: provider.kinds().count("embed") >= 1 and len(provider_captions(config)) == 6, timeout=30), (
            "the wait ran out and the lane looked again by itself"
        )
    finally:
        assert preparer.stop(TIMEOUT)


def provider_captions(config) -> dict:
    with Catalog(config.catalog_path) as catalog:
        return catalog.ai_captions()
