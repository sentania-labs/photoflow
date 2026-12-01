"""What the catalog says about one account: the `status` command's one query.

Spec sections 3.1, 3.2 and 8 want "last successful scan", "import history",
"incomplete previous imports" and "present in iCloud but not yet imported"
answerable without reading the JSONL audit log. This module is that answer,
shared by `photoflow status` and the GUI's Accounts tab so the two surfaces
cannot disagree: both render the same `AccountStatus` from the same catalog
queries.

Times are stored in the catalog as UTC. They are shown in the configured
period timezone, because that is the clock the owner reads.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from photoflow.catalog import (
    RUN_KIND_LOCAL,
    RUN_KIND_PLACE,
    RUN_KIND_SYNC,
    RUN_KIND_VERIFY,
    SYNC_ACCOUNT,
    Catalog,
    DateTotals,
    InventoryTotals,
    LocalTotals,
    PlacementTotals,
    RunRecord,
)

__all__ = [
    "AccountStatus",
    "SyncStatus",
    "account_status",
    "format_dates",
    "format_last_run",
    "format_last_verify",
    "format_library",
    "format_local",
    "format_status",
    "format_sync",
    "local_source_status",
    "sync_status",
]

#: The counts a run row carries that are worth a line of status output, in
#: display order. Anything else in `counts_json` stays in the catalog.
_SHOWN_COUNTS = (
    "observed",
    "in_period",
    "downloaded",
    "skipped",
    "duplicates",
    "restored",
    "collisions",
    "failed",
    "undated",
)

#: The local import counts shown on the status line, in display order.
_SHOWN_LOCAL_COUNTS = (
    "seen",
    "hashed",
    "unchanged",
    "staged",
    "already_recorded",
    "restored",
    "duplicates",
    "skipped",
    "unreadable",
    "failed",
    "gone",
)

#: The verify counts shown on the status line, in display order.
_SHOWN_VERIFY_COUNTS = (
    "checked",
    "ok",
    "missing",
    "modified",
    "unrecorded",
    "repaired",
    "quarantined",
    "unscanned",
)


@dataclass(frozen=True)
class AccountStatus:
    account: str
    last_successful: RunRecord | None
    last_run: RunRecord | None
    unfinished_runs: int
    inventory: InventoryTotals
    timezone: str
    #: The newest verify run of any outcome, or None if the account was never verified.
    last_verify: RunRecord | None = None
    #: Date decisions by confidence (slice 4). None only for a status built
    #: without them, which the catalog query never does.
    dates: DateTotals | None = None
    #: Placed, held for review and pending counts (slice 5), and the newest
    #: place run of any outcome.
    library: PlacementTotals | None = None
    last_place: RunRecord | None = None
    #: Set for a local folder source (slice 6) in place of the iCloud
    #: inventory: what the folder holds, what is staged, what no iCloud
    #: account has. `last_successful` and `last_run` are then the local
    #: imports, not downloads.
    local: LocalTotals | None = None


def local_source_status(
    catalog: Catalog, source: str, *, timezone: str, icloud_accounts: Sequence[str]
) -> AccountStatus:
    """Read everything the status surfaces show for one local source."""
    return AccountStatus(
        account=source,
        last_successful=catalog.last_successful_run(source, RUN_KIND_LOCAL),
        last_run=catalog.last_run(source, RUN_KIND_LOCAL),
        unfinished_runs=catalog.unfinished_runs(source, RUN_KIND_LOCAL),
        inventory=InventoryTotals(observed=0, imported=0, not_imported=0, gone=0),
        timezone=timezone,
        last_verify=catalog.last_run(source, RUN_KIND_VERIFY),
        dates=catalog.date_totals(source),
        library=catalog.placement_totals(source),
        last_place=catalog.last_run(source, RUN_KIND_PLACE),
        local=catalog.local_totals(source, icloud_accounts),
    )


def account_status(catalog: Catalog, account: str, *, timezone: str) -> AccountStatus:
    """Read everything the status surfaces show, in one place."""
    return AccountStatus(
        account=account,
        last_successful=catalog.last_successful_run(account),
        last_run=catalog.last_run(account),
        unfinished_runs=catalog.unfinished_runs(account),
        inventory=catalog.inventory_totals(account),
        timezone=timezone,
        last_verify=catalog.last_run(account, RUN_KIND_VERIFY),
        dates=catalog.date_totals(account),
        library=catalog.placement_totals(account),
        last_place=catalog.last_run(account, RUN_KIND_PLACE),
    )


def format_last_run(status: AccountStatus) -> str:
    """One line: the last successful run and its counts. The GUI's line."""
    run = status.last_successful
    what = "import" if status.local is not None else "run"
    if run is None:
        return f"{status.account}: no successful {what} recorded"
    when = _local(run.finished_at or run.started_at, status.timezone)
    shown = _SHOWN_LOCAL_COUNTS if status.local is not None else _SHOWN_COUNTS
    counts = ", ".join(
        f"{name.replace('_', ' ')} {run.counts[name]}" for name in shown if name in run.counts
    )
    return f"{status.account}: last successful {what} {when} ({run.period}): {counts}"


def format_status(status: AccountStatus) -> list[str]:
    """The `photoflow status` output, one entry per line."""
    lines = [format_last_run(status)]
    last = status.last_run
    if last is not None and (status.last_successful is None or last.id != status.last_successful.id):
        when = _local(last.finished_at or last.started_at, status.timezone)
        outcome = last.status if last.finished else "did not finish"
        lines.append(f"{status.account}: last run {when} ({last.period}): {outcome}")
    if status.unfinished_runs:
        lines.append(
            f"{status.account}: {status.unfinished_runs} run(s) never finished "
            "(interrupted, or still running)"
        )
    if status.local is not None:
        lines.append(format_local(status))
    else:
        inv = status.inventory
        lines.append(
            f"{status.account}: iCloud inventory: observed {inv.observed}, "
            f"imported {inv.imported}, not yet imported {inv.not_imported}, "
            f"no longer present {inv.gone}"
        )
    lines.append(format_last_verify(status))
    lines.append(format_dates(status))
    lines.append(format_library(status))
    return lines


def format_local(status: AccountStatus) -> str:
    """One line: what the local folder holds against the catalog.

    `local only` is the count `photoflow local-only` lists (no iCloud
    account holds the bytes); `shared with another source` the files some
    other source, iCloud or local, also holds, which `photoflow duplicates`
    groups.
    """
    totals = status.local
    if totals is None:
        return f"{status.account}: local source: not read"
    return (
        f"{status.account}: local source: files seen {totals.seen}, distinct {totals.assets}, "
        f"staged {totals.staged}, no longer there {totals.gone}, local only {totals.local_only}, "
        f"shared with another source {totals.shared}"
    )


def format_library(status: AccountStatus) -> str:
    """One line: files in the managed library, held for review, and still pending.

    `held for review` is the Needs Review count `photoflow review` lists.
    `pending` is everything a `place` run would still look at: decided and
    not yet moved, answered in review and not yet moved, or not yet dated.
    """
    totals = status.library
    if totals is None:
        return f"{status.account}: library: not read"
    line = (
        f"{status.account}: library: placed {totals.placed}, "
        f"held for review {totals.held}, pending {totals.pending}"
    )
    if totals.duplicates:
        line += f", duplicates {totals.duplicates}"
    if totals.set_aside:
        line += f", set aside {totals.set_aside} ({_bytes(totals.set_aside_bytes)})"
    run = status.last_place
    if run is not None and run.finished and not run.counts.get("dry_run"):
        when = _local(run.finished_at or run.started_at, status.timezone)
        line += f"; last place {when}: {run.status}"
    elif run is not None and not run.finished:
        when = _local(run.started_at, status.timezone)
        line += f"; last place {when}: did not finish"
    return line


def format_dates(status: AccountStatus) -> str:
    """One line: date decisions by confidence, the conflicts, and what is still undecided.

    `conflict` is the Needs Review count: the files whose trustworthy dates
    disagree and that a person has to decide. `not yet decided` is what
    `photoflow dates` would still do.
    """
    totals = status.dates
    if totals is None:
        return f"{status.account}: dates: not read"
    line = (
        f"{status.account}: dates: high {totals.high}, medium {totals.medium}, "
        f"low {totals.low}, conflict {totals.conflict}"
    )
    if totals.none:
        line += f", no evidence {totals.none}"
    return f"{line}, not yet decided {totals.undecided}"


def format_last_verify(status: AccountStatus) -> str:
    """One line: the last verify, its outcome and its counts, beside the last import.

    The newest verify whatever its outcome, because a verify that found
    damage is the one the owner needs to see; a successful one is shown by
    the same line reading `complete`.
    """
    run = status.last_verify
    if run is None:
        return f"{status.account}: no verify run recorded"
    when = _local(run.finished_at or run.started_at, status.timezone)
    outcome = run.status if run.finished else "did not finish"
    counts = ", ".join(
        f"{name} {run.counts[name]}" for name in _SHOWN_VERIFY_COUNTS if name in run.counts
    )
    mode = " with repair" if run.counts.get("repair") else ""
    line = f"{status.account}: last verify {when}{mode}: {outcome}"
    return f"{line}: {counts}" if counts else line


def _bytes(count: int) -> str:
    """`1.2 GB` style, base 1000, the same words `photoflow.dashboard.format_bytes` prints."""
    value = float(count)
    unit = "B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            break
        value /= 1000
    return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"


def _local(stamp: str, timezone: str) -> str:
    """A catalog UTC stamp as a local clock reading, or the stamp if it will not parse."""
    try:
        moment = datetime.fromisoformat(stamp)
        zone = ZoneInfo(timezone)
    except (ValueError, KeyError):
        return stamp
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


@dataclass(frozen=True)
class SyncStatus:
    """The last `photoflow sync` and the scheduled task, for `photoflow status` (slice 7)."""

    last_sync: RunRecord | None
    timezone: str
    #: The task's next run time as Task Scheduler prints it, or None when no
    #: task is installed or the host is not Windows.
    next_run: str | None = None


def sync_status(catalog: Catalog, *, timezone: str, next_run: str | None = None) -> SyncStatus:
    return SyncStatus(
        last_sync=catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC), timezone=timezone, next_run=next_run
    )


def format_sync(status: SyncStatus) -> list[str]:
    """Two lines: the last sync with its outcome, failing steps and log; the next scheduled run."""
    run = status.last_sync
    if run is None:
        lines = ["sync: never run"]
    else:
        when = _local(run.finished_at or run.started_at, status.timezone)
        if not run.finished:
            line = f"sync: last sync {when}: did not finish (interrupted, or still running)"
        else:
            line = f"sync: last sync {when}: {run.status}"
            finished = run.counts.get("finished")
            skipped = run.counts.get("skipped")
            if isinstance(finished, int):
                line += f" ({finished} step(s) finished"
                if isinstance(skipped, int) and skipped:
                    line += f", {skipped} skipped"
                line += ")"
            failed = run.counts.get("failed_steps")
            if isinstance(failed, list) and failed:
                line += f"; failing steps: {', '.join(str(step) for step in failed)}"
        log = run.counts.get("log")
        if isinstance(log, str) and log:
            line += f"; log {log}"
        lines = [line]
    if status.next_run:
        lines.append(f"sync: next scheduled run {status.next_run}")
    else:
        lines.append("sync: no scheduled task found here (photoflow schedule install)")
    return lines
