'Cross-account cloud coverage: which files iCloud is verified to hold (slice 24 and 25).'

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.albums import book_year_of
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_COVERAGE,
    RUN_NEEDS_SIGN_IN,
    Catalog,
    InventoryRow,
    RunRecord,
)
from photoflow.icloud.adapter import AccountRef, AssetSource, ICloudAdapter
from photoflow.icloud.ports import AuditSink
from photoflow.icloud.reasons import SIGN_IN_REASONS, message_for
from photoflow.icloud.records import AssetObservation
from photoflow.period import resolve_period

__all__ = [
    "ABSENT",
    "COVERAGE_STATUSES",
    "DEFAULT_MAX_AGE_DAYS",
    "PRESENT",
    "UNAVAILABLE",
    "UNKNOWN",
    "AccountState",
    "CloudCoverage",
    "CoverageReport",
    "HashRunReport",
    "NotVerified",
    "Verdict",
    "build_cloud_coverage",
    "coverage_report",
    "format_report",
    "run_hash_walk",
    "status_label",
]

PRESENT = "present"
ABSENT = "absent"
UNKNOWN = "unknown"
UNAVAILABLE = "unavailable"
COVERAGE_STATUSES = (PRESENT, ABSENT, UNKNOWN, UNAVAILABLE)

#: How old a complete walk may be and still count as a current enumeration.
#: A photo deleted from iCloud yesterday must not keep a file "verified
#: absent" a year later, so absence expires; `[coverage] max_age_days`
#: changes it.
DEFAULT_MAX_AGE_DAYS = 30

#: The account states, worst first for display.
STATE_CURRENT = "current"
STATE_UNHASHED = "unhashed"
STATE_STALE = "stale"
STATE_NEVER = "never"

_LABELS = {
    PRESENT: "Verified in iCloud",
    ABSENT: "Verified not in iCloud",
    UNKNOWN: "Not verified (unknown)",
    UNAVAILABLE: "Not verified (sign in needed)",
}


def status_label(status: str) -> str:
    return _LABELS.get(status, status)


@dataclass(frozen=True)
class AccountState:
    """What the catalog can say about one iCloud account as a place a file could be.

    `current` means a complete walk newer than the age limit and every asset
    it showed has known bytes: only then can this account say a file is not
    in it. `walk_at` is the finished time of the newest complete walk;
    `outstanding` the assets whose bytes are not known yet; `sign_in` the
    newest run of the account needed a person to sign in.
    """

    account: str
    state: str
    walk_at: str | None = None
    outstanding: int = 0
    sign_in: bool = False
    held: int = 0

    @property
    def current(self) -> bool:
        return self.state == STATE_CURRENT

    def describe(self) -> str:
        if self.state == STATE_CURRENT:
            return f"{self.account}: complete and current (walk {self.walk_at}); {self.held} assets hashed or imported"
        if self.state == STATE_NEVER:
            head = f"{self.account}: no complete walk of the library yet"
        elif self.state == STATE_STALE:
            head = f"{self.account}: last complete walk {self.walk_at} is older than the limit"
        else:
            head = f"{self.account}: {self.outstanding} assets not hashed yet (walk {self.walk_at})"
        return head + ("; sign in needed" if self.sign_in else "")


@dataclass(frozen=True)
class Verdict:
    """One file's coverage: the word, the accounts that verifiably hold it, and why not when they do not."""

    status: str
    accounts: tuple[str, ...] = ()
    #: Accounts that held these bytes once and a complete walk no longer shows.
    was_in: tuple[str, ...] = ()
    reason: str = ""

    @property
    def label(self) -> str:
        if self.status == PRESENT:
            return "In iCloud " + " + ".join(self.accounts)
        return status_label(self.status)


class CloudCoverage:
    """The coverage of the whole catalog, from the catalog alone. Built once, asked per file."""

    def __init__(
        self,
        states: Mapping[str, AccountState],
        present: Mapping[str, frozenset[str]],
        gone: Mapping[str, frozenset[str]],
    ) -> None:
        self.states = dict(states)
        self._present = dict(present)
        self._gone = dict(gone)
        self.accounts = tuple(self.states)

    @property
    def configured(self) -> bool:
        return bool(self.accounts)

    def verdict(self, sha256: str) -> Verdict:
        held = tuple(a for a in self.accounts if sha256 in self._present[a])
        was = tuple(a for a in self.accounts if sha256 in self._gone[a] and a not in held)
        if held:
            return Verdict(PRESENT, held, was)
        if not self.accounts:
            return Verdict(UNKNOWN, (), was, "no iCloud account is configured")
        if all(state.current for state in self.states.values()):
            return Verdict(ABSENT, (), was, "every account walked completely and recently, every asset hashed")
        waiting = [state for state in self.states.values() if not state.current]
        reason = "; ".join(state.describe() for state in waiting)
        if any(state.sign_in for state in waiting):
            return Verdict(UNAVAILABLE, (), was, reason)
        return Verdict(UNKNOWN, (), was, reason)


def build_cloud_coverage(
    catalog: Catalog,
    accounts: Sequence[str],
    *,
    now: datetime | None = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    sha256: str | None = None,
) -> CloudCoverage:
    """Read each account's walk, work list and hashes. SQL only; reads no file and asks nobody.

    `sha256` reads only that hash's presence, enough for its `verdict`; the
    other hashes (and each state's `held` count) are then not loaded. When
    an account holds that hash the verdict is `present` whatever the
    states, so the work lists are not read and the states are not reliable.
    """
    now = now or datetime.now(UTC)
    states: dict[str, AccountState] = {}
    present: dict[str, frozenset[str]] = {}
    gone: dict[str, frozenset[str]] = {}
    held_shas = {account: catalog.icloud_present_hashes(account, sha256) for account in accounts}
    skip_work_lists = sha256 is not None and any(held_shas.values())
    for account in accounts:
        walk = catalog.last_complete_walk(account)
        newest = catalog.last_account_run(account)
        outstanding = len(catalog.hash_outstanding(account)) if walk is not None and not skip_work_lists else 0
        walk_at = walk.finished_at if walk is not None else None
        if walk is None:
            state = STATE_NEVER
        elif _older_than(walk_at, now, max_age_days):
            state = STATE_STALE
        elif outstanding:
            state = STATE_UNHASHED
        else:
            state = STATE_CURRENT
        sign_in = (
            state != STATE_CURRENT
            and newest is not None
            and newest.status == RUN_NEEDS_SIGN_IN
            and (walk is None or newest.id > walk.id)
        )
        shas = held_shas[account]
        present[account] = frozenset(shas)
        gone[account] = frozenset(catalog.icloud_gone_hashes(account, sha256))
        states[account] = AccountState(
            account=account,
            state=state,
            walk_at=walk_at,
            outstanding=outstanding,
            sign_in=sign_in,
            held=len(shas),
        )
    return CloudCoverage(states, present, gone)


def _older_than(stamp: str | None, now: datetime, max_age_days: int) -> bool:
    if stamp is None:
        return True
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return now - moment > timedelta(days=max_age_days)


# ----------------------------------------------------------------------
# The report
# ----------------------------------------------------------------------

UNDATED = "Undated"


@dataclass(frozen=True)
class NotVerified:
    """One file not verified in iCloud, for the report (slice 25)."""

    sha256: str
    source: str
    path: str
    chosen: str | None
    book_year: str
    status: str
    reason: str
    was_in: tuple[str, ...] = ()
    copies: int = 1


@dataclass
class CoverageReport:
    """Counts by book year and account, and the files not verified in iCloud."""

    accounts: tuple[str, ...]
    states: dict[str, AccountState]
    #: book year label -> status -> count of distinct files.
    by_year: dict[str, Counter] = field(default_factory=dict)
    #: book year label -> account -> files verified present in that account.
    by_year_account: dict[str, Counter] = field(default_factory=dict)
    totals: Counter = field(default_factory=Counter)
    totals_account: Counter = field(default_factory=Counter)
    #: Verified present in every configured account (more than one).
    in_all: int = 0
    not_verified: list[NotVerified] = field(default_factory=list)

    @property
    def files(self) -> int:
        return sum(self.totals.values())

    @property
    def unverified(self) -> int:
        return self.files - self.totals[PRESENT]


def coverage_report(
    catalog: Catalog,
    *,
    accounts: Sequence[str],
    book_year_start: tuple[int, int],
    timezone: str,
    now: datetime | None = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    coverage: CloudCoverage | None = None,
) -> CoverageReport:
    """Coverage by book year and account over every distinct file the catalog holds.

    A file is its bytes: copies of one SHA-256 count once, and the report
    lists the earliest-recorded row as the one to look at. The book year is
    the one the Browser and the albums use for the file's chosen date.
    """
    coverage = coverage or build_cloud_coverage(catalog, accounts, now=now, max_age_days=max_age_days)
    zone = ZoneInfo(timezone)
    month, day = book_year_start
    report = CoverageReport(accounts=coverage.accounts, states=dict(coverage.states))
    rows = sorted(catalog.browser_rows(), key=lambda r: r.file_id)
    copies = Counter(row.sha256 for row in rows)
    done: set[str] = set()
    for row in rows:
        if row.sha256 in done:
            continue
        done.add(row.sha256)
        year = book_year_of(row.chosen, zone, month, day) if row.chosen else UNDATED
        verdict = coverage.verdict(row.sha256)
        report.by_year.setdefault(year, Counter())[verdict.status] += 1
        report.totals[verdict.status] += 1
        if verdict.status == PRESENT:
            account_counts = report.by_year_account.setdefault(year, Counter())
            for account in verdict.accounts:
                account_counts[account] += 1
                report.totals_account[account] += 1
            if len(verdict.accounts) == len(coverage.accounts) > 1:
                report.in_all += 1
        else:
            report.not_verified.append(
                NotVerified(
                    sha256=row.sha256,
                    source=row.account,
                    path=row.path,
                    chosen=row.chosen,
                    book_year=year,
                    status=verdict.status,
                    reason=verdict.reason,
                    was_in=verdict.was_in,
                    copies=copies[row.sha256],
                )
            )
    report.not_verified.sort(key=lambda item: (item.chosen is None, item.chosen or "", item.path))
    return report


def format_report(report: CoverageReport, stream: TextIO, *, listing: bool = False, limit: int | None = None) -> None:
    """Print the report; the account states first, because they say how far to trust the rest."""
    print("iCloud coverage (bytes compared by SHA-256; names and dates never count)", file=stream)
    if not report.accounts:
        print("No iCloud account is configured, so nothing can be verified in iCloud.", file=stream)
    for state in report.states.values():
        print(f"  {state.describe()}", file=stream)
    print(file=stream)
    header = f"{'Book year':<12}{'Files':>8}{'In iCloud':>11}"
    for account in report.accounts:
        header += f"{account[:10]:>12}"
    header += f"{'Absent':>9}{'Unknown':>9}{'Sign in':>9}"
    print(header, file=stream)
    for year in sorted(report.by_year, key=lambda y: (y == UNDATED, y)):
        counts = report.by_year[year]
        line = f"{year:<12}{sum(counts.values()):>8}{counts[PRESENT]:>11}"
        for account in report.accounts:
            line += f"{report.by_year_account.get(year, Counter())[account]:>12}"
        line += f"{counts[ABSENT]:>9}{counts[UNKNOWN]:>9}{counts[UNAVAILABLE]:>9}"
        print(line, file=stream)
    totals = report.totals
    line = f"{'All':<12}{report.files:>8}{totals[PRESENT]:>11}"
    for account in report.accounts:
        line += f"{report.totals_account[account]:>12}"
    line += f"{totals[ABSENT]:>9}{totals[UNKNOWN]:>9}{totals[UNAVAILABLE]:>9}"
    print(line, file=stream)
    if len(report.accounts) > 1:
        print(f"In every account: {report.in_all}", file=stream)
    print(
        f"Not verified in iCloud: {report.unverified} "
        f"({totals[ABSENT]} verified absent, {totals[UNKNOWN]} unknown, {totals[UNAVAILABLE]} sign in needed)",
        file=stream,
    )
    if not listing:
        return
    print(file=stream)
    shown = report.not_verified if limit is None else report.not_verified[:limit]
    for item in shown:
        when = item.chosen or "undated"
        note = f" (was in {', '.join(item.was_in)}, no longer there)" if item.was_in else ""
        print(f"{status_label(item.status)}: {when}  [{item.source}]  {item.path}{note}", file=stream)
    if len(shown) < len(report.not_verified):
        print(f"... and {len(report.not_verified) - len(shown)} more (use --limit 0 for all)", file=stream)


# ----------------------------------------------------------------------
# The hashing walk
# ----------------------------------------------------------------------


@dataclass
class HashRunReport:
    """What one `photoflow coverage hash` pass did."""

    account: str
    status: str = RUN_INCOMPLETE
    observed: int = 0
    hashed: int = 0
    known: int = 0
    failed: int = 0
    unavailable: int = 0
    bytes_hashed: int = 0
    inventory_gone: int = 0
    walk_complete: bool = False
    needs_sign_in: bool = False
    message: str = ""
    limit_skipped: int = 0

    def counts(self) -> dict[str, object]:
        return {
            "observed": self.observed,
            "hashed": self.hashed,
            "known": self.known,
            "failed": self.failed,
            "unavailable": self.unavailable,
            "bytes_hashed": self.bytes_hashed,
            "inventory_gone": self.inventory_gone,
            "limit_skipped": self.limit_skipped,
            "walk_complete": self.walk_complete,
        }

    @property
    def complete(self) -> bool:
        return self.walk_complete and not self.failed and not self.unavailable and not self.limit_skipped

    def summary(self) -> str:
        return (
            f"{self.account}: {self.status} (observed {self.observed}, hashed {self.hashed}, "
            f"already known {self.known}, failed {self.failed}, no original offered {self.unavailable}, "
            f"left for a later run {self.limit_skipped})"
        )


def run_hash_walk(
    account: AccountRef,
    *,
    catalog: Catalog,
    sink: AuditSink,
    timezone: str,
    inventory_row: Callable[[AssetObservation], InventoryRow],
    batch: int = 500,
    limit: int | None = None,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None],
    code_prompt: Callable[[], str | None] | None = None,
    stream: TextIO,
) -> HashRunReport:
    """Walk one account's whole library once, hashing each original nothing known covers.

    The walk is an enumeration like an import's, so it keeps the inventory and,
    when it runs to its natural end, marks what it did not show as gone; a
    pass that completes is therefore a current enumeration and the hashes it
    made are the other half of "verified absent". An asset is skipped without
    a fetch when a recorded copy or a kept hash of it was made under the Apple
    checksum iCloud shows now (the video half has its own). `limit` caps how many
    assets are hashed this pass (the rest are counted and left for the next,
    which resumes). Interactive Apple 2FA stays a human step: with no
    `code_prompt` a session that needs a code ends the pass as needing sign-in.
    """
    report = HashRunReport(account=account.name)
    period = resolve_period("2000-01", timezone=timezone)
    run_id = catalog.start_run(account=account.name, period="all (coverage)", kind=RUN_KIND_COVERAGE)
    sink.emit("run.started", {"account": account.name, "kind": RUN_KIND_COVERAGE, "run_row": run_id, "limit": limit})
    try:
        _hash_walk(
            account,
            report,
            catalog=catalog,
            sink=sink,
            period=period,
            run_id=run_id,
            inventory_row=inventory_row,
            batch=batch,
            limit=limit,
            open_source=open_source,
            password_provider=password_provider,
            code_prompt=code_prompt,
        )
    except BaseException as exc:
        interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
        if catalog.run(run_id) is not None and not catalog.run(run_id).finished:
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True, "walk_complete": False},
            )
        raise
    if report.needs_sign_in:
        status = RUN_NEEDS_SIGN_IN
    elif report.complete:
        status = RUN_COMPLETE
    elif report.walk_complete or report.observed:
        status = RUN_INCOMPLETE
    else:
        status = RUN_FAILED
    report.status = status
    catalog.finish_run(run_id, status=status, counts={**report.counts(), "message": report.message})
    sink.emit("run.finished", {"account": account.name, "kind": RUN_KIND_COVERAGE, "status": status, **report.counts()})
    print(report.summary(), file=stream)
    if report.message:
        print(report.message, file=stream)
    return report


def _hash_walk(
    account: AccountRef,
    report: HashRunReport,
    *,
    catalog: Catalog,
    sink: AuditSink,
    period,
    run_id: int,
    inventory_row: Callable[[AssetObservation], InventoryRow],
    batch: int,
    limit: int | None,
    open_source: Callable[..., AssetSource] | None,
    password_provider: Callable[[], str | None],
    code_prompt: Callable[[], str | None] | None,
) -> None:
    adapter = ICloudAdapter(account, sink)
    auth = adapter.authenticate(
        password_provider=password_provider, code_prompt=code_prompt, open_source=open_source
    )
    if not auth.ok or auth.source is None:
        report.message = auth.message
        report.needs_sign_in = auth.reason in SIGN_IN_REASONS
        return
    source = auth.source

    known_bytes = catalog.icloud_known(account.name)
    pending: list[InventoryRow] = []

    def flush() -> None:
        try:
            if pending:
                catalog.observe_inventory(run_id, account.name, pending)
        finally:
            pending.clear()

    def known(observation: AssetObservation, role: str) -> bool:
        return known_bytes(observation.asset_id, role, observation.content_version(role))

    def hash_one(observation: AssetObservation, role: str) -> None:
        outcome = adapter.hash_asset(source, observation, complement=role == "complement")
        if not outcome.ok:
            report.failed += 1
            return
        catalog.record_icloud_hash(
            account=account.name,
            asset_id=observation.asset_id,
            role=role,
            sha256=outcome.sha256,
            byte_size=outcome.byte_size,
            version=outcome.version,
            run_id=run_id,
        )
        report.hashed += 1
        report.bytes_hashed += outcome.byte_size or 0

    def on_observed(observation: AssetObservation) -> None:
        # The inventory first, so the walk is a real enumeration whatever
        # happens to the hashing; then the bytes while this page's signed
        # URLs are fresh (the issue #5 lesson: fetch at observation time).
        pending.append(inventory_row(observation))
        if len(pending) >= batch:
            flush()
        roles = ("original", "complement") if observation.video_complement is not None else ("original",)
        wanted = [role for role in roles if not known(observation, role)]
        if not wanted:
            report.known += 1
            return
        if not observation.is_downloadable:
            report.unavailable += 1
            return
        if limit is not None and report.hashed >= limit:
            report.limit_skipped += 1
            return
        for role in wanted:
            hash_one(observation, role)

    try:
        enumeration = adapter.enumerate_period(source, period, on_observed=on_observed)
    except BaseException:
        try:
            flush()
        except Exception:  # noqa: BLE001 - the interruption outranks it
            pass
        raise
    complete = enumeration.complete
    try:
        flush()
    except Exception:  # noqa: BLE001 - reported as an incomplete walk, below
        complete = False
        report.message = "the catalog refused the iCloud inventory for this walk; nothing was marked gone"
    report.observed = enumeration.observed
    report.walk_complete = complete
    if complete:
        report.inventory_gone = catalog.mark_gone(run_id, account.name)
    else:
        report.message = report.message or message_for(enumeration.reason)
    if report.limit_skipped:
        report.message = (
            report.message + " " if report.message else ""
        ) + f"{report.limit_skipped} assets were left for a later pass; run it again to resume."
