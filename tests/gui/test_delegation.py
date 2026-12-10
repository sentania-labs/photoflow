'`PhotoFlow.exe <subcommand>` reaches `photoflow.cli`. the documented contract, D2 and D3.'

from __future__ import annotations

import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from photoflow import cli
from photoflow.gui import app as gui_app
from photoflow.gui import delegate
from photoflow.failure_site import (
    FAILURE_SITES,
    UNKNOWN_FAILURE_SITE,
    FailureSite,
)

#: Every flag `gui/app.py`'s parser owns, written out rather than derived.
#: `delegate.gui_option_strings` reads them off the parser, which is what keeps
#: it correct as flags are added; this list is the independent statement that
#: makes the derivation checkable instead of self-confirming.
GUI_FLAGS = [
    "-h",
    "--help",
    "--version",
    "--config",
    "--self-test",
    "--screenshot",
    "--licenses",
]


class FakeCli:
    """Stands in for `cli.main`. Records what it was handed, returns a code."""

    def __init__(self, code: int = 0, out: str = "", err: str = "", boom=None) -> None:
        self.code = code
        self.out = out
        self.err = err
        self.boom = boom
        self.argv: list[str] | None = None

    def __call__(self, argv=None, stream=None) -> int:
        self.argv = list(argv or [])
        if self.out:
            print(self.out, file=stream if stream is not None else sys.stdout)
        if self.err:
            print(self.err, file=sys.stderr)
        if self.boom is not None:
            raise self.boom
        return self.code


class Notifier:
    """The injected stand-in for the Qt message box.

    `shows=False` is the case the real `show_failure` reaches whenever it
    declines: no display, a PySide6 that will not import, or a `QMessageBox`
    that threw. It does not raise, it answers False, and on Windows that is the
    route a packaged exe with broken Qt takes.
    """

    def __init__(self, shows: bool = True) -> None:
        self.calls: list[tuple[str, str]] = []
        self.shows = shows

    def __call__(self, title: str, body: str) -> bool:
        self.calls.append((title, body))
        return self.shows


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run with the working directory somewhere disposable.

    The fallback summary lands in the working directory, so a test that did
    not do this would write into the checkout.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path


# ----------------------------------------------------------------------
# The routing rule
# ----------------------------------------------------------------------


def test_the_derived_flag_set_is_the_parser_the_gui_actually_has() -> None:
    strings = delegate.gui_option_strings()
    for flag in GUI_FLAGS:
        assert flag in strings, f"{flag} is a GUI flag and must not be delegated"


def test_no_arguments_opens_the_window() -> None:
    # The double-click case. Everything else in this file is worth less than
    # this one line: a regression here means the user's exe stops opening.
    assert delegate.is_delegated([]) is False


@pytest.mark.parametrize("flag", GUI_FLAGS)
def test_every_gui_flag_still_belongs_to_the_gui(flag: str) -> None:
    assert delegate.is_delegated([flag]) is False
    assert delegate.is_delegated([flag, "value"]) is False


def test_a_flag_written_with_an_equals_sign_is_still_the_guis() -> None:
    assert delegate.is_delegated(["--config=C:/photoflow/config.toml"]) is False


def test_a_bare_double_dash_is_left_alone() -> None:
    assert delegate.is_delegated(["--"]) is False


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "--account", "personal"],
        ["download", "--account", "family", "--period", "2025-04"],
        ["diagnose", "--account", "personal", "--out", "d.jsonl"],
        ["a-command-nobody-has-written-yet"],
        ["--not-a-flag-either"],
    ],
)
def test_anything_the_gui_parser_does_not_own_is_delegated(argv: list[str]) -> None:
    # Written against `cli.main`'s general shape, not against any one
    # subcommand. `diagnose` is in the list precisely because it does not
    # exist yet: the routing must not care.
    assert delegate.is_delegated(argv) is True


# ----------------------------------------------------------------------
# A GUI option can lead a CLI command line. Round-4 external review, P2
# ----------------------------------------------------------------------
#
# `--config` is defined by both parsers, and `cli.py` defines it as a global
# option, so argparse requires it *before* the subcommand. The one legal
# position for it on a CLI command line was therefore the position that made
# the old rule answer "window", and there was no way at all to run a
# subcommand against a non-default config from the packaged exe. For a
# two-account setup that is a live invocation, not a corner.


#: Every subcommand `cli.py` has, read off the parser rather than written out,
#: because a fourth one must be routed correctly the day it is added and not
#: the day somebody remembers this list.
CLI_SUBCOMMANDS = sorted(delegate.cli_subcommand_names())


def test_the_derived_subcommand_set_is_the_parser_cli_actually_has() -> None:
    # The independent statement that keeps the derivation from being
    # self-confirming, matching what GUI_FLAGS does for the flags.
    assert CLI_SUBCOMMANDS == [
        "accept", "add", "ai", "albums", "apply", "auth", "authorizations", "authorize", "bring-back", "classify", "compare",
        "consolidate", "coverage", "create", "dates", "decline", "delete", "diagnose", "dismiss", "dismissed", "download",
        "download-models", "duplicates", "erase", "exclude", "export", "faces", "forget", "hash", "history",
        "import-local", "include", "index", "install", "layout", "list", "local-only", "merge", "move", "name", "no", "people", "place",
        "plan", "put-back", "rebuild-book-years", "refresh", "remove", "removed", "rename", "report", "restore", "review", "revoke",
        "run", "schedule", "search", "set", "set-key", "show", "status", "suggest", "sync", "take-out", "thumbnails",
        "undo", "unname", "validate", "variants", "verify", "videos", "who", "yes",
    ]


def test_the_subcommand_set_carries_no_option_strings() -> None:
    # `command_vocabulary` is the wrong set for routing precisely because it
    # includes these. If they leaked in, `--config --account` would delegate.
    for name in CLI_SUBCOMMANDS:
        assert not name.startswith("-")


@pytest.mark.parametrize("subcommand", CLI_SUBCOMMANDS)
def test_a_subcommand_behind_config_is_delegated(subcommand: str) -> None:
    # The reviewer's invocation. Every subcommand, so the answer cannot be
    # right for `diagnose` and wrong for the next one.
    assert delegate.is_delegated(["--config", r"C:\photoflow\config.toml", subcommand]) is True


def test_the_reviewers_exact_command_line_is_delegated() -> None:
    argv = [
        "--config",
        r"C:\x\config.toml",
        "diagnose",
        "--account",
        "personal",
        "--out",
        r"C:\x\d.jsonl",
    ]
    assert delegate.is_delegated(argv) is True


def test_config_written_with_an_equals_sign_still_reaches_the_subcommand() -> None:
    # `--config=X` carries its own value, so nothing after it is consumed and
    # the subcommand is the very next token.
    assert delegate.is_delegated([r"--config=C:\x\config.toml", "diagnose"]) is True


def test_config_with_no_subcommand_still_opens_the_window() -> None:
    # The behaviour the old rule was protecting, and the one that matters most
    # after the empty-argv case: `--config X` on its own is how somebody points
    # the window at a config, and it must not start going to `cli.main`.
    assert delegate.is_delegated(["--config", r"C:\x\config.toml"]) is False
    assert delegate.is_delegated([r"--config=C:\x\config.toml"]) is False


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--"],
        ["--version"],
        ["--config", "config.toml"],
        ["--self-test", "report.json"],
        ["--self-test", "report.json", "--screenshot", "shot.png"],
        ["--licenses", "notice.txt"],
        ["--config", "config.toml", "--self-test", "report.json"],
    ],
)
def test_a_gui_only_invocation_still_opens_the_window(argv: list[str]) -> None:
    # The whole GUI grammar, including the empty argv the double-click case
    # depends on. Widening `is_delegated` past `argv[0]` is only safe if none
    # of these moved, so all of them are asserted together.
    assert delegate.is_delegated(argv) is False


def test_an_option_value_that_looks_like_a_subcommand_is_still_a_value() -> None:
    # The ambiguous middle, decided deliberately: a file literally named
    # `diagnose` is unlikely but it is a real command line, and reading its
    # name as a subcommand would send a window-opening invocation to
    # `cli.main`. The scan steps over the value of any option that consumes
    # one, so the value never decides the route.
    assert delegate.is_delegated(["--config", "diagnose"]) is False
    assert delegate.is_delegated(["--self-test", "download"]) is False
    assert delegate.is_delegated(["--licenses", "auth"]) is False


def test_the_value_rule_does_not_swallow_a_real_subcommand_after_it() -> None:
    # The other half of the rule above: stepping over one value must not step
    # over the token after it.
    assert delegate.is_delegated(["--config", "diagnose", "diagnose"]) is True


def test_a_flag_that_takes_no_value_does_not_consume_the_next_token() -> None:
    # `--version` and `--help` have nargs 0. Treating them as value-takers
    # would hide the subcommand behind them.
    assert delegate.is_delegated(["--version", "diagnose"]) is True


def test_an_unknown_bare_token_behind_a_gui_flag_still_opens_the_window() -> None:
    # Not a subcommand, so it is not `cli.main`'s. The GUI parser rejects it,
    # which is what happened before this change and is unchanged by it: this
    # widening only ever moves *subcommands* to the delegated side.
    assert delegate.is_delegated(["--config", "x.toml", "not-a-subcommand"]) is False


def test_main_delegates_a_subcommand_that_arrives_behind_config(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # End to end at the seam the exe actually uses, and with the whole argv
    # forwarded: `cli.main` owns `--config` too, so dropping it here would run
    # the command against the wrong configuration rather than not at all.
    fake = FakeCli(code=0)
    monkeypatch.setattr(cli, "main", fake)
    monkeypatch.setattr(
        gui_app, "_run_gui", lambda config: pytest.fail("the window must not open")
    )
    argv = [
        "--config",
        str(in_tmp_cwd / "config.toml"),
        "diagnose",
        "--account",
        "personal",
    ]

    assert gui_app.main(list(argv)) == 0
    assert fake.argv == argv


def test_main_routes_a_subcommand_without_touching_the_gui_parser(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    fake = FakeCli(code=0)
    monkeypatch.setattr(cli, "main", fake)
    monkeypatch.setattr(
        gui_app, "_run_gui", lambda config: pytest.fail("the window must not open")
    )

    assert gui_app.main(["auth", "--account", "personal"]) == 0
    assert fake.argv == ["auth", "--account", "personal"]


def test_main_with_no_arguments_still_opens_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[Path | None] = []
    monkeypatch.setattr(gui_app, "_run_gui", lambda config: opened.append(config) or 0)

    assert gui_app.main([]) == 0
    assert opened == [None]


def test_main_with_config_still_opens_the_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    opened: list[Path | None] = []
    monkeypatch.setattr(gui_app, "_run_gui", lambda config: opened.append(config) or 0)

    assert gui_app.main(["--config", str(tmp_path / "config.toml")]) == 0
    assert opened == [tmp_path / "config.toml"]


def test_licenses_still_writes_its_file_rather_than_delegating(tmp_path: Path) -> None:
    target = tmp_path / "notice.txt"
    assert gui_app.main(["--licenses", str(target)]) == 0
    assert target.read_text(encoding="utf-8").strip()


def test_screenshot_without_self_test_is_still_a_usage_error(tmp_path: Path) -> None:
    assert gui_app.main(["--screenshot", str(tmp_path / "x.png")]) == gui_app.SELF_TEST_USAGE


# ----------------------------------------------------------------------
# The exit code is forwarded faithfully
# ----------------------------------------------------------------------


@pytest.mark.parametrize("code", [0, 1, 2, 3])
def test_the_delegated_exit_code_comes_back_unchanged(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path, code: int
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=code))
    assert delegate.run(["download", "--account", "x"], notify=Notifier()) == code


def test_an_unknown_subcommand_exits_two_and_says_so_in_the_file(
    in_tmp_cwd: Path,
) -> None:
    # The real `cli.main`, no monkeypatching. argparse rejects the token and
    # raises SystemExit(2) before any config is read, so this touches nothing
    # on disk except the summary.
    notifier = Notifier()
    code = delegate.run(["not-a-real-command"], notify=notifier)

    assert code == 2
    summary = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")
    assert "exit code: 2" in summary
    assert "FAILED" in summary
    # The exit code reached a file instead of a stream that does not exist,
    # which is the whole point. argparse's usage text did not: it quotes the
    # rejected token back, so it is not closed-vocabulary and the documented contract
    # keeps it out.
    assert "usage:" not in summary
    assert "not-a-real-command" not in summary
    assert "command line was invalid" in summary
    assert "No authentication attempt was made" in summary
    assert "failure site: cli_parse_args" in summary
    assert "two-factor sign-in" not in summary
    assert len(notifier.calls) == 1


def test_the_usage_exit_two_is_identified_as_usage_not_authentication(
    tmp_path: Path,
) -> None:
    """The v0.2.1 command shape never reached authentication."""
    artifact = tmp_path / "output.txt"
    artifact.write_text('{"event":"auth.ok","run_id":"old"}\n', encoding="utf-8")

    code = delegate.run(
        ["photoflow", "--out", str(artifact)], notify=Notifier()
    )

    assert code == 2
    summary = Path(str(artifact) + delegate.SUMMARY_SUFFIX).read_text(encoding="utf-8")
    assert "failure site: cli_parse_args" in summary
    assert "command line was invalid" in summary
    assert "No detailed records were written" in summary
    assert "belongs to an earlier run" in summary
    assert "two-factor sign-in" not in summary


# ----------------------------------------------------------------------
# D3.2: a human-readable summary lands somewhere findable
# ----------------------------------------------------------------------


def test_the_summary_lands_beside_the_out_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=0, out="all clear"))
    artifact = tmp_path / "reports" / "diag.jsonl"

    code = delegate.run(["diagnose", "--out", str(artifact)], notify=Notifier())

    assert code == 0
    summary = Path(str(artifact) + delegate.SUMMARY_SUFFIX)
    assert summary.is_file()
    text = summary.read_text(encoding="utf-8")
    assert "exit code: 0" in text
    assert "SUCCEEDED" in text
    # The command's own output is not reproduced, here or anywhere. The
    # summary's location beside the artifact is what ties it to the run.
    assert "all clear" not in text


def test_the_summary_lands_beside_an_out_written_with_an_equals_sign(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=0))
    artifact = tmp_path / "diag.jsonl"

    delegate.run(["diagnose", f"--out={artifact}"], notify=Notifier())

    assert Path(str(artifact) + delegate.SUMMARY_SUFFIX).is_file()


def test_a_command_with_no_out_still_leaves_a_summary(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=3, out="incomplete"))

    delegate.run(["download", "--account", "family"], notify=Notifier())

    text = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")
    assert "exit code: 3" in text
    # The command names itself; the account name it was given does not. The
    # fallback file is shared by every run with no --out, so "which command"
    # has to be in the text, and the documented contract is why the value is not.
    assert "download --account <value>" in text
    assert "family" not in text


def test_neither_stream_reaches_the_summary(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # This test used to assert the opposite, and that is the point: capturing
    # both streams into the summary is the property the documented contract removed.
    # `cli.main`'s output is not closed-vocabulary (it renders paths, account
    # names, and reason text, and a later subcommand could render a provider
    # string), so none of it is surfaced. It is not even retained: `_Discard`
    # stores nothing.
    monkeypatch.setattr(cli, "main", FakeCli(code=1, out="on stdout", err="on stderr"))

    delegate.run(["auth", "--account", "x"], notify=Notifier())

    text = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")
    assert "on stdout" not in text
    assert "on stderr" not in text
    # What replaced it still tells the operator what to do next.
    assert "exit code: 1" in text
    assert "did not start" in text


def test_a_command_that_prints_nothing_at_all_is_still_reported(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The summary no longer depends on the command having said anything, so
    # the silent-failure case reads exactly like the noisy one.
    monkeypatch.setattr(cli, "main", FakeCli(code=3))

    delegate.run(["download", "--account", "x"], notify=Notifier())

    text = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")
    assert "exit code: 3" in text
    assert "did not complete" in text


def test_a_command_that_writes_to_its_stream_in_odd_ways_does_not_break_the_run(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # A windowed build has no streams, so the stand-in has to behave like one
    # for whatever `cli.main` does to it, not only for `print`.
    def awkward(argv=None, stream=None) -> int:
        stream.writelines(["a\n", "b\n"])
        stream.flush()
        assert stream.isatty() is False
        assert stream.writable() is True
        print("and a print too", file=sys.stdout)
        return 0

    monkeypatch.setattr(cli, "main", awkward)

    assert delegate.run(["download", "--account", "x"], notify=Notifier()) == 0


def test_a_summary_that_cannot_be_written_beside_the_artifact_falls_back(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    blocked = in_tmp_cwd / "blocked"
    blocked.write_text("a file where a directory would have to go", encoding="utf-8")

    code = delegate.run(["diagnose", "--out", str(blocked / "diag.jsonl")], notify=Notifier())

    assert code == 1
    assert (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).is_file()


def test_a_run_that_cannot_write_any_summary_still_returns_its_code(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=3))
    monkeypatch.setattr(
        delegate, "_write_summary", lambda path, text: None
    )
    notifier = Notifier()

    assert delegate.run(["download", "--account", "x"], notify=notifier) == 3
    # The operator is not sent looking for a file that is not there.
    assert "could not write its report" in notifier.calls[0][1]


def test_a_command_that_raises_is_reported_rather_than_lost(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(boom=RuntimeError("a slice blew up")))
    notifier = Notifier()

    code = delegate.run(["download", "--account", "x"], notify=notifier)

    assert code == delegate.DELEGATION_FAILED
    text = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")
    # The family is named, because `RuntimeError` is on the frozen allowlist.
    # The message is not, because it is whatever raised it wanted it to be.
    assert "exception: RuntimeError" in text
    assert "a slice blew up" not in text
    assert len(notifier.calls) == 1


def test_a_systemexit_carrying_a_message_becomes_an_exit_code(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(boom=SystemExit("cannot continue")))

    code = delegate.run(["download", "--account", "x"], notify=Notifier())

    assert code == delegate.DELEGATION_FAILED
    text = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")
    # A `SystemExit` whose code is a message rather than a status. The exit is
    # reported; the message it carried is not, because `cli.main` is not the
    # only thing that can raise this and the string is not photoflow's.
    assert "exit code: 1" in text
    assert "cannot continue" not in text


# ----------------------------------------------------------------------
# D3.3: a failure is visible on screen, and never at the cost of the run
# ----------------------------------------------------------------------


def test_a_failure_raises_a_notice(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=3, out="two assets failed"))
    notifier = Notifier()

    delegate.run(["download", "--account", "personal"], notify=notifier)

    assert len(notifier.calls) == 1
    title, body = notifier.calls[0]
    assert "download" in title
    assert "3" in title
    # What the command printed is not on screen either. What replaced it is
    # the exit code, the fixed sentence for it, and where to look.
    assert "two assets failed" not in body
    assert "did not complete" in body
    assert str(in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME) in body


def test_the_headline_does_not_repeat_a_command_photoflow_does_not_have(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The title bar is a surface too. A leading token that neither parser owns
    # is an arbitrary string from the command line, so it does not go there.
    notifier = Notifier()

    delegate.run(["not-a-real-command"], notify=notifier)

    title, _ = notifier.calls[0]
    assert "not-a-real-command" not in title
    assert delegate.VALUE_PLACEHOLDER in title


def test_a_success_raises_no_notice(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=0))
    notifier = Notifier()

    delegate.run(["download", "--account", "x"], notify=notifier)

    assert notifier.calls == []


def test_the_notice_declines_headless_rather_than_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Qt does not raise when it cannot reach a display, it calls `qFatal` and
    # aborts the process. On a headless runner that would take the whole test
    # session down instead of failing one assertion, so the check has to
    # happen before `QApplication` is touched. This is that check.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    assert delegate.can_show_dialog() is False
    assert delegate.show_failure("photoflow failed", "details") is False


def test_the_notice_is_attempted_when_a_platform_plugin_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    assert delegate.can_show_dialog() is True


def test_the_notice_is_available_on_the_target_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows is the target. There is always a windowing server, so the
    # display-variable check must not be what decides it there.
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    assert delegate.can_show_dialog() is True


def test_a_notice_that_fails_does_not_change_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The degraded path end to end: the dialog is unavailable, and the run
    # still reports 3 and still leaves its file behind.
    def refuses(title: str, body: str) -> bool:
        return False

    monkeypatch.setattr(cli, "main", FakeCli(code=3))

    assert delegate.run(["diagnose"], notify=refuses) == 3
    assert (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).is_file()


def test_the_delegation_does_not_drag_qt_into_the_default_path(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # `show_failure` is the default `notify`, and it must not import PySide6
    # unless it is actually going to open something. A successful run never
    # calls it at all.
    monkeypatch.setattr(cli, "main", FakeCli(code=0))
    monkeypatch.setattr(
        delegate,
        "show_failure",
        lambda title, body: pytest.fail("no dialog on a successful run"),
    )

    assert delegate.run(["download", "--account", "x"]) == 0


# ----------------------------------------------------------------------
# the documented contract: nothing provider-controlled reaches the file or the screen
# ----------------------------------------------------------------------

#: The exact shape the documented contract keeps out of the audit log, and the exact
#: shape review got into `diag.jsonl.summary.txt` from this module.
SIGNED_URL = "https://provider.invalid/download?token=SIGNED-SECRET"

#: A provider message that carries no URL at all. A leak test that only ever
#: looks for `https://` certifies a URL filter rather than the property, and
#: the property is that no provider string is carried by any route.
PROVIDER_MESSAGE = "Apple ID user@example.invalid rejected: session token AQAAAAB-3f9c expired"

#: Every fragment that must not appear on any surface, in any test below.
SECRETS = ("SIGNED-SECRET", "provider.invalid", "AQAAAAB-3f9c", "user@example.invalid")


def assert_no_secret_anywhere(summary_text: str, notifier: "Notifier") -> None:
    """The blocking assertion: check the file and the dialog, not just the file.

    `_render` and `_dialog_body` are separate functions and were separately
    capable of leaking, so a test that reads only the summary would have passed
    against a message box that still showed the traceback.
    """
    surfaces = [summary_text]
    for title, body in notifier.calls:
        surfaces.extend([title, body])
    for surface in surfaces:
        for secret in SECRETS:
            assert secret not in surface, f"{secret!r} reached a surface:\n{surface}"


def read_fallback_summary(root: Path) -> str:
    return (root / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")


def test_a_signed_url_in_an_exception_reaches_neither_the_file_nor_the_dialog(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # review's reproduction, turned into the regression test. Before the
    # fix, `traceback.format_exception` put this whole URL in the summary file
    # and its tail in the message box.
    monkeypatch.setattr(cli, "main", FakeCli(boom=RuntimeError(f"failed fetching {SIGNED_URL}")))
    notifier = Notifier()

    code = delegate.run(["download", "--account", "personal"], notify=notifier)

    assert code == delegate.DELEGATION_FAILED
    summary = read_fallback_summary(in_tmp_cwd)
    assert_no_secret_anywhere(summary, notifier)
    # And the operator is still told enough to act.
    assert "exit code: 1" in summary
    assert "exception: RuntimeError" in summary
    assert len(notifier.calls) == 1


def test_a_provider_exception_message_reaches_neither_the_file_nor_the_dialog(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # No URL in this one. An Apple ID and a session token are the other two
    # things the constitution says never leave the machine's own boundaries,
    # and upstream raises `PyiCloudFailedLoginException` with the triggering
    # response attached, so its str() really can look like this.
    monkeypatch.setattr(cli, "main", FakeCli(boom=ValueError(PROVIDER_MESSAGE)))
    notifier = Notifier()

    delegate.run(["auth", "--account", "personal"], notify=notifier)

    assert_no_secret_anywhere(read_fallback_summary(in_tmp_cwd), notifier)


def test_a_secret_in_a_chained_cause_does_not_survive_either(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # `traceback.format_exception` follows `__cause__` and `__context__`, so
    # the old code leaked through a wrapper that was itself clean. Nothing here
    # reads the exception except `exception_family`, which reads its type.
    def raises_with_a_cause(argv=None, stream=None) -> int:
        try:
            raise ConnectionError(SIGNED_URL)
        except ConnectionError as cause:
            raise RuntimeError("the download stage failed") from cause

    monkeypatch.setattr(cli, "main", raises_with_a_cause)
    notifier = Notifier()

    delegate.run(["download", "--account", "personal"], notify=notifier)

    assert_no_secret_anywhere(read_fallback_summary(in_tmp_cwd), notifier)


def test_an_exception_class_named_with_provider_text_reports_as_other(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The reason `exception_family` is an allowlist rather than
    # `type(exc).__name__`. A class built at runtime with provider text in its
    # own name is the case a bare class name walks straight into a file.
    hostile = type(f"Error_{SIGNED_URL}", (Exception,), {})
    monkeypatch.setattr(cli, "main", FakeCli(boom=hostile("boom")))
    notifier = Notifier()

    delegate.run(["download", "--account", "personal"], notify=notifier)

    summary = read_fallback_summary(in_tmp_cwd)
    assert_no_secret_anywhere(summary, notifier)
    assert "exception: other" in summary


def test_a_secret_printed_to_the_streams_reaches_no_surface(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The half that is not about exceptions. `cli.main` printing a signed URL
    # would have gone into the summary verbatim under the old `output:` block.
    monkeypatch.setattr(
        cli, "main", FakeCli(code=3, out=f"fetching {SIGNED_URL}", err=PROVIDER_MESSAGE)
    )
    notifier = Notifier()

    delegate.run(["download", "--account", "personal"], notify=notifier)

    assert_no_secret_anywhere(read_fallback_summary(in_tmp_cwd), notifier)


def test_a_systemexit_carrying_a_secret_reaches_no_surface(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # `SystemExit` with a non-integer code used to be written to the stream and
    # from there into the file.
    monkeypatch.setattr(cli, "main", FakeCli(boom=SystemExit(f"aborting: {SIGNED_URL}")))
    notifier = Notifier()

    delegate.run(["download", "--account", "personal"], notify=notifier)

    assert_no_secret_anywhere(read_fallback_summary(in_tmp_cwd), notifier)


def test_a_secret_on_the_command_line_is_not_echoed_back(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The command line is the operator's own input rather than the provider's,
    # so this is the weakest of these cases. It is here because the summary
    # names the command, and naming it by reproducing the argv would make that
    # line as wide as whatever a scheduled task was configured with.
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    notifier = Notifier()

    delegate.run(["download", "--account", PROVIDER_MESSAGE], notify=notifier)

    summary = read_fallback_summary(in_tmp_cwd)
    assert_no_secret_anywhere(summary, notifier)
    assert "download --account <value>" in summary


def test_the_summary_is_built_only_from_values_that_cannot_carry_provider_text(
    in_tmp_cwd: Path,
) -> None:
    # The structural half of the claim. `_render`'s signature takes an argv, an
    # int, an allowlisted family or None, and a clock. There is no parameter
    # through which provider text could arrive, which is what makes the no-leak
    # property a fact about the function rather than a rule its body keeps.
    import inspect

    parameters = list(inspect.signature(delegate._render).parameters)
    assert parameters == ["argv", "code", "family", "site", "records", "now"]

    body_parameters = list(inspect.signature(delegate._dialog_body).parameters)
    assert body_parameters == ["code", "family", "summary", "site"]


def test_every_serialized_failure_site_is_from_the_declared_vocabulary() -> None:
    for site in FAILURE_SITES:
        text = delegate._render([], 1, "RuntimeError", site, False, None)
        assert f"failure site: {site}" in text


def test_a_clean_non_zero_exit_reports_a_position_rather_than_a_crash_site() -> None:
    # Nothing raised, so the marker is where the run finished, not where it
    # broke. Only a parse failure and a captured exception may call it a
    # failure site.
    for site in FAILURE_SITES - {str(FailureSite.PARSE_ARGS)}:
        text = delegate._render([], 1, None, site, False, None)
        assert f"last position: {site}" in text
        assert "failure site:" not in text

    parse_text = delegate._render([], 2, None, str(FailureSite.PARSE_ARGS), False, None)
    assert f"failure site: {FailureSite.PARSE_ARGS}" in parse_text
    assert "last position:" not in parse_text


def test_a_run_that_ended_before_the_out_sink_opened_claims_no_records() -> None:
    # Keyed on the sink marker alone, so no position, on either side of the
    # open and including the error handler's own, can change the answer.
    asked = ["diagnose", "--account", "primary", "--out", "diag.jsonl"]
    for site in FAILURE_SITES:
        text = delegate._render(asked, 1, None, site, False, None)
        assert "No detailed records were written" in text
        assert "belongs to an earlier run" in text

        opened = delegate._render(asked, 1, None, site, True, None)
        assert "No detailed records were written" not in opened
        assert "was opened for this run" in opened
        # The marker is set before the first emit, so the file may be empty.
        # The summary may say whose file it is; it may not say records landed.
        assert "may be empty or incomplete" in opened
        assert "records are in the file" not in opened


def test_a_command_that_asked_for_no_artifact_says_nothing_about_records() -> None:
    # `download` and `auth` have no `--out` in their grammar and write their
    # records to the operational audit log. A summary that answered a question
    # the run never asked would be describing a file that does not exist.
    for argv in (["download", "--account", "primary"], ["auth", "--account", "primary"]):
        for code in (0, 1):
            text = delegate._render(argv, code, None, str(FailureSite.UNKNOWN), False, None)
            assert "detailed records" not in text
            assert "--out" not in text


def test_a_successful_download_summary_makes_no_claim_about_an_artifact(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=0))

    assert delegate.run(["download", "--account", "primary"], notify=Notifier()) == 0

    summary = read_fallback_summary(in_tmp_cwd)
    assert "result:    SUCCEEDED" in summary
    assert "No detailed records were written" not in summary
    assert "detailed records" not in summary


def test_the_sink_marker_decides_the_records_wording_not_the_last_position(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # An unknown account raises `ConfigError` inside `run_diagnose`, ten lines
    # before the sink opens, and the handler that reports it marks itself. The
    # artifact from an earlier run is still untouched, and the summary beside
    # it must say so.
    from photoflow.failure_site import FailureSite as Site
    from photoflow.failure_site import site_was_reached

    artifact = tmp_path / "diag.jsonl"
    artifact.write_text('{"event":"auth.ok","run_id":"old"}\n', encoding="utf-8")

    class Parser:
        def parse_args(self, argv):
            return Namespace(
                config=tmp_path / "config.toml",
                command="diagnose",
                account="typo",
                out=artifact,
            )

    def account(name):
        raise cli.ConfigError(f"no account named {name!r}")

    monkeypatch.setattr(cli, "build_parser", lambda: Parser())
    monkeypatch.setattr(
        cli, "load_config", lambda path: SimpleNamespace(account=account)
    )
    monkeypatch.setattr(cli, "build_sink", lambda config: object())
    monkeypatch.setattr(cli, "build_index", lambda config: object())
    monkeypatch.setattr(cli, "build_coverage", lambda config: object())
    monkeypatch.setattr(cli, "stdin_is_interactive", lambda: False)

    code = delegate.run(
        ["diagnose", "--account", "typo", "--out", str(artifact)], notify=Notifier()
    )

    assert code == int(cli.ExitCode.CONFIG_ERROR)
    assert not site_was_reached(Site.DIAGNOSE_SINK_OPEN)
    summary = Path(str(artifact) + delegate.SUMMARY_SUFFIX).read_text(encoding="utf-8")
    assert "No detailed records were written" in summary
    assert "belongs to an earlier run" in summary
    assert artifact.read_text(encoding="utf-8").strip() == (
        '{"event":"auth.ok","run_id":"old"}'
    )


def test_a_config_error_before_the_diagnose_run_does_not_claim_a_stale_artifact(
    tmp_path: Path,
) -> None:
    # The config never loads, so `run_diagnose` never opens `--out`. The
    # summary beside an artifact from an earlier run must not present it as
    # this run's records.
    artifact = tmp_path / "diag.jsonl"
    artifact.write_text('{"event":"auth.ok","run_id":"old"}\n', encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text("this is not valid toml = = =\n", encoding="utf-8")

    code = delegate.run(
        [
            "--config",
            str(config),
            "diagnose",
            "--account",
            "primary",
            "--out",
            str(artifact),
        ],
        notify=Notifier(),
    )

    assert code == int(cli.ExitCode.CONFIG_ERROR)
    summary = Path(str(artifact) + delegate.SUMMARY_SUFFIX).read_text(encoding="utf-8")
    assert "No detailed records were written" in summary
    assert "belongs to an earlier run" in summary
    assert f"last position: {FailureSite.LOAD_CONFIG}" in summary
    assert artifact.read_text(encoding="utf-8").strip() == (
        '{"event":"auth.ok","run_id":"old"}'
    )


def test_every_cli_call_site_marks_itself_with_a_declared_vocabulary_member() -> None:
    # The marker degrades to `unknown` silently, so a bare string here that no
    # longer matches the vocabulary would cost exactly the localization the
    # marker exists for, with nothing failing to say so. Marking with
    # `FailureSite` members makes that a name error instead of a silent one,
    # and this test is what keeps the call sites on the members.
    import ast
    import inspect

    from photoflow import diagnose as diagnose_module

    marks = [
        node
        for module in (cli, diagnose_module)
        for node in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "set_failure_site"
    ]

    assert marks
    for call in marks:
        (argument,) = call.args
        assert isinstance(argument, ast.Attribute), ast.dump(argument)
        assert isinstance(argument.value, ast.Name)
        assert argument.value.id == "FailureSite"
        assert getattr(FailureSite, argument.attr).value in FAILURE_SITES


@pytest.mark.parametrize("site", [None, "", "provider-controlled", object()])
def test_an_unknown_or_unset_failure_site_uses_the_fixed_fallback(site: object) -> None:
    text = delegate._render([], 1, "RuntimeError", site, False, None)
    assert f"failure site: {UNKNOWN_FAILURE_SITE}" in text
    assert "provider-controlled" not in text


def test_a_crafted_code_filename_cannot_affect_the_failure_site(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    hostile_filename = r"C:\Example\PRIVATE-USER\AppData\Local\Temp\_MEI123\provider.py"
    namespace: dict[str, object] = {}
    source = "def crash(argv=None, stream=None):\n raise RuntimeError('secret')"
    exec(compile(source, hostile_filename, "exec"), namespace)
    monkeypatch.setattr(cli, "main", namespace["crash"])

    delegate.run(["download"], notify=Notifier())

    summary = read_fallback_summary(in_tmp_cwd)
    assert f"failure site: {UNKNOWN_FAILURE_SITE}" in summary
    assert hostile_filename not in summary
    assert "PRIVATE-USER" not in summary


def test_diagnose_argument_evaluation_has_its_own_failure_site(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    artifact = tmp_path / "diag.jsonl"

    class Parser:
        def parse_args(self, argv):
            return Namespace(
                config=tmp_path / "config.toml",
                command="diagnose",
                account="primary",
                out=artifact,
            )

    monkeypatch.setattr(cli, "build_parser", lambda: Parser())
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda path: SimpleNamespace(),
    )
    monkeypatch.setattr(cli, "build_sink", lambda config: object())
    monkeypatch.setattr(cli, "build_index", lambda config: object())
    monkeypatch.setattr(cli, "build_coverage", lambda config: object())
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(cli, "stdin_is_interactive", lambda: sys.stdin.isatty())

    code = delegate.run(
        ["diagnose", "--account", "primary", "--out", str(artifact)],
        notify=Notifier(),
    )

    assert code == delegate.DELEGATION_FAILED
    summary = Path(str(artifact) + delegate.SUMMARY_SUFFIX).read_text(encoding="utf-8")
    assert "exception: AttributeError" in summary
    assert "failure site: cli_diagnose_interactive" in summary


def test_the_delegation_keeps_no_buffer_of_the_run_it_captured() -> None:
    # `_Discard` is the stand-in for the streams a windowed build does not
    # have. It must not accumulate: what is never stored cannot be printed by
    # a later edit to this module.
    sink = delegate._Discard()
    assert sink.write(SIGNED_URL) == len(SIGNED_URL)
    assert sink.writable() is True
    for attribute in vars(sink).values():
        assert SIGNED_URL not in repr(attribute)


# ----------------------------------------------------------------------
# the documented contract, second pass: the reporting path itself fails closed
# ----------------------------------------------------------------------
#
# review's second reproduction. The tests above make the *report* safe;
# these make the report's own failure safe. A `_render` that raises
# `RuntimeError(<signed URL>)` used to send that exception out of
# `delegate.run`, past `gui.app.main`, and into the exe's unhandled-exception
# machinery: the leak D4 forbids, plus the silence 009 D3 forbids.


def raises_the_secret(*args, **kwargs):
    """A reporting-path stand-in that fails the way the reviewer's did."""
    raise RuntimeError(SIGNED_URL)


#: Every part of the reporting path, by the name `delegate.run` reaches it
#: under. Parametrized rather than one test per name because the property is
#: about the path, not about any one function on it, and a fourth function
#: added to `_report` later should be added here rather than trusted.
REPORTING_PATH = ["_outcome_for", "_render", "_write_summary", "_dialog_body"]


@pytest.mark.parametrize("target", REPORTING_PATH)
@pytest.mark.parametrize("dialog_shows", [True, False])
def test_a_reporting_path_that_raises_leaks_nothing_and_does_not_propagate(
    target: str,
    dialog_shows: bool,
    monkeypatch: pytest.MonkeyPatch,
    in_tmp_cwd: Path,
    capsys,
) -> None:
    # Both values of `dialog_shows` on purpose. With the dialog refusing, the
    # last-resort surface is reached, and a surface added to close the silence
    # is a surface that can leak: it has to be in this assertion from the day
    # it exists, not from the day somebody remembers it.
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    monkeypatch.setattr(delegate, target, raises_the_secret)
    notifier = Notifier(shows=dialog_shows)
    fallback = Notifier()

    # The whole claim: it returns rather than raising.
    code = delegate.run(
        ["download", "--account", "personal"], notify=notifier, last_resort=fallback
    )

    assert code in (1, 2, 3, delegate.DELEGATION_FAILED)
    assert code != 0
    captured = capsys.readouterr()
    surfaces = [captured.out, captured.err, repr(code)]
    summary_file = in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME
    if summary_file.exists():
        surfaces.append(summary_file.read_text(encoding="utf-8"))
    for title, body in [*notifier.calls, *fallback.calls]:
        surfaces.extend([title, body])
    for surface in surfaces:
        for secret in SECRETS:
            assert secret not in surface, f"{secret!r} reached a surface:\n{surface}"


@pytest.mark.parametrize("target", REPORTING_PATH)
def test_a_reporting_path_that_raises_is_still_visible_on_screen(
    target: str, monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # the documented contract. Failing closed is not failing quietly: the operator gets a
    # notice naming the reporting exception's family and nothing else.
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    monkeypatch.setattr(delegate, target, raises_the_secret)
    notifier = Notifier()

    delegate.run(["download", "--account", "personal"], notify=notifier)

    assert notifier.calls, "a reporting failure left nothing on screen"
    title, body = notifier.calls[-1]
    assert title == delegate._REPORT_FAILURE_TITLE
    assert "family: RuntimeError" in body


def test_a_notifier_that_raises_does_not_escape_the_delegation(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The notifier is injected, so it is the one part of the reporting path a
    # caller supplies, and the fallback notice goes through it too. Raising
    # twice must still end in a return.
    monkeypatch.setattr(cli, "main", FakeCli(code=1))

    code = delegate.run(["download", "--account", "personal"], notify=raises_the_secret)

    assert code != 0
    summary = read_fallback_summary(in_tmp_cwd)
    for secret in SECRETS:
        assert secret not in summary


def test_a_reporting_failure_over_a_successful_run_does_not_report_success(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The bug that failing closed must not introduce. `cli.main` returned 0, so
    # the old path wrote a summary and showed nothing; if the write raises,
    # returning 0 would tell a scheduled task everything was fine while leaving
    # no evidence at all. From the operator's side that is indistinguishable
    # from a run that did not finish, so it is reported as one.
    monkeypatch.setattr(cli, "main", FakeCli(code=0))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)
    notifier = Notifier()

    code = delegate.run(["download", "--account", "personal"], notify=notifier)

    assert code == delegate.DELEGATION_FAILED
    assert notifier.calls


def test_a_reporting_failure_does_not_hand_an_earlier_runs_artifact_to_this_one(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The degraded path used to say the run's records "are in the file it was
    # given with --out" unconditionally. Here the run never opened that file,
    # so an artifact from an earlier run is sitting beside it, and the fallback
    # summary must not present it as this run's evidence.
    artifact = in_tmp_cwd / "diag.jsonl"
    artifact.write_text('{"event":"auth.ok","run_id":"old"}\n', encoding="utf-8")
    monkeypatch.setattr(cli, "main", FakeCli(code=int(cli.ExitCode.CONFIG_ERROR)))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    code = delegate.run(
        ["diagnose", "--account", "primary", "--out", str(artifact)],
        notify=Notifier(),
    )

    assert code == int(cli.ExitCode.CONFIG_ERROR)
    summary = read_fallback_summary(in_tmp_cwd)
    assert "No detailed records were written" in summary
    assert "belongs to an earlier run" in summary
    assert "was opened for this run" not in summary
    for secret in SECRETS:
        assert secret not in summary
    # The earlier run's file is still exactly as it was.
    assert artifact.read_text(encoding="utf-8").strip() == (
        '{"event":"auth.ok","run_id":"old"}'
    )


def test_a_reporting_failure_after_the_sink_opened_says_so_without_claiming_records(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The other half of the degraded path. The run did open `--out`, so the
    # fallback may say whose file it is, and still may not say records landed:
    # the marker is set before the first emit.
    from photoflow.failure_site import set_failure_site

    def opens_the_sink(argv=None, stream=None) -> int:
        set_failure_site(FailureSite.DIAGNOSE_SINK_OPEN)
        return int(cli.ExitCode.INCOMPLETE)

    monkeypatch.setattr(cli, "main", opens_the_sink)
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    code = delegate.run(
        ["diagnose", "--account", "primary", "--out", "diag.jsonl"],
        notify=Notifier(),
    )

    assert code == int(cli.ExitCode.INCOMPLETE)
    summary = read_fallback_summary(in_tmp_cwd)
    assert "was opened for this run" in summary
    assert "may be empty or incomplete" in summary
    assert "No detailed records were written" not in summary
    assert "records are in the file" not in summary


def test_a_reporting_failure_over_a_command_with_no_artifact_mentions_none(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # `download` has no `--out` in its grammar, so the degraded summary must
    # not describe a records file the run was never asked to write. The old
    # text mentioned one on every path.
    monkeypatch.setattr(cli, "main", FakeCli(code=int(cli.ExitCode.INCOMPLETE)))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    delegate.run(["download", "--account", "personal"], notify=Notifier())

    summary = read_fallback_summary(in_tmp_cwd)
    assert "--out" not in summary
    assert "detailed records" not in summary


def test_a_failed_run_whose_report_fails_keeps_its_own_exit_code(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # AUTH_REQUIRED still says sign-in was unusable, even though the reason is
    # unavailable when the report itself failed. It is closed-vocabulary.
    monkeypatch.setattr(cli, "main", FakeCli(code=int(cli.ExitCode.AUTH_REQUIRED)))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    code = delegate.run(["auth", "--account", "personal"], notify=Notifier())

    assert code == int(cli.ExitCode.AUTH_REQUIRED)


def test_a_reporting_failure_that_cannot_write_either_still_returns_a_code(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # Both surfaces gone: the renderer raises and so does every write. The exit
    # code is all that is left, which is exactly why it must be non-zero.
    monkeypatch.setattr(cli, "main", FakeCli(code=0))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)
    monkeypatch.setattr(delegate, "_write_summary", raises_the_secret)
    notifier = Notifier()

    code = delegate.run(["download", "--account", "personal"], notify=notifier)

    assert code == delegate.DELEGATION_FAILED
    title, body = notifier.calls[-1]
    assert "could not write any report file" in body
    for secret in SECRETS:
        assert secret not in title and secret not in body


def test_the_reporting_failure_report_is_built_only_from_safe_values() -> None:
    # The structural half, matching the one above for `_render`: no parameter
    # of the fallback report can carry provider text either.
    import inspect

    parameters = list(inspect.signature(delegate._render_report_failure).parameters)
    assert parameters == [
        "code",
        "family",
        "report_family",
        "verdict",
        "out_named",
        "records",
    ]

    # `_report_closed` takes `argv`, but reduces it to one boolean before any
    # renderer sees it, so nothing it is handed can carry provider text into
    # the file either.
    closed = list(inspect.signature(delegate._report_closed).parameters)
    assert closed == ["argv", "code", "family", "report_family", "records", "notice"]


def test_the_packaged_entry_point_does_not_propagate_a_reporting_failure(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The route the reviewer walked: `gui.app.main` returns `delegate.run`'s
    # value with no handler of its own, so the fix has to hold at that seam and
    # not only when a test calls `delegate.run` directly.
    #
    # `gui.app.main` calls `delegate.run(tokens)` with no `notify`, so the
    # default applies and the default is the real `show_failure`. That is the
    # honest thing for this test to exercise, but the real one opens a
    # `QMessageBox` and calls `exec()`, which is a modal event loop with nobody
    # to dismiss it. Under `QT_QPA_PLATFORM=offscreen` Qt supplies a working
    # platform plugin and blocks forever; in an environment with no PySide6 it
    # returns False and the test passes, which is why this only ever showed up
    # in CI. `run` resolves `show_failure` as a module global at call time, so
    # patching it here substitutes at exactly the seam `main` uses, without
    # `main` growing an injection point it does not otherwise need.
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)
    notifier = Notifier()
    monkeypatch.setattr(delegate, "show_failure", notifier)

    code = gui_app.main(["download", "--account", "personal"])

    assert code != 0
    # Stronger than the assertion this test used to carry alone: the seam does
    # not merely fail to propagate, it still surfaces the failure, which is the
    # half the documented contract is about. Substituting the notifier is what makes that
    # observable at all.
    assert notifier.calls, "the entry-point seam reported nothing on screen"
    assert notifier.calls[-1][0] == delegate._REPORT_FAILURE_TITLE


def test_no_test_here_can_enter_a_modal_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real notifier blocks, so a test that reaches it hangs rather than fails.

    `show_failure` ends in `QMessageBox.exec()`, a modal event loop. With no
    PySide6 installed it declines early and every test above is safe by
    accident; with the `gui` extra installed and an offscreen platform plugin,
    CI reaches the loop and the job runs until GitHub kills it at six hours.
    A hang is the worst failure mode a suite has, because it reports nothing.

    This is the standing check that the blocking call stays behind an
    injectable seam: `run`'s default notifier must be reachable by name on this
    module, so that any test driving `delegate.run` or `gui.app.main` without
    injecting one can substitute it the way the test above does.
    """
    import inspect

    parameters = inspect.signature(delegate.run).parameters
    assert parameters["notify"].default is None
    assert parameters["last_resort"].default is None
    assert callable(delegate.show_failure)
    assert callable(delegate.show_last_resort)


def test_every_outcome_sentence_is_written_in_this_repo() -> None:
    # The closed-vocabulary claim, checked rather than asserted in prose: the
    # only strings the summary can produce for an outcome are these.
    for code in (0, 1, 2, 3):
        assert delegate._outcome_for(code) in delegate._OUTCOMES.values()
    assert (
        delegate._outcome_for(2, FailureSite.PARSE_ARGS)
        == delegate._USAGE_ERROR_OUTCOME
    )
    assert delegate._outcome_for(97) == delegate._UNMODELLED_OUTCOME


def test_the_auth_outcome_does_not_invent_a_reason(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    """An exit code has less information than the reason-bearing artifact."""
    monkeypatch.setattr(cli, "main", FakeCli(code=int(cli.ExitCode.AUTH_REQUIRED)))

    code = delegate.run(["diagnose", "--account", "personal"], notify=Notifier())
    summary = (in_tmp_cwd / delegate.FALLBACK_SUMMARY_NAME).read_text(encoding="utf-8")

    assert code == int(cli.ExitCode.AUTH_REQUIRED)
    assert "sign-in was not usable" in summary
    assert "does not identify" in summary
    assert "password" in summary
    assert "two-factor challenge" in summary
    assert "needs a two-factor" not in summary
    # The whole sentence is still a literal of `delegate.py`, which is what
    # makes the summary safe by construction. Correcting it must not have been
    # done by interpolating something the run was handed.
    assert delegate._outcome_for(int(cli.ExitCode.AUTH_REQUIRED)) in summary


# ----------------------------------------------------------------------
# the documented contract, second pass: a dialog that declines is not the end of it
# ----------------------------------------------------------------------
#
# review's third finding. `show_failure` never raises; it returns False
# when it could not open a dialog, and `_report` discarded that answer. On
# Windows `can_show_dialog` returns True unconditionally, so a packaged exe
# whose bundled Qt fails to load takes exactly that route: False, no stream
# because `console=False`, and the operator told nothing at all.
#
# The tests that used to cover this asserted the exit code and the file and
# stopped there, which is why they passed against the silence.


def test_the_last_resort_fires_when_the_dialog_reports_it_did_not_show(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=3))
    notifier = Notifier(shows=False)
    fallback = Notifier()

    code = delegate.run(
        ["download", "--account", "personal"], notify=notifier, last_resort=fallback
    )

    assert code == 3
    assert len(notifier.calls) == 1
    # The operator is told, by the other route, the same thing the first route
    # could not deliver.
    assert len(fallback.calls) == 1
    title, body = fallback.calls[0]
    assert "download" in title
    assert "did not complete" in body


def test_the_last_resort_is_not_reached_when_the_dialog_shows(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # Two message boxes for one failure would be worse than one.
    monkeypatch.setattr(cli, "main", FakeCli(code=3))
    notifier = Notifier()
    fallback = Notifier()

    delegate.run(["download", "--account", "x"], notify=notifier, last_resort=fallback)

    assert len(notifier.calls) == 1
    assert fallback.calls == []


def test_the_last_resort_fires_on_the_reporting_failure_path_too(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The other half of the silence. `_report_closed` had the same gap, and it
    # runs on the path where the notifier is a candidate for being the broken
    # thing in the first place.
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)
    notifier = Notifier(shows=False)
    fallback = Notifier()

    code = delegate.run(
        ["download", "--account", "personal"], notify=notifier, last_resort=fallback
    )

    assert code != 0
    assert len(fallback.calls) == 1
    title, body = fallback.calls[0]
    assert title == delegate._REPORT_FAILURE_TITLE
    for secret in SECRETS:
        assert secret not in title and secret not in body


def test_a_notifier_that_already_declined_is_not_asked_again() -> None:
    # The re-entrancy half of the finding: `_attempt_notice` used to retry the
    # very notifier that had just failed. Driven directly because no single run
    # reaches both surfaces twice today, and the guard has to hold for the one
    # that will.
    notifier = Notifier(shows=False)
    fallback = Notifier(shows=False)
    notice = delegate._Notice(notifier, fallback)

    assert notice.show("first", "body") is False
    assert notice.show("second", "body") is False

    assert len(notifier.calls) == 1, "a notifier that failed was asked again"
    assert notice.shown is False


def test_the_last_resort_is_entered_at_most_once_per_run() -> None:
    # Whatever answer it gave. A Win32 call that is refused, or that hangs, is
    # not a thing to walk into twice while reporting one failure.
    fallback = Notifier(shows=False)
    notice = delegate._Notice(Notifier(shows=False), fallback)

    notice.show("first", "body")
    notice.show("second", "body")
    notice.show("third", "body")

    assert len(fallback.calls) == 1


def test_a_notice_that_showed_is_remembered_as_shown() -> None:
    notice = delegate._Notice(Notifier(shows=False), Notifier(shows=True))
    assert notice.show("title", "body") is True
    assert notice.shown is True


def test_the_summary_says_so_when_no_surface_could_be_reached(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # Neither route worked, so the file is the only record there is, and it has
    # to read as one rather than as though somebody had been told.
    monkeypatch.setattr(cli, "main", FakeCli(code=3))

    code = delegate.run(
        ["download", "--account", "x"],
        notify=Notifier(shows=False),
        last_resort=Notifier(shows=False),
    )

    assert code == 3
    text = read_fallback_summary(in_tmp_cwd)
    assert "could not put this on screen" in text
    # And the rest of the summary is still there to read.
    assert "exit code: 3" in text


def test_the_reporting_failure_summary_says_so_when_no_surface_was_reached(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    monkeypatch.setattr(cli, "main", FakeCli(code=1))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    code = delegate.run(
        ["download", "--account", "personal"],
        notify=Notifier(shows=False),
        last_resort=Notifier(shows=False),
    )

    assert code != 0
    text = read_fallback_summary(in_tmp_cwd)
    assert "could not put this on screen" in text
    for secret in SECRETS:
        assert secret not in text


def test_a_summary_that_could_not_be_written_either_still_returns_a_code(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # Nothing on screen and nothing on disk. The note has nowhere to go, and
    # that must not become a third failure on top of the two.
    monkeypatch.setattr(cli, "main", FakeCli(code=3))
    monkeypatch.setattr(delegate, "_write_summary", lambda path, text: None)

    code = delegate.run(
        ["download", "--account", "x"],
        notify=Notifier(shows=False),
        last_resort=Notifier(shows=False),
    )

    assert code == 3


def test_the_real_last_resort_declines_off_windows_rather_than_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `ctypes.windll` does not exist here, and this test runs on Linux and in
    # CI. The guard is the platform, and the answer is False rather than an
    # exception, because the caller's whole contract is that it can act on the
    # answer.
    monkeypatch.setattr(sys, "platform", "linux")
    assert delegate.show_last_resort("photoflow failed", "details") is False

    monkeypatch.setattr(sys, "platform", "darwin")
    assert delegate.show_last_resort("photoflow failed", "details") is False


def test_the_last_resort_is_attempted_on_the_target_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows is where this route exists, so this pins that the platform guard
    # lets it through there and that a failing Win32 call is still an answer.
    # `ctypes.windll` is absent on this box, which is exactly the "the call did
    # not work" shape the wrapper has to absorb.
    monkeypatch.setattr(sys, "platform", "win32")
    assert delegate.show_last_resort("photoflow failed", "details") is False


def test_the_last_resort_carries_no_provider_text_of_its_own() -> None:
    # Structural, matching the claims made about `_render` and `_dialog_body`:
    # the last resort is handed strings this module already built and reads
    # nothing else. There is no exception parameter for a message to arrive on.
    import inspect

    assert list(inspect.signature(delegate.show_last_resort).parameters) == ["title", "body"]
    assert list(inspect.signature(delegate._Notice.show).parameters) == ["self", "title", "body"]


# ----------------------------------------------------------------------
# An exit code photoflow does not model does not survive a reporting failure
# ----------------------------------------------------------------------


def test_an_unmodelled_delegated_code_is_normalized_when_the_report_fails(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # review drove `cli.main` to 99 with `_render` raising and got 99
    # back. 99 is not an `ExitCode`, so nothing in this repo can tell a
    # scheduled task what it means, and this is the one path where there may be
    # no file to explain it either.
    monkeypatch.setattr(cli, "main", FakeCli(code=99))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    code = delegate.run(["download", "--account", "personal"], notify=Notifier())

    assert code == delegate.DELEGATION_FAILED


@pytest.mark.parametrize(
    "code", [int(member) for member in cli.ExitCode if int(member) != 0]
)
def test_every_modelled_non_zero_code_survives_a_reporting_failure(
    code: int, monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The design the normalization must not break, over the whole enum rather
    # than over `AUTH_REQUIRED` alone. Each of these is written down in
    # `exit_codes.py`, so each says more to a scheduled task than 1 does.
    monkeypatch.setattr(cli, "main", FakeCli(code=code))
    monkeypatch.setattr(delegate, "_render", raises_the_secret)

    assert delegate.run(["auth", "--account", "personal"], notify=Notifier()) == code


def test_an_unmodelled_code_still_comes_back_unchanged_when_the_report_works(
    monkeypatch: pytest.MonkeyPatch, in_tmp_cwd: Path
) -> None:
    # The normalization is scoped to the reporting-failure path. An ordinary
    # run forwards its code faithfully, whatever it is, because the summary
    # beside it says which command produced it.
    monkeypatch.setattr(cli, "main", FakeCli(code=99))

    assert delegate.run(["download", "--account", "x"], notify=Notifier()) == 99


def test_the_modelled_set_is_the_enum_rather_than_a_written_out_list() -> None:
    # The derivation, checked against the enum itself: a fifth `ExitCode` is
    # known here on the day it is added.
    assert delegate._MODELLED_EXIT_CODES == {int(member) for member in cli.ExitCode}
    for member in cli.ExitCode:
        expected = delegate.DELEGATION_FAILED if int(member) == 0 else int(member)
        assert delegate._verdict_for(int(member)) == expected
    assert delegate._verdict_for(99) == delegate.DELEGATION_FAILED
    assert delegate._verdict_for(-1) == delegate.DELEGATION_FAILED


def test_the_command_vocabulary_tracks_the_parsers_rather_than_a_list() -> None:
    # `diagnose` is deliberately not asserted here: it lands in `cli.py` in a
    # different slice, and the point of deriving the vocabulary is that it
    # names itself on the day it does, with nobody editing `delegate.py`.
    vocabulary = delegate.command_vocabulary()
    assert {"auth", "download", "--account", "--config"} <= vocabulary
    assert {"--self-test", "--licenses"} <= vocabulary
    assert "personal" not in vocabulary
