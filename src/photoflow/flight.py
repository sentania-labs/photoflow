'A few provider requests in flight at once, for the AI lane the documented contract. No Qt.'

from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from concurrent.futures import CancelledError, Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from photoflow.stop import stop_requested

__all__ = ["MAX_IN_FLIGHT", "MIN_IN_FLIGHT", "POLL_SECONDS", "Flight", "clamp_width", "settle"]

#: The fewest and the most requests one lane has out at once.
MIN_IN_FLIGHT = 2
MAX_IN_FLIGHT = 4
#: How long `settle` waits on an answer before it looks for a stop request again.
POLL_SECONDS = 0.1


def clamp_width(width: int) -> int:
    """`width` kept between 1 (serial) and the cap."""
    return max(1, min(MAX_IN_FLIGHT, int(width)))


class Flight:
    """Up to `width` calls at once on daemon threads of its own. See the module docstring."""

    def __init__(self, width: int = 1, *, name: str = "photoflow-ai-flight") -> None:
        self.width = clamp_width(width)
        self._name = name
        self._queue: queue.SimpleQueue[tuple[Future, Callable[..., Any], tuple, dict] | None] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._closed = False
        self._running = 0
        #: The most calls that were ever running at the same moment (what the tests and the measurements read).
        self.peak = 0

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        """Start `fn(*args, **kwargs)`. A width of one runs it now; a wider flight runs it on one of its threads."""
        future: Future = Future()
        if self.width <= 1:
            self._run(future, fn, args, kwargs)
            return future
        with self._lock:
            if self._closed:
                future.cancel()
                return future
            while len(self._threads) < self.width:
                thread = threading.Thread(target=self._work, name=f"{self._name}-{len(self._threads) + 1}", daemon=True)
                self._threads.append(thread)
                thread.start()
        self._queue.put((future, fn, args, kwargs))
        return future

    def close(self) -> None:
        """Abandon what is queued and let the threads end. Does not wait: a request on the wire finishes alone."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            threads = len(self._threads)
        for _ in range(threads):
            self._queue.put(None)

    # -- the threads ------------------------------------------------------------

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            future, fn, args, kwargs = job
            if self._closed:
                future.cancel()
                continue
            self._run(future, fn, args, kwargs)

    def _run(self, future: Future, fn: Callable[..., Any], args: tuple, kwargs: dict) -> None:
        if not future.set_running_or_notify_cancel():
            return
        with self._lock:
            self._running += 1
            self.peak = max(self.peak, self._running)
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 - handed to whoever reads the answer, like a plain call would raise it there
            future.set_exception(exc)
        finally:
            with self._lock:
                self._running -= 1


def settle(future: Future) -> tuple[bool, Any]:
    """`(True, answer)` once the future has one; `(False, None)` when a stop request came first.

    A call that raised raises here, on the reader's thread, exactly as it
    would have if it had been made there. A cancelled future (the flight
    closed under it) reads as a stop.
    """
    while True:
        try:
            return True, future.result(timeout=POLL_SECONDS)
        except FutureTimeout:
            if stop_requested():
                return False, None
        except CancelledError:
            return False, None
