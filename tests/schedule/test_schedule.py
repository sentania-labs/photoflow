"""`photoflow schedule` against a fake `schtasks`, the task XML, the toast, and the delegate's unattended rule."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import pytest

from photoflow import notify
from photoflow.cli import ConfigError, load_config, main, run_schedule_command
from photoflow.gui import delegate
from photoflow.schedule import (
    DEFAULT_START_TIME,
    TASK_FILE_NAME,
    TASK_NAME,
    CommandResult,
    ScheduleError,
    build_definition,
    install_task,
    next_run_time,
    remove_task,
    show_task,
    task_xml,
)

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"

[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"
"""

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

CSV_WITH_NEXT_RUN = (
    '"HostName","TaskName","Next Run Time","Status","Logon Mode"\r\n'
    '"DESK","\\PhotoFlow sync","10/25/2026 2:00:00 AM","Ready","Interactive only"\r\n'
)


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return path


class FakeSchtasks:
    """A `schtasks` that remembers one task, as the real one would."""

    def __init__(self, *, installed: bool = False, fail_create: bool = False) -> None:
        self.installed = installed
        self.fail_create = fail_create
        self.calls: list[list[str]] = []
        self.xml_written: str | None = None

    def __call__(self, args) -> CommandResult:
        args = list(args)
        self.calls.append(args)
        verb = args[0]
        if verb == "/Create":
            if self.fail_create:
                return CommandResult(returncode=1, stderr="ERROR: Access is denied.")
            self.xml_written = Path(args[args.index("/XML") + 1]).read_text(encoding="utf-16")
            self.installed = True
            return CommandResult(returncode=0, stdout=f'SUCCESS: The scheduled task "{TASK_NAME}" has successfully been created.')
        if verb == "/Query":
            if not self.installed:
                return CommandResult(returncode=1, stderr="ERROR: The system cannot find the file specified.")
            if "/XML" in args:
                return CommandResult(returncode=0, stdout=self.xml_written or "<Task/>")
            return CommandResult(returncode=0, stdout=CSV_WITH_NEXT_RUN)
        if verb == "/Delete":
            self.installed = False
            return CommandResult(returncode=0, stdout="SUCCESS")
        return CommandResult(returncode=1, stderr="unknown verb")


# ----------------------------------------------------------------------
# The definition and its XML
# ----------------------------------------------------------------------


def test_the_definition_names_the_running_program_the_config_and_the_log_folder(tmp_path: Path) -> None:
    definition = build_definition(
        config_path=tmp_path / "config.toml",
        log_dir=tmp_path / "logs",
        executable=r"C:\Tools\PhotoFlow.exe",
        frozen=True,
        user=r"DESK\scott",
        working_dir=tmp_path / "here",
    )
    assert definition.command == r"C:\Tools\PhotoFlow.exe"
    assert definition.arguments == f'--config "{(tmp_path / "config.toml").resolve()}" sync'
    assert definition.working_directory == str((tmp_path / "here").resolve())
    assert definition.log_dir == str((tmp_path / "logs").resolve())
    assert definition.start_time == DEFAULT_START_TIME and definition.every_hours is None
    assert definition.user == r"DESK\scott"
    lines = definition.describe()
    assert lines[0] == f"task: {TASK_NAME}"
    assert lines[1] == r"runs: daily at 02:00, as DESK\scott, no elevation"


def test_a_source_checkout_runs_the_module_through_the_interpreter(tmp_path: Path) -> None:
    definition = build_definition(
        config_path=tmp_path / "c.toml", log_dir=tmp_path, executable="/usr/bin/python3", frozen=False, user="me"
    )
    assert definition.command == "/usr/bin/python3"
    assert definition.arguments.startswith("-m photoflow.cli --config ")


@pytest.mark.parametrize("at", ["7:05", "07:05", "23:59", "0:00"])
def test_start_times_are_normalized(tmp_path: Path, at: str) -> None:
    definition = build_definition(config_path=tmp_path / "c", log_dir=tmp_path, at=at, user="me")
    hour, minute = at.split(":")
    assert definition.start_time == f"{int(hour):02d}:{minute}"


@pytest.mark.parametrize("at", ["24:00", "2:5", "noon", "02:60", ""])
def test_a_bad_start_time_is_refused(tmp_path: Path, at: str) -> None:
    with pytest.raises(ScheduleError, match="--at must be HH:MM"):
        build_definition(config_path=tmp_path / "c", log_dir=tmp_path, at=at or " ", user="me")


@pytest.mark.parametrize("every", [0, 24, -1, True])
def test_a_bad_repeat_interval_is_refused(tmp_path: Path, every) -> None:
    with pytest.raises(ScheduleError, match="--every must be"):
        build_definition(config_path=tmp_path / "c", log_dir=tmp_path, every=every, user="me")


def test_the_xml_is_a_task_scheduler_task_with_the_working_folder_and_the_user(tmp_path: Path) -> None:
    definition = build_definition(
        config_path=tmp_path / "config.toml",
        log_dir=tmp_path / "logs",
        at="03:30",
        every=6,
        executable=r"C:\Tools\PhotoFlow.exe",
        frozen=True,
        user="DESK\\scott & co",
        working_dir=tmp_path / "here",
    )
    text = task_xml(definition, today=datetime(2026, 10, 24, 15, 0))
    assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    root = ET.fromstring(text.split("\n", 1)[1])
    assert root.tag == "{http://schemas.microsoft.com/windows/2004/02/mit/task}Task"
    assert root.find("t:Triggers/t:CalendarTrigger/t:StartBoundary", NS).text == "2026-10-24T03:30:00"
    assert root.find("t:Triggers/t:CalendarTrigger/t:Repetition/t:Interval", NS).text == "PT6H"
    assert root.find("t:Triggers/t:CalendarTrigger/t:ScheduleByDay/t:DaysInterval", NS).text == "1"
    assert root.find("t:Principals/t:Principal/t:UserId", NS).text == "DESK\\scott & co"
    assert root.find("t:Principals/t:Principal/t:LogonType", NS).text == "InteractiveToken"
    assert root.find("t:Principals/t:Principal/t:RunLevel", NS).text == "LeastPrivilege"
    assert root.find("t:Settings/t:MultipleInstancesPolicy", NS).text == "IgnoreNew"
    exec_ = root.find("t:Actions/t:Exec", NS)
    assert exec_.find("t:Command", NS).text == r"C:\Tools\PhotoFlow.exe"
    assert exec_.find("t:Arguments", NS).text == f'--config "{(tmp_path / "config.toml").resolve()}" sync'
    assert exec_.find("t:WorkingDirectory", NS).text == str((tmp_path / "here").resolve())
    assert str(tmp_path / "logs") in root.find("t:RegistrationInfo/t:Description", NS).text


def test_the_working_directory_defaults_to_where_install_runs(tmp_path: Path, monkeypatch) -> None:
    here = tmp_path / "run-from-here"
    here.mkdir()
    monkeypatch.chdir(here)
    definition = build_definition(config_path=tmp_path / "c.toml", log_dir=tmp_path / "logs", user="me")
    assert definition.working_directory == str(here.resolve())
    assert "relative config paths are judged from here" in definition.describe()[3]


def test_without_every_there_is_no_repetition(tmp_path: Path) -> None:
    definition = build_definition(config_path=tmp_path / "c", log_dir=tmp_path, user="me")
    root = ET.fromstring(task_xml(definition).split("\n", 1)[1])
    assert root.find("t:Triggers/t:CalendarTrigger/t:Repetition", NS) is None


# ----------------------------------------------------------------------
# install, show, remove against the fake schtasks
# ----------------------------------------------------------------------


def test_install_writes_the_xml_registers_it_and_prints_the_next_run(tmp_path: Path) -> None:
    fake = FakeSchtasks()
    definition = build_definition(config_path=tmp_path / "c.toml", log_dir=tmp_path / "logs", user="me")
    stream = io.StringIO()
    code = install_task(definition, stream=stream, run=fake, platform="win32")
    assert code == 0
    task_file = tmp_path / "logs" / TASK_FILE_NAME
    assert task_file.exists()
    pending = task_file.with_name(task_file.name + ".new")
    assert fake.calls[0] == ["/Create", "/TN", TASK_NAME, "/XML", str(pending), "/F"]
    assert fake.xml_written == task_file.read_text(encoding="utf-16")
    assert not pending.exists()
    assert fake.calls[1][:2] == ["/Query", "/TN"]
    out = stream.getvalue()
    assert f"installed: {TASK_NAME}" in out
    assert "next run: 10/25/2026 2:00:00 AM" in out
    assert f"task definition: {task_file}" in out


def test_install_reports_a_refusing_schtasks_as_an_error(tmp_path: Path) -> None:
    fake = FakeSchtasks(fail_create=True)
    definition = build_definition(config_path=tmp_path / "c.toml", log_dir=tmp_path / "logs", user="me")
    with pytest.raises(ScheduleError, match="Access is denied"):
        install_task(definition, stream=io.StringIO(), run=fake, platform="win32")


def test_a_refused_install_saves_no_xml_and_leaves_a_previous_one_untouched(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    task_file = logs / TASK_FILE_NAME
    first = build_definition(config_path=tmp_path / "c.toml", log_dir=logs, user="me")
    with pytest.raises(ScheduleError, match="Access is denied"):
        install_task(first, stream=io.StringIO(), run=FakeSchtasks(fail_create=True), platform="win32")
    assert not task_file.exists()
    assert list(logs.iterdir()) == []

    install_task(first, stream=io.StringIO(), run=FakeSchtasks(), platform="win32")
    saved = task_file.read_bytes()
    later = build_definition(config_path=tmp_path / "c.toml", log_dir=logs, user="me", at="05:45")
    with pytest.raises(ScheduleError, match="Access is denied"):
        install_task(later, stream=io.StringIO(), run=FakeSchtasks(fail_create=True), platform="win32")
    assert task_file.read_bytes() == saved
    assert [p.name for p in logs.iterdir()] == [TASK_FILE_NAME]


def test_show_prints_the_installed_task_and_its_next_run(tmp_path: Path) -> None:
    fake = FakeSchtasks()
    definition = build_definition(config_path=tmp_path / "c.toml", log_dir=tmp_path / "logs", user="me")
    install_task(definition, stream=io.StringIO(), run=fake, platform="win32")
    stream = io.StringIO()
    assert show_task(log_dir=tmp_path / "logs", stream=stream, run=fake, platform="win32") == 0
    out = stream.getvalue()
    assert "<WorkingDirectory>" in out
    assert out.rstrip().endswith("next run: 10/25/2026 2:00:00 AM")


def test_show_with_no_task_says_so_and_exits_zero(tmp_path: Path) -> None:
    stream = io.StringIO()
    assert show_task(log_dir=tmp_path, stream=stream, run=FakeSchtasks(), platform="win32") == 0
    assert "no task named 'PhotoFlow sync' is installed" in stream.getvalue()


def test_remove_deletes_the_task_and_a_second_remove_is_a_no_op(tmp_path: Path) -> None:
    fake = FakeSchtasks(installed=True)
    stream = io.StringIO()
    assert remove_task(stream=stream, run=fake, platform="win32") == 0
    assert fake.calls[-1] == ["/Delete", "/TN", TASK_NAME, "/F"]
    assert f"removed: {TASK_NAME}" in stream.getvalue()
    stream = io.StringIO()
    assert remove_task(stream=stream, run=fake, platform="win32") == 0
    assert "nothing to remove" in stream.getvalue()
    assert fake.calls[-1][0] == "/Query", "a missing task is not deleted"


def test_next_run_time_reads_the_column_by_name_and_declines_politely() -> None:
    assert next_run_time(run=FakeSchtasks(installed=True), platform="win32") == "10/25/2026 2:00:00 AM"
    assert next_run_time(run=FakeSchtasks(installed=False), platform="win32") is None
    assert next_run_time(run=FakeSchtasks(installed=True), platform="linux") is None
    reordered = lambda args: CommandResult(0, '"Next Run Time","TaskName"\r\n"N/A","\\PhotoFlow sync"\r\n')  # noqa: E731
    assert next_run_time(run=reordered, platform="win32") is None
    garbage = lambda args: CommandResult(0, "not,a,header\r\nx,y,z\r\n")  # noqa: E731
    assert next_run_time(run=garbage, platform="win32") is None

    def raises(args):
        raise OSError("boom")

    assert next_run_time(run=raises, platform="win32") is None


# ----------------------------------------------------------------------
# Off Windows: the commands print what they would do
# ----------------------------------------------------------------------


def test_off_windows_install_show_and_remove_print_the_definition_and_exit_zero(tmp_path: Path) -> None:
    fake = FakeSchtasks()
    definition = build_definition(config_path=tmp_path / "c.toml", log_dir=tmp_path / "logs", user="me")
    stream = io.StringIO()
    assert install_task(definition, stream=stream, run=fake, platform="linux") == 0
    out = stream.getvalue()
    assert fake.calls == [], "nothing was run"
    assert "not Windows: would run: schtasks /Create /TN PhotoFlow sync /XML " in out
    assert "<Task version=\"1.2\"" in out
    assert (tmp_path / "logs" / TASK_FILE_NAME).exists()

    stream = io.StringIO()
    assert show_task(log_dir=tmp_path / "logs", stream=stream, run=fake, platform="linux") == 0
    assert "task definition saved by schedule install" in stream.getvalue()
    assert "<WorkingDirectory>" in stream.getvalue()

    stream = io.StringIO()
    assert remove_task(stream=stream, run=fake, platform="linux") == 0
    assert "would run: schtasks /Delete /TN PhotoFlow sync /F" in stream.getvalue()
    assert fake.calls == []


def test_off_windows_show_with_nothing_saved_prints_the_default_definition(tmp_path: Path) -> None:
    definition = build_definition(config_path=tmp_path / "c.toml", log_dir=tmp_path / "logs", user="me")
    stream = io.StringIO()
    assert show_task(log_dir=tmp_path / "logs", stream=stream, platform="linux", fallback=definition) == 0
    assert "runs: daily at 02:00, as me, no elevation" in stream.getvalue()


# ----------------------------------------------------------------------
# Through the CLI
# ----------------------------------------------------------------------


def test_the_schedule_commands_through_main_on_this_host(config_path: Path, tmp_path: Path) -> None:
    stream = io.StringIO()
    code = main(["--config", str(config_path), "schedule", "install", "--at", "4:15", "--every", "3"], stream=stream)
    assert code == 0, stream.getvalue()
    out = stream.getvalue()
    assert "runs: daily at 04:15, then every 3 hour(s)" in out
    assert f'--config "{config_path.resolve()}" sync' in out
    assert str((tmp_path / "logs").resolve()) in out
    assert f"working folder: {Path.cwd().resolve()}" in out
    stream = io.StringIO()
    assert main(["--config", str(config_path), "schedule", "show"], stream=stream) == 0
    stream = io.StringIO()
    assert main(["--config", str(config_path), "schedule", "remove"], stream=stream) == 0


RELATIVE_CONFIG = """
[paths]
staging_root = "staging"
catalog = "catalog.sqlite"
audit_log_dir = "logs"
library_root = "library"

[period]
timezone = "America/Chicago"

[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "sessions/primary"

[[local_sources]]
name = "exports"
path = "source"
"""


def _config_paths(config) -> dict[str, Path]:
    return {
        "catalog": config.catalog_path.resolve(),
        "staging": config.staging_root.resolve(),
        "library": config.library_root.resolve(),
        "logs": config.audit_log_dir.resolve(),
        "session": config.accounts[0].session_dir.resolve(),
        "source": config.local_sources[0].path.resolve(),
    }


def test_the_scheduled_run_sees_the_same_paths_as_the_hand_run_that_installed_it(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression: a config with relative paths must mean the same files from the task's working folder.

    The task used to start in the log folder, so `catalog = "catalog.sqlite"`
    became `<root>/logs/catalog.sqlite` for the scheduled run and the hand
    run's catalog, sessions and sources were abandoned.
    """
    root = tmp_path / "photoflow"
    (root / "source").mkdir(parents=True)
    config_path = root / "config.toml"
    config_path.write_text(RELATIVE_CONFIG, encoding="utf-8")
    monkeypatch.chdir(root)
    by_hand = _config_paths(load_config(config_path))
    assert by_hand["catalog"] == (root / "catalog.sqlite").resolve()

    stream = io.StringIO()
    code = main(["--config", str(config_path), "schedule", "install"], stream=stream)
    assert code == 0, stream.getvalue()
    xml = (root / "logs" / TASK_FILE_NAME).read_text(encoding="utf-16")
    exec_ = ET.fromstring(xml.split("\n", 1)[1]).find("t:Actions/t:Exec", NS)
    working_directory = Path(exec_.find("t:WorkingDirectory", NS).text)
    assert working_directory == root.resolve()
    assert working_directory != (root / "logs").resolve()

    monkeypatch.chdir(working_directory)
    scheduled = _config_paths(load_config(Path(exec_.find("t:Arguments", NS).text.split('"')[1])))
    assert scheduled == by_hand
    assert scheduled["source"].is_dir(), "the local source the hand run imports still exists for the task"


def test_a_bad_schedule_argument_is_a_config_error_through_main(config_path: Path) -> None:
    stream = io.StringIO()
    assert main(["--config", str(config_path), "schedule", "install", "--at", "25:00"], stream=stream) == 1
    assert "photoflow: --at must be HH:MM" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(config_path), "schedule", "install", "--every", "0"], stream=stream) == 1
    assert "--every must be" in stream.getvalue()


def test_run_schedule_command_wraps_a_refusing_schtasks(config_path: Path) -> None:
    config = load_config(config_path)
    with pytest.raises(ConfigError, match="could not create"):
        run_schedule_command(
            config,
            action="install",
            config_path=config_path,
            at=None,
            every=None,
            stream=io.StringIO(),
            run=FakeSchtasks(fail_create=True),
            platform="win32",
        )


# ----------------------------------------------------------------------
# The toast
# ----------------------------------------------------------------------


def test_the_toast_runs_powershell_with_the_words_in_the_environment() -> None:
    calls: list[tuple] = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))

        class Done:
            returncode = 0

        return Done()

    assert notify.raise_toast("Title here", "Body <with> & markup", runner=runner, platform="win32") is True
    argv, kwargs = calls[0]
    assert argv[:2] == ["powershell", "-NoProfile"]
    assert "-NonInteractive" in argv and argv[-1] == notify.TOAST_SCRIPT
    assert kwargs["env"]["PHOTOFLOW_TOAST_TITLE"] == "Title here"
    assert kwargs["env"]["PHOTOFLOW_TOAST_BODY"] == "Body <with> & markup"
    assert "Body <with>" not in argv[-1], "the words travel in the environment, not the script"
    assert kwargs["timeout"] == notify.TOAST_TIMEOUT_SECONDS


def test_the_toast_declines_off_windows_and_on_any_failure() -> None:
    def must_not_run(*a, **k):
        pytest.fail("no toast process off Windows")

    assert notify.raise_toast("t", "b", runner=must_not_run, platform="linux") is False

    def raises(*a, **k):
        raise FileNotFoundError("powershell")

    assert notify.raise_toast("t", "b", runner=raises, platform="win32") is False

    def nonzero(*a, **k):
        class Done:
            returncode = 1

        return Done()

    assert notify.raise_toast("t", "b", runner=nonzero, platform="win32") is False


# ----------------------------------------------------------------------
# The windowed exe does not block a scheduled sync with a dialog
# ----------------------------------------------------------------------


class Notifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, title: str, body: str) -> bool:
        self.calls.append((title, body))
        return True


def test_a_failed_sync_through_the_delegate_writes_the_summary_and_shows_no_dialog(
    monkeypatch, tmp_path: Path
) -> None:
    from photoflow import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "main", lambda argv, stream=None: 3)
    notifier = Notifier()
    assert delegate.run(["--config", "C:/x/config.toml", "sync"], notify=notifier, last_resort=notifier) == 3
    assert notifier.calls == []
    assert (tmp_path / delegate.FALLBACK_SUMMARY_NAME).exists()


def test_a_failed_download_through_the_delegate_still_shows_the_dialog(monkeypatch, tmp_path: Path) -> None:
    from photoflow import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "main", lambda argv, stream=None: 3)
    notifier = Notifier()
    assert delegate.run(["download", "--account", "x"], notify=notifier) == 3
    assert len(notifier.calls) == 1


def test_the_unattended_rule_reads_the_first_bare_token_only() -> None:
    assert delegate._is_unattended(["sync"])
    assert delegate._is_unattended(["--config", "sync", "sync", "--dry-run"])
    assert not delegate._is_unattended(["--config", "sync"])
    assert not delegate._is_unattended(["download", "--account", "sync"])
    assert not delegate._is_unattended([])
