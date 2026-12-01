'Real startup wiring: the components the entry point actually builds.'

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.exit_codes import ExitCode
from photoflow.icloud import adapter as adapter_module
from photoflow.icloud.fake import FakeSource
from photoflow.icloud.ports import AuditSink, HashIndex

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/New_York"
book_year_start_month = 4
book_year_start_day = 1
default = "last-month"

[[accounts]]
name = "scott"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/scott"
"""


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return path


@pytest.fixture
def config(config_path: Path) -> cli.Config:
    return cli.load_config(config_path)


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """No network, no prompt. Any attempt at either fails the test."""

    def no_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError("startup prompted for input")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(cli.getpass, "getpass", no_prompt)

    def fake_upstream(**_: object) -> FakeSource:
        return FakeSource([])

    monkeypatch.setattr(adapter_module, "open_upstream_source", fake_upstream)


@pytest.fixture
def windowed_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream state of the runtime this program actually ships into.

    Every test below that drives the real `cli.main` already executed the
    dispatch block's `interactive=` argument on every run, and passed, because
    pytest replaces `sys.stdin` with a capture object that has a working
    `isatty()`. PyInstaller's windowed bootloader replaces it with `None`.
    The boundary was never wrong; the stream state was missing, and this
    fixture supplies that state.

    All three streams, not just stdin. `sys.stdin` is the one that carried
    the shipped defect, but a fixture that supplied only the stream we
    already know about would repeat the original test gap: the next
    reach for `sys.stdout` on this path has to fail here rather than on
    Scott's machine. These tests pass an explicit `stream=` for their own
    output, so nothing here depends on a real `sys.stdout` existing.
    """
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)


# ----------------------------------------------------------------------
# The two components, built the way the entry point builds them
# ----------------------------------------------------------------------


def test_build_sink_writes_into_the_audit_directory(config: cli.Config) -> None:
    # The failure this pins is not only the unresolved name. `audit_log_dir`
    # is a directory by config contract and `AuditLog` opens its argument as
    # a file, so passing the directory straight through raises IsADirectoryError
    # on POSIX and would clobber nothing useful on Windows either.
    sink = cli.build_sink(config)
    assert isinstance(sink, AuditSink)

    sink.emit("run.started", {"account": "scott"})

    assert config.audit_log_dir.is_dir()
    log_file = config.audit_log_dir / cli.AUDIT_LOG_NAME
    assert log_file.is_file()
    written = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    # `ts` and `run_id` are attached by `AuditLog.emit` itself the documented contract,
    # D3), so every record carries them whatever the caller passed. Their
    # values are checked in tests/audit; here the caller's field is what
    # matters.
    assert len(written) == 1
    assert {"event": "run.started", "account": "scott"}.items() <= written[0].items()
    # `log_level` is attached to the record that opens a check, the same way the documented contract.
    assert set(written[0]) == {"event", "ts", "run_id", "account", "log_level"}


def test_build_index_is_a_real_catalog(config: cli.Config) -> None:
    index = cli.build_index(config)
    assert isinstance(index, HashIndex)

    assert index.has_hash("a" * 64) is False
    index.record(
        sha256="a" * 64,
        path="C:/staging/scott/IMG_0001-ABCDEFG.HEIC",
        account="scott",
        asset_id="ABCDEFG",
        byte_size=12,
    )
    assert index.has_hash("a" * 64) is True
    assert index.hash_for_path("C:/staging/scott/IMG_0001-ABCDEFG.HEIC") == "a" * 64
    assert config.catalog_path.is_file()


def test_a_second_build_appends_rather_than_truncating(config: cli.Config) -> None:
    # Idempotency is the load-bearing property, and the audit trail is how a
    # missing picture gets found. A rebuild that truncated the log would lose
    # the record of every prior run.
    cli.build_sink(config).emit("run.started", {"account": "scott"})
    cli.build_sink(config).emit("run.finished", {"account": "scott"})

    log_file = config.audit_log_dir / cli.AUDIT_LOG_NAME
    events = [
        json.loads(line)["event"] for line in log_file.read_text(encoding="utf-8").splitlines()
    ]
    assert events == ["run.started", "run.finished"]


# ----------------------------------------------------------------------
# Fail-closed
# ----------------------------------------------------------------------


def test_a_missing_sink_class_stops_the_run(
    config: cli.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No no-op fallback, ever. A run with no audit trail that still exits 0 is
    # the worst available outcome.
    import photoflow.audit

    monkeypatch.delattr(photoflow.audit, "AuditLog")
    with pytest.raises(cli.ConfigError, match="AuditLog"):
        cli.build_sink(config)


def test_a_nonconforming_sink_stops_the_run(
    config: cli.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import photoflow.audit

    class NotASink:
        def __init__(self, path: Path, **_options: object) -> None:
            self.path = path

    monkeypatch.setattr(photoflow.audit, "AuditLog", NotASink)
    with pytest.raises(cli.ConfigError, match="does not satisfy AuditSink"):
        cli.build_sink(config)


def test_a_nonconforming_index_stops_the_run(
    config: cli.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import photoflow.catalog

    class NotAnIndex:
        def __init__(self, path: Path) -> None:
            self.path = path

    monkeypatch.setattr(photoflow.catalog, "Catalog", NotAnIndex)
    with pytest.raises(cli.ConfigError, match="does not satisfy HashIndex"):
        cli.build_index(config)


# ----------------------------------------------------------------------
# The gate walkthrough's environment check, end to end through main
#
# Every test in this section drives the real `cli.main` with nothing mocked
# past the Apple seam, and every one of them takes `windowed_streams`. That
# is deliberate: these are the only tests in the suite that execute
# `cli.main`'s dispatch block for real, so they are where the windowed
# runtime's stream state has to be supplied. Without it they run the line
# that shipped the round-4 crash and pass.
# ----------------------------------------------------------------------


def test_auth_status_starts_and_wires_both_components(
    config_path: Path, tmp_path: Path, offline: None, windowed_streams: None
) -> None:
    # This is the exact shape the first-run walkthrough uses as its
    # environment check. It must start, build both real components, report
    # session health, and never prompt.
    stream = io.StringIO()
    code = cli.main(
        ["--config", str(config_path), "auth", "--account", "scott", "--status"],
        stream=stream,
    )

    assert code == int(ExitCode.OK)
    assert "scott:" in stream.getvalue()

    # Built for real, not mocked past: both artifacts exist on disk and the
    # audit trail carries the auth outcome.
    log_file = tmp_path / "logs" / cli.AUDIT_LOG_NAME
    assert (tmp_path / "catalog.sqlite").is_file()
    events = [
        json.loads(line)["event"] for line in log_file.read_text(encoding="utf-8").splitlines()
    ]
    assert "auth.ok" in events


def test_auth_status_reports_an_unusable_session_as_exit_2(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    offline: None,
    windowed_streams: None,
) -> None:
    # The other half of the health check: no usable session is exit 2 with a
    # remediation line, not a crash and not a silent 0.
    def refuses(**_: object) -> FakeSource:
        raise adapter_module.MFARequired

    monkeypatch.setattr(adapter_module, "open_upstream_source", refuses)

    stream = io.StringIO()
    code = cli.main(
        ["--config", str(config_path), "auth", "--account", "scott", "--status"],
        stream=stream,
    )

    assert code == int(ExitCode.AUTH_REQUIRED)
    assert "photoflow auth --account scott" in stream.getvalue()


def test_auth_status_reports_missing_dependency_as_config_error(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    offline: None,
    windowed_streams: None,
) -> None:
    message = (
        "the vendored tree is present, but dependency 'srp' is not installed. "
        "Install the project dependencies with `python -m pip install -e '.[dev]'`."
    )

    def missing_dependency(**_: object) -> FakeSource:
        raise adapter_module.VendoredDependencyMissing(message)

    monkeypatch.setattr(adapter_module, "open_upstream_source", missing_dependency)

    stream = io.StringIO()
    code = cli.main(
        ["--config", str(config_path), "auth", "--account", "scott", "--status"],
        stream=stream,
    )

    assert code == int(ExitCode.CONFIG_ERROR)
    # The message still comes first and still comes through verbatim. The
    # trailing config-path line is the config-location contract binding condition,
    # which says *every* CONFIG_ERROR path names the absolute config path,
    # and this exit shares that code. It is arguably noise for a missing
    # dependency, and the ruling was written knowing a rule with exceptions
    # is a rule nobody can rely on.
    assert stream.getvalue() == (
        f"photoflow: {message}\n"
        f"photoflow: config path: {config_path.resolve()}\n"
    )


def test_download_starts_with_both_real_components(
    config_path: Path, tmp_path: Path, offline: None, windowed_streams: None
) -> None:
    # `download` never evaluates stdin (`cli.py:672-682` passes no
    # `interactive=`), so this one passes on the pre-2.1 tree too. It is
    # regression coverage against a future reach for a stream, not evidence
    # of the fix.
    # An empty library is a complete run over an empty period: exit 0, and a
    # full audit trail written by the real sink.
    stream = io.StringIO()
    code = cli.main(
        ["--config", str(config_path), "download", "--account", "scott", "--period", "2025-04"],
        stream=stream,
    )

    assert code == int(ExitCode.OK)
    log_file = tmp_path / "logs" / cli.AUDIT_LOG_NAME
    events = [
        json.loads(line)["event"] for line in log_file.read_text(encoding="utf-8").splitlines()
    ]
    assert events[0] == "run.started"
    assert events[-1] == "run.finished"
    assert (tmp_path / "catalog.sqlite").is_file()
