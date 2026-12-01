"""`[logging]` in the config, `--log-level` on the command line, and the control in Settings, all reach the audit log."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.audit import (
    DEFAULT_KEEP,
    DEFAULT_LEVEL,
    DEFAULT_MAX_MB,
    LEVEL_DETAILED,
    AuditLog,
)
from photoflow.cli import ConfigError, build_parser, build_sink, load_config

TEMPLATE = """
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
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"
"""


def _write(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "config.toml"
    path.write_text(TEMPLATE.format(root=tmp_path.as_posix()) + extra, encoding="utf-8")
    return path


def test_the_defaults_are_normal_25_megabytes_and_five_older_files(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path))
    assert (config.audit_log_level, config.audit_log_max_mb, config.audit_log_keep) == ("normal", 25, 5)
    assert (DEFAULT_LEVEL, DEFAULT_MAX_MB, DEFAULT_KEEP) == ("normal", 25, 5)


def test_the_logging_table_sets_the_level_the_size_and_the_count(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, '\n[logging]\nlevel = "detailed"\nmax_mb = 10\nkeep = 3\n'))
    assert (config.audit_log_level, config.audit_log_max_mb, config.audit_log_keep) == ("detailed", 10, 3)


@pytest.mark.parametrize(
    ("body", "word"),
    [
        ('level = "chatty"', "level"),
        ("level = 3", "level"),
        ("max_mb = 0", "max_mb"),
        ("max_mb = 5000", "max_mb"),
        ("max_mb = 2.5", "max_mb"),
        ('max_mb = "25"', "max_mb"),
        ("keep = 0", "keep"),
        ("keep = true", "keep"),
        ("keep = 101", "keep"),
    ],
)
def test_a_logging_value_that_cannot_work_is_refused_by_name(tmp_path: Path, body: str, word: str) -> None:
    with pytest.raises(ConfigError, match=word):
        load_config(_write(tmp_path, f"\n[logging]\n{body}\n"))


def test_logging_must_be_a_table(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('logging = "yes"\n' + TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    with pytest.raises(ConfigError, match="logging"):
        load_config(path)


def test_the_settings_writer_keeps_the_choices_and_adds_no_table_for_the_defaults(tmp_path: Path) -> None:
    from photoflow.gui.config_writer import write_config_file

    path = _write(tmp_path)
    config = load_config(path)
    write_config_file(path, config)
    assert "[logging]" not in path.read_text(encoding="utf-8")

    changed = replace(config, audit_log_level="detailed", audit_log_max_mb=40, audit_log_keep=7)
    saved = write_config_file(path, changed)
    assert (saved.audit_log_level, saved.audit_log_max_mb, saved.audit_log_keep) == ("detailed", 40, 7)
    assert (load_config(path).audit_log_level, load_config(path).audit_log_max_mb) == ("detailed", 40)


def test_the_sink_the_commands_build_carries_the_configured_level_and_bounds(tmp_path: Path) -> None:
    config = replace(load_config(_write(tmp_path)), audit_log_level="detailed", audit_log_max_mb=3, audit_log_keep=2)
    sink = build_sink(config)
    try:
        assert isinstance(sink, AuditLog)
        assert sink.level == LEVEL_DETAILED
        assert (sink._shared.max_bytes, sink._shared.keep) == (3 * 1024 * 1024, 2)
    finally:
        sink.close()


def test_the_flag_is_accepted_before_any_command_and_nothing_else_is() -> None:
    parser = build_parser()
    assert parser.parse_args(["--log-level", "detailed", "status"]).log_level == "detailed"
    assert parser.parse_args(["status"]).log_level is None
    with pytest.raises(SystemExit):
        parser.parse_args(["--log-level", "loud", "status"])


@pytest.mark.parametrize(("flag", "expected"), [(["--log-level", "detailed"], "detailed"), ([], "normal")])
def test_the_flag_overrides_the_config_for_that_command_only(tmp_path: Path, monkeypatch, flag: list[str], expected: str) -> None:
    seen: list[str] = []

    def stop_here(config):
        seen.append(config.audit_log_level)
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "build_sink", stop_here)
    path = _write(tmp_path)
    cli.main([*flag, "--config", str(path), "status"], io.StringIO())
    assert seen == [expected]
    assert load_config(path).audit_log_level == "normal", "the file is not changed by a flag"


def test_the_flag_wins_over_a_detailed_config_too(tmp_path: Path, monkeypatch) -> None:
    seen: list[str] = []

    def stop_here(config):
        seen.append(config.audit_log_level)
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "build_sink", stop_here)
    path = _write(tmp_path, '\n[logging]\nlevel = "detailed"\n')
    cli.main(["--log-level", "normal", "--config", str(path), "status"], io.StringIO())
    cli.main(["--config", str(path), "status"], io.StringIO())
    assert seen == ["normal", "detailed"]
