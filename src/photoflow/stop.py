"""Cooperative cancellation scoped to one worker run, never inside a file transaction.

The context travels down the engine call stack. Serial downloads consult it
at asset boundaries, and so do the library passes (thumbnails, the semantic
index, verify, faces, suggestions, look-alikes, classify, dates), between
files. The parallel pilot explicitly passes the same event to
byte-transfer workers, which can abandon an uncommitted partial between reads.
Verification, catalog writes, audit emission and inventory flushing stay atomic
with respect to cooperative cancellation on the owner thread.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event

_current: ContextVar[Event | None] = ContextVar("photoflow_stop", default=None)


def current_stop_event() -> Event | None:
    """Capture the run's signal for explicitly managed transfer workers."""
    return _current.get()


def stop_requested() -> bool:
    flag = _current.get()
    return flag is not None and flag.is_set()


@contextmanager
def stopping_with(flag: Event):
    token = _current.set(flag)
    try:
        yield
    finally:
        _current.reset(token)
