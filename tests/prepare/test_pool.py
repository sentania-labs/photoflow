"`photoflow.pool`: the bounded pool the local lane's passes use the documented contract. Synthetic work only."

from __future__ import annotations

import contextlib
import sys
import threading
import time
import types

import pytest

from photoflow import pool as pool_module
from photoflow.pool import SERIAL, Pool, default_workers, lower_thread_priority


@pytest.mark.parametrize(
    ("cores", "expected"),
    [(1, 1), (2, 1), (3, 1), (4, 2), (6, 3), (8, 4), (16, 4), (128, 4)],
)
def test_the_default_is_half_the_cores_at_least_one_and_at_most_four(cores: int, expected: int) -> None:
    assert default_workers(cores) == expected


def test_the_default_asks_the_machine_when_not_told(monkeypatch) -> None:
    monkeypatch.setattr(pool_module.os, "cpu_count", lambda: 8)
    assert default_workers() == 4
    monkeypatch.setattr(pool_module.os, "cpu_count", lambda: None)
    assert default_workers() == 1


def test_results_come_back_in_the_order_given_even_when_a_later_item_finishes_first() -> None:
    pool = Pool(4)
    try:
        def slow_first(number: int) -> int:
            time.sleep(0.15 if number == 0 else 0.0)
            return number * 10

        assert list(pool.map_ordered(slow_first, range(8))) == [(number, number * 10) for number in range(8)]
    finally:
        pool.close()


def test_never_more_items_in_flight_than_the_width_and_a_narrower_width_is_honoured_at_once() -> None:
    gauge = {"width": 3}
    pool = Pool(4, width=lambda: gauge["width"])
    lock = threading.Lock()
    running = {"now": 0, "most": 0}
    seen: list[int] = []

    def work(number: int) -> int:
        with lock:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
            seen.append(running["now"])
        time.sleep(0.03)
        with lock:
            running["now"] -= 1
        return number

    try:
        for number, _result in pool.map_ordered(work, range(12)):
            if number == 5:
                gauge["width"] = 1
        assert running["most"] == 3, "at most the width, and the width was used"
        # Once narrowed to one, the items already in flight finish and then only one runs at a time.
        assert seen[-3:] == [1, 1, 1]
    finally:
        pool.close()


def test_a_width_wider_than_the_pool_or_a_broken_gauge_is_made_safe() -> None:
    assert Pool(2, width=lambda: 50).width() == 2
    assert Pool(2, width=lambda: 0).width() == 1

    def broken() -> int:
        raise RuntimeError("no gauge")

    assert Pool(3, width=broken).width() == 1


def test_items_are_read_lazily_by_the_asking_thread_and_only_when_there_is_room() -> None:
    pool = Pool(2)
    asked: list[tuple[str, int]] = []

    def items():
        for number in range(6):
            asked.append((threading.current_thread().name, number))
            yield number

    release = threading.Event()

    def work(number: int) -> int:
        release.wait(5)
        return number

    try:
        results = pool.map_ordered(work, items())
        release.set()
        first = next(results)
        assert first == (0, 0)
        assert len(asked) <= 3, "two in flight, one more read after the first came back"
        assert {name for name, _n in asked} == {threading.current_thread().name}, "the asking thread read them"
        results.close()
    finally:
        pool.close()


def test_an_exception_comes_out_at_its_turn_and_nothing_is_left_running() -> None:
    pool = Pool(3)
    finished: list[int] = []

    def work(number: int) -> int:
        time.sleep(0.05)
        finished.append(number)
        if number == 1:
            raise ValueError("one broke")
        return number

    try:
        seen: list[int] = []
        with pytest.raises(ValueError, match="one broke"):
            with contextlib.closing(pool.map_ordered(work, range(9))) as results:
                for number, _result in results:
                    seen.append(number)
        assert seen == [0]
        assert sorted(finished)[:3] == [0, 1, 2], "the ones already running were allowed to finish"
        count = len(finished)
        time.sleep(0.2)
        assert len(finished) == count, "and nothing started afterwards"
    finally:
        pool.close()


def test_leaving_early_cancels_what_has_not_started_and_waits_for_what_has() -> None:
    pool = Pool(2)
    started: list[int] = []
    done: list[int] = []

    def work(number: int) -> int:
        started.append(number)
        time.sleep(0.1)
        done.append(number)
        return number

    try:
        results = pool.map_ordered(work, range(20))
        next(results)
        results.close()
        assert sorted(started) == sorted(done), "nothing is still running once the iterator is closed"
        assert len(started) < 20
    finally:
        pool.close()


def test_a_pool_of_one_does_the_work_on_the_asking_thread_and_starts_no_thread() -> None:
    pool = Pool(1)
    names = [name for _n, name in pool.map_ordered(lambda number: threading.current_thread().name, range(3))]
    assert set(names) == {threading.current_thread().name}
    assert pool._executor is None
    assert list(SERIAL.map_ordered(lambda number: number + 1, [1, 2])) == [(1, 2), (2, 3)]


def test_the_helpers_are_other_threads_and_close_ends_them_twice_over() -> None:
    pool = Pool(3)
    names = {name for _n, name in pool.map_ordered(lambda number: (time.sleep(0.02), threading.current_thread().name)[1], range(9))}
    assert threading.current_thread().name not in names
    assert all(name.startswith("photoflow-prepare") for name in names)
    pool.close()
    pool.close()
    with pytest.raises(RuntimeError):
        list(pool.map_ordered(lambda number: number, [1]))


def test_priority_is_lowered_only_on_windows_and_never_raises(monkeypatch) -> None:
    calls: list[tuple] = []

    class Kernel:
        def GetCurrentThread(self):  # noqa: N802 - the Windows API's name
            return 77

        def SetThreadPriority(self, handle, level):  # noqa: N802
            calls.append((handle, level))
            return 1

    monkeypatch.setattr(sys, "platform", "linux")
    assert lower_thread_priority() is False and calls == []

    monkeypatch.setattr(sys, "platform", "win32")
    import ctypes

    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=Kernel()), raising=False)
    assert lower_thread_priority() is True
    assert calls == [(77, -1)], "THREAD_PRIORITY_BELOW_NORMAL on the calling thread"

    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=object()), raising=False)
    assert lower_thread_priority() is False, "a refusal or a missing call is not an error"


def test_pool_threads_ask_for_the_lower_priority(monkeypatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(pool_module, "lower_thread_priority", lambda: asked.append(threading.current_thread().name) or True)
    pool = Pool(2)
    try:
        list(pool.map_ordered(lambda number: time.sleep(0.02), range(4)))
    finally:
        pool.close()
    assert asked and all(name.startswith("photoflow-prepare") for name in asked)
