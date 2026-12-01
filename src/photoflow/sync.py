'`photoflow sync`: get new photos and file them, unattended, with one dated log.'

from __future__ import annotations

from photoflow.stop import stop_requested

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_SYNC,
    RUN_TRIGGER_MANUAL,
    RUN_TRIGGER_SCHEDULED,
    RUN_NEEDS_SIGN_IN,
    SYNC_ACCOUNT,
    Catalog,
)
from photoflow.coverage import CoverageRecord
from photoflow.dates import run_dates
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.adapter import AssetSource
from photoflow.icloud.ports import AuditSink
from photoflow.local import run_import_local
from photoflow.notify import raise_toast
from photoflow.period import PeriodSpecError, resolve_period
from photoflow.place import run_place

__all__ = [
    "LOG_PREFIX",
    "open_log",
    "KEEP_LOGS",
    "OUTCOME_CRASHED",
    "OUTCOME_FAILED",
    "OUTCOME_NEEDS_SIGN_IN",
    "OUTCOME_OK",
    "OUTCOME_SKIPPED",
    "STEPS",
    "STEP_DATES",
    "STEP_DOWNLOAD",
    "STEP_IMPORT_LOCAL",
    "STEP_PLACE",
    "StepResult",
    "SyncReport",
    "log_file_name",
    "rotate_logs",
    "run_sync",
    "sign_in_toast",
    "total_steps",
]

STEP_DOWNLOAD = "download"
STEP_IMPORT_LOCAL = "import-local"
STEP_DATES = "dates"
STEP_PLACE = "place"
#: Every step a check has, in order the documented contract. A check row written
#: before that decision also carries `book-years`, `verify`, `thumbnails`,
#: `classify`, `variants`, `faces` and `index` steps; a reader that asks
#: whether a check finished looks only at the steps named here
#: (`photoflow.outcome`), so an old row whose only trouble was one of those
#: no longer reads as a check that did not finish.
STEPS = (STEP_DOWNLOAD, STEP_IMPORT_LOCAL, STEP_DATES, STEP_PLACE)


def total_steps(config) -> int:
    """How many steps a check of this config runs: one get per source, then dates and place per source."""
    return len(config.accounts) + len(config.local_sources) + 2 * len(config.source_names())


#: What one step came to. `ok` is exit 0 (`ok` or `empty_period` from the
#: step's own report). `needs_sign_in` is an account whose download got no
#: session because a person has to sign in (`icloud.reasons.SIGN_IN_REASONS`:
#: a two-factor code wanted or refused, a rejected password, or an expired
#: session with no password in the environment). `failed` is any other
#: non-zero exit, a provider fault included: those exit 2 too, but the
#: sign-in toast is not raised for them, because signing in is not what
#: clears them. `skipped` is a step not run because an earlier step of the same
#: source did not finish. `crashed` is an exception escaping a step; the
#: sync goes on with the other sources and the exit code says 1.
OUTCOME_OK = "ok"
OUTCOME_NEEDS_SIGN_IN = "needs_sign_in"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED = "skipped"
OUTCOME_CRASHED = "crashed"
OUTCOME_STOPPED = "stopped"

#: The sync log's filename prefix and how many to keep.
LOG_PREFIX = "sync-"
KEEP_LOGS = 30

#: What the toast says. The body names the account and both ways to clear
#: it. Built here so the tests and the log line read the same words.
TOAST_TITLE = "PhotoFlow needs a sign-in"
#: The generic title for a check that ended with trouble. The toast itself says what
#: happened in `photoflow.outcome.toast_words`; this is what that falls back to.
FAILURE_TOAST_TITLE = "PhotoFlow didn't finish its last check"


@dataclass
class StepResult:
    source: str
    step: str
    outcome: str
    exit_code: int = 0
    counts: dict[str, object] = field(default_factory=dict)
    message: str = ""

    @property
    def finished(self) -> bool:
        return self.outcome == OUTCOME_OK

    @property
    def label(self) -> str:
        return f"{self.step} {self.source}"

    def as_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "step": self.step,
            "outcome": self.outcome,
            "exit_code": self.exit_code,
            "counts": dict(self.counts),
            "message": self.message,
        }


@dataclass
class SyncReport:
    steps: list[StepResult] = field(default_factory=list)
    log_path: Path | None = None
    dry_run: bool = False
    run_id: int | None = None
    stopped: bool = False

    @property
    def failed_steps(self) -> list[StepResult]:
        return [step for step in self.steps if step.outcome not in (OUTCOME_OK, OUTCOME_SKIPPED, OUTCOME_STOPPED)]

    @property
    def finished_steps(self) -> int:
        return sum(1 for step in self.steps if step.finished)

    @property
    def skipped_steps(self) -> int:
        return sum(1 for step in self.steps if step.outcome == OUTCOME_SKIPPED)

    @property
    def exit_code(self) -> ExitCode:
        """0 when every step finished; otherwise the worst code any step returned.

        A skipped step carries its cause's code, so the worst code is the
        worst thing that actually happened. `needs_sign_in` alone is 2,
        matching `photoflow download` on the same account.
        """
        if not self.failed_steps:
            return ExitCode.INCOMPLETE if self.stopped else ExitCode.OK
        worst = max(step.exit_code for step in self.failed_steps)
        try:
            return ExitCode(worst)
        except ValueError:
            return ExitCode.CONFIG_ERROR

    @property
    def status(self) -> str:
        """The `runs.status` for the sync row."""
        failed = self.failed_steps
        if not failed:
            return "stopped" if self.stopped else RUN_COMPLETE
        if all(step.outcome == OUTCOME_NEEDS_SIGN_IN for step in failed):
            return RUN_NEEDS_SIGN_IN
        return RUN_INCOMPLETE

    def counts(self) -> dict[str, object]:
        return {
            "steps": [step.as_dict() for step in self.steps],
            "failed_steps": [step.label for step in self.failed_steps],
            "finished": self.finished_steps,
            "skipped": self.skipped_steps,
            "exit_code": int(self.exit_code),
            "log": str(self.log_path) if self.log_path is not None else None,
            "dry_run": self.dry_run,
        }

    def plain_line(self, name_of=None) -> str:
        """The one line the owner reads about this check, in their words. `last_line` is for the log.

        `name_of` maps a stored person key to the name the window shows.
        """
        from photoflow.outcome import plain_line

        return plain_line([step.as_dict() for step in self.steps], stopped=self.stopped, name_of=name_of)

    def last_line(self) -> str:
        """The machine summary the log ends with: complete, or which steps failed."""
        if self.stopped and not self.failed_steps:
            return "Sync stopped after the current photo. Sync again to continue."
        if not self.failed_steps:
            return f"sync complete: {self.finished_steps} step(s) finished"
        names = ", ".join(f"{step.label} ({step.outcome})" for step in self.failed_steps)
        return (
            f"sync did not finish (exit {int(self.exit_code)}): {self.finished_steps} step(s) finished, "
            f"{self.skipped_steps} skipped; failing steps: {names}"
        )


class _Tee:
    """Write to the console stream and the log file at once; flush the log each time."""

    def __init__(self, stream: TextIO, log: TextIO | None) -> None:
        self._stream = stream
        self._log = log

    def write(self, text: str) -> int:
        self._stream.write(text)
        if self._log is not None:
            self._log.write(text)
            self._log.flush()
        return len(text)

    def flush(self) -> None:
        self._stream.flush()
        if self._log is not None:
            self._log.flush()


def log_file_name(moment: datetime, attempt: int = 0) -> str:
    """`sync-YYYYMMDD-HHMMSS.log`; `_N` before the suffix when the second is taken.

    The underscore sorts after the dot, so a second run in the same second
    (two syncs started at once, or the repeated hour when daylight saving
    time ends) stays newer than the first in `rotate_logs`' name order.
    """
    stamp = moment.strftime("%Y%m%d-%H%M%S")
    if attempt:
        return f"{LOG_PREFIX}{stamp}_{attempt}.log"
    return f"{LOG_PREFIX}{stamp}.log"


def open_log(log_dir: Path, moment: datetime) -> tuple[Path, TextIO]:
    """Create this run's log with a name no other run holds.

    Exclusive create (`x`), so two syncs that start in the same second get
    two files and two catalog rows that point at two logs, rather than one
    file holding both runs and a rotation that keeps thirty names instead
    of thirty runs.
    """
    attempt = 0
    while True:
        path = log_dir / log_file_name(moment, attempt)
        try:
            return path, open(path, "x", encoding="utf-8")
        except FileExistsError:
            attempt += 1


def rotate_logs(log_dir: Path, *, keep: int = KEEP_LOGS) -> list[Path]:
    """Delete all but the newest `keep` sync logs. Returns what was deleted.

    Newest by name: the names carry the start time, so lexical order is
    time order. A log that will not delete is left; the next sync tries
    again.
    """
    logs = sorted(p for p in log_dir.glob(f"{LOG_PREFIX}*.log") if p.is_file())
    deleted: list[Path] = []
    for path in logs[:-keep] if keep > 0 else logs:
        try:
            path.unlink()
        except OSError:
            continue
        deleted.append(path)
    return deleted


def sign_in_toast(account: str) -> tuple[str, str]:
    """The title and body of the toast raised for an account that needs a code."""
    return (
        TOAST_TITLE,
        f"iCloud wants a two-factor code for account {account!r}. Open PhotoFlow and click "
        f"Sign in for {account}, or run: photoflow auth --account {account}. "
        "The next sync will carry on from there.",
    )


def run_sync(
    config,
    *,
    dry_run: bool,
    sink: AuditSink,
    catalog: Catalog,
    coverage: CoverageRecord,
    stream: TextIO,
    open_source: Callable[..., AssetSource] | None = None,
    password_provider: Callable[[], str | None] | None = None,
    notify: Callable[[str, str], bool] | None = None,
    now: Callable[[], datetime] | None = None,
    keep_logs: int = KEEP_LOGS,
    manual: bool = False,
) -> SyncReport:
    """Run the chain for every configured source. See the module docstring.

    `manual` marks a run a person started (Check now, Get earlier photos, Another
    period, `sync --period`). It is recorded on the run row and keeps that run from
    moving the `since-last-sync` anchor; the scheduled task never sets it.

    `config` is `photoflow.cli.Config`, typed loosely so this module does not
    import the CLI it is called from at module level. `open_source` and
    `password_provider` reach the download and verify steps as they would
    from their own commands; the tests inject the offline fake through them.
    `notify` is the toast; `now` the clock, in the configured period zone.
    """
    from photoflow import cli  # the download step lives there; a module-level import would be circular

    zone = _zone(config.period.timezone)
    moment = now() if now is not None else datetime.now(zone)
    toast = notify if notify is not None else raise_toast
    report = SyncReport(dry_run=dry_run)

    if dry_run:
        _dry_run(config, catalog=catalog, stream=stream, report=report, zone=zone)
        return report

    log_dir = Path(config.audit_log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    report.log_path, log_file = open_log(log_dir, moment)
    with log_file:
        out = _Tee(stream, log_file)
        rotate_logs(log_dir, keep=keep_logs)
        report.run_id = catalog.start_run(
            account=SYNC_ACCOUNT,
            period=config.period.default,
            kind=RUN_KIND_SYNC,
            trigger=RUN_TRIGGER_MANUAL if manual else RUN_TRIGGER_SCHEDULED,
        )
        _header(config, out, moment, report)
        sink.emit(
            "sync.started",
            {
                "photoflow_version": __version__,
                "run_row": report.run_id,
                "sources": config.source_names(),
                "total_steps": total_steps(config),
                "period": config.period.default,
                "log": str(report.log_path),
            },
        )
        try:
            _run_steps(
                config,
                cli=cli,
                sink=sink,
                catalog=catalog,
                coverage=coverage,
                out=out,
                report=report,
                open_source=open_source,
                password_provider=password_provider,
                toast=toast,
            )
        except BaseException:
            # Ctrl-C, a shutdown, or a bug outside any step: the row says the
            # sync did not finish, the log says where it stopped, and the
            # escape goes on to the caller. A row already closed is left alone.
            closed = catalog.run(report.run_id)
            if closed is not None and not closed.finished:
                catalog.finish_run(report.run_id, status=RUN_FAILED, counts={**report.counts(), "crashed": True})
            print(f"sync interrupted after {len(report.steps)} step(s)", file=out)
            raise
        _footer(out, report)
        catalog.finish_run(report.run_id, status=report.status, counts=report.counts())
        sink.emit(
            "sync.finished",
            {
                "status": report.status,
                "exit_code": int(report.exit_code),
                "finished": report.finished_steps,
                "skipped": report.skipped_steps,
                "failed_steps": [step.label for step in report.failed_steps],
                "log": str(report.log_path),
            },
        )
        if report.failed_steps and report.status != RUN_NEEDS_SIGN_IN:
            # One toast for the whole sync, in the same place the sign-in
            # toast goes, naming the failing steps. A needs_sign_in-only
            # sync already raised its own toast per account.
            from photoflow.outcome import toast_words

            title, body = toast_words([step.as_dict() for step in report.steps])
            if not toast(title, body):
                print(f"toast not shown here: {title}: {body} Log: {report.log_path}", file=out)
    return report


def _zone(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        return None


def _header(config, out: _Tee, moment: datetime, report: SyncReport) -> None:
    when = moment.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    print(f"photoflow sync {__version__} started {when}", file=out)
    print(f"accounts: {', '.join(config.account_names()) or 'none'}", file=out)
    print(f"local sources: {', '.join(config.local_source_names()) or 'none'}", file=out)
    print(f"period: {config.period.default} ({config.period.timezone})", file=out)
    print(f"catalog: {config.catalog_path}", file=out)
    print(f"audit log: {Path(config.audit_log_dir) / 'photoflow.jsonl'}", file=out)
    print(f"this log: {report.log_path}", file=out)
    print(f"sync run row: {report.run_id}", file=out)
    print("", file=out)


def _footer(out: _Tee, report: SyncReport) -> None:
    print("", file=out)
    print("counts per step:", file=out)
    for step in report.steps:
        counts = ", ".join(f"{key.replace('_', ' ')} {value}" for key, value in _numeric(step.counts).items())
        line = f"  {step.label}: {step.outcome}"
        if counts:
            line += f" ({counts})"
        if step.message:
            line += f": {step.message}"
        print(line, file=out)
    print(report.last_line(), file=out)


def _numeric(counts: Mapping[str, object]) -> dict[str, int]:
    return {
        key: value
        for key, value in counts.items()
        if isinstance(value, int) and not isinstance(value, bool)
    }


def _run_steps(
    config,
    *,
    cli,
    sink: AuditSink,
    catalog: Catalog,
    coverage: CoverageRecord,
    out: _Tee,
    report: SyncReport,
    open_source,
    password_provider,
    toast: Callable[[str, str], bool],
) -> None:
    stopped: dict[str, StepResult] = {}

    def record(step: StepResult) -> None:
        report.steps.append(step)
        sink.emit(
            "sync.step",
            {
                "source": step.source,
                "step": step.step,
                "outcome": step.outcome,
                "exit_code": step.exit_code,
                "message": step.message,
                "counts": _numeric(step.counts),
            },
        )
        if not step.finished and step.outcome != OUTCOME_SKIPPED and step.step != STEP_DOWNLOAD:
            # Not the download: what it staged before it failed is still
            # there to be dated and placed (see the module docstring).
            stopped[step.source] = step

    def attempt(source: str, step_name: str, action: Callable[[], object]) -> None:
        if report.stopped or stop_requested():
            report.stopped = True
            record(StepResult(source, step_name, OUTCOME_SKIPPED, message="Stopped by request"))
            return
        if source in stopped:
            cause = stopped[source]
            record(
                StepResult(
                    source,
                    step_name,
                    OUTCOME_SKIPPED,
                    exit_code=cause.exit_code,
                    message=f"not run: {cause.step} {cause.outcome}",
                )
            )
            return
        sink.emit("sync.step_started", {"source": source, "step": step_name})
        print(f"== {step_name} {source}", file=out)
        try:
            result = action()
        except Exception as exc:  # noqa: BLE001 - one step's crash must not stop the other sources
            record(
                StepResult(
                    source,
                    step_name,
                    OUTCOME_CRASHED,
                    exit_code=int(ExitCode.CONFIG_ERROR),
                    message=f"{type(exc).__name__}; see the audit log",
                )
            )
            print(f"{source}: {step_name} crashed ({type(exc).__name__}); see the audit log", file=out)
            return
        step = _from_report(source, step_name, result)
        record(step)
        if step.outcome == OUTCOME_STOPPED:
            report.stopped = True

    # Phase 1: bring every source's files into staging.
    for account in config.accounts:

        def download_account(account=account):
            return cli.run_download(
                config,
                account_name=account.name,
                period_spec=config.period.default,
                limit=None,
                full_inventory=False,
                sink=sink,
                index=catalog,
                coverage=coverage,
                open_source=open_source,
                password_provider=password_provider,
                code_prompt=None,
                stream=out,
                interactive=False,
            )

        attempt(account.name, STEP_DOWNLOAD, download_account)
        last = report.steps[-1]
        if last.outcome == OUTCOME_NEEDS_SIGN_IN:
            title, body = sign_in_toast(account.name)
            if not toast(title, body):
                print(f"toast not shown here: {title}: {body}", file=out)

    for source in config.local_sources:
        attempt(
            source.name,
            STEP_IMPORT_LOCAL,
            lambda source=source: run_import_local(
                config, source_name=source.name, sink=sink, catalog=catalog, stream=out
            ),
        )

    # Phase 2: decide and place, per source in config order.
    for name in config.source_names():
        attempt(
            name,
            STEP_DATES,
            lambda name=name: run_dates(config, account_name=name, sink=sink, catalog=catalog, stream=out),
        )
    for name in config.source_names():
        attempt(
            name,
            STEP_PLACE,
            lambda name=name: run_place(
                config, account_name=name, sink=sink, catalog=catalog, stream=out, dry_run=False
            ),
        )


def _from_report(source: str, step_name: str, result) -> StepResult:
    """One step's own report (download, local, dates or place) as a `StepResult`."""
    status = getattr(result, "status", None)
    code = int(getattr(result, "exit_code", ExitCode.CONFIG_ERROR))
    counts = dict(result.counts()) if hasattr(result, "counts") else {}
    message = str(getattr(result, "message", "") or "")
    if status is RunStatus.STOPPED:
        outcome = OUTCOME_STOPPED
    elif status is RunStatus.AUTH_REQUIRED and getattr(result, "needs_sign_in", False):
        outcome = OUTCOME_NEEDS_SIGN_IN
    elif code == 0:
        outcome = OUTCOME_OK
    else:
        outcome = OUTCOME_FAILED
    return StepResult(source, step_name, outcome, exit_code=code, counts=counts, message=message)


def _dry_run(config, *, catalog: Catalog, stream: TextIO, report: SyncReport, zone) -> None:
    """Say what each step would do, from the catalog and the config alone."""
    from photoflow import cli  # the period helper lives beside the download; a module-level import would be circular

    print(f"photoflow sync {__version__} dry run: nothing is contacted, written or moved", file=stream)
    try:
        period = resolve_period(
            config.period.default,
            timezone=config.period.timezone,
            book_year_start=config.book_year_start,
            since=cli.last_sync_moment(catalog, config.period.timezone),
        )
        period_text = period.describe()
    except PeriodSpecError as exc:
        period_text = f"{config.period.default} (not resolvable: {exc})"
    for account in config.accounts:
        last = catalog.last_successful_run(account.name)
        when = f"last successful import {last.finished_at}" if last is not None else "no successful import yet"
        print(f"download {account.name}: would download {period_text}; {when}", file=stream)
        report.steps.append(StepResult(account.name, STEP_DOWNLOAD, OUTCOME_SKIPPED, message="dry run"))
    for source in config.local_sources:
        print(f"import-local {source.name}: would walk {source.path} into staging", file=stream)
        report.steps.append(StepResult(source.name, STEP_IMPORT_LOCAL, OUTCOME_SKIPPED, message="dry run"))
    for name in config.source_names():
        undecided = len(catalog.undecided_files(name))
        print(f"dates {name}: would decide {undecided} staged file(s) not yet dated", file=stream)
        report.steps.append(StepResult(name, STEP_DATES, OUTCOME_SKIPPED, message="dry run"))
    for name in config.source_names():
        totals = catalog.placement_totals(name)
        print(
            f"place {name}: would look at {totals.pending} pending file(s); "
            f"{totals.held} held for review would stay held until answered",
            file=stream,
        )
        report.steps.append(StepResult(name, STEP_PLACE, OUTCOME_SKIPPED, message="dry run"))
    print(
        "after the check: thumbnails, kinds, look-alikes, faces, the search index, the book years and the slow "
        "check of every file are not part of it; the window does them in the background while it is open",
        file=stream,
    )
    print(f"log would be written under {Path(config.audit_log_dir)} as {LOG_PREFIX}YYYYMMDD-HHMMSS.log", file=stream)
