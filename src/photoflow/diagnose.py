"""The diagnose subcommand for targeted download failure analysis.

## A run that could not begin says so, in the artifact

An audit that only ever authenticated is not a diagnostic result, and the
worst version of it is the one that writes a file: a single `auth.failed`
line in a `diagnose.jsonl` looks like output, and a file that exists reads
as an answer. So the sign-in failure path here emits a terminal
`run.blocked` record carrying a plain statement that the diagnostic never
started, and it emits neither `run.started` nor `run.finished`. The absence
of the `diagnose.first` and `diagnose.second` records is then unambiguous:
nothing was measured, rather than nothing being found.

`diagnose` never refuses up front because no human is watching, and it must
not: the ordinary case is a stored session that needs nobody. It attempts the
sign-in, and when an observed challenge is the thing that stopped it, it
routes the operator to the PhotoFlow window, which owns the only two-factor
flow this build has. The delegated subcommand cannot raise that
prompt for itself; that needs the Qt prompt broker threaded through the
delegation boundary, which is a follow-up issue rather than something to do
here.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from photoflow.audit import AuditLog, process_run_id, rotated_files
from photoflow.catalog import Catalog
from photoflow.cli import (
    AUDIT_LOG_NAME,
    COVERAGE_RECORD_NAME,
    Config,
    ConfigError,
    RunReport,
)
from photoflow.exit_codes import RunStatus
from photoflow.failure_site import FailureSite, set_failure_site
from photoflow.icloud.adapter import ICloudAdapter
from photoflow.icloud.reasons import Reason
from photoflow.icloud.records import AssetObservation
from photoflow.period import resolve_period

#: The two reasons that are a two-factor prompt: iCloud asked for a code, or
#: rejected the one it was given. The two-factor step is human-only by
#: constitution, so this set is not a list of things to automate later.
_NEEDS_A_CODE: frozenset[Reason] = frozenset(
    {
        Reason.AUTH_MFA_REQUIRED,
        Reason.AUTH_MFA_REJECTED,
    }
)

#: The two reasons that are a password: this machine was never given one, or
#: the one it had was refused. iCloud never got as far as asking for a code on
#: either, so the statement for these must not say that it did.
_NEEDS_A_PASSWORD: frozenset[Reason] = frozenset(
    {
        Reason.AUTH_FAILED,
        Reason.AUTH_NO_PASSWORD,
    }
)

#: Auth reasons that no unattended run can clear on its own, because clearing
#: them needs a person. Same remediation for all four (sign in at the window),
#: different statements, because the record must say only what is known.
_NEEDS_A_HUMAN: frozenset[Reason] = _NEEDS_A_CODE | _NEEDS_A_PASSWORD

#: What a `run.blocked` record tells the operator to do next. Fixed tokens are
#: written here so the field stays as closed a vocabulary as `reason` is.
_NEXT_SIGN_IN = "sign_in_at_the_photoflow_window"
_NEXT_RETRY = "retry_when_icloud_is_reachable"
_NEXT_RETRY_LATER = "retry_later"
_NEXT_REVIEW = "review_the_failure_reason"

#: Failures that establish iCloud could not be reached. A provider response,
#: even one photoflow could not understand, proves that iCloud was reached and
#: must not be mapped to `_NEXT_RETRY`.
_RETRY_WHEN_REACHABLE: frozenset[Reason] = frozenset(
    {
        Reason.PROVIDER_CONNECTION_ERROR,
        Reason.PROVIDER_UNAVAILABLE,
    }
)

#: For a reason that is not a member of `Reason`. Nothing in photoflow produces
#: one, but this field is serialized into the artifact the user sends back, so it
#: reports an honest placeholder rather than whatever object it was handed.
_REASON_UNKNOWN = "unknown"

#: The plain statement that goes in the record and on the stream when the
#: diagnostic could not begin. Written out here, both halves, because the whole
#: point is that the file says this rather than leaving one `auth.failed` line
#: to be read as a result.
#:
#: `diagnose` cannot refuse to start just because no human is watching, since
#: the ordinary case is a stored session that needs nobody. So it attempts the
#: sign-in and then says exactly this when the attempt is the thing that
#: stopped it, and only for a challenge iCloud actually raised.
_BLOCKED_NEEDS_A_CODE = (
    "The diagnostic did not begin. photoflow could not sign in to iCloud for "
    "this account without a person: iCloud wants a two-factor code, and only "
    "you can supply it. Open PhotoFlow, go to the Accounts tab, click Sign in "
    "for this account, and complete the sign-in there, then run this command "
    "again. Nothing was enumerated and nothing was measured, so this file "
    "records why the run could not start and nothing else. It is not a "
    "diagnostic result."
)

#: The password half. iCloud never asked for a code on this path, so this
#: statement does not say it did: it says the sign-in itself did not go
#: through, which is the whole of what is known here.
_BLOCKED_NEEDS_A_PASSWORD = (
    "The diagnostic did not begin. photoflow could not sign in to iCloud for "
    "this account without a person: the password was missing or was not "
    "accepted, and only you can supply it. Open PhotoFlow, go to the Accounts "
    "tab, click Sign in for this account, and complete the sign-in there, then "
    "run this command again. Nothing was enumerated and nothing was measured, "
    "so this file records why the run could not start and nothing else. It is "
    "not a diagnostic result."
)

_BLOCKED_NO_SESSION = (
    "The diagnostic did not begin. photoflow could not sign in to iCloud for "
    "this account, and the reason is on the records above. Nothing was "
    "enumerated and nothing was measured, so this file records why the run "
    "could not start and nothing else. It is not a diagnostic result."
)


def _blocked_fields(account_name: str, reason: object) -> dict[str, object]:
    """The `run.blocked` payload, built only from this module's own vocabulary.

    `reason` arrives from the auth result and is admitted only if it is a
    `Reason` member, so the record cannot carry a provider string that reached
    that field by some route this function does not know about.
    """
    known = reason if isinstance(reason, Reason) else None
    needs_human = known in _NEEDS_A_HUMAN
    if known in _NEEDS_A_CODE:
        statement = _BLOCKED_NEEDS_A_CODE
    elif known in _NEEDS_A_PASSWORD:
        statement = _BLOCKED_NEEDS_A_PASSWORD
    else:
        statement = _BLOCKED_NO_SESSION
    if needs_human:
        next_action = _NEXT_SIGN_IN
    elif known in _RETRY_WHEN_REACHABLE:
        next_action = _NEXT_RETRY
    elif known is Reason.PROVIDER_THROTTLED:
        next_action = _NEXT_RETRY_LATER
    else:
        next_action = _NEXT_REVIEW
    return {
        "account": account_name,
        "reason": str(known) if known is not None else _REASON_UNKNOWN,
        "needs_human_sign_in": needs_human,
        "diagnostic_complete": False,
        "next_action": next_action,
        "statement": statement,
    }


def _is_the_same_file(left: Path, right: Path) -> bool:
    """Do these two paths name one file, under any spelling of either?

    `--out` is opened in replacement mode, so "different string, same file" is
    the whole risk: a relative path, a `..` hop, a symlinked directory, or a
    drive-letter case difference on Windows all reach the same bytes. Resolved
    real paths catch every spelling that exists only on paper; `samefile`
    catches the ones that need the filesystem to answer, hard links being the
    case resolution cannot see.
    """
    try:
        if os.path.normcase(os.path.realpath(left)) == os.path.normcase(
            os.path.realpath(right)
        ):
            return True
    except (OSError, ValueError):
        # Resolution failing says nothing about whether these are one file, and
        # the two checks answer different questions. Fall through to the one
        # that asks the filesystem rather than letting the guard fail open.
        pass
    try:
        return left.exists() and right.exists() and os.path.samefile(left, right)
    except (OSError, ValueError):
        return False


def _reject_a_state_path(config: Config, out_path: Path) -> None:
    """Refuse an `--out` that names configured persistent state.

    The open below replaces its file. Replacing an earlier *diagnostic* is the
    point, and the documented contract authorizes exactly that. photoflow's own durable
    state is not that: the operational audit log is the cross-run history the
    same record leans on, the catalog is the idempotency guarantee itself, and
    the coverage record is what the empty-period guard reads to know an earlier
    run saw the same window. Any of them named here would be truncated before
    anything checked, and the repo's copy-verify-delete invariant does not
    admit a destination that is destroyed before its replacement exists. The
    coverage record is the worst of the three to lose in place rather than
    outright: `CoverageRecord` parses whatever file it finds, so a zero-byte
    one raises out of `build_coverage` and stops every later `download` until
    somebody deletes it by hand.

    Only those configured targets are refused, and each is joined from the same
    name its own builder uses so this list cannot drift from what photoflow
    actually writes. An operator who names some other file is naming an output
    file, and this is not the place to second guess that.
    """
    for label, target in (
        ("the audit log", config.audit_log_dir / AUDIT_LOG_NAME),
        *(("the audit log", older) for older in rotated_files(config.audit_log_dir / AUDIT_LOG_NAME)),
        ("the catalog", config.catalog_path),
        ("the coverage record", config.audit_log_dir / COVERAGE_RECORD_NAME),
    ):
        if _is_the_same_file(out_path, target):
            raise ConfigError(
                f"--out would replace {label} at {target}. The diagnostic "
                "artifact is written fresh each run, so photoflow will not "
                "point it at its own state. Give --out a path of its own."
            )


def run_diagnose(
    config: Config,
    *,
    account_name: str,
    out_path: Path,
    stream: TextIO,
    interactive: bool,
) -> RunReport:
    """Run the targeted diagnostic check."""
    from photoflow.cli import (
        _console_code_prompt,
        _env_password_provider,
        _interactive_password_provider,
    )

    account = config.account(account_name)
    run_id = process_run_id()

    # 1. Initialize diagnostic log
    # `--out` is a single-run artifact, not the continuous operational audit
    # log. Replace any earlier diagnostic here, before the first record, so a
    # crash still leaves only records from this invocation. The summary
    # sidecar is replaced by the windowed delegate for the same reason. What
    # that replacement may not touch is photoflow's own state, so the two
    # configured state paths are refused before anything is opened.
    _reject_a_state_path(config, out_path)
    sink = AuditLog(out_path, run_id=run_id, append=False)
    set_failure_site(FailureSite.DIAGNOSE_SINK_OPEN)
    adapter = ICloudAdapter(account, sink)

    sink.emit(
        "diagnose.stream_state",
        {
            "stdin_is_none": sys.stdin is None,
            "stdout_is_none": sys.stdout is None,
            "stderr_is_none": sys.stderr is None,
        },
    )

    # 2. Authenticate
    auth = adapter.authenticate(
        password_provider=_interactive_password_provider(account)
        if interactive
        else _env_password_provider(account),
        code_prompt=_console_code_prompt if interactive else None,
    )
    if not auth.ok or auth.source is None:
        # The adapter has already written `auth.failed`, which says why the
        # sign-in failed. On its own that is one line in a file that otherwise
        # looks like a diagnostic run, and a file that exists reads as an
        # answer. So the run says, in the artifact itself, that it never
        # started: `run.blocked` is the terminal record, there is no
        # `run.started` and no `run.finished`, and the two events the section
        # 5.3 discrimination table consumes are absent because nothing was
        # measured, not because nothing was found.
        fields = _blocked_fields(account.name, auth.reason)
        sink.emit("run.blocked", fields)
        sink.close()
        statement = str(fields["statement"])
        report = RunReport(status=RunStatus.AUTH_REQUIRED, message=statement)
        print(auth.message, file=stream)
        print(statement, file=stream)
        return report

    # 3. Check stale_rscd_401_present
    stale_rscd_401 = getattr(auth.source, "stale_rscd_401_present", False)

    sink.emit(
        "run.started",
        {
            "account": account.name,
            "stale_rscd_401_present": stale_rscd_401,
        },
    )

    held_url: str | None = None
    first_observation: AssetObservation | None = None

    period = resolve_period(
        config.period.default,
        timezone=config.period.timezone,
        book_year_start=config.book_year_start,
    )

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        with Catalog(Path(tmpdir) / "scratch.sqlite") as scratch_index:

            def on_selected(observation: AssetObservation) -> None:
                nonlocal held_url, first_observation
                if held_url is None and observation.original_url:
                    held_url = observation.original_url
                    first_observation = observation

                    scratch_dest = Path(tmpdir) / f"first-{observation.asset_id[:7]}.bin"
                    adapter._stage(
                        auth.source,  # type: ignore
                        observation,
                        scratch_dest,
                        scratch_index,
                        url=held_url,
                        expected_size=observation.byte_size,
                        event_prefix="diagnose.first",
                    )

            # 4. Walk the library
            enum_result = adapter.enumerate_period(
                auth.source, period, on_selected=on_selected
            )

            # 5. Re-fetch the held URL
            if held_url and first_observation:
                scratch_dest = Path(tmpdir) / f"second-{first_observation.asset_id[:7]}.bin"
                adapter._stage(
                    auth.source,
                    first_observation,
                    scratch_dest,
                    scratch_index,
                    url=held_url,
                    expected_size=first_observation.byte_size,
                    event_prefix="diagnose.second",
                )

    # 7. Emit summary histogram line
    sink.emit(
        "run.finished",
        {
            "account": account.name,
            **{name: dict(buckets) for name, buckets in adapter.histogram().items()},
        },
    )
    sink.close()

    if not enum_result.complete:
        return RunReport(status=RunStatus.INCOMPLETE, message="Enumeration incomplete")

    return RunReport(status=RunStatus.OK)
