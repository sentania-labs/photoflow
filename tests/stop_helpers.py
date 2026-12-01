"""Shared by the per-pass stop tests: the owner pressing Stop (or closing the window) mid-pass.

A pass looks for a stop request between files. `StopAfter` is an audit sink
that asks for one once it has seen `count` events of one name, which is the
moment a person would have pressed Stop: after that many files were done and
while the pass still has more. The pass is then run inside `StopAfter.running()`,
which carries the same cooperative signal the engine's worker carries.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager

from photoflow.stop import stopping_with


class StopAfter:
    def __init__(self, inner, event: str, count: int) -> None:
        self.inner = inner
        self.event = event
        self.count = count
        self.seen = 0
        self.flag = threading.Event()

    def emit(self, event: str, fields) -> None:
        self.inner.emit(event, fields)
        if event == self.event:
            self.seen += 1
            if self.seen >= self.count:
                self.flag.set()

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    @contextmanager
    def running(self):
        with stopping_with(self.flag):
            yield self
