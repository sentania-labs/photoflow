'A small bounded pool for the local lane of background preparation the documented contract. No Qt.'

from __future__ import annotations

import contextlib
import os
import sys
import threading
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import TypeVar

__all__ = ["DEFAULT_MAX_WORKERS", "SERIAL", "Pool", "SerialPool", "default_workers", "lower_thread_priority"]

T = TypeVar("T")
R = TypeVar("R")

#: The most threads the default ever asks for. Measured scaling on a four-core
#: box was about 1.8x at two threads and no better than 2.3x at four, so more
#: cores than this buy little and take the machine from the person using it.
DEFAULT_MAX_WORKERS = 4

#: `THREAD_PRIORITY_BELOW_NORMAL` in the Windows API.
_THREAD_PRIORITY_BELOW_NORMAL = -1


def default_workers(cores: int | None = None) -> int:
    """Half the cores, at least one and at most four. `cores` is for tests; None asks the machine."""
    count = cores if cores is not None else (os.cpu_count() or 1)
    return max(1, min(DEFAULT_MAX_WORKERS, count // 2))


def lower_thread_priority() -> bool:
    """Put the calling thread below normal priority on Windows. True when it did; False elsewhere or when Windows refused.

    Never raises: a thread that keeps normal priority is slower to give way
    to a click and nothing worse.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        return bool(kernel32.SetThreadPriority(kernel32.GetCurrentThread(), _THREAD_PRIORITY_BELOW_NORMAL))
    except Exception:  # noqa: BLE001 - priority is a courtesy, never a reason to fail
        return False


class SerialPool:
    """The pool of one: every item is done on the asking thread, one after the other."""

    workers = 1

    def map_ordered(self, fn: Callable[[T], R], items: Iterable[T]) -> Iterator[tuple[T, R]]:
        for item in items:
            yield item, fn(item)

    def close(self) -> None:
        """Nothing to end."""


#: What a pass uses when nobody gave it a pool.
SERIAL = SerialPool()


class Pool:
    """Up to `workers` threads, started on first use, and ordered, bounded hand-out of items. See the module docstring."""

    def __init__(
        self,
        workers: int | None = None,
        *,
        width: Callable[[], int] | None = None,
        low_priority: bool = True,
        name: str = "photoflow-prepare",
    ) -> None:
        self.workers = max(1, workers if workers is not None else default_workers())
        self._width = width
        self._low_priority = low_priority
        self._name = name
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False

    def width(self) -> int:
        """How many items may be in flight right now: at least one, at most `workers`."""
        wanted = self.workers
        if self._width is not None:
            try:
                wanted = int(self._width())
            except Exception:  # noqa: BLE001 - a broken gauge means "go gently"
                wanted = 1
        return max(1, min(self.workers, wanted))

    def _pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise RuntimeError("the pool is closed")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self.workers,
                    thread_name_prefix=self._name,
                    initializer=lower_thread_priority if self._low_priority else None,
                )
            return self._executor

    def map_ordered(self, fn: Callable[[T], R], items: Iterable[T]) -> Iterator[tuple[T, R]]:
        """`(item, fn(item))` for every item, in the order given, with at most `width()` in flight.

        `items` is read lazily, by the thread consuming this iterator, only
        when there is room for the next one: whatever it does (look at a stop
        request, read the catalog) happens there and then. An exception from
        `fn` comes out of the iteration at that item's turn, after the
        items already running have finished. Close the iterator (or use
        `contextlib.closing`) when leaving it early: nothing is left running.
        """
        if self.workers == 1:
            yield from SERIAL.map_ordered(fn, items)
            return
        source = iter(items)
        flying: deque[tuple[T, Future[R]]] = deque()
        exhausted = False
        try:
            while True:
                room = self.width()
                while not exhausted and len(flying) < room:
                    try:
                        item = next(source)
                    except StopIteration:
                        exhausted = True
                        break
                    flying.append((item, self._pool().submit(fn, item)))
                if not flying:
                    return
                item, future = flying.popleft()
                yield item, future.result()
        finally:
            for _item, future in flying:
                future.cancel()
            wait([future for _item, future in flying])

    def close(self) -> None:
        """End the threads (after the items they are on). Safe to call twice."""
        with self._lock:
            self._closed = True
            executor, self._executor = self._executor, None
        if executor is not None:
            with contextlib.suppress(Exception):
                executor.shutdown(wait=True, cancel_futures=True)
