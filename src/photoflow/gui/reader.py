"The page reads' own thread and read-only catalog connection the documented contract. No Qt."

from __future__ import annotations

import contextlib
import queue
import threading
from collections.abc import Callable
from pathlib import Path

from photoflow.catalog import Catalog

__all__ = ["Reader"]


class Reader:
    """One thread that runs reads against a read-only connection, one at a time. Safe to call from any thread."""

    _STOP = object()

    def __init__(self, *, open_catalog: Callable[[Path], Catalog] = Catalog.reader) -> None:
        self._open = open_catalog
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False

    def submit(self, db_path: Path, read: Callable[[Catalog], object], answer: Callable[[object], None]) -> bool:
        """Queue one read. False when the reader is closed; never blocks.

        `read(catalog)` runs on the reader's thread with the read-only
        connection open. `answer(outcome)` is called on that thread once
        the connection is closed again, with what `read` returned or the
        exception it (or opening the catalog) raised. Every read taken is
        answered exactly once.
        """
        with self._lock:
            if self._closed:
                return False
            if self._thread is None:
                # Started with the first read, so an engine that never reads this way starts no thread.
                self._thread = threading.Thread(target=self._loop, name="photoflow-reader", daemon=True)
                self._thread.start()
            self._queue.put((Path(db_path), read, answer))
        return True

    def close(self, timeout: float | None = None) -> bool:
        """Take no more reads, finish the ones already asked for, and wait for the thread. True when it is gone."""
        with self._lock:
            self._closed = True
            thread = self._thread
            if thread is not None:
                self._queue.put(self._STOP)
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is self._STOP:
                return
            db_path, read, answer = item
            outcome: object
            catalog = None
            try:
                catalog = self._open(db_path)
                outcome = read(catalog)
            except Exception as exc:  # noqa: BLE001 - handed to the asker, never fatal to the thread
                outcome = exc
            finally:
                if catalog is not None:
                    with contextlib.suppress(Exception):
                        catalog.close()
            with contextlib.suppress(Exception):
                answer(outcome)
