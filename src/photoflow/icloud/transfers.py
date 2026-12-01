"""Bounded byte-transfer lanes. Catalog, naming and audit stay with the caller.

Each lane holds one asset transaction, including its retries and complement.
Only a TransferRequest crosses into the executor; the transaction generator
always resumes on the owner thread. Backpressure caps outstanding assets at
worker count, even though ThreadPoolExecutor itself has an unbounded queue.
"""
from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event
from typing import Any

from photoflow.icloud.reasons import FailureStage
from photoflow.stop import current_stop_event, stop_requested

_PROGRESS_INTERVAL_NS = 1_000_000_000


@dataclass(frozen=True)
class TransferRequest:
    partial: Path
    url: str
    asset_id: str
    role: str
    minted_ns: int | None
    created: Event = field(default_factory=Event, compare=False, repr=False)


@dataclass
class TransferResult:
    written: int = 0
    sha256: str | None = None
    fields: dict[str, object] = field(default_factory=dict)
    error: Exception | None = None
    stage: FailureStage = FailureStage.PARTIAL_OPEN
    cancelled: bool = False
    owns_partial: bool = False


def stream_transfer(
    request: TransferRequest, source: Any, *, cancel: Event | None = None,
    progress: Callable[[dict[str, object]], None] | None = None,
    stop: Event | None = None,
) -> TransferResult:
    """Stream bounded chunks, close every iterator, return facts without auditing."""
    # Local import avoids a module cycle; this allowlist is shared with hashing.
    from photoflow.icloud.adapter import _fetch_diagnostic_fields

    result = TransferResult()
    digest = hashlib.sha256()
    started = time.monotonic_ns()
    write_ns = 0
    first_byte = None
    get_started = started
    headers_ns = None
    chunks = None
    next_progress = started + _PROGRESS_INTERVAL_NS
    try:
        if (cancel is not None and cancel.is_set()) or (stop is not None and stop.is_set()):
            result.cancelled = True
            return result
        # The owner reserved a free name. Exclusive creation also protects a
        # partial unexpectedly created by another process after reservation.
        with request.partial.open("xb") as handle:
            result.owns_partial = True
            request.created.set()
            result.stage = FailureStage.PROVIDER_REQUEST
            get_started = time.monotonic_ns()
            chunks = iter(source.fetch(request.url))
            headers_ns = time.monotonic_ns() - get_started
            while True:
                if (cancel is not None and cancel.is_set()) or (stop is not None and stop.is_set()):
                    result.cancelled = True
                    break
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                if (cancel is not None and cancel.is_set()) or (stop is not None and stop.is_set()):
                    result.cancelled = True
                    break
                now = time.monotonic_ns()
                if first_byte is None:
                    first_byte = now
                result.stage = FailureStage.LOCAL_WRITE
                writing = time.monotonic_ns()
                handle.write(chunk)
                digest.update(chunk)
                write_ns += time.monotonic_ns() - writing
                result.written += len(chunk)
                result.stage = FailureStage.PROVIDER_STREAM
                if progress is not None and now >= next_progress:
                    progress({"asset_id": request.asset_id, "role": request.role,
                              "downloaded_bytes": result.written,
                              "elapsed_ms": (now - started) / 1_000_000})
                    next_progress = now + _PROGRESS_INTERVAL_NS
            result.stage = FailureStage.LOCAL_WRITE
        result.sha256 = digest.hexdigest()
    except Exception as exc:
        result.error = exc
    finally:
        try:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()
        except Exception as exc:
            if result.error is None:
                result.error = exc
        finally:
            ended = time.monotonic_ns()
            result.fields = _fetch_diagnostic_fields(source)
            result.fields.update({
                "stream_end_ms": (ended - started) / 1_000_000,
                "write_hash_ms": write_ns / 1_000_000,
                "downloaded_bytes": result.written,
            })
            if headers_ns is not None:
                result.fields["get_headers_ms"] = headers_ns / 1_000_000
            if first_byte is not None:
                result.fields["get_first_byte_ms"] = (first_byte - get_started) / 1_000_000
            if request.minted_ns is not None:
                result.fields["url_age_ms"] = max(0, (get_started - request.minted_ns) // 1_000_000)
    return result


class DownloadPool:
    """Owner-driven bounded queue with one executor per sticky asset lane."""

    def __init__(self, adapter: Any, source: Any, index: Any, workers: int = 2):
        if type(workers) is not int or not 1 <= workers <= 4:
            raise ValueError("download workers must be an integer from 1 to 4")
        self.adapter, self.source, self.index = adapter, source, index
        # An arbitrary injected source must explicitly support isolation.
        # Existing serial-only provider doubles remain safe and usable.
        self.workers = workers if hasattr(source, "transfer_source") else 1
        self.cancel = Event()
        self.stop = current_stop_event()
        self.progress: Queue[dict[str, object]] = Queue(maxsize=workers * 2)
        self.executors: list[ThreadPoolExecutor] = []
        self.stems: dict[int, Path] = {}
        self.transports: dict[int, Any] = {}
        self.active: dict[int, tuple[Any, Future, Any, Callable, str, TransferRequest]] = {}

    def __enter__(self):
        if self.workers > 1:
            self.executors = [ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"download-{n}")
                              for n in range(self.workers)]
        self.adapter._emit("transfer.pool", {"account": self.adapter._account.name, "workers": self.workers})
        return self

    def submit(self, observation: Any, destination: Path, completed: Callable) -> None:
        if self.workers == 1:
            try:
                completed(self.adapter.download(self.source, observation, destination, self.index))
            finally:
                self.adapter._url_minted_ns.pop(observation.asset_id, None)
            return
        # Repeated records for one asset must see the preceding transaction's
        # commit before checking ownership or deciding whether it is a skip.
        while len(self.active) == self.workers or any(
            entry[4] == observation.asset_id for entry in self.active.values()
        ) or destination.with_suffix("") in self.stems.values():
            self.pump(block=True)
        self.pump()
        if stop_requested():
            self.cancel.set()
            return
        lane = next(n for n in range(self.workers) if n not in self.active)
        self.stems[lane] = destination.with_suffix("")
        steps = self.adapter.download_steps(self.source, observation, destination, self.index)
        self._advance(lane, steps, None, completed, observation.asset_id)

    def _progress(self, fields: dict[str, object]) -> None:
        # Never let a worker wait for the enumerator to return from a page
        # request. The next cumulative update supersedes dropped progress.
        try:
            self.progress.put_nowait(fields)
        except Full:
            pass

    def _advance(self, lane, steps, result, completed, asset_id):
        try:
            request = steps.send(result)
        except StopIteration as done:
            self.stems.pop(lane, None)
            self.adapter._url_minted_ns.pop(asset_id, None)
            completed(done.value)
            return
        # Snapshot authenticated transport state on the owner, including for
        # retries after an owner-only record refresh. No worker sees pyicloud.
        try:
            prepare = getattr(self.source, "prepare_transfer", None)
            transport = self.transports.get(lane)
            if transport is not None and prepare is not None:
                prepare(transport)
            else:
                if transport is not None:
                    close = getattr(transport, "close", None)
                    if close is not None:
                        close()
                transport = self.source.transfer_source()
                self.transports[lane] = transport
            future = self.executors[lane].submit(
                stream_transfer, request, transport, cancel=self.cancel, progress=self._progress,
                stop=self.stop,
            )
        except BaseException:
            steps.close()
            raise
        self.active[lane] = (steps, future, transport, completed, asset_id, request)

    def pump(self, *, block=False):
        if stop_requested():
            self.cancel.set()
        if block and self.active:
            wait([entry[1] for entry in self.active.values()], timeout=0.1,
                 return_when=FIRST_COMPLETED)
        while True:
            try:
                fields = self.progress.get_nowait()
            except Empty:
                break
            self.adapter._transfer_progress(fields)
        for lane, entry in list(self.active.items()):
            steps, future, transport, completed, asset_id, request = entry
            if not future.done():
                continue
            del self.active[lane]
            try:
                result = future.result()
            except BaseException:
                steps.close()
                raise
            accept = getattr(self.source, "accept_transfer", None)
            try:
                if accept is not None:
                    accept(transport)
                self._advance(lane, steps, result, completed, asset_id)
            except BaseException:
                steps.close()
                if request.created.is_set():
                    request.partial.unlink(missing_ok=True)
                raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                while self.active:
                    self.pump(block=True)
        finally:
            # On any owner failure or Ctrl-C, join transfers before closing
            # generators and unlinking their partials. No writer can race cleanup.
            self.cancel.set()
            for executor in self.executors:
                executor.shutdown(wait=True, cancel_futures=True)
            try:
                for steps, future, transport, completed, asset_id, request in self.active.values():
                    steps.close()
            finally:
                for transport in self.transports.values():
                    close = getattr(transport, "close", None)
                    if close is not None:
                        close()
                self.active.clear()
                self.transports.clear()
