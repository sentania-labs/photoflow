'Photoflow-owned exit codes.'

from __future__ import annotations

from enum import IntEnum, StrEnum

__all__ = ["ExitCode", "RunStatus", "exit_code_for"]


class ExitCode(IntEnum):
    """The complete set of process exit codes photoflow may produce."""

    OK = 0
    CONFIG_ERROR = 1
    AUTH_REQUIRED = 2
    INCOMPLETE = 3


class RunStatus(StrEnum):
    """What actually happened, at the granularity the run report needs.

    Several statuses map onto the same exit code on purpose. The exit code is
    what a scheduled task can act on; the status is what the run record says.
    """

    #: Enumeration covered the whole period and every selected asset resolved.
    OK = "ok"

    #: Enumeration completed and the period genuinely held no assets. This is
    #: a successful run the documented contract narrowed the empty-period guard), so
    #: it exits 0. It is reported under its own name so that "nothing to do"
    #: never reads the same as "found and downloaded things".
    EMPTY_PERIOD = "empty_period"

    #: Enumeration did not reach the end of the library, or at least one
    #: selected asset failed to download. Re-running is safe and will retry.
    INCOMPLETE = "incomplete"
    STOPPED = "stopped"

    #: No usable session and no human present to make one.
    AUTH_REQUIRED = "auth_required"

    #: Bad config, bad arguments, or an unusable environment. The run never
    #: started, so nothing was enumerated and nothing was written.
    CONFIG_ERROR = "config_error"


_EXIT_CODES: dict[RunStatus, ExitCode] = {
    RunStatus.OK: ExitCode.OK,
    RunStatus.EMPTY_PERIOD: ExitCode.OK,
    RunStatus.INCOMPLETE: ExitCode.INCOMPLETE,
    RunStatus.STOPPED: ExitCode.INCOMPLETE,
    RunStatus.AUTH_REQUIRED: ExitCode.AUTH_REQUIRED,
    RunStatus.CONFIG_ERROR: ExitCode.CONFIG_ERROR,
}


def exit_code_for(status: RunStatus) -> ExitCode:
    """Map a run status onto the process exit code.

    Total by construction: every member of RunStatus has an entry, and a new
    member without one fails here rather than silently exiting 0.
    """
    try:
        return _EXIT_CODES[status]
    except KeyError:  # pragma: no cover - guards a future enum addition
        raise AssertionError(f"no exit code defined for run status {status!r}") from None
