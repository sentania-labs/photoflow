'The library noticing its own folder: one scan of `library_root`, no iCloud, no sync.'

from __future__ import annotations

import io
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from photoflow import __version__
from photoflow.catalog import (
    LIBRARY_SOURCE,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_LIBRARY,
    RUN_STOPPED,
    Catalog,
    CatalogConflict,
    LibraryFile,
    LocalEntry,
    calculate_hash,
)
from photoflow.consolidate import SET_ASIDE_DIR
from photoflow.dates import run_dates
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.local import MEDIA_SUFFIXES
from photoflow.mismatch import judge_mismatches, mismatch_for
from photoflow.place import PlaceReport, recover_open_moves
from photoflow.stop import stop_requested
from photoflow.videos import move_found

__all__ = [
    "GUARD_MIN_KNOWN",
    "MASS_REMOVAL_SHARE",
    "SETTLE_SECONDS",
    "LibraryScanReport",
    "mismatch_for",
    "run_library_scan",
    "summary_line",
]

#: A file modified more recently than this is a copy that may still be running.
SETTLE_SECONDS = 60.0
#: More than this share of the known files vanishing in one sweep marks none of them.
MASS_REMOVAL_SHARE = 0.20
#: The share guard needs at least this many known files; below it a single
#: deletion would always look like a mass removal. (An entirely empty folder
#: with files known trips the guard whatever the count.)
GUARD_MIN_KNOWN = 10
#: How many inventory rows are held before one commit.
INVENTORY_BATCH = 500


@dataclass
class LibraryScanReport:
    """The numeric outcome of one library scan, as `library.finished` and the run row carry it."""

    status: RunStatus
    #: Directory entries the walk visited, media or not.
    seen: int = 0
    #: Files read and hashed (new, or size or mtime changed).
    hashed: int = 0
    #: Known files proven unchanged without being read.
    unchanged: int = 0
    #: Photos and videos adopted where they sit.
    new: int = 0
    #: Of `new`, how many have bytes another row already holds.
    duplicates: int = 0
    #: Files moved or renamed inside the folder, same row.
    moved: int = 0
    #: Files whose bytes changed in place.
    edited: int = 0
    #: Files newly recorded as deleted by hand.
    removed: int = 0
    #: Deleted files seen again.
    returned: int = 0
    #: Files too new to trust, left for the next sweep.
    settling: int = 0
    #: Files named by an open placement, a `.partial`, hidden, a symlink or not media.
    skipped: int = 0
    #: New-path files whose bytes match a known row, left for a complete walk.
    deferred: int = 0
    #: Files that could not be read.
    unreadable: int = 0
    #: Folders the walk could not list.
    folders_unreadable: int = 0
    #: Mismatches newly noted this sweep, and ones that no longer apply.
    mismatches_new: int = 0
    mismatches_cleared: int = 0
    #: Files that would have been marked removed but the guard held them.
    guarded: int = 0
    #: Whether the walk listed every folder and was not stopped.
    complete: bool = False
    message: str = ""
    #: What the dates passes the scan ran decided (library source first).
    dates_decided: int = 0
    run_row: int | None = None
    notes: list[str] = field(default_factory=list)
    #: The files this sweep adopted as new, by id, and of those the videos it
    #: then moved to the videos folder (`photoflow.videos.move_found`).
    adopted_ids: list[int] = field(default_factory=list)
    videos_moved_ids: list[int] = field(default_factory=list)

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "seen": self.seen,
            "hashed": self.hashed,
            "unchanged": self.unchanged,
            "new": self.new,
            "duplicates": self.duplicates,
            "moved": self.moved,
            "edited": self.edited,
            "removed": self.removed,
            "returned": self.returned,
            "settling": self.settling,
            "skipped": self.skipped,
            "deferred": self.deferred,
            "unreadable": self.unreadable,
            "folders_unreadable": self.folders_unreadable,
            "mismatches_new": self.mismatches_new,
            "mismatches_cleared": self.mismatches_cleared,
            "guarded": self.guarded,
            "complete": self.complete,
            **({"videos_moved": len(self.videos_moved_ids)} if self.videos_moved_ids else {}),
        }


def run_library_scan(
    config,
    *,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO | None = None,
    clock: Callable[[], float] = time.time,
    settle_seconds: float = SETTLE_SECONDS,
    mass_removal_share: float = MASS_REMOVAL_SHARE,
    guard_min_known: int = GUARD_MIN_KNOWN,
    keep_quiet_run: bool = True,
) -> LibraryScanReport:
    """Scan the library folder once. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely so this module does not
    import the CLI; `library_root`, `period.timezone` and `dates` are read, and
    nothing about accounts. The run row (kind `library`, account
    `LIBRARY_SOURCE`) is opened before the walk and closed from the actual
    outcome, or as interrupted or failed if the process escapes, the contract
    the other passes keep. Stop is checked between files.

    `keep_quiet_run=False` (the background preparation, which looks every few
    minutes) leaves no run row behind when the walk was complete, changed
    nothing and recorded nothing: a row every five minutes would say nothing.
    """
    stream = stream if stream is not None else io.StringIO()
    root: Path = config.library_root
    real_sink = sink
    if not keep_quiet_run:
        # Audit lines wait until the walk shows it was not quiet; a quiet one leaves nothing behind.
        sink = _Deferred()
    run_id = catalog.start_run(account=LIBRARY_SOURCE, period=root.as_posix(), kind=RUN_KIND_LIBRARY)
    sink.emit(
        "library.started",
        {"path": root.as_posix(), "photoflow_version": __version__, "run_row": run_id},
    )
    try:
        report = _run(
            config, root=root, sink=sink, catalog=catalog, stream=stream, run_id=run_id,
            clock=clock, settle_seconds=settle_seconds, mass_removal_share=mass_removal_share,
            guard_min_known=guard_min_known, keep_quiet_run=keep_quiet_run,
        )
        if isinstance(sink, _Deferred) and not _quiet(report):
            sink.flush(real_sink)
        return report
    except BaseException as exc:
        if isinstance(sink, _Deferred):
            sink.flush(real_sink)
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


def _run(
    config,
    *,
    root: Path,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
    run_id: int,
    clock: Callable[[], float],
    settle_seconds: float,
    mass_removal_share: float,
    guard_min_known: int,
    keep_quiet_run: bool = True,
) -> LibraryScanReport:
    report = LibraryScanReport(status=RunStatus.OK, run_row=run_id)
    try:
        root_ok = root.is_dir()
    except OSError:
        root_ok = False
    if not root_ok:
        # An unmounted drive or an offline OneDrive folder lists as nothing.
        # That says nothing about the photos in it, so nothing is marked.
        report.status = RunStatus.INCOMPLETE
        report.folders_unreadable += 1
        report.message = f"the library folder is not there, or is not a folder: {root.as_posix()}"
        sink.emit("library.folder_unreadable", {"path": root.as_posix(), "message": report.message})
        return _finish(sink, report, stream, catalog, run_id)

    prefix = root.as_posix().rstrip("/") + "/"
    set_aside = (root / SET_ASIDE_DIR).as_posix()
    recover_open_moves(
        LIBRARY_SOURCE, catalog=catalog, sink=sink, report=PlaceReport(status=RunStatus.OK)
    )
    rows = catalog.library_files(prefix)
    by_path: dict[str, LibraryFile] = {row.copy.path: row for row in rows}
    inventory: dict[str, LocalEntry] = {
        entry.relative_path: entry for entry in catalog.local_inventory_for(LIBRARY_SOURCE)
    }
    open_paths = catalog.open_placement_paths()
    now = clock()

    seen_paths: set[str] = set()
    new_files: list[tuple[str, str, str, int, str]] = []  # (path, relative, sha, size, mtime)
    pending: list[LocalEntry] = []
    touched_accounts: set[str] = set()
    walk_complete = True

    def flush() -> None:
        try:
            if pending:
                catalog.observe_local(run_id, LIBRARY_SOURCE, pending)
        finally:
            pending.clear()

    def on_error(exc: OSError) -> None:
        nonlocal walk_complete
        walk_complete = False
        report.folders_unreadable += 1
        sink.emit(
            "library.folder_unreadable",
            {
                "path": Path(getattr(exc, "filename", None) or root).as_posix(),
                "message": exc.strerror or str(exc),
            },
        )

    def remember(relative: str, sha256: str, size: int, mtime: str) -> None:
        pending.append(
            LocalEntry(
                source=LIBRARY_SOURCE, relative_path=relative, asset_id=sha256,
                byte_size=size, mtime=mtime, first_seen_run=0, last_seen_run=0,
            )
        )

    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=False):
            if stop_requested():
                walk_complete = False
                break
            folder = Path(dirpath)
            # Hidden folders and the set-aside folder are not walked; the sort
            # keeps an interrupted walk and its rerun in the same order.
            dirnames[:] = sorted(
                d for d in dirnames if not _hidden(d) and (folder / d).as_posix() != set_aside
            )
            for name in sorted(filenames):
                if stop_requested():
                    walk_complete = False
                    break
                path = folder / name
                key = path.as_posix()
                relative = key[len(prefix):]
                report.seen += 1
                seen_paths.add(key)
                _visit(
                    path, key, relative, sink=sink, catalog=catalog, report=report,
                    by_path=by_path, inventory=inventory, open_paths=open_paths,
                    new_files=new_files, remember=remember, touched=touched_accounts,
                    run_id=run_id, now=now, settle_seconds=settle_seconds,
                )
                if len(pending) >= INVENTORY_BATCH:
                    flush()
            else:
                continue
            break
    except BaseException:
        try:
            flush()
        except Exception:
            pass
        raise
    flush()

    stopped = stop_requested()
    complete = walk_complete and not stopped and not report.unreadable
    report.complete = complete

    claimed: set[int] = set()
    _adopt_new(
        new_files, sink=sink, catalog=catalog, report=report, rows=rows, seen_paths=seen_paths,
        claimed=claimed, complete=complete, remember=remember, run_id=run_id,
    )
    flush()

    if complete and not stop_requested():
        _mark_removed(
            rows, seen_paths=seen_paths, claimed=claimed, sink=sink, catalog=catalog, report=report,
            run_id=run_id, share=mass_removal_share, guard_min_known=guard_min_known,
        )

    if not stop_requested():
        _read_dates(config, sink=sink, catalog=catalog, report=report, touched=touched_accounts)
    catalog.settle_adopted_dates()
    if report.adopted_ids and not stop_requested() and getattr(config, "videos_root", None) is not None:
        # A video the owner copied into the photos folder goes to the videos
        # folder, by the journal, and the sweep says so. Only the files this
        # sweep adopted: one the owner put back is known and is left alone.
        found = move_found(config, report.adopted_ids, catalog=catalog, sink=sink, stream=stream)
        report.videos_moved_ids.extend(found.moved_ids)
    _record_mismatches(config, sink=sink, catalog=catalog, report=report, run_id=run_id)

    if (not complete and not stopped) or report.guarded or report.folders_unreadable or report.unreadable:
        report.status = RunStatus.INCOMPLETE
        parts = []
        if report.folders_unreadable:
            parts.append(f"{report.folders_unreadable} folder(s) could not be listed")
        if report.unreadable:
            parts.append(f"{report.unreadable} file(s) could not be read")
        if report.guarded:
            parts.append(
                f"{report.guarded} photo(s) look deleted but that is too many at once to trust; "
                "none were marked, check that the library folder is the right one and is mounted"
            )
        if not parts:
            parts.append("the walk did not finish")
        report.message = "; ".join(parts) + ". Nothing was marked removed or moved on this walk's word"
    if stop_requested() and report.status is not RunStatus.INCOMPLETE:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current photo."
    return _finish(sink, report, stream, catalog, run_id, keep_quiet_run=keep_quiet_run)


def _visit(
    path: Path,
    key: str,
    relative: str,
    *,
    sink: AuditSink,
    catalog: Catalog,
    report: LibraryScanReport,
    by_path: dict[str, LibraryFile],
    inventory: dict[str, LocalEntry],
    open_paths: set[str],
    new_files: list[tuple[str, str, str, int, str]],
    remember: Callable[[str, str, int, str], None],
    touched: set[str],
    run_id: int,
    now: float,
    settle_seconds: float,
) -> None:
    """One directory entry: skip it, trust it, or read it and say what changed."""
    fields: dict[str, object] = {"path": key, "relative_path": relative}
    if _hidden(path.name) or path.name.endswith(".partial") or key in open_paths:
        report.skipped += 1
        return
    try:
        if path.is_symlink() or path.suffix.lower() not in MEDIA_SUFFIXES:
            report.skipped += 1
            return
        if not path.is_file():
            raise OSError("not a regular file")
        stat = path.stat()
    except (OSError, MemoryError) as exc:
        report.unreadable += 1
        sink.emit("library.item", {**fields, "outcome": "unreadable", "message": str(exc)})
        return
    size = int(stat.st_size)
    mtime = str(stat.st_mtime_ns)
    if now - stat.st_mtime < settle_seconds:
        # A copy that may still be running: present, not yet trusted.
        report.settling += 1
        return

    row = by_path.get(key)
    if row is not None and not row.placed and not row.removed:
        # A row the library scan did not adopt and `place` has not finished
        # with (a move in some other state): not ours to judge.
        report.skipped += 1
        return

    entry = inventory.get(relative)
    if row is not None:
        recorded = row.copy
        if (
            entry is not None
            and entry.asset_id == recorded.sha256
            and entry.byte_size == size
            and entry.mtime == mtime
        ):
            _unchanged(row, fields, sink=sink, catalog=catalog, report=report)
            return
        if entry is None and not row.removed and recorded.byte_size == size:
            # Placed by `place` (or adopted before inventory) and never
            # scanned: the size is the recorded one, so trust it once and
            # remember its mtime. `verify` is the deep audit.
            remember(relative, recorded.sha256, size, mtime)
            report.unchanged += 1
            return

    try:
        sha256 = calculate_hash(path)
    except (OSError, MemoryError) as exc:
        report.unreadable += 1
        sink.emit("library.item", {**fields, "outcome": "unreadable", "message": str(exc)})
        return
    report.hashed += 1

    if row is None:
        new_files.append((key, relative, sha256, size, mtime))
        return

    recorded = row.copy
    assert recorded.id is not None
    if sha256 == recorded.sha256:
        remember(relative, sha256, size, mtime)
        _unchanged(row, fields, sink=sink, catalog=catalog, report=report)
        return
    # Edited in place: the same path holds other bytes.
    old = catalog.replace_library_bytes(recorded.id, sha256=sha256, byte_size=size, run_id=run_id)
    remember(relative, sha256, size, mtime)
    if old is None:
        return
    touched.add(recorded.account)
    report.edited += 1
    if row.removed:
        report.returned += 1
    sink.emit(
        "library.item",
        {
            **fields,
            "outcome": "edited",
            "file_id": recorded.id,
            "account": recorded.account,
            "sha256": sha256,
            "superseded_sha256": old,
            "byte_size": size,
        },
    )


def _unchanged(
    row: LibraryFile, fields: dict[str, object], *, sink: AuditSink, catalog: Catalog, report: LibraryScanReport
) -> None:
    report.unchanged += 1
    if row.removed and row.copy.id is not None and catalog.clear_library_removed(row.copy.id):
        # Deleted before, here again with the same bytes: back in Photos.
        report.returned += 1
        sink.emit(
            "library.item", {**fields, "outcome": "returned", "file_id": row.copy.id, "sha256": row.copy.sha256}
        )


def _adopt_new(
    new_files: list[tuple[str, str, str, int, str]],
    *,
    sink: AuditSink,
    catalog: Catalog,
    report: LibraryScanReport,
    rows: list[LibraryFile],
    seen_paths: set[str],
    claimed: set[int],
    complete: bool,
    remember: Callable[[str, str, int, str], None],
    run_id: int,
) -> None:
    """Decide each file at a path no row owns: a move, or a new photo adopted where it sits.

    After the walk, so a file moved from a folder the walk had not reached yet
    is not mistaken for a new one. A move needs a complete walk (a row's file
    that was not listed may simply not have been looked at); on an incomplete
    walk a file whose bytes match a known row is deferred, and the next sweep
    decides it. Genuinely new bytes are adopted either way.
    """
    in_library = {row.copy.id: row for row in rows}
    for key, relative, sha256, size, mtime in new_files:
        if stop_requested():
            break
        fields = {"path": key, "relative_path": relative, "sha256": sha256, "byte_size": size}
        known = catalog.copies_of(sha256)
        candidates = [
            in_library[copy.id]
            for copy in known
            if copy.id in in_library
            and copy.id not in claimed
            and copy.path not in seen_paths
            and (in_library[copy.id].placed or in_library[copy.id].removed)
        ]
        if candidates and not complete:
            report.deferred += 1
            continue
        if candidates:
            holder = candidates[0]
            assert holder.copy.id is not None
            try:
                catalog.adopt_library_move(holder.copy.id, key)
            except CatalogConflict:
                report.deferred += 1
                continue
            claimed.add(holder.copy.id)
            remember(relative, sha256, size, mtime)
            report.moved += 1
            if holder.removed:
                report.returned += 1
            sink.emit(
                "library.item",
                {
                    **fields,
                    "outcome": "moved",
                    "file_id": holder.copy.id,
                    "from_path": holder.copy.path,
                    "returned": holder.removed,
                },
            )
            continue
        file_id = catalog.adopt_library_file(sha256=sha256, path=key, byte_size=size)
        if file_id is None:
            continue
        remember(relative, sha256, size, mtime)
        report.adopted_ids.append(file_id)
        removed_ids = catalog.library_removed_ids()
        duplicate_of = next((c.path for c in known if c.id not in removed_ids and c.id != file_id), None)
        report.new += 1
        if duplicate_of is not None:
            report.duplicates += 1
        sink.emit(
            "library.item",
            {**fields, "outcome": "new", "file_id": file_id, "duplicate_of": duplicate_of},
        )


def _mark_removed(
    rows: list[LibraryFile],
    *,
    seen_paths: set[str],
    claimed: set[int],
    sink: AuditSink,
    catalog: Catalog,
    report: LibraryScanReport,
    run_id: int,
    share: float,
    guard_min_known: int,
) -> None:
    """Record the known files a complete walk did not list, unless there are too many to trust."""
    known = [row for row in rows if row.placed and not row.removed]
    absent = [
        row for row in known if row.copy.path not in seen_paths and row.copy.id not in claimed
    ]
    if not absent:
        return
    empty_folder = report.seen == 0
    too_many = len(known) >= guard_min_known and len(absent) / len(known) > share
    if empty_folder or too_many:
        report.guarded = len(absent)
        sink.emit(
            "library.removal_guarded",
            {
                "known": len(known),
                "absent": len(absent),
                "empty_folder": empty_folder,
                "message": "too many photos vanished at once to be the owner's deletions; none marked removed",
            },
        )
        return
    marked = catalog.mark_library_removed(
        [(row.copy.id, row.copy.sha256) for row in absent if row.copy.id is not None], run_id
    )
    report.removed += marked
    for row in absent:
        sink.emit(
            "library.item",
            {
                "path": row.copy.path,
                "outcome": "removed",
                "file_id": row.copy.id,
                "account": row.copy.account,
                "sha256": row.copy.sha256,
            },
        )


def _read_dates(
    config, *, sink: AuditSink, catalog: Catalog, report: LibraryScanReport, touched: set[str]
) -> None:
    """Decide the dates of what the scan adopted or changed, like any file.

    The library source first, then any configured source whose placed file was
    edited in place (its decision is stale, `dates.sha256` differs).
    """
    names = [LIBRARY_SOURCE, *sorted(touched)]
    for name in names:
        if stop_requested():
            return
        if not catalog.undecided_files(name):
            continue
        try:
            config.source(name)
        except Exception:
            continue
        dates_report = run_dates(config, account_name=name, sink=sink, catalog=catalog, stream=io.StringIO())
        report.dates_decided += dates_report.decided


def _record_mismatches(
    config, *, sink: AuditSink, catalog: Catalog, report: LibraryScanReport, run_id: int
) -> None:
    """Note each hand-placed file sitting in a month folder that clearly does not match it (decision 2)."""
    before = {m.file_id for m in catalog.library_mismatches()}
    found, added, cleared = judge_mismatches(config, catalog, run_id)
    report.mismatches_new += added
    report.mismatches_cleared += cleared
    for mismatch in found:
        if mismatch.file_id not in before:
            sink.emit(
                "library.item",
                {
                    "path": mismatch.path,
                    "outcome": "mismatch",
                    "file_id": mismatch.file_id,
                    "sha256": mismatch.sha256,
                    "folder": f"{mismatch.folder_year}/{mismatch.folder_month}",
                    "dated": f"{mismatch.decided_year}/{mismatch.decided_month}",
                    "chosen": mismatch.chosen,
                },
            )


def _hidden(name: str) -> bool:
    return name.startswith((".", "@eaDir"))


class _Deferred:
    """An audit sink that keeps its lines until told where to send them."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, Mapping[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.lines.append((event, dict(fields)))

    def flush(self, sink: AuditSink) -> None:
        for event, fields in self.lines:
            sink.emit(event, fields)
        self.lines = []


def _quiet(report: LibraryScanReport) -> bool:
    """A complete walk that recorded and changed nothing."""
    return (
        report.status is RunStatus.OK and report.complete and not report.guarded
        and not (report.new or report.moved or report.edited or report.removed or report.returned
                 or report.mismatches_new or report.mismatches_cleared or report.dates_decided or report.deferred)
    )


def summary_line(report: LibraryScanReport) -> str:
    return (
        f"library: scan {report.status} "
        f"(seen {report.seen}, hashed {report.hashed}, unchanged {report.unchanged}, "
        f"new {report.new}, duplicates {report.duplicates}, moved {report.moved}, "
        f"edited {report.edited}, removed {report.removed}, returned {report.returned}, "
        f"settling {report.settling}, deferred {report.deferred}, mismatches {report.mismatches_new})"
    )


def _finish(
    sink: AuditSink, report: LibraryScanReport, stream: TextIO, catalog: Catalog, run_id: int, *, keep_quiet_run: bool = True
) -> LibraryScanReport:
    if not keep_quiet_run and _quiet(report):
        catalog.forget_run(run_id)
        return report
    counts: Mapping[str, object] = report.counts()
    if report.status is RunStatus.STOPPED:
        ledger_status = RUN_STOPPED
    elif report.status is RunStatus.OK:
        ledger_status = RUN_COMPLETE
    else:
        ledger_status = RUN_INCOMPLETE
    catalog.finish_run(run_id, status=ledger_status, counts={**counts, "run_status": str(report.status)})
    sink.emit("library.finished", {"status": str(report.status), "run_row": run_id, **counts})
    print(summary_line(report), file=stream)
    if report.message:
        print(report.message, file=stream)
    return report
