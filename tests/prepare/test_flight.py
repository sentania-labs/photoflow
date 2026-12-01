'`photoflow.flight`: a few provider requests in flight at once, never more than the cap the documented contract. No Qt.'

from __future__ import annotations

import threading
import time
from concurrent.futures import Future

import pytest

from photoflow.flight import MAX_IN_FLIGHT, Flight, clamp_width, settle
from photoflow.stop import stopping_with


def test_a_width_of_one_runs_the_call_there_and_then_on_the_callers_own_thread() -> None:
    flight = Flight(1)
    seen: list[str] = []
    future = flight.submit(lambda value: seen.append(threading.current_thread().name) or value * 2, 21)
    assert future.done() and future.result() == 42, "finished before submit returned"
    assert seen == [threading.current_thread().name]
    assert flight.peak == 1


def test_the_width_is_kept_between_one_and_the_cap() -> None:
    assert [clamp_width(width) for width in (-3, 0, 1, 3, 4, 9)] == [1, 1, 1, 3, MAX_IN_FLIGHT, MAX_IN_FLIGHT]
    assert Flight(99).width == MAX_IN_FLIGHT


def test_a_wider_flight_overlaps_its_calls_and_never_runs_more_than_its_width_at_once() -> None:
    flight = Flight(3)
    running = 0
    peak = 0
    lock = threading.Lock()
    release = threading.Event()
    arrived = threading.Event()

    def call(index: int) -> int:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
            if running == 3:
                arrived.set()
        release.wait(5)
        with lock:
            running -= 1
        return index

    try:
        futures = [flight.submit(call, index) for index in range(9)]
        assert arrived.wait(5), "three calls were out at the same moment"
        time.sleep(0.05)
        assert peak == 3, "and the fourth waited for one of them"
        release.set()
        assert [future.result(timeout=5) for future in futures] == list(range(9)), "every answer reaches its own future"
        assert peak == 3 and flight.peak == 3
    finally:
        release.set()
        flight.close()


def test_a_call_that_raises_raises_where_its_answer_is_read() -> None:
    for width in (1, 3):
        flight = Flight(width)
        try:
            future = flight.submit(lambda: (_ for _ in ()).throw(ValueError("the request broke")))
            with pytest.raises(ValueError, match="the request broke"):
                settle(future)
        finally:
            flight.close()


def test_a_stop_request_ends_the_wait_for_an_answer_that_has_not_come() -> None:
    flight = Flight(2)
    release = threading.Event()
    stop = threading.Event()
    try:
        future = flight.submit(release.wait, 10)
        started = time.monotonic()
        threading.Timer(0.05, stop.set).start()
        with stopping_with(stop):
            ok, answer = settle(future)
        assert (ok, answer) == (False, None)
        assert time.monotonic() - started < 2, "returned on the stop request, not when the request came back"
        assert not future.done(), "the call on the wire is left to finish alone"
    finally:
        release.set()
        flight.close()


def test_settle_returns_an_answer_that_is_already_there_even_with_a_stop_requested() -> None:
    done: Future = Future()
    done.set_result("answer")
    stop = threading.Event()
    stop.set()
    with stopping_with(stop):
        assert settle(done) == (True, "answer")


def test_closing_abandons_what_is_queued_and_does_not_wait_for_what_is_on_the_wire() -> None:
    flight = Flight(2)
    release = threading.Event()
    on_the_wire = threading.Barrier(3, timeout=5)

    def hold() -> str:
        on_the_wire.wait()
        release.wait(10)
        return "late"

    try:
        out = [flight.submit(hold) for _ in range(2)]
        queued = [flight.submit(lambda: "never") for _ in range(3)]
        on_the_wire.wait()
        started = time.monotonic()
        flight.close()
        assert time.monotonic() - started < 1, "close does not join"
        release.set()
        assert [future.result(timeout=5) for future in out] == ["late", "late"], "a request on the wire finishes alone"
        deadline = time.monotonic() + 5
        while not all(future.done() for future in queued) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert all(future.cancelled() for future in queued), "the ones that never started never will"
        assert settle(queued[0]) == (False, None), "and a cancelled answer reads as a stop"
        assert flight.submit(lambda: "after close").cancelled()
    finally:
        release.set()
        flight.close()


def test_the_threads_are_daemons_so_a_request_that_never_returns_cannot_hold_the_process_open() -> None:
    flight = Flight(2)
    release = threading.Event()
    try:
        flight.submit(release.wait, 30)
        flight.submit(release.wait, 30)
        names = [thread.name for thread in threading.enumerate() if thread.name.startswith("photoflow-ai-flight")]
        assert len(names) == 2
        assert all(thread.daemon for thread in threading.enumerate() if thread.name.startswith("photoflow-ai-flight"))
    finally:
        release.set()
        flight.close()
