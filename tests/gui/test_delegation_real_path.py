"""The delegation path with nothing mocked, in the windowed runtime's state.

`tests/gui/test_delegation.py` is the routing suite: it makes 46
`delegate.run` calls and monkeypatches `cli.main` in 39 of them, which is the
right shape for testing the routing rule and the outcome surfacing, and is
exactly why nothing in it reaches `cli.main`'s dispatch block. This file is
the other one. It enters at `gui.app.main`, goes through `delegate.run` into
the real `cli.main`, mocks none of those three, and sets all three standard
streams to `None` the way PyInstaller's windowed bootloader does.

The one seam below the boundary is the Apple one, `open_upstream_source`,
which is where the network would be. That seam is below `cli.main`, so
mocking it does not weaken what this file certifies.

Qt-free like its sibling, and it must stay that way: `gui.app.main` routes a
delegated argv before it touches the GUI parser, so this whole path runs in
an environment with no PySide6.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.exit_codes import ExitCode
from photoflow.gui import app as gui_app
from photoflow.gui import delegate
from photoflow.icloud import adapter as adapter_module
from photoflow.icloud.fake import FakeSource

# ----------------------------------------------------------------------
# The stream-state record is named here so a rename is a one-line change. It
# has one boolean per standard stream and is flushed before authentication.
# ----------------------------------------------------------------------

STREAM_STATE_EVENT = "diagnose.stream_state"
# Keyed by what the delegated windowed path actually produces, not by what
# the `windowed` fixture sets. The fixture sets all three streams to `None`,
# and `delegate.run` then installs a `_Discard` for stdout and stderr
# (`delegate.py:520-524`) so `cli.main`'s first `print` has somewhere to go.
# stdin gets no such stand-in, which is precisely why it was stdin that
# carried the shipped crash. Expecting `True` for all three would assert a
# state this path never reaches, and would fail against correct 2.4 output.
STREAM_STATE_EXPECTED = {
    "stdin_is_none": True,
    "stdout_is_none": False,
    "stderr_is_none": False,
}

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/New_York"
book_year_start_month = 4
book_year_start_day = 1
default = "2025-04"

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
def windowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The windowed runtime, offline, writing nothing outside `tmp_path`.

    Three separate obligations, kept in one fixture because every test here
    needs all three:

    1. All three standard streams are `None`. That is PyInstaller's
       documented contract for a `console=False` build and it is the state
       the round-4 crash needed.
    2. No network and no prompt. Either one reaching a real implementation
       fails the test rather than hanging it.
    3. The working directory is `tmp_path`, because a command with no `--out`
       leaves its summary at `Path.cwd() / FALLBACK_SUMMARY_NAME` and this
       suite is not entitled to write into the repo.
    """
    monkeypatch.chdir(tmp_path)

    def no_prompt(*args: object, **kwargs: object) -> str:
        raise AssertionError("the delegated run prompted for input")

    monkeypatch.setattr("builtins.input", no_prompt)

    def fake_upstream(**_: object) -> FakeSource:
        return FakeSource([])

    monkeypatch.setattr(adapter_module, "open_upstream_source", fake_upstream)

    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)


def argv_for(subcommand: str, config_path: Path, tmp_path: Path) -> list[str]:
    """The real command line for `subcommand`, config-first.

    Config-first because that is the shape `gui.app.main` has to disambiguate:
    `is_delegated` sees a GUI flag in front and has to look past its value to
    find the `cli.py` subcommand behind it.
    """
    base = ["--config", str(config_path)]
    if subcommand == "auth":
        return base + ["auth", "--account", "scott", "--status"]
    if subcommand == "diagnose":
        return base + ["diagnose", "--account", "scott", "--out", str(tmp_path / "diagnose.jsonl")]
    if subcommand == "download":
        return base + ["download", "--account", "scott", "--period", "2025-04"]
    raise AssertionError(f"no argv written for {subcommand}")


# `--self-test`, `--licenses`, `--screenshot` and a bare `--help` are
# deliberately absent: `is_delegated` is False for all four, so parametrizing
# over them here would assert that a path that does not exist behaves well.
# `gui.app.main` handles those itself, and `test_delegation.py` covers the
# routing rule that keeps them.
@pytest.mark.parametrize("subcommand", ["auth", "diagnose", "download"])
def test_the_real_delegation_path_survives_a_windowed_runtime(
    subcommand: str, config_path: Path, tmp_path: Path, windowed: None
) -> None:
    """`gui.app.main -> delegate.run -> cli.main`, no stream, no crash.

    `auth` and `diagnose` are the fail-then-pass cases: both evaluate stdin
    in `cli.main`'s dispatch block, and on the pre-2.1 tree both raise
    `AttributeError` inside the delegation, which `delegate.run` converts
    into exit 1 plus an `exception:` line in the summary.

    `download` is regression coverage, not evidence. `cli.py:672-682` passes
    no `interactive=` at all, so this case passes on both trees. It is here
    so that a future reach for a standard stream on the download path fails
    in this suite rather than on the target machine.
    """
    argv = argv_for(subcommand, config_path, tmp_path)

    code = gui_app.main(argv)

    summary = delegate.summary_path_for(argv)
    assert summary.is_file(), "the delegated run left no summary at all"
    text = summary.read_text(encoding="utf-8")

    # `delegate.run` writes an `exception:` line only when the delegated run
    # raised instead of returning its own outcome, so its absence confirms
    # that nothing on this path crashed.
    assert "exception:" not in text, text
    assert f"exit code: {int(ExitCode.OK)}" in text, text
    assert code == int(ExitCode.OK)


def test_the_windowed_delegation_reaches_the_apple_boundary_for_auth(
    config_path: Path, tmp_path: Path, windowed: None
) -> None:
    """The positive half for `auth`, which needs no seam that does not exist.

    A purely negative assertion passes when the command exits before doing
    anything (review's standing objection). `auth --status` writes its
    own outcome into the audit log through the real sink, downstream of the
    dispatch block that carried the crash, so the record's presence says the
    run got past it rather than merely not raising.
    """
    gui_app.main(argv_for("auth", config_path, tmp_path))

    log_file = tmp_path / "logs" / cli.AUDIT_LOG_NAME
    assert log_file.is_file()
    events = [
        json.loads(line)["event"] for line in log_file.read_text(encoding="utf-8").splitlines()
    ]
    assert "auth.ok" in events


def test_windowed_diagnose_records_the_three_stream_booleans(
    config_path: Path, tmp_path: Path, windowed: None
) -> None:
    """The positive assertion for the windowed `diagnose` case.

    The record is written entirely upstream of the Apple boundary and flushed
    instead of batched. Asserting on it costs no new seam: `run_diagnose`
    calls `adapter.authenticate(...)` with no `open_source` argument, so
    reaching a staged asset from this boundary would require growing that
    seam.

    The expected values are `STREAM_STATE_EXPECTED`, and only stdin is `True`.
    The fixture sets all three streams to `None`, but the delegation puts a
    `_Discard` in front of stdout and stderr on the way down, so by the time
    `run_diagnose` takes the measurement stdin is the only one still missing.
    That asymmetry is the finding, not an artifact: it is the shape of the
    measurement the packaged application takes through this same path.
    """
    out_path = tmp_path / "diagnose.jsonl"
    gui_app.main(argv_for("diagnose", config_path, tmp_path))

    assert out_path.is_file(), "diagnose wrote no artifact at all"
    records = [
        json.loads(line)
        for line in out_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    matching = [r for r in records if r.get("event") == STREAM_STATE_EVENT]
    assert matching, (
        f"no {STREAM_STATE_EVENT!r} record. Events present: "
        f"{[r.get('event') for r in records]}"
    )

    payload = matching[0]
    for key, expected in STREAM_STATE_EXPECTED.items():
        assert payload.get(key) is expected, (
            f"{key} should be {expected} on the delegated windowed path: {payload}"
        )


def test_windowed_diagnose_replaces_artifact_and_summary_as_one_run(
    config_path: Path, tmp_path: Path, windowed: None
) -> None:
    """The two files beside each other describe the same invocation."""
    argv = argv_for("diagnose", config_path, tmp_path)
    out_path = tmp_path / "diagnose.jsonl"
    summary_path = delegate.summary_path_for(argv)
    out_path.write_text(
        '{"event":"auth.ok","run_id":"prior-run","photoflow_version":"0.1.0"}\n',
        encoding="utf-8",
    )
    summary_path.write_text("prior summary\n", encoding="utf-8")

    code = gui_app.main(argv)

    records = [
        json.loads(line)
        for line in out_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert code == int(ExitCode.OK)
    assert {record["run_id"] for record in records} != {"prior-run"}
    assert len({record["run_id"] for record in records}) == 1
    assert all(record.get("photoflow_version") != "0.1.0" for record in records)

    summary = summary_path.read_text(encoding="utf-8")
    assert "prior summary" not in summary
    assert "exit code: 0" in summary
    assert "SUCCEEDED" in summary
