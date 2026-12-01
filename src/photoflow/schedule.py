"""The Windows Task Scheduler task that runs `photoflow sync` unattended.

Slice 7. The owner wants the whole chain to run on its own on his Windows
machine, scheduled by a human once. `photoflow schedule install` writes one
task, `schedule show` prints it and `schedule remove` deletes it. Everything
goes through `schtasks.exe`, which every Windows carries and which needs no
elevation for a task that runs as the current user.

The task is written as Task Scheduler XML rather than as `schtasks /Create`
flags, because the flags cannot set a working directory and the working
directory matters twice. Relative paths in the config (`catalog`,
`audit_log_dir`, `session_dir`, a local source's `path`) are judged from
the working directory when the config loads, so the task must start where
`schedule install` was run, or a config that works by hand would open a
second catalog, a second set of sessions and a second library when the
task runs it. And the windowed exe writes its last-run summary to the
working directory, so the owner finds it where he installed the task. The
XML names the exe that is running now (the onefile `PhotoFlow.exe` when
frozen, `python -m photoflow.cli` from a checkout), the config path
resolved absolute, the folder `schedule install` ran from as the working
directory, and the current user with an interactive logon and the lowest
run level. Task Scheduler's own export format is UTF-16, so the file is
written that way.

Off Windows `schtasks` does not exist. The commands then print the task
definition and the command they would run, and exit 0: the tests run on
Linux, and so does CI, and a dry description beats a traceback. The
`schtasks` call itself is injectable so the Windows path is tested too,
against a fake.
"""

from __future__ import annotations

import csv
import getpass
import io
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO
from xml.sax.saxutils import escape

from photoflow.exit_codes import ExitCode
from photoflow.runtime import describe_config_path, is_frozen

__all__ = [
    "CommandResult",
    "DEFAULT_START_TIME",
    "TASK_NAME",
    "TASK_FILE_NAME",
    "TaskDefinition",
    "ScheduleError",
    "build_definition",
    "install_task",
    "next_run_time",
    "remove_task",
    "run_schtasks",
    "show_task",
    "task_xml",
]

#: The task's name in Task Scheduler. Shown in the Task Scheduler window
#: under the library root, and what `schedule show`, `schedule remove` and
#: `status` ask `schtasks` about.
TASK_NAME = "PhotoFlow sync"

#: The XML definition, kept in the log folder so `schedule show` off Windows
#: and a curious owner can read what was installed.
TASK_FILE_NAME = "photoflow-sync-task.xml"

#: When the task runs when `--at` is not given: two in the morning, local
#: time, every day.
DEFAULT_START_TIME = "02:00"

#: The longest one sync may run before Task Scheduler stops it. A first run
#: over a big period can take hours; a run that is still going after twelve
#: is stuck, and the next scheduled start would otherwise be ignored forever.
EXECUTION_TIME_LIMIT = "PT12H"

_TIME_RE = re.compile(r"^(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)$")


class ScheduleError(Exception):
    """A schedule argument or a `schtasks` outcome that stops the command. Exit 1."""


@dataclass(frozen=True)
class CommandResult:
    """What one `schtasks` invocation returned."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class TaskDefinition:
    """Everything the task XML says, in photoflow's own terms."""

    name: str
    command: str
    arguments: str
    working_directory: str
    start_time: str
    every_hours: int | None
    user: str
    log_dir: str
    config_path: str

    def describe(self) -> list[str]:
        """The human lines `schedule show` prints beside the XML."""
        when = f"daily at {self.start_time}"
        if self.every_hours is not None:
            when += f", then every {self.every_hours} hour(s)"
        return [
            f"task: {self.name}",
            f"runs: {when}, as {self.user}, no elevation",
            f"command: {self.command} {self.arguments}",
            f"working folder: {self.working_directory} (relative config paths are judged from here)",
            f"logs: {self.log_dir} (sync-YYYYMMDD-HHMMSS.log, last 30 kept)",
        ]


def build_definition(
    *,
    config_path: Path,
    log_dir: Path,
    at: str | None = None,
    every: int | None = None,
    executable: str | None = None,
    frozen: bool | None = None,
    user: str | None = None,
    working_dir: Path | None = None,
) -> TaskDefinition:
    """Resolve the task from the arguments and the running program.

    `at` is `HH:MM` local time (default `DEFAULT_START_TIME`); `every` is a
    repeat interval in hours, 1 to 23, applied after the daily start. Both
    are validated here so a bad value is a `ScheduleError` and not a
    `schtasks` message in a language of its own.

    `working_dir` is where the task starts; by default the directory this
    command is running in, resolved absolute. That keeps a relative path in
    the config meaning the same file for the scheduled run as for the hand
    run that installed it.
    """
    start = (at or DEFAULT_START_TIME).strip()
    match = _TIME_RE.match(start)
    if match is None:
        raise ScheduleError(f"--at must be HH:MM on a 24-hour clock, not {start!r}")
    start = f"{int(match.group('hour')):02d}:{match.group('minute')}"
    if every is not None and (isinstance(every, bool) or not 1 <= every <= 23):
        raise ScheduleError(f"--every must be a whole number of hours from 1 to 23, not {every!r}")
    program = executable if executable is not None else sys.executable
    is_exe = frozen if frozen is not None else is_frozen()
    config_text = describe_config_path(config_path)
    if is_exe:
        arguments = f'--config "{config_text}" sync'
    else:
        arguments = f'-m photoflow.cli --config "{config_text}" sync'
    return TaskDefinition(
        name=TASK_NAME,
        command=program,
        arguments=arguments,
        working_directory=str((Path(working_dir) if working_dir is not None else Path.cwd()).resolve()),
        start_time=start,
        every_hours=every,
        user=user if user is not None else _current_user(),
        log_dir=str(Path(log_dir).resolve()),
        config_path=config_text,
    )


def _current_user() -> str:
    """`DOMAIN\\user` on Windows, the login name elsewhere. Never raises."""
    domain = os.environ.get("USERDOMAIN", "").strip()
    name = os.environ.get("USERNAME", "").strip()
    if not name:
        try:
            name = getpass.getuser()
        except Exception:  # noqa: BLE001 - no account name is still a usable definition
            name = "current user"
    return f"{domain}\\{name}" if domain else name


def task_xml(definition: TaskDefinition, *, today: datetime | None = None) -> str:
    """The Task Scheduler 1.2 XML for `definition`.

    Every value is XML-escaped. The start boundary is today's date at the
    start time; Task Scheduler runs a daily trigger whose first boundary has
    passed at the next day's time, so no date arithmetic is needed.
    """
    day = (today or datetime.now()).date().isoformat()
    repetition = ""
    if definition.every_hours is not None:
        repetition = (
            "      <Repetition>\n"
            f"        <Interval>PT{definition.every_hours}H</Interval>\n"
            "        <Duration>P1D</Duration>\n"
            "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
            "      </Repetition>\n"
        )
    description = f"PhotoFlow unattended sync. Logs: {definition.log_dir}. Config: {definition.config_path}"
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{escape(description)}</Description>\n"
        f"    <URI>\\{escape(definition.name)}</URI>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <CalendarTrigger>\n"
        f"      <StartBoundary>{day}T{definition.start_time}:00</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        f"{repetition}"
        "      <ScheduleByDay>\n"
        "        <DaysInterval>1</DaysInterval>\n"
        "      </ScheduleByDay>\n"
        "    </CalendarTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{escape(definition.user)}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        f"    <ExecutionTimeLimit>{EXECUTION_TIME_LIMIT}</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{escape(definition.command)}</Command>\n"
        f"      <Arguments>{escape(definition.arguments)}</Arguments>\n"
        f"      <WorkingDirectory>{escape(definition.working_directory)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def run_schtasks(args: Sequence[str]) -> CommandResult:
    """Run `schtasks` with `args`. The real runner; tests inject a fake.

    A missing `schtasks` (not Windows, or a stripped image) is reported as a
    failed result with the reason in `stderr`, so callers have one shape to
    handle.
    """
    try:
        completed = subprocess.run(
            ["schtasks", *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            # A console program run from the windowed exe; no window for it.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CommandResult(returncode=1, stderr=f"schtasks could not be run: {exc}")
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


def _is_windows(platform: str | None) -> bool:
    return (platform if platform is not None else sys.platform).startswith("win")


def _create_args(task_file: Path) -> list[str]:
    return ["/Create", "/TN", TASK_NAME, "/XML", str(task_file), "/F"]


def _query_xml_args() -> list[str]:
    return ["/Query", "/TN", TASK_NAME, "/XML", "ONE"]


def _query_csv_args() -> list[str]:
    return ["/Query", "/TN", TASK_NAME, "/FO", "CSV", "/V"]


def _delete_args() -> list[str]:
    return ["/Delete", "/TN", TASK_NAME, "/F"]


def install_task(
    definition: TaskDefinition,
    *,
    stream: TextIO,
    run: Callable[[Sequence[str]], CommandResult] | None = None,
    platform: str | None = None,
    today: datetime | None = None,
) -> int:
    """Register the task with `schtasks`, then save its XML into the log folder.

    On Windows the saved XML is only ever what Task Scheduler accepted: the
    definition goes to a temporary file for `schtasks`, and replaces the saved
    one only after registration succeeds. Off Windows: write the XML all the
    same (so `show` has it), print the definition and the command that would
    register it, exit 0.
    """
    runner = run if run is not None else run_schtasks
    log_dir = Path(definition.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    task_file = log_dir / TASK_FILE_NAME
    xml = task_xml(definition, today=today)
    windows = _is_windows(platform)
    pending = task_file.with_name(task_file.name + ".new")
    written = pending if windows else task_file
    written.write_text(xml, encoding="utf-16")
    for line in definition.describe():
        print(line, file=stream)
    print(f"task definition: {task_file}", file=stream)
    if not windows:
        print(f"not Windows: would run: {' '.join(['schtasks', *_create_args(task_file)])}", file=stream)
        print(xml.rstrip(), file=stream)
        return int(ExitCode.OK)
    try:
        result = runner(_create_args(pending))
        if result.returncode != 0:
            raise ScheduleError(
                f"schtasks could not create the task (exit {result.returncode}): "
                f"{(result.stderr or result.stdout).strip()}"
            )
        os.replace(pending, task_file)
    finally:
        pending.unlink(missing_ok=True)
    print(f"installed: {TASK_NAME}", file=stream)
    when = next_run_time(run=runner, platform=platform)
    if when:
        print(f"next run: {when}", file=stream)
    return int(ExitCode.OK)


def show_task(
    *,
    log_dir: Path,
    stream: TextIO,
    run: Callable[[Sequence[str]], CommandResult] | None = None,
    platform: str | None = None,
    fallback: TaskDefinition | None = None,
) -> int:
    """Print the installed task: the XML Task Scheduler holds and the next run time.

    Off Windows, print the XML `install` saved in the log folder, or, when
    none was saved, the definition `install` would write today.
    """
    runner = run if run is not None else run_schtasks
    task_file = Path(log_dir) / TASK_FILE_NAME
    if not _is_windows(platform):
        print(f"not Windows: Task Scheduler is not available here; task would be {TASK_NAME!r}", file=stream)
        if task_file.exists():
            print(f"task definition saved by schedule install: {task_file}", file=stream)
            print(task_file.read_text(encoding="utf-16").rstrip(), file=stream)
        elif fallback is not None:
            for line in fallback.describe():
                print(line, file=stream)
            print(task_xml(fallback).rstrip(), file=stream)
        return int(ExitCode.OK)
    result = runner(_query_xml_args())
    if result.returncode != 0:
        print(f"no task named {TASK_NAME!r} is installed (photoflow schedule install)", file=stream)
        return int(ExitCode.OK)
    print(result.stdout.rstrip(), file=stream)
    when = next_run_time(run=runner, platform=platform)
    print(f"next run: {when if when else 'not scheduled'}", file=stream)
    return int(ExitCode.OK)


def remove_task(
    *,
    stream: TextIO,
    run: Callable[[Sequence[str]], CommandResult] | None = None,
    platform: str | None = None,
) -> int:
    """Delete the task. A task that is not there is already removed, exit 0."""
    runner = run if run is not None else run_schtasks
    command = " ".join(["schtasks", *_delete_args()])
    if not _is_windows(platform):
        print(f"not Windows: would run: {command}", file=stream)
        return int(ExitCode.OK)
    if runner(_query_xml_args()).returncode != 0:
        print(f"no task named {TASK_NAME!r} is installed; nothing to remove", file=stream)
        return int(ExitCode.OK)
    result = runner(_delete_args())
    if result.returncode != 0:
        raise ScheduleError(
            f"schtasks could not delete the task (exit {result.returncode}): "
            f"{(result.stderr or result.stdout).strip()}"
        )
    print(f"removed: {TASK_NAME}", file=stream)
    return int(ExitCode.OK)


def next_run_time(
    *,
    run: Callable[[Sequence[str]], CommandResult] | None = None,
    platform: str | None = None,
) -> str | None:
    """The task's next run time as `schtasks` prints it (local clock), or None.

    None when not on Windows, when no task is installed, or when the output
    cannot be read. `schtasks /FO CSV /V` prints one header row and one row
    per trigger; the `Next Run Time` column is read by name so a column
    order that differs between Windows builds does not matter. Never raises.
    """
    if not _is_windows(platform):
        return None
    runner = run if run is not None else run_schtasks
    try:
        result = runner(_query_csv_args())
    except Exception:  # noqa: BLE001 - a status line must not crash status
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        rows = list(csv.reader(io.StringIO(result.stdout)))
    except csv.Error:
        return None
    if len(rows) < 2:
        return None
    header = [column.strip().lower() for column in rows[0]]
    try:
        column = header.index("next run time")
    except ValueError:
        return None
    for row in rows[1:]:
        if len(row) > column and row[column].strip():
            value = row[column].strip()
            if value.upper() in {"N/A", "DISABLED"}:
                return None
            return value
    return None
