"""Verify and repair the staging tree (roadmap slice 3, Milestone 1).

The catalog says what was staged and what its bytes were. Nothing before
this checked that the files on disk still agree. `run_verify` walks every
catalog row for one account, re-hashes the file at its recorded path, and
classifies it as one of the four `VerifyClass` members:

* `ok`: the file is there and hashes to what the row recorded.
* `missing`: nothing is at the recorded path.
* `modified`: something is there, and it either hashes differently or could
  not be read at all. The reason distinguishes the two.
* `unrecorded`: a file sits in this account's staging folder and no row in
  the catalog, for any account, describes it.

Every item gets one `verify.item` audit record with its class and reason,
both from the closed vocabularies in `icloud/reasons.py`.

Without `--repair` nothing on disk changes and nothing talks to iCloud. With
it, missing and modified files whose source asset the iCloud inventory still
lists are re-staged through the adapter's own download path, so the repair
has exactly the same guarantees as an import: `.partial` sibling, streamed
hash, size check, catalog row written before the file is installed. A
modified file is never overwritten in place. It is moved aside first, by
copy-verify-delete, into `<staging root>/quarantine/<account>/` under its
own name, and only then is the fresh copy staged. Unrecorded files are
reported and never touched.

The run is recorded in `runs` with kind `verify`. It is resumable in the
only sense that matters: an interruption anywhere leaves the catalog
consistent (a row is written before its file is installed, and a quarantine
move completes or does not), and a rerun walks from the first row again.
Rows already repaired verify as `ok`, so no repair is done twice.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_VERIFY,
    RUN_STOPPED,
    Catalog,
    CopyRecord,
    VerifyResultRow,
    calculate_hash,
    move_with_verify,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.adapter import AccountRef, AssetSource, DownloadOutcome, ICloudAdapter
from photoflow.icloud.ports import AuditSink
from photoflow.icloud.reasons import (
    Reason,
    VerifyClass,
    exception_family,
    message_for,
    reason_for_exception,
)
from photoflow.icloud.records import AssetObservation, project_asset
from photoflow.stop import stop_requested

__all__ = [
    "QUARANTINE_DIR",
    "VERIFY_SCOPE",
    "VerifyReport",
    "next_pending",
    "pending",
    "run_verify",
    "verify_page",
]

#: The `runs.period` text for a verify. A verify has no date range: its scope
#: is every row the catalog holds for the account.
VERIFY_SCOPE = "all recorded files"

#: The folder inside the staging root where a modified copy is moved aside.
#: Inside the staging root so it is on the same volume as the files it
#: holds, and outside every account's own folder so the unrecorded scan does
#: not report the copies photoflow itself put there.
QUARANTINE_DIR = "quarantine"


@dataclass
class VerifyReport:
    """The numeric outcome of one verify, as `verify.finished` and the run row carry it."""

    status: RunStatus
    repair: bool = False
    #: Catalog rows walked.
    checked: int = 0
    ok: int = 0
    missing: int = 0
    modified: int = 0
    unrecorded: int = 0
    #: Damaged rows whose file was re-staged and re-hashed clean this run.
    repaired: int = 0
    #: Modified copies moved aside into the quarantine folder this run.
    quarantined: int = 0
    #: Damaged rows with nothing to re-stage from: the source asset is not in
    #: the inventory, or the repair walk ran to its end without showing it.
    unrepairable: int = 0
    #: Damaged rows whose repair was attempted and did not leave a clean file.
    repair_failed: int = 0
    #: Folders inside the staging tree that could not be listed, so the
    #: files under them were not checked for catalog rows.
    unscanned: int = 0
    #: The repair walk did not reach its natural end (provider failure).
    walk_incomplete: bool = False
    #: A stop request (Stop, or the window closing) ended the run between files.
    #: Nothing is recorded for a run cut short, so what it saw is not a result.
    stopped: bool = False
    message: str = ""
    #: Slice 15: rows a consolidation moved into the set-aside folder,
    #: left to the owner (the folder is his to empty) and not checked.
    set_aside: int = 0

    @property
    def damaged(self) -> int:
        return self.missing + self.modified

    @property
    def outstanding(self) -> int:
        """Damaged rows still damaged when the run ended."""
        return max(0, self.damaged - self.repaired)

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "repair": self.repair,
            "checked": self.checked,
            "ok": self.ok,
            "missing": self.missing,
            "modified": self.modified,
            "unrecorded": self.unrecorded,
            "unscanned": self.unscanned,
            "repaired": self.repaired,
            "quarantined": self.quarantined,
            "unrepairable": self.unrepairable,
            "repair_failed": self.repair_failed,
            "outstanding": self.outstanding,
            "set_aside": self.set_aside,
        }


def run_verify(
    config,
    *,
    account_name: str,
    repair: bool,
    sink: AuditSink,
    catalog: Catalog,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    code_prompt: Callable[[], str | None] | None = None,
    stream: TextIO,
) -> VerifyReport:
    """Verify one account's recorded files, repairing them if asked.

    `config` is `photoflow.cli.Config`; typed loosely so this module does not
    import the CLI it is called from. The caller resolves `password_provider`
    and `code_prompt` the way it does for an import (environment or console,
    a human for the code or nobody); with neither, a trusted saved session
    still signs in and anything more stops safely as `auth_required`. Both
    are only consulted when `repair` is set and something is repairable.

    The run row is opened before the walk and closed from the actual
    outcome, or as interrupted or failed if the process escapes, the same
    contract `cli.run_download` keeps.
    """
    # A local folder source (slice 6) is verified by the same walk; only the
    # repair needs the account's session, and a local row is never
    # repairable from iCloud (`inventory_present` is false for it).
    source = config.source(account_name)
    account = config.account(account_name) if source.kind == "icloud" else source
    run_id = catalog.start_run(account=account.name, period=VERIFY_SCOPE, kind=RUN_KIND_VERIFY)
    sink.emit(
        "verify.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "repair": repair,
            "run_row": run_id,
        },
    )
    try:
        return _run_verify(
            config,
            account=account,
            repair=repair,
            sink=sink,
            catalog=catalog,
            run_id=run_id,
            open_source=open_source,
            password_provider=password_provider,
            code_prompt=code_prompt,
            stream=stream,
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


def _run_verify(
    config,
    *,
    account: AccountRef,
    repair: bool,
    sink: AuditSink,
    catalog: Catalog,
    run_id: int,
    open_source: Callable[..., AssetSource] | None,
    password_provider: Callable[[], str | None] | None,
    code_prompt: Callable[[], str | None] | None,
    stream: TextIO,
) -> VerifyReport:
    report = VerifyReport(status=RunStatus.OK, repair=repair)
    staging_dir: Path = config.staging_root / account.name

    # Pass one: every row, in id order. The classification is made against
    # the file as it is now, never against size or mtime.
    damaged: dict[str, list[CopyRecord]] = {}
    results: list[VerifyResultRow] = []
    for copy in catalog.copies_for_account(account.name):
        if stop_requested():
            report.stopped = True
            break
        if catalog.is_set_aside(copy):
            # Slice 15: a copy the owner's consolidation set aside is in his
            # folder now, which he may empty at any time. It is neither
            # damage nor repairable: not checked, never re-staged, counted
            # on its own so the run row says it was left alone.
            report.set_aside += 1
            sink.emit(
                "verify.set_aside",
                {
                    "account": account.name,
                    "asset_id": copy.asset_id,
                    "role": copy.role,
                    "file_id": copy.id,
                    "path": copy.path,
                    "message": "set aside by a consolidation; left to the owner, not checked",
                },
            )
            continue
        report.checked += 1
        verify_class, reason, actual = classify(copy)
        _emit_item(sink, account.name, copy, verify_class, reason, actual)
        if copy.id is not None:
            results.append(
                VerifyResultRow(
                    file_id=copy.id, sha256=copy.sha256, verify_class=str(verify_class), reason=str(reason), run_id=run_id
                )
            )
        if verify_class is VerifyClass.OK:
            report.ok += 1
        elif verify_class is VerifyClass.MISSING:
            report.missing += 1
            damaged.setdefault(copy.asset_id, []).append(copy)
        else:
            report.modified += 1
            damaged.setdefault(copy.asset_id, []).append(copy)
    # The same facts the audit lines carry, in the catalog for the Browser's
    # filters and the inspector (slice 10). Written once the walk reached
    # its end, in one transaction: a walk cut short records nothing and
    # the run row says it was cut short.
    if not report.stopped:
        catalog.record_verify_results(results)

    # Pass two: the staging folder against every recorded path. Reported,
    # never moved and never deleted: a file no row vouches for is a question
    # for a person, not for photoflow.
    recorded = catalog.recorded_paths() if not report.stopped else set()
    for path in [] if report.stopped else _files_under(
        staging_dir, lambda folder, exc: _emit_unscanned(sink, account.name, report, folder, exc)
    ):
        if stop_requested():
            report.stopped = True
            break
        if path.as_posix() in recorded:
            continue
        report.unrecorded += 1
        sink.emit(
            "verify.item",
            {
                "account": account.name,
                "class": str(VerifyClass.UNRECORDED),
                "reason": str(Reason.NO_CATALOG_ROW),
                "path": path.as_posix(),
                "message": message_for(Reason.NO_CATALOG_ROW),
            },
        )

    if repair and damaged and not report.stopped:
        _repair(
            config,
            account=account,
            damaged=damaged,
            sink=sink,
            catalog=catalog,
            report=report,
            open_source=open_source,
            password_provider=password_provider,
            code_prompt=code_prompt,
            run_id=run_id,
        )

    if report.stopped and report.status is RunStatus.OK:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current file. Run it again to check the rest."
    if report.status is RunStatus.OK:
        if report.outstanding or report.walk_incomplete or report.unscanned:
            report.status = RunStatus.INCOMPLETE
        if report.outstanding and not report.walk_incomplete:
            report.message = _outstanding_message(account.name, report)
        if report.unscanned:
            # Said last so it is the line under the summary: a tree only
            # partly inspected is not a tree proved whole, whatever the rows
            # that were reached said.
            report.message = (report.message + "\n" if report.message else "") + (
                f"{report.unscanned} folder(s) in the staging tree could not be listed, "
                "so the unrecorded-file scan is incomplete."
            )
    return _finish(sink, account.name, report, stream, catalog, run_id)


# ----------------------------------------------------------------------
# The background preparation's side the documented contract
# ----------------------------------------------------------------------


def pending(catalog: Catalog, accounts, *, checked_before: str) -> int:
    """How many files of these sources are due a check: never checked, or last checked before `checked_before`."""
    return catalog.verify_due_count(accounts, checked_before=checked_before)


def next_pending(catalog: Catalog, accounts, *, checked_before: str, limit: int) -> list[CopyRecord]:
    """The files `pending` counts, the never checked first, then the longest unchecked."""
    return catalog.verify_due_page(accounts, checked_before=checked_before, limit=limit)


def verify_page(
    copies,
    *,
    catalog: Catalog,
    sink: AuditSink,
    run_id: int,
    report: VerifyReport,
    moving: Callable[[], bool] = lambda: False,
) -> tuple[list[int], bool]:
    """Re-hash these files and record what was found, in one transaction. `(ids left to the owner, stopped)`.

    The same per-file check as the whole-source walk, a few files at a
    time, read only: nothing is repaired, moved or re-staged, and the
    staging folder is not scanned for unrecorded files (that stays with
    the full check). A copy the owner's consolidation set aside is left
    alone and comes back in the list. `moving` says a job that moves
    photos has started: the page ends there, and a file found damaged
    while one was running is not recorded, because a file being filed is
    not a file that has gone missing.
    """
    results: list[VerifyResultRow] = []
    left: list[int] = []
    stopped = False
    for copy in copies:
        if copy.id is None:
            continue
        if stop_requested() or moving():
            stopped = True
            break
        if catalog.is_set_aside(copy):
            report.set_aside += 1
            left.append(copy.id)
            sink.emit(
                "verify.set_aside",
                {
                    "account": copy.account,
                    "asset_id": copy.asset_id,
                    "role": copy.role,
                    "file_id": copy.id,
                    "path": copy.path,
                    "message": "set aside by a consolidation; left to the owner, not checked",
                },
            )
            continue
        verify_class, reason, actual = classify(copy)
        if verify_class is not VerifyClass.OK and (moving() or catalog.copy_by_id(copy.id) != copy):
            # The row moved or changed while it was being read, or a job
            # that moves photos began: the file is on its way somewhere,
            # so nothing is said about it now. It stays due.
            stopped = True
            break
        report.checked += 1
        _emit_item(sink, copy.account, copy, verify_class, reason, actual)
        # Damage an earlier check already found keeps the run it was found
        # by, so the full check's own count and this one's never both count
        # the same file (`Catalog.verify_findings_by`).
        earlier = catalog.verify_result_for(copy.id) if verify_class is not VerifyClass.OK else None
        known = earlier is not None and earlier.sha256 == copy.sha256 and earlier.verify_class == str(verify_class)
        results.append(
            VerifyResultRow(
                file_id=copy.id, sha256=copy.sha256, verify_class=str(verify_class), reason=str(reason),
                run_id=earlier.run_id if known else run_id,
            )
        )
        if verify_class is VerifyClass.OK:
            report.ok += 1
        elif verify_class is VerifyClass.MISSING:
            report.missing += 1
        else:
            report.modified += 1
    catalog.record_verify_results(results)
    return left, stopped


# ----------------------------------------------------------------------
# Classification
# ----------------------------------------------------------------------


def classify(copy: CopyRecord) -> tuple[VerifyClass, Reason, str | None]:
    """One row against the disk: its class, the reason, and the hash found.

    A directory or anything else that is not a regular file at the path is
    `modified` with `file_unreadable`: something is there and it is not the
    file the row describes. `missing` is reserved for nothing at all.
    """
    path = Path(copy.path)
    try:
        exists = path.exists()
    except OSError:
        return VerifyClass.MODIFIED, Reason.FILE_UNREADABLE, None
    if not exists:
        return VerifyClass.MISSING, Reason.FILE_MISSING, None
    try:
        if not path.is_file():
            return VerifyClass.MODIFIED, Reason.FILE_UNREADABLE, None
        actual = calculate_hash(path)
    except OSError:
        return VerifyClass.MODIFIED, Reason.FILE_UNREADABLE, None
    if actual == copy.sha256:
        return VerifyClass.OK, Reason.HASH_MATCH, actual
    return VerifyClass.MODIFIED, Reason.HASH_MISMATCH, actual


def _emit_item(
    sink: AuditSink,
    account: str,
    copy: CopyRecord,
    verify_class: VerifyClass,
    reason: Reason,
    actual: str | None,
) -> None:
    fields: dict[str, object] = {
        "account": account,
        "class": str(verify_class),
        "reason": str(reason),
        "asset_id": copy.asset_id,
        "role": copy.role,
        "file_id": copy.id,
        "path": copy.path,
        "recorded_sha256": copy.sha256,
        "recorded_byte_size": copy.byte_size,
    }
    if actual is not None:
        fields["actual_sha256"] = actual
    if verify_class is not VerifyClass.OK:
        fields["message"] = message_for(reason)
    sink.emit("verify.item", fields)


def _files_under(root: Path, on_error: Callable[[Path, OSError], None]) -> list[Path]:
    """Every regular file under `root`, sorted. Nothing if there is no folder.

    `os.walk` rather than `Path.rglob`: `rglob` swallows a folder it cannot
    list, which would let an unreadable subtree vanish from the scan and the
    run still say the tree was inspected. Every folder that cannot be
    listed, the root included, goes to `on_error` instead. An entry whose
    type cannot be determined (a dangling link, a permission wall on the
    entry itself) is treated as a file and reported, never skipped: the
    scan errs on the side of a line in the audit.
    """
    found: list[Path] = []
    try:
        if not root.exists():
            return []
    except OSError as exc:
        on_error(root, exc)
        return []
    for dirpath, _dirnames, filenames in os.walk(root, onerror=lambda exc: on_error(Path(exc.filename or root), exc)):
        folder = Path(dirpath)
        for name in filenames:
            path = folder / name
            try:
                if path.is_dir():
                    continue
            except OSError:
                pass
            found.append(path)
    return sorted(found)


def _emit_unscanned(sink: AuditSink, account: str, report: VerifyReport, folder: Path, exc: OSError) -> None:
    report.unscanned += 1
    sink.emit(
        "verify.scan_failed",
        {
            "account": account,
            "reason": str(Reason.FOLDER_UNREADABLE),
            "path": folder.as_posix(),
            "exception_family": exception_family(exc),
            "message": message_for(Reason.FOLDER_UNREADABLE),
        },
    )


# ----------------------------------------------------------------------
# Repair
# ----------------------------------------------------------------------


def _repair(
    config,
    *,
    account: AccountRef,
    damaged: dict[str, list[CopyRecord]],
    sink: AuditSink,
    catalog: Catalog,
    report: VerifyReport,
    open_source: Callable[..., AssetSource] | None,
    password_provider: Callable[[], str | None] | None,
    code_prompt: Callable[[], str | None] | None,
    run_id: int = 0,
) -> None:
    """Re-stage what can be re-staged, through the adapter's download path.

    The inventory decides what is attempted before iCloud is contacted at
    all: a damaged row whose source asset no walk has seen, or a complete
    walk no longer shows, has nothing to be re-staged from and is reported as
    such without a sign-in. Only when something is repairable does this
    authenticate and walk the library, downloading each candidate at the
    moment the walk reaches it (the same selection-time fetch the import
    uses, for the same expired-link reason), and stopping once every
    candidate has been seen.
    """
    candidates: dict[str, list[CopyRecord]] = {}
    for asset_id, rows in damaged.items():
        if catalog.inventory_present(account.name, asset_id):
            candidates[asset_id] = rows
            continue
        report.unrepairable += len(rows)
        for row in rows:
            _emit_repair(sink, account.name, row, "verify.repair_skipped", Reason.SOURCE_NOT_IN_INVENTORY)
    if not candidates:
        return

    adapter = ICloudAdapter(account, sink)
    auth = adapter.authenticate(
        password_provider=password_provider if password_provider is not None else _no_password,
        code_prompt=code_prompt,
        open_source=open_source,
    )
    if not auth.ok or auth.source is None:
        report.status = RunStatus.AUTH_REQUIRED
        report.message = auth.message
        return
    source = auth.source

    remaining = dict(candidates)
    try:
        for master_record, asset_record in source.iter_records():
            if not remaining:
                break
            if stop_requested():
                # Between assets: each repair so far landed whole and was
                # re-verified. What was not reached is still damaged, and the
                # walk did not end, so nothing is called unrepairable.
                report.stopped = True
                return
            observation = project_asset(master_record, asset_record)
            rows = remaining.pop(observation.asset_id, None)
            if rows is None:
                continue
            _repair_asset(
                config,
                account=account,
                rows=rows,
                observation=observation,
                adapter=adapter,
                source=source,
                sink=sink,
                catalog=catalog,
                report=report,
                run_id=run_id,
            )
    except Exception as exc:
        # The provider stopped answering part way. What was repaired before
        # this point is repaired (each row was re-verified as it landed);
        # what was not reached is still damaged and says so in the counts.
        reason = reason_for_exception(exc)
        report.walk_incomplete = True
        report.message = message_for(reason)
        sink.emit(
            "verify.repair_incomplete",
            {
                "account": account.name,
                "reason": str(reason),
                "message": message_for(reason),
                "exception_family": exception_family(exc),
                "not_reached": sum(len(rows) for rows in remaining.values()),
            },
        )
        return

    for rows in remaining.values():
        # The walk ran to its end and never showed these. The inventory said
        # iCloud held them; the library has moved on since that walk.
        report.unrepairable += len(rows)
        for row in rows:
            _emit_repair(sink, account.name, row, "verify.repair_skipped", Reason.SOURCE_NOT_OBSERVED)


def _repair_asset(
    config,
    *,
    account: AccountRef,
    rows: list[CopyRecord],
    observation: AssetObservation,
    adapter: ICloudAdapter,
    source: AssetSource,
    sink: AuditSink,
    catalog: Catalog,
    report: VerifyReport,
    run_id: int = 0,
) -> None:
    """Quarantine this asset's modified copies, then re-stage through `download`.

    `ICloudAdapter.download` already does the right thing for a row whose
    file is gone: it recognises the row as this asset's own, stages the bytes
    under the same identity, and reports the file as restored. It refuses,
    correctly, to touch a file that is present and modified. So the modified
    copy is moved aside first, which turns the modified case into the missing
    case the download path already repairs. Success is decided afterwards by
    re-classifying the asset's rows, not by reading the download outcome.
    """
    if not observation.is_downloadable:
        report.repair_failed += len(rows)
        for row in rows:
            _emit_repair(sink, account.name, row, "verify.repair_failed", Reason.NO_ORIGINAL_VERSION)
        return

    for row in rows:
        path = Path(row.path)
        if not path.exists():
            continue
        try:
            quarantine_path = _quarantine_destination(config.staging_root, account.name, path)
            move_with_verify(path, quarantine_path)
        except (OSError, ValueError) as exc:
            # The copy, its hash check, or the delete of the original failed
            # (a sync client or a scanner holding the file open is the
            # Windows shape of this). The modified copy is still in place, so
            # nothing is staged over it; the next run retries from here, and
            # a copy that already landed in quarantine is reused, not
            # duplicated.
            report.repair_failed += len(rows)
            for failed in rows:
                _emit_repair(
                    sink, account.name, failed, "verify.repair_failed", Reason.QUARANTINE_FAILED, exc=exc
                )
            return
        report.quarantined += 1
        sink.emit(
            "verify.quarantined",
            {
                "account": account.name,
                "reason": str(Reason.QUARANTINED),
                "asset_id": row.asset_id,
                "role": row.role,
                "path": row.path,
                "quarantine_path": quarantine_path.as_posix(),
                "message": message_for(Reason.QUARANTINED),
            },
        )

    # One download per damaged still, pointed at that row's own path. The
    # recorded path rather than a freshly computed staging name, because the
    # owner's tree was staged by several versions of this tool and the
    # catalog row is the authority on where this asset's file lives. Several
    # damaged rows of one role each get their own pass: the download path
    # repairs the row at the path it is pointed at, so pointing it at the
    # first intact row would skip every other.
    still_for_row = _still_destinations(config, account, rows, observation, catalog)
    outcomes: dict[Path, DownloadOutcome] = {}
    for destination in dict.fromkeys(still_for_row.values()):
        outcomes[destination] = adapter.download(source, observation, destination, catalog)

    # The row is what was promised; the file is what is there. Re-hash the
    # rows that were damaged, found again by id: `record` may have moved a
    # row's path or hash, and an asset can hold several rows of one role
    # (two versions of this tool staging the same asset under two names), so
    # neither path nor role identifies the row that was broken.
    current_by_id = {c.id: c for c in catalog.copies_for_source(account.name, observation.asset_id)}
    results: list[VerifyResultRow] = []
    for row in rows:
        current = current_by_id.get(row.id, row)
        verify_class, reason, actual = classify(current)
        if verify_class is VerifyClass.OK:
            report.repaired += 1
            _emit_repair(sink, account.name, current, "verify.repaired", Reason.REPAIRED, sha256=actual)
            if current.id is not None:
                results.append(
                    VerifyResultRow(
                        file_id=current.id, sha256=current.sha256, verify_class=str(VerifyClass.OK),
                        reason=str(Reason.REPAIRED), run_id=run_id,
                    )
                )
            continue
        report.repair_failed += 1
        outcome = outcomes[still_for_row[row.id]]
        attempt = outcome if current.role == "original" else outcome.complement
        failure = attempt.reason if attempt is not None else Reason.INTERNAL_ERROR
        _emit_repair(sink, account.name, current, "verify.repair_failed", failure)
    # The repaired rows' last word is now `ok` (slice 10); a row still
    # damaged keeps the walk's class.
    catalog.record_verify_results(results)


def _still_destinations(
    config, account: AccountRef, rows: list[CopyRecord], observation: AssetObservation, catalog: Catalog
) -> dict[int | None, Path]:
    """The still path `download` is pointed at for each damaged row, by row id.

    A damaged still is its own destination. A damaged video half goes
    through the still it sits beside (the download path stages the
    complement next to the still, under the still's stem): the asset's
    recorded still whose stem the complement shares, else any recorded
    still, else the staging name a fresh import would compute. The last case
    is an asset with only a complement row, which has no recorded still path
    to point at.
    """
    stills = [Path(c.path) for c in catalog.copies_for_source(account.name, observation.asset_id) if c.role == "original"]
    destinations: dict[int | None, Path] = {}
    for row in rows:
        path = Path(row.path)
        if row.role == "original":
            destinations[row.id] = path
            continue
        beside = [still for still in stills if still.with_suffix(path.suffix) == path]
        if beside:
            destinations[row.id] = beside[0]
        elif stills:
            destinations[row.id] = stills[0]
        else:
            # Imported here rather than at module scope because `cli`
            # imports this module.
            from photoflow.cli import staging_name  # noqa: PLC0415

            destinations[row.id] = config.staging_root / account.name / staging_name(observation)
    return destinations


def _quarantine_destination(staging_root: Path, account: str, path: Path) -> Path:
    """`<staging root>/quarantine/<account>/<original name>`, never another file's name.

    A name already taken by *these same bytes* is reused: that is a copy an
    earlier run made before its delete of the original failed, and
    `move_with_verify` finishes that move rather than making a second copy.
    A name taken by different bytes (the same file damaged twice, across two
    runs) gets a numbered sibling. Nothing in quarantine is ever overwritten.
    """
    folder = staging_root / QUARANTINE_DIR / account
    source_hash = calculate_hash(path)
    candidate = folder / path.name
    counter = 1
    while candidate.exists():
        try:
            if candidate.is_file() and calculate_hash(candidate) == source_hash:
                return candidate
        except OSError:
            pass
        counter += 1
        candidate = folder / f"{path.stem}-{counter}{path.suffix}"
    return candidate


def _emit_repair(
    sink: AuditSink,
    account: str,
    row: CopyRecord,
    event: str,
    reason: Reason,
    *,
    sha256: str | None = None,
    exc: BaseException | None = None,
) -> None:
    fields: dict[str, object] = {
        "account": account,
        "reason": str(reason),
        "asset_id": row.asset_id,
        "role": row.role,
        "file_id": row.id,
        "path": row.path,
        "message": message_for(reason),
    }
    if sha256 is not None:
        fields["sha256"] = sha256
    if exc is not None:
        fields["exception_family"] = exception_family(exc)
    sink.emit(event, fields)


def _no_password() -> str | None:
    """The provider used when the caller supplied none: a saved session or nothing."""
    return None


# ----------------------------------------------------------------------
# Finish
# ----------------------------------------------------------------------


def _outstanding_message(account: str, report: VerifyReport) -> str:
    if not report.repair:
        return (
            f"{report.outstanding} recorded file(s) are missing or modified. "
            f"Run: photoflow verify --account {account} --repair"
        )
    return (
        f"{report.outstanding} recorded file(s) are still missing or modified after repair "
        f"({report.unrepairable} with no source to re-stage from, "
        f"{report.repair_failed} whose repair did not land)."
    )


def _ledger_status(report: VerifyReport) -> str:
    """`complete` only when every row verified clean by the end of the run."""
    if report.status is RunStatus.AUTH_REQUIRED:
        return RUN_FAILED
    if report.status is RunStatus.STOPPED:
        return RUN_STOPPED
    if report.status is RunStatus.OK:
        return RUN_COMPLETE
    return RUN_INCOMPLETE


def _finish(
    sink: AuditSink,
    account: str,
    report: VerifyReport,
    stream: TextIO,
    catalog: Catalog,
    run_id: int,
) -> VerifyReport:
    catalog.finish_run(
        run_id,
        status=_ledger_status(report),
        counts={
            **report.counts(),
            "run_status": str(report.status),
            "message": report.message,
            # A verify cut short shows neither repair nor clean files, so readers
            # treat the row like an interrupted one (`run_was_interrupted`).
            **({"interrupted": True} if report.status is RunStatus.STOPPED else {}),
        },
    )
    sink.emit(
        "verify.finished",
        {
            "account": account,
            "status": str(report.status),
            "exit_code": int(report.exit_code),
            **report.counts(),
            "message": report.message,
        },
    )
    print(summary_line(account, report), file=stream)
    if report.message:
        print(report.message, file=stream)
    return report


def summary_line(account: str, report: VerifyReport) -> str:
    return (
        f"{account}: verify {report.status} "
        f"(checked {report.checked}, ok {report.ok}, missing {report.missing}, "
        f"modified {report.modified}, unrecorded {report.unrecorded}, "
        f"unscanned {report.unscanned}, "
        f"repaired {report.repaired}, quarantined {report.quarantined}, "
        f"unrepairable {report.unrepairable}, repair failed {report.repair_failed})"
    )
