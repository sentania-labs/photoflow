'Audit fan-out and the bounded log tail. No Qt.'

from __future__ import annotations

import io
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping

__all__ = ["FanOutSink", "CallbackSink", "LogTail", "LineStream"]


class CallbackSink:
    """An `AuditSink` that hands every event to a plain callable.

    The callable is invoked on the *worker* thread, so whatever it does must
    be safe there. The Qt side satisfies this by emitting a queued signal.
    """

    def __init__(self, callback: Callable[[str, Mapping[str, object]], None]) -> None:
        self._callback = callback

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self._callback(event, fields)


class FanOutSink:
    """Tees one audit stream to durable sinks and to optional listeners.

    The two groups are separate arguments because they are separate events,
    and the round-3 external review caught them sharing a handler. A GUI
    listener failing means a widget went away, and aborting a download over
    that would lose real work for no gain. The durable `AuditLog` failing
    means the disk filled or a permission changed, and from that moment the
    run is no longer auditable. This project's premise is that any run is
    auditable and safe to repeat, so continuing to install destinations and
    write catalog rows with no durable record is the worse outcome by far.

    So: a `durable` sink that raises propagates, and the run dies at the next
    audit point. A `listener` that raises is reported to `on_error` and the
    run continues. There is no argument that makes a durable failure
    non-fatal, on purpose, because the whole finding was that one existed.

    Ordering still holds. Durable sinks are written first and in order, so a
    listener cannot cost the run its audit record by misbehaving, and a
    durable failure aborts before any listener sees the event at all.
    """

    def __init__(
        self,
        durable: Iterable[object],
        listeners: Iterable[object] = (),
        *,
        on_error: Callable[[object, BaseException], None] | None = None,
    ) -> None:
        self._durable = tuple(durable)
        self._listeners = tuple(listeners)
        self._on_error = on_error

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        for sink in self._durable:
            # No try. A durable audit failure is fatal to the run and the
            # exception is the mechanism that makes it so.
            sink.emit(event, fields)
        for sink in self._listeners:
            try:
                sink.emit(event, fields)
            except Exception as exc:  # noqa: BLE001 - reported, never fatal
                if self._on_error is not None:
                    self._on_error(sink, exc)


class LogTail:
    """A bounded, thread-safe ring of recent lines.

    Bounded because the documented contract scopes "a bounded log tail", and because the
    alternative is a `QTextEdit` that grows without limit for as long as
    photoflow runs. A full-library enumeration emits a record per asset, so an
    unbounded widget is a memory leak with a UI in front of it.

    Old lines are dropped, not paged. Anyone who needs the whole history has
    it: the audit trail on disk is the durable record, and this is a tail of
    it. That is the honest division, and it is why dropping here is safe.
    """

    def __init__(self, capacity: int = 500) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self._lines: deque[str] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self._dropped = 0

    @property
    def capacity(self) -> int:
        return self._lines.maxlen or 0

    @property
    def dropped(self) -> int:
        """How many lines fell off the end. Shown so the tail admits it is one."""
        with self._lock:
            return self._dropped

    def append(self, line: str) -> None:
        with self._lock:
            if len(self._lines) == self._lines.maxlen:
                self._dropped += 1
            self._lines.append(line)

    def lines(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._lines)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._dropped = 0


class LineStream(io.TextIOBase):
    "A `TextIO` for `run_*`'s `stream=`, delivering whole lines to a callback."

    def __init__(self, on_line: Callable[[str], None]) -> None:
        super().__init__()
        self._on_line = on_line
        self._buffer = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self._buffer += text
        while "\n" in self._buffer:
            line, _, self._buffer = self._buffer.partition("\n")
            if line:
                self._on_line(line)
        return len(text)

    def flush(self) -> None:
        """Emit a trailing partial line, if any.

        Without this, a final `print(..., end="")` would be held forever and
        the last thing a run said would never reach the window.
        """
        if self._buffer:
            line, self._buffer = self._buffer, ""
            self._on_line(line)
