"""`photoflow import-local`: a folder on this machine as a source in the same catalog.

Roadmap slice 6, Milestone 1 (issue #10 is the vehicle). The owner's words:
"I want it to point out to me photos that are local, that aren't in
iCloud." Photos already on his machines (old exports, camera dumps,
OneDrive folders) enter the same catalog as the iCloud accounts, so that
duplicates are found on both sides, local-only photos can be listed, and
local files flow through the same `dates` and `place` passes into the one
library.

A local source is `[[local_sources]]` in the config: a name and a folder.
The name keys `files.account` exactly as an account name does, so every
pass that takes `--account NAME` takes a local source's name too.

**Identity is the bytes.** A local file has no provider id, so its asset
id is its sha256. A file moved or renamed inside the folder between runs
is the same asset and is not staged twice; a file whose bytes changed is a
new asset with its own row, and the old row keeps its staged copy and its
history (dates, placement, holds). `local_inventory` (schema v7) remembers
every path each asset was seen at, so `status` can say what the folder
holds and `local-only` can name the original path.

**The source folder is read only.** The walk opens files for reading and
nothing else; the copy lands in `<staging_root>/<source>/` and `place`
moves that copy, never the original. Nothing is ever deleted, renamed or
written under the source folder.

**Staging follows the download invariants**, in the adapter's order. For
each photo or video the walk finds: the file is hashed; a row already
holding these bytes for this source with its staged copy intact is
`already_recorded`; otherwise the bytes stream to a `.partial` sibling of
the staged name and are hashed on the way, the partial is re-read and
re-hashed, both equal to the hash the walk took (a file that changes under
the copy is `unreadable`, reason `source_changed`, and gets no row), then
the row is recorded (`files.dest_path` names the staged name), and only
then is the partial renamed into place. A copy at the staged name never
exists without a row; a crash between the record and the rename leaves a
row whose file is missing, which `verify` reports and the next run
restores from the folder (`restored`). A file at the staged name that no
row owns is a `collision`, and a staged copy at a row's own path that is
not the row's bytes is `destination_modified`: neither is trusted,
overwritten or stepped around; a person decides. Only timestamps are
copied onto the staged copy, never the original's mode or attributes, so
a read-only original never makes a staged copy `place` cannot delete.

**Cross-source duplicates.** A local file whose bytes some other source
already holds is staged and recorded like any other (every copy is
preserved, spec 3.3) and reported with `duplicate_of`; `photoflow
duplicates` lists the groups, and `place` puts one copy in the library and
marks the rest (`photoflow.place`).

One `local.item` audit record per file visited, including the files the
walk skipped (not a photo or video, a symlink, a hidden file), with the
outcome and the reason. Resumable: every row commits as it is made, the
inventory is committed in batches, and a rerun adds nothing twice.

**Two scan modes (issue #40).** The default is the fast path: a file whose
size and mtime still match its `local_inventory` row, whose `files` row is
present and whose staged copy is still there with the recorded size, is
recorded `unchanged` and never read, which is what makes a re-scan of a
large OneDrive tree cheap. A placeholder counts as such a file: OneDrive
fills it on the first read and re-optimizes later on its own, so the walk
just reads. `--full-hash` opts into the old behaviour, where every photo
and video is hashed on every run. The idempotency invariant is the same in
both modes: unchanged bytes add no row and no second copy, and a file whose
size or mtime moved is hashed and re-processed.
"""

from __future__ import annotations

from photoflow.stop import stop_requested

import hashlib
import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_LOCAL,
    Catalog,
    CatalogConflict,
    CopyRecord,
    LocalEntry,
    calculate_hash,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink

__all__ = [
    "LOCAL_ITEM_OUTCOMES",
    "MEDIA_SUFFIXES",
    "OUTCOME_ALREADY_RECORDED",
    "OUTCOME_COLLISION",
    "OUTCOME_FAILED",
    "OUTCOME_SKIPPED",
    "OUTCOME_STAGED",
    "OUTCOME_UNCHANGED",
    "OUTCOME_UNREADABLE",
    "LocalReport",
    "LocalSourceRef",
    "format_duplicates",
    "format_local_only",
    "list_duplicates",
    "list_local_only",
    "local_staging_name",
    "run_import_local",
]


@dataclass(frozen=True)
class LocalSourceRef:
    """One configured local folder source: a name and the folder it reads."""

    name: str
    path: Path


#: The file extensions the walk treats as a photo or a video, lower-cased.
#: Anything else is reported `skipped` with reason `not_media` and never
#: hashed: a OneDrive folder holds documents too, and they are not the
#: owner's photographs. Sidecar files (`.aae`, `.xmp`) are deliberately
#: not media here; they carry edits, not the picture.
MEDIA_SUFFIXES = frozenset(
    {
        ".jpg", ".jpeg", ".jpe", ".heic", ".heif", ".hif", ".png", ".gif", ".tif", ".tiff",
        ".bmp", ".webp", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".raf", ".rw2",
        ".mov", ".mp4", ".m4v", ".avi", ".3gp", ".3g2", ".mts", ".m2ts", ".mkv", ".wmv",
    }
)

#: The outcomes a `local.item` record can carry.
OUTCOME_STAGED = "staged"
OUTCOME_ALREADY_RECORDED = "already_recorded"
#: Fast mode only (issue #40): the file matched its `local_inventory` row on
#: size and mtime, its recorded copy is at its path with the recorded size,
#: and nothing was hashed.
OUTCOME_UNCHANGED = "unchanged"
OUTCOME_SKIPPED = "skipped"
OUTCOME_UNREADABLE = "unreadable"
OUTCOME_COLLISION = "collision"
OUTCOME_FAILED = "failed"
LOCAL_ITEM_OUTCOMES = (
    OUTCOME_STAGED,
    OUTCOME_ALREADY_RECORDED,
    OUTCOME_UNCHANGED,
    OUTCOME_SKIPPED,
    OUTCOME_UNREADABLE,
    OUTCOME_COLLISION,
    OUTCOME_FAILED,
)

#: Why a file was handled the way it was (`local.item` reason) in fast mode.
REASON_FAST_UNCHANGED = "fast_unchanged"

#: Why a file was skipped (`local.item` reason).
SKIP_NOT_MEDIA = "not_media"
SKIP_SYMLINK = "symlink"
SKIP_HIDDEN = "hidden"
SKIP_PARTIAL = "partial"

#: How many inventory rows are held before one commit (see `cli.INVENTORY_BATCH`).
INVENTORY_BATCH = 500

_CHUNK = 1024 * 1024
_UNSAFE_CHARS = frozenset(" \t\n\r/\\:*?\"<>|")


@dataclass
class LocalReport:
    """The numeric outcome of one local import, as `local.finished` and the run row carry it."""

    status: RunStatus
    #: Directory entries the walk visited, media or not.
    seen: int = 0
    #: Photos and videos hashed.
    hashed: int = 0
    #: Copies staged this run (new assets plus `restored`).
    staged: int = 0
    #: Files whose bytes this source already held with the copy intact.
    already_recorded: int = 0
    #: Rows whose staged copy was missing or changed and was staged again.
    restored: int = 0
    #: Files staged this run whose bytes another source already holds.
    duplicates: int = 0
    #: Files that are not a photo or a video, or were a symlink or hidden.
    skipped: int = 0
    #: Files that could not be read or hashed.
    unreadable: int = 0
    #: Fast mode only: media files matched by path, size and mtime against
    #: `local_inventory` and were not hashed at all (issue #40).
    unchanged: int = 0
    #: Files whose staged name was taken by a file the catalog does not know.
    collisions: int = 0
    #: Copies that could not be written or verified.
    failed: int = 0
    #: Folders the walk could not list.
    folders_unreadable: int = 0
    #: Inventory paths a complete walk no longer showed.
    gone: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "seen": self.seen,
            "hashed": self.hashed,
            "staged": self.staged,
            "already_recorded": self.already_recorded,
            "restored": self.restored,
            "duplicates": self.duplicates,
            "skipped": self.skipped,
            "unreadable": self.unreadable,
            "collisions": self.collisions,
            "failed": self.failed,
            "folders_unreadable": self.folders_unreadable,
            "gone": self.gone,
            "unchanged": self.unchanged,
        }


class _CopyFailed(Exception):
    """The staged copy could not be written, verified or installed."""


class _SourceChanged(Exception):
    """The source file's bytes changed between the hash and the copy."""


def run_import_local(
    config,
    *,
    source_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
    full_hash: bool = False,
) -> LocalReport:
    """Import one local source. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI it is called from; `local_source`, `staging_root`
    and `account_names` are read. The run row is opened before the walk
    and closed from the actual outcome, or as interrupted or failed if the
    process escapes, the contract the other passes keep.

    `full_hash` (issue #40) turns off the fast path: every photo or video
    is re-hashed as in the first implementation. The default is the fast
    path, where a file whose size and mtime still match its
    `local_inventory` row, with the recorded copy still where the row says,
    is skipped without being read.
    """
    source: LocalSourceRef = config.local_source(source_name)
    staging_dir: Path = config.staging_root / source.name
    run_id = catalog.start_run(
        account=source.name, period=source.path.as_posix(), kind=RUN_KIND_LOCAL
    )
    sink.emit(
        "local.started",
        {
            "source": source.name,
            "photoflow_version": __version__,
            "path": source.path.as_posix(),
            "staging_dir": staging_dir.as_posix(),
            "mode": "full-hash" if full_hash else "fast",
            "run_row": run_id,
        },
    )
    try:
        return _run_import_local(
            source=source,
            staging_dir=staging_dir,
            sink=sink,
            catalog=catalog,
            run_id=run_id,
            stream=stream,
            full_hash=full_hash,
        )
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


def _run_import_local(
    *,
    source: LocalSourceRef,
    staging_dir: Path,
    sink: AuditSink,
    catalog: Catalog,
    run_id: int,
    stream: TextIO,
    full_hash: bool,
) -> LocalReport:
    report = LocalReport(status=RunStatus.OK)
    root = source.path
    pending: list[LocalEntry] = []
    # The fast path compares each file against what the last walk recorded
    # (issue #40). One read before the walk: the batched `observe_local`
    # writes during it must not change what a later file is compared with.
    inventory: dict[str, LocalEntry] = {}
    if not full_hash:
        inventory = {entry.relative_path: entry for entry in catalog.local_inventory_for(source.name)}

    def flush() -> None:
        try:
            if pending:
                catalog.observe_local(run_id, source.name, pending)
        finally:
            pending.clear()

    if not root.is_dir():
        report.status = RunStatus.INCOMPLETE
        report.folders_unreadable += 1
        report.message = f"the source folder is not there, or is not a folder: {root.as_posix()}"
        sink.emit(
            "local.folder_unreadable",
            {"source": source.name, "path": root.as_posix(), "message": report.message},
        )
        return _finish(sink, source, report, stream, catalog, run_id)

    walk_complete = True

    def on_error(exc: OSError) -> None:
        nonlocal walk_complete
        walk_complete = False
        report.folders_unreadable += 1
        sink.emit(
            "local.folder_unreadable",
            {
                "source": source.name,
                "path": Path(getattr(exc, "filename", None) or root).as_posix(),
                "message": exc.strerror or str(exc),
            },
        )

    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=on_error, followlinks=False):
            if stop_requested():
                walk_complete = False
                break
            # Hidden folders are not walked (`.Trash`, `@eaDir`, `.photoslibrary`
            # internals); the sort keeps an interrupted walk and its rerun in
            # the same order.
            dirnames[:] = sorted(d for d in dirnames if not _hidden(d))
            folder = Path(dirpath)
            for name in sorted(filenames):
                if stop_requested():
                    walk_complete = False
                    break
                path = folder / name
                relative = path.relative_to(root).as_posix()
                report.seen += 1
                _visit(
                    path, relative, source=source, staging_dir=staging_dir, sink=sink,
                    catalog=catalog, report=report, pending=pending,
                    inventory=inventory, full_hash=full_hash,
                )
                if len(pending) >= INVENTORY_BATCH:
                    flush()
    except BaseException:
        try:
            flush()
        except Exception:  # noqa: BLE001 - the interruption outranks it
            pass
        raise
    flush()

    if walk_complete and not report.unreadable and not stop_requested():
        # Only a walk that listed every folder and hashed every media file
        # may say a path is gone: a file the walk could not read is still
        # there, and a folder it could not list may hold anything.
        report.gone = catalog.mark_local_gone(run_id, source.name)

    if report.unreadable or report.collisions or report.failed or report.folders_unreadable:
        report.status = RunStatus.INCOMPLETE
        parts = []
        if report.folders_unreadable:
            parts.append(f"{report.folders_unreadable} folder(s) could not be listed")
        if report.unreadable:
            parts.append(f"{report.unreadable} file(s) could not be read")
        if report.collisions:
            parts.append(f"{report.collisions} staged name(s) are taken by a file the catalog does not know")
        if report.failed:
            parts.append(f"{report.failed} cop(ies) could not be written")
        report.message = "; ".join(parts) + ". See local.item records in the audit log, then rerun"
    if stop_requested() and report.status is not RunStatus.INCOMPLETE:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current photo. Sync again to continue."
    return _finish(sink, source, report, stream, catalog, run_id)


def _visit(  # noqa: PLR0913 - the walk's context is flat by nature
    path: Path,
    relative: str,
    *,
    source: LocalSourceRef,
    staging_dir: Path,
    sink: AuditSink,
    catalog: Catalog,
    report: LocalReport,
    pending: list[LocalEntry],
    inventory: dict[str, LocalEntry],
    full_hash: bool,
) -> None:
    """One directory entry: classify, hash, stage, one audit line."""
    fields: dict[str, object] = {"source": source.name, "relative_path": relative}
    if _hidden(path.name):
        report.skipped += 1
        sink.emit("local.item", {**fields, "outcome": OUTCOME_SKIPPED, "reason": SKIP_HIDDEN})
        return
    if path.name.endswith(".partial"):
        report.skipped += 1
        sink.emit("local.item", {**fields, "outcome": OUTCOME_SKIPPED, "reason": SKIP_PARTIAL})
        return
    if path.is_symlink():
        report.skipped += 1
        sink.emit("local.item", {**fields, "outcome": OUTCOME_SKIPPED, "reason": SKIP_SYMLINK})
        return
    if path.suffix.lower() not in MEDIA_SUFFIXES:
        report.skipped += 1
        sink.emit("local.item", {**fields, "outcome": OUTCOME_SKIPPED, "reason": SKIP_NOT_MEDIA})
        return

    try:
        if not path.is_file():
            raise OSError("not a regular file")
        stat = path.stat()
    except (OSError, MemoryError) as exc:
        report.unreadable += 1
        sink.emit(
            "local.item",
            {**fields, "outcome": OUTCOME_UNREADABLE, "reason": "file_unreadable", "message": str(exc)},
        )
        return
    byte_size = int(stat.st_size)
    mtime = datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(timespec="seconds")

    if not full_hash:
        # The fast path (issue #40): a file the last walk recorded with these
        # exact bytes, still the same size and mtime, whose staged copy is
        # still there at the recorded size, is unchanged. Nothing is read.
        entry = inventory.get(relative)
        if _fast_match(entry, byte_size, mtime) and _fast_carry(
            entry, source=source, sink=sink, catalog=catalog, report=report,
            pending=pending, fields=fields,
        ):
            return

    try:
        sha256 = calculate_hash(path)
    except (OSError, MemoryError) as exc:
        report.unreadable += 1
        sink.emit(
            "local.item",
            {**fields, "outcome": OUTCOME_UNREADABLE, "reason": "file_unreadable", "message": str(exc)},
        )
        return
    report.hashed += 1
    pending.append(
        LocalEntry(
            source=source.name,
            relative_path=relative,
            asset_id=sha256,
            byte_size=byte_size,
            mtime=mtime,
            first_seen_run=0,
            last_seen_run=0,
        )
    )
    fields.update({"asset_id": sha256, "sha256": sha256, "byte_size": byte_size})

    copies = catalog.copies_of(sha256)
    duplicate_of = next((c.path for c in copies if c.account != source.name), None)
    restored = False
    destination: Path | None = None
    for copy in copies:
        if copy.account != source.name:
            continue
        # This source already holds these bytes. The copy where the catalog
        # says, intact, is the rerun case; otherwise that row is restored
        # at its own path.
        recorded = Path(copy.path)
        if catalog.is_set_aside(copy):
            # Slice 15: the owner's consolidation moved this copy into the
            # set-aside folder; whether it is still there is his business.
            # It is never re-copied: the folder is his to empty.
            report.already_recorded += 1
            sink.emit(
                "local.item",
                {
                    **fields,
                    "outcome": OUTCOME_ALREADY_RECORDED,
                    "reason": "set_aside",
                    "path": copy.path,
                    "file_id": copy.id,
                    "duplicate_of": duplicate_of,
                    "set_aside": True,
                },
            )
            return
        if _intact(recorded, sha256):
            report.already_recorded += 1
            sink.emit(
                "local.item",
                {
                    **fields,
                    "outcome": OUTCOME_ALREADY_RECORDED,
                    "reason": "hash_match",
                    "path": copy.path,
                    "file_id": copy.id,
                    "duplicate_of": duplicate_of,
                },
            )
            return
        restored = True
        destination = recorded

    if destination is None:
        destination = staging_dir / local_staging_name(path.name, sha256)
        owner = catalog.copy_for_path(destination.as_posix())
        if owner is not None and owner.asset_id != sha256:
            destination = staging_dir / local_staging_name(path.name, sha256, length=16)
            owner = catalog.copy_for_path(destination.as_posix())
        if owner is None and _exists(destination):
            report.collisions += 1
            sink.emit(
                "local.item",
                {
                    **fields,
                    "outcome": OUTCOME_COLLISION,
                    "reason": "destination_collision",
                    "path": destination.as_posix(),
                    "message": "a file the catalog does not know sits at the staged name; not overwritten",
                },
            )
            return

    if restored and _exists(destination) and not _intact(destination, sha256):
        # The row's own path holds something that is not the row's bytes
        # (edited, truncated, replaced). Not overwritten and not stepped
        # around: photoflow does not know which copy is authoritative.
        report.failed += 1
        sink.emit(
            "local.item",
            {
                **fields,
                "outcome": OUTCOME_FAILED,
                "reason": "destination_modified",
                "path": destination.as_posix(),
                "message": (
                    "the staged copy at the recorded path is not the recorded bytes; "
                    "nothing written; run photoflow verify"
                ),
            },
        )
        return

    # Partial, verify, record, rename: the adapter's order. The bytes are
    # proven before a row names them, and the row exists before anything
    # sits at the staged name.
    try:
        partial = _write_partial(path, destination, sha256)
    except _SourceChanged as exc:
        report.unreadable += 1
        sink.emit(
            "local.item",
            {
                **fields,
                "outcome": OUTCOME_UNREADABLE,
                "reason": "source_changed",
                "path": destination.as_posix(),
                "message": str(exc),
            },
        )
        return
    except (_CopyFailed, OSError) as exc:
        report.failed += 1
        sink.emit(
            "local.item",
            {
                **fields,
                "outcome": OUTCOME_FAILED,
                "reason": "copy_failed",
                "path": destination.as_posix(),
                "message": str(exc),
            },
        )
        return
    try:
        catalog.record(
            sha256=sha256,
            path=destination.as_posix(),
            account=source.name,
            asset_id=sha256,
            byte_size=byte_size,
        )
    except CatalogConflict as exc:
        partial.unlink(missing_ok=True)
        report.failed += 1
        sink.emit(
            "local.item",
            {
                **fields,
                "outcome": OUTCOME_FAILED,
                "reason": "catalog_conflict",
                "path": destination.as_posix(),
                "message": str(exc),
            },
        )
        return
    recorded_copy = catalog.copy_for_path(destination.as_posix())
    try:
        _install(partial, destination, sha256)
    except (_CopyFailed, OSError) as exc:
        report.failed += 1
        sink.emit(
            "local.item",
            {
                **fields,
                "outcome": OUTCOME_FAILED,
                "reason": "install_failed",
                "path": destination.as_posix(),
                "file_id": recorded_copy.id if recorded_copy else None,
                "message": f"{exc}; the row is recorded and the next run restores the copy",
            },
        )
        return
    report.staged += 1
    if restored:
        report.restored += 1
    if duplicate_of is not None:
        report.duplicates += 1
    sink.emit(
        "local.item",
        {
            **fields,
            "outcome": OUTCOME_STAGED,
            "reason": "restored" if restored else "new",
            "path": destination.as_posix(),
            "file_id": recorded_copy.id if recorded_copy else None,
            "restored": restored,
            "duplicate_of": duplicate_of,
        },
    )


def _fast_match(entry: LocalEntry | None, byte_size: int, mtime: str) -> bool:
    """Whether the recorded row for this path still describes the file on disk."""
    return (
        entry is not None
        and entry.asset_id
        and entry.byte_size == byte_size
        and entry.mtime == mtime
    )


def _fast_carry(
    entry: LocalEntry,
    *,
    source: LocalSourceRef,
    sink: AuditSink,
    catalog: Catalog,
    report: LocalReport,
    pending: list[LocalEntry],
    fields: dict[str, object],
) -> bool:
    """Finish one file on the fast path. False when the walk must hash it.

    The conditions are the cheap ones, no content read: this source's
    recorded row for these bytes exists, and either the owner's
    consolidation holds the copy (slice 15, the folder is his to empty) or
    a file of the recorded size still sits at the recorded path. A missing
    or resized copy is not proven, so the file is hashed and the ordinary
    staging logic restores it.
    """
    sha256 = entry.asset_id
    copies = catalog.copies_of(sha256)
    own = [copy for copy in copies if copy.account == source.name]
    if not own:
        return False
    copy = own[0]
    duplicate_of = next((c.path for c in copies if c.account != source.name), None)
    if catalog.is_set_aside(copy):
        _carry_unchanged(entry, sink=sink, report=report, pending=pending, fields=fields,
                         path=copy.path, set_aside=True, duplicate_of=duplicate_of)
        return True
    recorded = Path(copy.path)
    try:
        size = recorded.stat().st_size if recorded.is_file() else None
    except OSError:
        size = None
    if size != entry.byte_size:
        return False
    _carry_unchanged(entry, sink=sink, report=report, pending=pending, fields=fields,
                     path=copy.path, set_aside=False, duplicate_of=duplicate_of)
    return True


def _carry_unchanged(
    entry: LocalEntry,
    *,
    sink: AuditSink,
    report: LocalReport,
    pending: list[LocalEntry],
    fields: dict[str, object],
    path: str,
    set_aside: bool,
    duplicate_of: str | None,
) -> None:
    """Count and record one file the fast path proved unchanged."""
    report.unchanged += 1
    # The row is re-observed with the run id so a later complete walk still
    # sees the path present (`mark_local_gone` compares `last_seen_run`).
    pending.append(entry)
    sink.emit(
        "local.item",
        {
            **fields,
            "asset_id": entry.asset_id,
            "sha256": entry.asset_id,
            "byte_size": entry.byte_size,
            "mtime": entry.mtime,
            "outcome": OUTCOME_UNCHANGED,
            "reason": REASON_FAST_UNCHANGED,
            "path": path,
            "set_aside": set_aside,
            "duplicate_of": duplicate_of,
        },
    )


def _write_partial(source: Path, destination: Path, sha256: str) -> Path:
    """Stream `source` to a free `.partial` beside `destination`, hashing on the way, and re-hash it.

    Returns the partial's path. `_SourceChanged` when the bytes read are not
    the hash the walk computed moments ago (the file is being written);
    `_CopyFailed` when the partial cannot be written or does not re-hash.
    Neither leaves a partial behind. Only the timestamps are copied onto
    the partial: the original's mode (a read-only file from a disc or a
    camera tool) must not make a staged copy `place` cannot delete, which
    on Windows is exactly what the read-only attribute would do.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = _free_partial(destination)
    digest = hashlib.sha256()
    try:
        with source.open("rb") as handle, partial.open("wb") as out:
            while True:
                chunk = handle.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise _CopyFailed(f"the staged copy could not be written: {exc}") from exc
    if digest.hexdigest() != sha256:
        partial.unlink(missing_ok=True)
        raise _SourceChanged("the file changed while it was being copied; it is hashed again next run")
    try:
        copied = calculate_hash(partial)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise _CopyFailed(f"the staged copy could not be re-read: {exc}") from exc
    if copied != sha256:
        partial.unlink(missing_ok=True)
        raise _CopyFailed("the staged copy did not re-hash to the source")
    try:
        stat = source.stat()
        os.utime(partial, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    except OSError:
        # Timestamps are a courtesy (`dates` reads mtime as its weakest
        # candidate); the bytes are what is verified.
        pass
    return partial


def _install(partial: Path, destination: Path, sha256: str) -> None:
    """Rename the verified, recorded partial to the staged name.

    A file already at the destination with these exact bytes is a copy an
    earlier attempt installed before it could say so: it stands and the
    partial is dropped. Any other file there is never overwritten.
    """
    if destination.exists():
        if _intact(destination, sha256):
            partial.unlink(missing_ok=True)
            return
        partial.unlink(missing_ok=True)
        raise _CopyFailed(f"a different file already sits at {destination.as_posix()}")
    os.replace(partial, destination)


def _free_partial(destination: Path) -> Path:
    """The `.partial` sibling the bytes stream into: a name nothing occupies (see the adapter)."""
    candidate = destination.with_name(destination.name + ".partial")
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        counter += 1
        candidate = destination.with_name(f"{destination.name}.{counter}.partial")
    return candidate


def local_staging_name(filename: str, sha256: str, *, length: int = 7) -> str:
    """The staged filename: `<stem>-<h7>.<ext>` from the file's own name and hash.

    The same shape as the download's `<name>-<id7>` the documented contract Q3), with
    the hash standing in for the asset id it is. Two different files with
    one name differ in the fragment; a longer fragment is the step-aside
    when even that collides.
    """
    fragment = sha256[:length]
    cleaned = "".join("_" if c in _UNSAFE_CHARS or not c.isprintable() else c for c in filename)
    cleaned = cleaned.strip("._")
    if not cleaned:
        return f"{fragment}.bin"
    stem, dot, suffix = cleaned.rpartition(".")
    if not dot or not stem:
        return f"{cleaned}-{fragment}"
    return f"{stem}-{fragment}.{suffix.lower()}"


def _hidden(name: str) -> bool:
    return name.startswith(".") or name.startswith("@eaDir")


def _intact(path: Path, sha256: str) -> bool:
    try:
        return path.is_file() and calculate_hash(path) == sha256
    except OSError:
        return False


def _exists(path: Path) -> bool:
    try:
        return path.exists() or path.is_symlink()
    except OSError:
        return True


def _finish(
    sink: AuditSink,
    source: LocalSourceRef,
    report: LocalReport,
    stream: TextIO,
    catalog: Catalog,
    run_id: int,
) -> LocalReport:
    counts: Mapping[str, object] = report.counts()
    ledger_status = "stopped" if report.status is RunStatus.STOPPED else (RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE)
    catalog.finish_run(run_id, status=ledger_status, counts={**counts, "run_status": str(report.status)})
    sink.emit(
        "local.finished",
        {"source": source.name, "status": str(report.status), "run_row": run_id, **counts},
    )
    print(summary_line(source.name, report), file=stream)
    if report.message:
        print(report.message, file=stream)
    return report


def summary_line(source: str, report: LocalReport) -> str:
    return (
        f"{source}: import-local {report.status} "
        f"(seen {report.seen}, hashed {report.hashed}, unchanged {report.unchanged}, "
        f"staged {report.staged}, "
        f"already recorded {report.already_recorded}, restored {report.restored}, "
        f"duplicates {report.duplicates}, skipped {report.skipped}, "
        f"unreadable {report.unreadable}, collisions {report.collisions}, "
        f"failed {report.failed}, gone {report.gone})"
    )


# ----------------------------------------------------------------------
# Listings: duplicates and local-only
# ----------------------------------------------------------------------


def list_duplicates(config, *, source_name: str | None, catalog: Catalog, stream: TextIO) -> int:
    """Print every exact-duplicate group, or those involving one source. Returns the group count."""
    if source_name is not None:
        config.source(source_name)
    groups = [
        group
        for group in catalog.duplicate_groups()
        if source_name is None or any(copy.account == source_name for copy in group)
    ]
    for line in format_duplicates(groups, catalog, source_name=source_name):
        print(line, file=stream)
    return len(groups)


def format_duplicates(
    groups: Sequence[Sequence[CopyRecord]], catalog: Catalog, *, source_name: str | None = None
) -> list[str]:
    scope = f" involving {source_name}" if source_name else ""
    lines = [f"== Duplicates{scope}: {len(groups)} group{'s' if len(groups) != 1 else ''} =="]
    if not groups:
        lines.append("  no identical files recorded from more than one source asset")
        return lines
    for number, group in enumerate(groups, start=1):
        sha256 = group[0].sha256
        size = group[0].byte_size
        size_text = f", {size} bytes" if size is not None else ""
        lines.append(f"group {number}: {sha256[:8]} ({len(group)} copies{size_text})")
        for copy in group:
            lines.append(f"  id {copy.id}  {copy.account}/{_short_asset(copy)}  {copy.path}  [{_where(copy, catalog)}]")
            origin = _origin(copy, catalog)
            if origin:
                lines.append(f"      from: {origin}")
    return lines


def list_local_only(config, *, source_name: str, catalog: Catalog, stream: TextIO) -> int:
    """Print what one local source holds that no iCloud account's copy matches. Returns the count."""
    source = config.local_source(source_name)
    rows = catalog.local_only(source.name, config.account_names())
    for line in format_local_only(source.name, rows, catalog):
        print(line, file=stream)
    return len(rows)


def format_local_only(source: str, rows: Sequence[CopyRecord], catalog: Catalog) -> list[str]:
    lines = [
        f"== Local only: {source} ({len(rows)} file{'s' if len(rows) != 1 else ''} "
        f"not in any iCloud account) =="
    ]
    if not rows:
        lines.append("  every file of this source is also held by an iCloud account")
        return lines
    for copy in rows:
        origin = _origin(copy, catalog) or copy.path
        size = f"  {copy.byte_size} bytes" if copy.byte_size is not None else ""
        lines.append(f"  id {copy.id}  {origin}{size}  [{_where(copy, catalog)}]")
    return lines


def _short_asset(copy: CopyRecord) -> str:
    asset = copy.asset_id
    return asset[:8] if len(asset) == 64 and all(c in "0123456789abcdef" for c in asset) else asset


def _where(copy: CopyRecord, catalog: Catalog) -> str:
    if catalog.is_placed(copy):
        return "in library"
    mark = catalog.current_duplicate_for(copy)
    if mark is not None:
        return f"duplicate of id {mark.duplicate_of}"
    review = catalog.current_review_for(copy)
    if review is not None and not review.resolved:
        return "held for review"
    return "staged"


def _origin(copy: CopyRecord, catalog: Catalog) -> str | None:
    """The source folder path a local file was last seen at, or None for an iCloud file."""
    entries = catalog.local_paths_for_asset(copy.account, copy.asset_id)
    if not entries:
        return None
    entry = entries[0]
    return entry.relative_path if entry.gone_at is None else f"{entry.relative_path} (no longer there)"
