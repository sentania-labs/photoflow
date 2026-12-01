'The JSONL audit sink.'

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

__all__ = [
    "CHECK_START",
    "DEFAULT_KEEP",
    "DEFAULT_LEVEL",
    "DEFAULT_MAX_MB",
    "LEVELS",
    "LEVEL_DETAILED",
    "LEVEL_NORMAL",
    "SYNC_END",
    "SYNC_START",
    "AuditLog",
    "check_begin",
    "is_quiet",
    "log_files",
    "new_run_id",
    "process_run_id",
    "rotated_files",
    "utc_timestamp",
]

#: One uuid4 per process, minted at import. Every sink built in this process
#: shares it, so records written by the adapter, the CLI, and any future
#: subcommand all carry the same run identity without threading it through.
_PROCESS_RUN_ID = uuid.uuid4().hex

#: The events that open and close a check (a sync, or one download run). The
#: help report and retention both read the log by them.
CHECK_START, SYNC_START, SYNC_END = "run.started", "sync.started", "sync.finished"

#: How much detail the log carries. `normal` leaves out the per-item lines
#: that only say nothing happened; `detailed` writes every line.
LEVEL_NORMAL = "normal"
LEVEL_DETAILED = "detailed"
LEVELS = (LEVEL_NORMAL, LEVEL_DETAILED)
DEFAULT_LEVEL = LEVEL_NORMAL

#: Rotation defaults: one file is at most this many megabytes, and this many
#: older files are kept beside it. At most about `DEFAULT_MAX_MB * (DEFAULT_KEEP + 1)`
#: megabytes of log, plus any older file the newest check still needs.
DEFAULT_MAX_MB = 25
DEFAULT_KEEP = 5

#: After a rename fails (the file is open elsewhere), the next try waits this long.
_RETRY_SECONDS = 30.0
#: A rotation lock older than this is a dead process's, and is taken over.
_LOCK_STALE_SECONDS = 120.0
#: The most bytes written between two looks at the file's size.
_CHECK_EVERY_BYTES = 256 * 1024
#: A handle nobody has written to for this long is closed (and reopened by the
#: next write). On Windows an open handle is what makes another process's
#: rename of the file fail, so a window left open all day, or a lane waiting
#: for work, must not hold the log open while it is idle.
_IDLE_SECONDS = 5.0
#: Look at whether the path still names the open file before every write. Only
#: where a rename or delete can happen under an open handle (POSIX); Windows
#: refuses both, so there the periodic look is enough.
_FOLLOW_BEFORE_WRITE = os.name != "nt"

#: Per-item lines that say only that nothing happened, written at `detailed`
#: and dropped at `normal`. `event: (field, {value: reasons})` where `reasons`
#: is None for every line with that value, or the `reason` values it is
#: limited to (a skip for another reason is something to read and is kept).
#: The step's `*.finished` line carries the count of what was left out. An
#: event or value that is not named here is always written.
_QUIET: Mapping[str, tuple[str, Mapping[str, frozenset[str] | None]]] = {
    "classify.item": ("outcome", {"present": None, "skipped": frozenset({"video"})}),
    "variants.item": ("outcome", {"present": None, "skipped": frozenset({"video", "unsupported"})}),
    "faces.item": ("outcome", {"present": None, "skipped": frozenset({"video", "unsupported"})}),
    "index.item": ("outcome", {"present": None, "skipped": frozenset({"video"})}),
    "thumbnails.item": ("outcome", {"present": None}),
    "local.item": (
        "outcome",
        {
            "unchanged": None,
            "already_recorded": None,
            "skipped": frozenset({"hidden", "symlink", "not_media"}),
        },
    ),
    "verify.item": ("class", {"ok": None}),
    "export.file": ("outcome", {"present": None}),
}


def is_quiet(event: str, fields: Mapping[str, object]) -> bool:
    """Is this a line that only records that nothing happened (dropped at the normal level)?"""
    rule = _QUIET.get(event)
    if rule is None:
        return False
    field, values = rule
    value = fields.get(field)
    if not isinstance(value, str) or value not in values:
        return False
    reasons = values[value]
    return reasons is None or fields.get("reason") in reasons


def process_run_id() -> str:
    """The run identifier shared by every sink in this process."""
    return _PROCESS_RUN_ID


def new_run_id() -> str:
    """A fresh run identifier, for a caller that wants its own scope."""
    return uuid.uuid4().hex


def utc_timestamp() -> str:
    """Now, as ISO-8601 UTC with a `Z` suffix and millisecond precision.

    Millisecond precision because the thing this exists to measure is a walk
    of several hundred sequential requests; microseconds would be noise, and
    seconds would round away the per-page interval.
    """
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ----------------------------------------------------------------------
# The files a log is spread over
# ----------------------------------------------------------------------


def _rotated_pattern(path: Path) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(path.stem)}\.(\d{{8}}-\d{{6}})(?:-(\d+))?{re.escape(path.suffix)}$"
    )


def _rotated_keys(path: Path) -> list[tuple[str, int, Path]]:
    """The rotated files beside this log as (stamp, sequence, path), oldest first."""
    pattern = _rotated_pattern(path)
    found: list[tuple[str, int, Path]] = []
    try:
        names = os.listdir(path.parent)
    except OSError:
        return []
    for name in names:
        match = pattern.match(name)
        if match:
            found.append((match.group(1), int(match.group(2) or 0), path.parent / name))
    found.sort()
    return found


def rotated_files(path: Path | str) -> list[Path]:
    """The rotated files beside this log, oldest first. Never the active file itself."""
    return [item[2] for item in _rotated_keys(Path(path))]


def log_files(path: Path | str) -> list[Path]:
    """Every file of this log that exists, oldest first, the active file last.

    Everything that reads the log reads this list, so a read crosses a
    rotation boundary the same way it crosses any other line.
    """
    path = Path(path)
    files = rotated_files(path)
    if path.exists():
        files.append(path)
    return files


def check_begin(events: Sequence[Mapping[str, object]]) -> int:
    """Where the newest check starts in these check-boundary records, oldest first.

    A check is a sync (`sync.started` to `sync.finished`), or a single download
    run after the last sync. The help report and retention both ask this one
    function, so what a report reads and what a rotation keeps cannot drift.
    """
    names = [str(event.get("event")) for event in events]
    starts = [i for i, name in enumerate(names) if name == SYNC_START]
    last_sync = starts[-1] if starts else None
    begin = last_sync if last_sync is not None else 0
    if last_sync is not None and SYNC_END in names[last_sync:]:
        # The sync is over; a download run started after it is the newer check.
        after = last_sync + names[last_sync:].index(SYNC_END)
        later = [i for i in range(after, len(names)) if names[i] == CHECK_START]
        if later:
            begin = later[-1]
    elif last_sync is not None:
        # A sync that never finished (the program was closed or crashed under it).
        # A download run from a later program start is the newer check; one from
        # the same program start is that sync's own download. A sync that failed
        # inside one program start and was followed there by a lone download
        # cannot be told apart, and reads as one check.
        mine = events[last_sync].get("run_id")
        later = [i for i in range(last_sync, len(names)) if names[i] == CHECK_START and events[i].get("run_id") != mine]
        if later:
            begin = later[-1]
    else:
        runs = [i for i, name in enumerate(names) if name == CHECK_START]
        begin = runs[-1] if runs else 0
    return begin


_BOUNDARY_MARKERS = tuple(f'"{name}"'.encode() for name in (CHECK_START, SYNC_START, SYNC_END))


def _boundaries(path: Path) -> list[dict]:
    """The check-boundary records of one file, oldest first."""
    found: list[dict] = []
    with path.open("rb") as handle:
        for raw in handle:
            if not any(marker in raw for marker in _BOUNDARY_MARKERS):
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("event") in (CHECK_START, SYNC_START, SYNC_END):
                found.append(record)
    return found


def _newest_check_file(files: Sequence[Path]) -> int | None:
    """The index in `files` (oldest first) of the oldest file holding lines of the newest check.

    Looks back from the newest file until a `sync.started` is in hand, because
    until then the start of the newest check is not known. None when no file
    holds any record of a check. A file that cannot be read is treated as
    holding it, so nothing is deleted on a guess.
    """
    seen: list[tuple[int, dict]] = []
    for index in range(len(files) - 1, -1, -1):
        try:
            records = _boundaries(files[index])
        except OSError:
            return index
        seen = [(index, record) for record in records] + seen
        if any(record.get("event") == SYNC_START for _, record in seen):
            break
    if not seen:
        return None
    return seen[check_begin([record for _, record in seen])][0]


# ----------------------------------------------------------------------
# One open file per path per process
# ----------------------------------------------------------------------


def _rename(source: Path, target: Path) -> None:
    """The one rename a rotation does. Named so a test can make it fail the way Windows does."""
    os.rename(source, target)


class _RotationLock:
    """A lock file shared by every process that writes this log. Held only while a rotation runs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._held = False

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    continue  # it went away between the two calls: try once more
                if age < _LOCK_STALE_SECONDS:
                    return False
                with contextlib.suppress(OSError):
                    self.path.unlink()
                continue
            except OSError:
                return False
            os.close(fd)
            self._held = True
            return True
        return False

    def release(self) -> None:
        if self._held:
            self._held = False
            with contextlib.suppress(OSError):
                self.path.unlink()


class _Shared:
    """The one handle, one lock and one rotation state for a log path in this process.

    Every `AuditLog` for the same path (the window's worker, each preparation
    lane, the legacy-move courtesy record) writes through this, so there is
    never a second handle of ours open on the file when a rotation renames it,
    and two threads can never interleave halves of a line.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.users = 0
        self.handle = None
        self.max_bytes = DEFAULT_MAX_MB * 1024 * 1024
        self.keep = DEFAULT_KEEP
        self._since_check = 0
        self._not_before = 0.0
        self._ident: tuple[int, int] | None = None
        self._last_write = 0.0
        self._timer: threading.Timer | None = None

    # -- limits and opening ------------------------------------------------

    def configure(self, max_bytes: int, keep: int) -> None:
        self.max_bytes = max(1, int(max_bytes))
        self.keep = max(0, int(keep))

    def _open(self) -> None:
        # Binary and unbuffered, so one record is one write call: a second
        # process appending at the same moment gets whole lines either side.
        self.handle = open(self.path, "ab", buffering=0)  # noqa: SIM115 - held open on purpose
        stat = os.fstat(self.handle.fileno())
        self._ident = (stat.st_ino, stat.st_dev)
        self._last_write = time.monotonic()
        self._arm(_IDLE_SECONDS)

    def _close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        handle, self.handle = self.handle, None
        if handle is not None:
            with contextlib.suppress(OSError):
                handle.close()

    def _arm(self, delay: float) -> None:
        timer = threading.Timer(delay, self._idle)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _idle(self) -> None:
        """Close the handle if nothing has been written for `_IDLE_SECONDS`; otherwise look again when it would be."""
        with self.lock:
            self._timer = None
            if self.handle is None:
                return
            quiet = time.monotonic() - self._last_write
            if quiet >= _IDLE_SECONDS:
                handle, self.handle = self.handle, None
                with contextlib.suppress(OSError):
                    handle.close()
            else:
                self._arm(_IDLE_SECONDS - quiet)

    def _follow(self) -> None:
        """Reopen the path if another process rotated or removed the file this handle holds.

        Without this an idle writer keeps appending to a file that was renamed
        and then pruned, and its records land in a file nobody can see.
        """
        try:
            there = os.stat(self.path)
        except FileNotFoundError:
            there = None
        except OSError:
            return
        if there is None or (there.st_ino, there.st_dev) != self._ident:
            self._close()
            self._open()

    def attach(self) -> None:
        with self.lock:
            self.users += 1
            if self.handle is None:
                self._open()
                self._check(force=True)

    def detach(self) -> None:
        with self.lock:
            self.users -= 1
            if self.users <= 0:
                self.users = 0
                self._close()

    # -- writing -----------------------------------------------------------

    def write(self, data: bytes) -> str | None:
        """Append one whole record. The name of the file a rotation just made, if one did."""
        with self.lock:
            if self.handle is None:
                self._open()
            elif _FOLLOW_BEFORE_WRITE:
                self._follow()
            view = memoryview(data)
            while view:
                written = self.handle.write(view)
                view = view[written:]
            self._last_write = time.monotonic()
            self._since_check += len(data)
            if self._since_check >= min(_CHECK_EVERY_BYTES, max(1, self.max_bytes // 8)):
                return self._check()
            return None

    # -- rotation ----------------------------------------------------------

    def _check(self, *, force: bool = False) -> str | None:
        """Look at the file, follow a rotation another process made, and rotate if it is over the bound."""
        self._since_check = 0
        if self.handle is None:
            self._open()
        try:
            mine = os.fstat(self.handle.fileno())
            try:
                there = os.stat(self.path)
            except FileNotFoundError:
                there = None
        except OSError:
            return None
        if there is None or (there.st_ino, there.st_dev) != (mine.st_ino, mine.st_dev):
            # Another process rotated the file under us: follow the new one.
            self._close()
            self._open()
            mine = os.fstat(self.handle.fileno())
        if mine.st_size < self.max_bytes:
            if force:
                self._prune()
            return None
        if time.monotonic() < self._not_before:
            return None
        return self._rotate()

    def _rotate(self) -> str | None:
        lock = _RotationLock(self.path.with_name(self.path.name + ".rotating"))
        if not lock.acquire():
            self._not_before = time.monotonic() + _RETRY_SECONDS
            return None
        rotated: str | None = None
        try:
            try:
                size = self.path.stat().st_size
            except OSError:
                size = 0
            if size >= self.max_bytes:  # still true now that nobody else can be rotating it
                target = self._unused_name()
                self._close()  # a rename of an open file fails on Windows, ours included
                try:
                    _rename(self.path, target)
                except OSError:
                    # Another process, or a program reading the file, has it
                    # open (Windows says no). Not an error: keep appending to
                    # the same file and try again a little later.
                    self._not_before = time.monotonic() + _RETRY_SECONDS
                else:
                    rotated = target.name
                finally:
                    self._open()
            if rotated is not None:
                self._prune()
        finally:
            lock.release()
        return rotated

    def _unused_name(self) -> Path:
        """A name that sorts after every rotated file there is, so deleting the oldest never lets a name come back out of order."""
        stamp, n = datetime.now(UTC).strftime("%Y%m%d-%H%M%S"), 0
        existing = _rotated_keys(self.path)
        if existing and (stamp, n) <= (existing[-1][0], existing[-1][1]):
            stamp, n = existing[-1][0], existing[-1][1] + 1  # the same second, or a clock set back
        suffix = "" if n == 0 else f"-{n}"
        return self.path.with_name(f"{self.path.stem}.{stamp}{suffix}{self.path.suffix}")

    def _prune(self) -> None:
        """Delete the oldest rotated files beyond `keep`, never one the newest check needs."""
        rotated = rotated_files(self.path)
        excess = len(rotated) - self.keep
        if excess <= 0:
            return
        chain = [*rotated, self.path] if self.path.exists() else rotated
        needed = _newest_check_file(chain)
        for index, old in enumerate(rotated[:excess]):
            if needed is not None and index >= needed:
                break
            with contextlib.suppress(OSError):  # open elsewhere on Windows: the next rotation retries
                old.unlink()


_SHARED: dict[str, _Shared] = {}
_SHARED_LOCK = threading.Lock()


def _shared_for(path: Path) -> _Shared:
    key = os.path.normcase(os.path.abspath(path))
    with _SHARED_LOCK:
        shared = _SHARED.get(key)
        if shared is None:
            shared = _SHARED[key] = _Shared(Path(os.path.abspath(path)))
        return shared


class AuditLog:
    """Write one JSON object per line, flushed on every write.

    Flushed rather than buffered because the audit trail's whole job is to
    survive the run that was writing it. A crash mid-download must leave every
    record up to that point on disk. Ordinary audit logs append across runs;
    single-run artifacts can explicitly replace prior content (`append=False`),
    and those are neither shared nor rotated.
    """

    def __init__(
        self,
        log_path: Path | str,
        full_inventory: bool = False,
        run_id: str | None = None,
        append: bool = True,
        *,
        level: str = DEFAULT_LEVEL,
        max_bytes: int | None = None,
        keep: int | None = None,
    ):
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.full_inventory = full_inventory
        self.run_id = run_id or _PROCESS_RUN_ID
        self.level = level if level in LEVELS else DEFAULT_LEVEL
        self._closed = False
        #: One writer at a time. The window's worker and a background pass can
        #: emit together, and an unlocked pair of writes can interleave their
        #: halves into one unreadable line (or write after `close`).
        self._lock = threading.Lock()
        self._shared: _Shared | None = None
        self._own = None
        if append:
            self._shared = _shared_for(self.log_path)
            with self._shared.lock:
                self._shared.configure(
                    DEFAULT_MAX_MB * 1024 * 1024 if max_bytes is None else max_bytes,
                    DEFAULT_KEEP if keep is None else keep,
                )
                self._shared.attach()
        else:
            self._own = open(self.log_path, "wb", buffering=0)  # noqa: SIM115

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        """Record an event. asset.seen is dropped unless full_inventory is True.

        `ts` and `run_id` are attached to every record that is written. They
        are placed early for readability and then re-asserted after the
        caller's fields are merged, so a caller cannot shadow either one with
        a value this module did not produce. Re-assignment keeps the original
        key position, so the ordering on disk stays stable.

        At the normal level a line that only records that nothing happened is
        not written (`is_quiet`). The record that opens a check carries
        `log_level`, so a reader of the log knows what to expect in it.
        """
        if event == "asset.seen" and not self.full_inventory:
            return
        if self.level != LEVEL_DETAILED and is_quiet(event, fields):
            return
        self._write(event, fields)

    def _write(self, event: str, fields: Mapping[str, object]) -> None:
        record: dict[str, object] = {
            "event": event,
            "ts": "",
            "run_id": "",
            **fields,
        }
        record["ts"] = utc_timestamp()
        record["run_id"] = self.run_id
        if event in (CHECK_START, SYNC_START):
            record["log_level"] = self.level
        data = (json.dumps(record) + "\n").encode("utf-8")
        with self._lock:
            if self._closed:
                raise ValueError("write to a closed audit log")
            if self._shared is not None:
                rotated = self._shared.write(data)
            else:
                self._own.write(data)
                rotated = None
        if rotated is not None:
            self._write("audit.rotated", {"previous": rotated})

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._shared is not None:
                self._shared.detach()
            elif self._own is not None:
                self._own.close()
