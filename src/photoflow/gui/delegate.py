'Route a command-line invocation of the windowed build to `photoflow.cli`.'

from __future__ import annotations

import io
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from photoflow.exit_codes import ExitCode
from photoflow.failure_site import (
    FailureSite,
    failure_site,
    normalize_failure_site,
    reset_failure_site,
    site_was_reached,
)

__all__ = [
    "is_delegated",
    "run",
    "gui_option_strings",
    "cli_subcommand_names",
    "summary_path_for",
]

#: Every exit code photoflow defines, as integers. Derived from `ExitCode` so
#: that a member added there is known here on the day it is added, rather than
#: on the day somebody remembers to extend a list. See `_verdict_for`.
_MODELLED_EXIT_CODES: frozenset[int] = frozenset(int(member) for member in ExitCode)

#: Exit code for a delegated run that died in a way `cli.main` does not model.
#: `ExitCode.CONFIG_ERROR`'s value, and it means the same thing from the
#: operator's side: photoflow did not complete, and re-running is safe.
DELEGATION_FAILED = 1

#: Written beside the `--out` artifact. A suffix rather than a replacement, so
#: it can never collide with the artifact itself or with a second run's.
SUMMARY_SUFFIX = ".summary.txt"

#: Where the summary goes when the command named no `--out`. `auth` and
#: `download` are in this case, and the operator still needs to see how they
#: ended.
FALLBACK_SUMMARY_NAME = "photoflow-last-run.txt"

#: What a command-line token that neither parser owns is called in the summary.
#: See `_sanitize_command`.
VALUE_PLACEHOLDER = "<value>"

#: Exit code -> what it means, in photoflow's own words. Keyed on `ExitCode`
#: members rather than on bare integers so that a renumbering there cannot
#: quietly re-label an outcome here.
#:
#: This table plus `_USAGE_ERROR_OUTCOME` and `_UNMODELLED_OUTCOME` is the
#: entire vocabulary the summary has for saying how a run ended, which is what
#: makes that line safe by construction: every character of it is written here.
#:
#: Exit 2 alone cannot distinguish a reported authentication outcome from
#: argparse's usage error. Even on a real authentication path, the integer does
#: not identify password, MFA, or provider failure. The fixed sentence therefore
#: says exactly what the integer establishes and directs the reader to the
#: reason-bearing artifact.
_OUTCOMES: dict[int, str] = {
    int(ExitCode.OK): "the command completed.",
    int(ExitCode.CONFIG_ERROR): (
        "the command did not start. Its configuration or its environment was "
        "unusable, so nothing was enumerated and nothing was written."
    ),
    int(ExitCode.AUTH_REQUIRED): (
        "iCloud sign-in was not usable for this command. Exit code 2 does not "
        "identify whether the cause was a password, a two-factor challenge, "
        "or a provider failure. Review the run's detailed records for the "
        "reason photoflow actually observed."
    ),
    int(ExitCode.INCOMPLETE): (
        "the command ran but did not complete. Nothing was lost and nothing "
        "was duplicated; re-running is safe and will retry."
    ),
}

#: For an exit code photoflow does not define. `cli.main` cannot produce one,
#: but this module forwards whatever it is handed rather than asserting, and an
#: honest "photoflow does not model this" beats an empty line.
_UNMODELLED_OUTCOME = "the command ended with a code photoflow does not model. Re-running is safe."

#: Argparse also exits 2. The closed failure-site marker is what separates this
#: from an authentication outcome without inspecting or reproducing argparse's
#: potentially sensitive error text.
_USAGE_ERROR_OUTCOME = (
    "the command did not start because its command line was invalid. No "
    "authentication attempt was made. Check the command syntax and run it again."
)

#: The headline for a reporting-path failure. A fixed string rather than
#: `_headline`'s rendering of the command, because the command line is rendered
#: by `_sanitize_command`, which consults the parsers, and this notice runs on
#: the path where something in that neighbourhood has already raised once.
_REPORT_FAILURE_TITLE = "photoflow could not report how its run ended"

#: What that means for the operator, in the same closed vocabulary `_OUTCOMES`
#: is written in.
_REPORT_FAILURE_OUTCOME = (
    "photoflow ran the command and then failed while writing down how it went, "
    "so what you are reading is all it can say about the run. Nothing was lost "
    "and nothing was duplicated; re-running is safe and will retry."
)

#: What may be said about the `--out` file once this run opened it. The open
#: replaces the file's contents, so "whatever is in there is this run's" is
#: known. That a record reached the disk is not: the open is marked before the
#: first emit, and a crash between the two leaves the file empty. So this says
#: whose file it is and stops there, rather than claiming records were written.
_RECORDS_OPENED = (
    "The file named with --out was opened for this run, which replaced "
    "anything an earlier run left there. It holds this run's records only, and "
    "it may be empty or incomplete if the run stopped before writing them."
)

#: The other side: the run ended before the open, so the file on disk, if there
#: is one, has nothing to do with this invocation.
_RECORDS_NOT_OPENED = (
    "No detailed records were written. If the file named with --out already "
    "exists, it belongs to an earlier run."
)

#: Appended to the summary when no on-screen surface could be reached at all.
#: The file is then the only place the failure exists, and it says so rather
#: than reading as though somebody was told.
_UNSEEN_NOTE = (
    "photoflow could not put this on screen. No dialog could be opened, so "
    "this file is the only record that the run failed, and nobody was told at "
    "the time it happened."
)


def gui_option_strings() -> frozenset[str]:
    """Every flag `gui/app.py`'s own parser answers to.

    Derived from the parser rather than listed here, so a sixth GUI flag keeps
    working the day it is added instead of being silently handed to `cli.py`.
    `_actions` is argparse's only route to this and it has been stable across
    every version photoflow supports; `test_delegation.py` pins the result
    against a written-out list, which is what would catch it changing.
    """
    from photoflow.gui.app import build_parser

    names: set[str] = set()
    for action in build_parser()._actions:
        names.update(action.option_strings)
    # A bare `--` parses fine today and opens the window. Delegating it would
    # be a behaviour change for no benefit.
    names.add("--")
    return frozenset(names)


def command_vocabulary() -> frozenset[str]:
    """Every token the GUI parser or `cli.py`'s parser answers to, by name.

    Subcommand names as well as option strings, and it recurses into
    subparsers, so it is the full set of words a photoflow command line can be
    built from. Derived from the live parsers for the same reason
    `gui_option_strings` is: a subcommand `cli.py` grows later names itself here
    on the day it is added, with nobody editing this file. On a checkout where
    `cli.py` has no `diagnose` yet, `diagnose` is simply not in the vocabulary
    and renders as the placeholder, which is a true statement about that
    checkout.

    Returns the empty set rather than raising if `cli.py` cannot be imported.
    That fails closed: an empty vocabulary reduces every token to the
    placeholder, and this function runs while reporting a failure, where
    raising would replace the report with a second crash.
    """
    names: set[str] = set(gui_option_strings())
    try:
        from photoflow import cli

        names |= _vocabulary_of(cli.build_parser())
    except Exception:  # noqa: BLE001
        return frozenset(names)
    return frozenset(names)


def _vocabulary_of(parser) -> set[str]:
    """Option strings, subcommand names, and literal choices, all the way down."""
    names: set[str] = set()
    for action in parser._actions:
        names.update(action.option_strings)
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            # argparse's subparsers action. The keys are the subcommand names
            # and the values are the parsers to descend into.
            for name, subparser in choices.items():
                names.add(name)
                names |= _vocabulary_of(subparser)
        elif isinstance(choices, (list, tuple, set, frozenset)):
            names.update(choice for choice in choices if isinstance(choice, str))
    return names


def cli_subcommand_names() -> frozenset[str]:
    """Every subcommand name `cli.py`'s parser answers to, and nothing else.

    `command_vocabulary` is the wrong set for the routing decision, because it
    includes option strings, and every option string a CLI command line carries
    before its subcommand is exactly the ambiguity `is_delegated` has to see
    past. This is the subcommand names alone, derived from the live parser for
    the same reason everything else here is: `cli.py` growing a fourth
    subcommand names itself here on the day it is added.

    Recurses, so a nested subcommand counts too. Returns the empty set rather
    than raising if `cli.py` cannot be imported, which routes such a checkout to
    the window instead of to a `cli.main` that is not there.
    """
    try:
        from photoflow import cli

        return frozenset(_subcommand_names_of(cli.build_parser()))
    except Exception:  # noqa: BLE001
        return frozenset()


def _subcommand_names_of(parser) -> set[str]:
    """Subparser keys, all the way down. No option strings and no literal choices."""
    names: set[str] = set()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            for name, subparser in choices.items():
                names.add(name)
                names |= _subcommand_names_of(subparser)
    return names


def _options_taking_a_value() -> frozenset[str]:
    'Option strings that consume the token after them, from both parsers.'
    names: set[str] = set()
    for build in (_gui_parser, _cli_parser):
        parser = build()
        if parser is None:
            continue
        for action in parser._actions:
            if action.nargs == 0:
                continue
            names.update(action.option_strings)
    return frozenset(names)


def _gui_parser():
    from photoflow.gui.app import build_parser

    return build_parser()


def _cli_parser():
    try:
        from photoflow import cli

        return cli.build_parser()
    except Exception:  # noqa: BLE001
        return None


def _names_a_cli_subcommand(argv: list[str]) -> bool:
    """Does `argv` reach a `cli.py` subcommand before it reaches anything else?

    Walks left to right, stepping over options and over the values they
    consume, and answers on the first bare token it finds: True if that token
    is a subcommand name, False otherwise. Stopping at the first bare token
    rather than scanning the whole list is deliberate. A subcommand name
    appearing later, as some other option's value, is a value; only the first
    positional can be the subcommand, because that is where argparse looks for
    it too.
    """
    subcommands = cli_subcommand_names()
    if not subcommands:
        return False
    with_values = _options_taking_a_value()
    skip_next = False
    for token in argv:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            # argparse's end-of-options marker. Everything after it is
            # positional, so the next bare token is still the candidate.
            continue
        if token.startswith("-") and token != "-":
            # `--flag=value` carries its value, so nothing is consumed after it.
            if "=" not in token and token in with_values:
                skip_next = True
            continue
        return token in subcommands
    return False


def _is_unattended(argv: list[str]) -> bool:
    """Does `argv` name a subcommand that runs with nobody watching?

    `cli.UNATTENDED_SUBCOMMANDS` (today: `sync`) is the set; the first bare
    token is the subcommand, found the same way `_names_a_cli_subcommand`
    finds it. A modal dialog after a scheduled run would hold the task open
    until a person clicked it, so for these the summary file is written and
    nothing goes on screen; the command raises its own non-blocking notice.
    Fails closed, and never raises: when `cli.py` cannot be imported, or
    its parser cannot be read (a test stubs it), nothing is unattended and
    the dialog goes up as it always has. This runs on the reporting path,
    where an exception would replace the report with a second failure.
    """
    try:
        from photoflow import cli

        unattended = frozenset(cli.UNATTENDED_SUBCOMMANDS)
        with_values = _options_taking_a_value()
    except Exception:  # noqa: BLE001 - reporting a failure must not raise
        return False
    skip_next = False
    for token in argv:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            continue
        if token.startswith("-") and token != "-":
            if "=" not in token and token in with_values:
                skip_next = True
            continue
        return token in unattended
    return False


def _sanitize_command(argv: list[str]) -> str:
    """Render `argv` using only words the parsers themselves define.

    The operator needs to know which command the summary is about, and the
    fallback summary file is shared by every run that named no `--out`, so
    "which command" cannot be inferred from the file's own location there.

    A token is kept only if it is a member of `command_vocabulary()`, and
    `--flag=value` keeps the flag and drops the value. Everything else becomes
    `VALUE_PLACEHOLDER`. That covers account names, periods, paths, and any
    flag a future subcommand grows, without this module needing to know which
    of them might be sensitive: the question is not asked, because the value is
    never carried. `photoflow download --account family` reads as
    `download --account <value>`, which is the whole of what the operator needs
    from this line.
    """
    if not argv:
        return "photoflow"
    vocabulary = command_vocabulary()
    rendered: list[str] = []
    for token in argv:
        head = token.split("=", 1)[0]
        if token in vocabulary:
            rendered.append(token)
        elif "=" in token and head in vocabulary:
            rendered.append(f"{head}={VALUE_PLACEHOLDER}")
        else:
            rendered.append(VALUE_PLACEHOLDER)
    return " ".join(rendered)


def is_delegated(argv: list[str]) -> bool:
    """Does this argv belong to `cli.main` rather than to the window?

    No arguments means the window, which is the double-click case and the one
    a regression here would hurt most. A leading token the GUI parser does not
    own, a subcommand or an unrecognized flag, goes to `cli.main`, where it
    either runs or produces an error message that this module then puts
    somewhere visible. Either beats exit 2 into the void.

    A leading token the GUI parser *does* own is not the end of the question,
    which is what the round-4 external review found. `--config` is defined by
    both parsers, and `cli.py` defines it as a global option, so argparse
    requires it before the subcommand. The one legal position for it on a CLI
    command line was therefore the position that made the old rule say
    "window", and `PhotoFlow.exe --config C:\\x\\config.toml diagnose --out
    C:\\x\\d.jsonl` was unreachable: the GUI parser rejected `diagnose` rather
    than delegating it, and there was no way at all to run a subcommand against
    a non-default config. That is not academic for a two-account setup.

    So when a GUI option leads, the rest of the argv decides:
    `_names_a_cli_subcommand` steps over options and the values they consume
    and looks at the first bare token. A subcommand there means `cli.main`;
    anything else, including nothing at all, means the window.

    The two behaviours the old rule protected still hold, and are pinned in
    `test_delegation.py`: an empty argv opens the window, and so does a
    GUI-only invocation, because a GUI-only invocation has no bare token that
    is a `cli.py` subcommand.
    """
    if not argv:
        return False
    leading = argv[0].split("=", 1)[0]
    if leading not in gui_option_strings():
        return True
    return _names_a_cli_subcommand(argv)


def summary_path_for(argv: list[str]) -> Path:
    """Where the human-readable summary of `argv`'s run should land.

    Beside the `--out` artifact when there is one, because that is the
    directory the operator is already looking in, and it means the answer to
    "did it work" sits next to the thing they were told to send. Otherwise the
    working directory, under a fixed name.
    """
    out = _value_of(argv, "--out")
    if out:
        return Path(out + SUMMARY_SUFFIX)
    return Path.cwd() / FALLBACK_SUMMARY_NAME


def _value_of(argv: list[str], flag: str) -> str | None:
    """Read `--flag value` or `--flag=value` out of an argv this module did not parse.

    Deliberately not an `argparse` pass. The whole point of the delegation is
    that this module does not model `cli.py`'s grammar, and a second parser
    that has to be kept in step with the first is the defect this file exists
    to avoid. Scanning for one optional flag cannot go stale.
    """
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(flag + "="):
            return token.split("=", 1)[1]
    return None


class _Discard(io.TextIOBase):
    """Absorbs the delegated run's stdout and stderr, and keeps none of it.

    A windowed build has no streams, so something has to stand in for them or
    `cli.main`'s first `print` raises. The reason it is this rather than an
    `io.StringIO` is the documented contract: what is never stored cannot later be
    written to a file or copied into a message box, by this code or by an edit
    to it. There is no buffer here to leak.

    `io.TextIOBase` supplies everything else a caller might reach for
    (`writelines`, `flush`, `isatty`, the context-manager protocol), so an
    arbitrary printing style cannot break the delegation.
    """

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        return len(text)


def run(argv: list[str], *, notify=None, now=None, last_resort=None) -> int:
    """Run `argv` through `cli.main`, record the outcome, return its exit code.

    The exit code is forwarded faithfully. Everything else this function does
    is about the fact that nobody can see it, within the limits the documented contract
    put on what it is allowed to say.

    Nothing raised by the delegated run, and nothing raised by the reporting of
    that run, leaves this function. See the module docstring's last three
    sections for why all three halves need saying.

    `notify` and `last_resort` are injected so that both on-screen surfaces can
    be driven from a test on a machine that has neither Qt nor Win32.
    """
    notice = _Notice(
        notify if notify is not None else show_failure,
        last_resort if last_resort is not None else show_last_resort,
    )
    sink = _Discard()
    family: str | None = None
    site: str | None = None
    records = False
    reset_failure_site()

    try:
        with redirect_stdout(sink), redirect_stderr(sink):
            code = _invoke(argv, sink)
        site = failure_site()
        records = site_was_reached(FailureSite.DIAGNOSE_SINK_OPEN)
    except BaseException as exc:  # noqa: BLE001
        # Anything at all, including a `KeyboardInterrupt` or a Qt-free crash
        # in a slice this module does not own. A delegated run that dies
        # without leaving a summary is the exact failure the documented contract exists to
        # stop, so the summary is written even for the cases the command
        # itself never contemplated.
        #
        # `exc` is read exactly once, by a function that maps it to a member of
        # a frozen allowlist. Its message, its args, and its traceback are not
        # touched here and must not be: that is the defect the documented contract names.
        family = _exception_family(exc)
        site = failure_site()
        records = site_was_reached(FailureSite.DIAGNOSE_SINK_OPEN)
        code = DELEGATION_FAILED

    try:
        _report(argv, code, family, site, records, now, notice)
    except BaseException as exc:  # noqa: BLE001
        # The reporting path broke while explaining a run. `exc` is read once,
        # by the same allowlist, for the same reason: a renderer that raises
        # `RuntimeError(<signed URL>)` must not publish that URL by escaping,
        # any more than by being formatted into the file.
        return _report_closed(argv, code, family, _exception_family(exc), records, notice)
    return code


def _report(
    argv: list[str],
    code: int,
    family: str | None,
    site: str | None,
    records: bool,
    now,
    notice: "_Notice",
) -> None:
    """Write the summary and, on failure, put a notice on screen.

    Split out of `run` so that "everything the reporting does" is one call with
    one handler around it. Anything this raises is caught by that handler; it
    does not have to be careful, and `_write_summary` is deliberately still
    allowed to raise something other than the `OSError` it handles itself.

    `notice.show` returning False is not a caught exception, it is an answer,
    and throwing it away was the defect review found: on Windows that is
    the route a bundled-Qt failure takes, and it ended in nobody being told
    anything. So the file gets the note instead.
    """
    summary = _render(argv, code, family, site, records, now)
    written = _write_summary(summary_path_for(argv), summary)
    if code != 0 and not _is_unattended(argv):
        if not notice.show(
            _headline(argv, code), _dialog_body(code, family, written, site)
        ):
            _note_unseen(written)


def _report_closed(
    argv: list[str],
    code: int,
    family: str | None,
    report_family: str,
    records: bool,
    notice: "_Notice",
) -> int:
    """Report that the reporting failed, and return a code that says so.

    Everything written here is built from string literals in this file, one
    integer, and two members of the `exception_family` allowlist. `argv` is
    read for one thing only, whether the run named `--out`, and reduced to a
    boolean before it reaches any renderer, so no parameter through which
    provider text could arrive gets as far as the file. That is the same
    construction `_render` and `_dialog_body` have and for the same reason.

    `records` is the same sink-open state the ordinary summary is given. This
    path used to say the run's records "are in the file it was given with
    --out" no matter what, which on a run that died before the open described
    an earlier run's file as though it were this one's.

    Both surfaces are attempted and neither is allowed to raise: the summary
    write because the disk may be the thing that broke, and the notice because
    the notifier may be. If both fail, the exit code is all that is left, and
    the exit code is why it must not be 0.
    """
    verdict = _verdict_for(code)
    out_named = _value_of(argv, "--out") is not None
    text = _render_report_failure(code, family, report_family, verdict, out_named, records)
    written = _attempt_summary(Path.cwd() / FALLBACK_SUMMARY_NAME, text)

    parts = [
        f"photoflow exited {verdict}.",
        _REPORT_FAILURE_OUTCOME,
        f"The report failed with an exception of family: {report_family}",
    ]
    if family is not None:
        parts.append(f"The run itself raised an exception of family: {family}")
    if written is not None:
        parts.append(f"A short report is at:\n{written}")
    else:
        parts.append("photoflow could not write any report file either.")
    if not notice.show(_REPORT_FAILURE_TITLE, "\n\n".join(parts)):
        _note_unseen(written)
    return verdict


def _verdict_for(code: int) -> int:
    """The exit code to return when the reporting failed over a run that ended `code`.

    A modelled non-zero code survives, because it says more than 1 does and
    every one of them is written down in `exit_codes.py`. Zero does not, because
    a run whose report never got written is not a run the operator can call
    successful. Neither does a code photoflow does not define: `cli.main` cannot
    produce one, so it arrived from somewhere this module cannot explain, and
    forwarding it would hand a scheduled task a number with no meaning attached
    on the one path where no file may exist to explain it.

    The modelled set is derived from `ExitCode` rather than written out, so it
    cannot drift from the enum it is about.
    """
    if code != 0 and code in _MODELLED_EXIT_CODES:
        return code
    return DELEGATION_FAILED


def _render_report_failure(
    code: int,
    family: str | None,
    report_family: str,
    verdict: int,
    out_named: bool,
    records: bool,
) -> str:
    """The short summary for a reporting-path failure. Literals, integers, booleans."""
    lines = [
        "photoflow, windowed build",
        "",
        "This build has no console. A command ran, and then photoflow failed "
        "while writing down how it went, so this is the short version.",
        "",
        f"exit code: {verdict}",
        "result:    FAILED",
        f"the run's own exit code: {code}",
        f"reporting exception:     {report_family}",
    ]
    if family is not None:
        lines.append(f"the run's exception:      {family}")
    lines.extend(
        [
            "",
            "what this means:",
            "",
            _REPORT_FAILURE_OUTCOME,
            "",
            "Neither exception's message is reproduced here. Either one can "
            "carry provider text, and this file is not the place for that.",
        ]
    )
    lines.extend(_records_lines(out_named, records))
    return "\n".join(lines).rstrip() + "\n"


def _attempt_summary(path: Path, text: str) -> Path | None:
    """`_write_summary` with everything caught, including what it does not catch.

    `_write_summary` handles `OSError` because that is what a bad path raises.
    This wrapper exists because the reporting failure being handled may *be*
    inside `_write_summary`, in which case calling it again raises again, and a
    second crash here would undo the whole point of failing closed.
    """
    try:
        return _write_summary(path, text)
    except BaseException:  # noqa: BLE001
        return None


def _attempt_notice(notify, title: str, body: str) -> bool:
    """Show the notice, or report that it could not be shown. Never raise.

    `show_failure` already promises this, but `notify` is injected, and the
    reporting failure being handled may be the notifier itself.
    """
    try:
        return bool(notify(title, body))
    except BaseException:  # noqa: BLE001
        return False


class _Notice:
    """The on-screen surface for one `run`, with the last resort behind it.

    One object rather than two loose callables because the invariants are about
    the run as a whole rather than about either call:

    * a notifier that has already answered "I could not show this" is not asked
      again. On the reporting-failure path the notifier is a candidate for
      being the thing that broke, and re-entering it there was the second half
      of what review found,
    * the last resort is entered at most once per run, whatever answer it gave,
      so a Win32 call that hangs or is refused cannot be walked into twice, and
    * `shown` remembers whether *anything* reached a screen, which is what the
      summary needs in order to say that nothing did.

    Nothing here reads an exception, and the only strings it handles are the
    ones its callers already built out of this file's literals.
    """

    def __init__(self, notify, last_resort) -> None:
        self._notify = notify
        self._last_resort = last_resort
        self._notify_failed = False
        self._last_resort_used = False
        #: Did any surface accept a notice during this run?
        self.shown = False

    def show(self, title: str, body: str) -> bool:
        """Put `title` and `body` in front of the operator, by any route. Never raise."""
        if not self._notify_failed:
            if _attempt_notice(self._notify, title, body):
                self.shown = True
                return True
            self._notify_failed = True
        return self._fall_back(title, body)

    def _fall_back(self, title: str, body: str) -> bool:
        if self._last_resort_used:
            return False
        self._last_resort_used = True
        if _attempt_notice(self._last_resort, title, body):
            self.shown = True
            return True
        return False


def _note_unseen(path: Path | None) -> None:
    """Record in the summary that no surface could be reached. Never raise.

    Appended rather than rendered into the body because the answer only exists
    after the notice has been tried, and the notice needs the written path in
    order to point at it. If there is no file either, there is nothing left to
    write on and the exit code carries the run on its own.
    """
    if path is None:
        return
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n" + _UNSEEN_NOTE + "\n")
    except BaseException:  # noqa: BLE001
        return


def _exception_family(exc: BaseException) -> str:
    """The allowlisted class name for `exc`, or `other`, and never a message.

    `reasons.exception_family` is the frozen allowlist the documented contract built
    for the audit log: a class name is reported only if it is a builtin or one
    the reason mapping already names, and everything else is the literal
    `other`. An exception class constructed with provider text in its own name
    lands on `other` rather than putting that text here.

    Imported inside the handler so the ordinary GUI launch never pays for it,
    and wrapped because this runs while reporting a failure, where an import
    error must not become the failure.
    """
    try:
        from photoflow.icloud.reasons import exception_family

        return exception_family(exc)
    except Exception:  # noqa: BLE001
        # The same literal `reasons.EXCEPTION_FAMILY_OTHER` holds, written out
        # because the import that would have supplied it is what failed.
        return "other"


def _invoke(argv: list[str], stream: io.TextIOBase) -> int:
    """Call `cli.main` and turn every way it can end into an integer.

    Imported here rather than at module scope so that importing this module
    costs nothing on the ordinary GUI launch.
    """
    from photoflow import cli

    try:
        return int(cli.main(argv, stream=stream))
    except SystemExit as exc:
        # argparse's route out. `parse_args` on an unknown subcommand exits 2
        # after printing usage, and that usage text is discarded with the rest
        # of the stream: it echoes the rejected token back, so it is not
        # closed-vocabulary either.
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        # A `SystemExit` carrying a message rather than a status. The message
        # is not read, printed, or stored; the exit is reported as the failure
        # it is.
        return DELEGATION_FAILED


def _headline(argv: list[str], code: int) -> str:
    command = argv[0] if argv else "photoflow"
    if command not in command_vocabulary():
        command = VALUE_PLACEHOLDER
    return f"photoflow {command} failed (exit code {code})"


def _outcome_for(code: int, site: str | None = None) -> str:
    if code == int(ExitCode.AUTH_REQUIRED) and normalize_failure_site(site) == str(
        FailureSite.PARSE_ARGS
    ):
        return _USAGE_ERROR_OUTCOME
    return _OUTCOMES.get(code, _UNMODELLED_OUTCOME)


def _render(
    argv: list[str], code: int, family: str | None, site: str | None, records: bool, now
) -> str:
    """Build the summary text. Every line below is written in this file.

    The only inputs are an integer exit code, an allowlisted class name or
    None, a source-authored failure site, a boolean, a timestamp, and a command
    line
    reduced to parser-owned tokens. There is deliberately no parameter here
    that could carry provider text, so the no-leak property is a fact about
    this signature rather than a rule the body has to keep.
    """
    stamp = _timestamp(now)
    verdict = "SUCCEEDED" if code == 0 else "FAILED"
    lines = [
        "photoflow, windowed build",
        "",
        "This build has no console, so the run below could not print anything.",
        "This file is how that run ended.",
        "",
        f"when:      {stamp}",
        f"command:   {_sanitize_command(argv)}",
        f"exit code: {code}",
        f"result:    {verdict}",
    ]
    marker = normalize_failure_site(site)
    if code != 0:
        crashed = family is not None or marker == str(FailureSite.PARSE_ARGS)
        label = "failure site:" if crashed else "last position:"
        lines.append(f"{label} {marker}")
    if family is not None:
        lines.append(f"exception: {family}")
    lines.extend(["", "what this means:", "", _outcome_for(code, site)])
    if family is not None:
        lines.extend(
            [
                "",
                "The command raised rather than reporting an outcome of its own, so "
                "photoflow named the exception's family and nothing else. Its message "
                "is deliberately not reproduced here: it can carry provider text, and "
                "this file is not the place for that.",
            ]
        )
    lines.extend(_records_lines(_value_of(argv, "--out") is not None, records))
    return "\n".join(lines).rstrip() + "\n"


def _records_lines(out_named: bool, records: bool) -> list[str]:
    """What the summary may say about the `--out` artifact, on either path.

    Two booleans in, file-local literals out. Shared by the ordinary summary
    and the reporting-failure summary so the degraded path cannot drift into
    claiming an artifact this run never opened, which is the whole failure it
    was carrying before.
    """
    if not out_named:
        return []
    return ["", _RECORDS_OPENED if records else _RECORDS_NOT_OPENED]


def _timestamp(now) -> str:
    from datetime import datetime

    moment = now() if now is not None else datetime.now().astimezone()
    return moment.isoformat(timespec="seconds")


def _write_summary(path: Path, text: str) -> Path | None:
    """Write the summary, or return None having written nothing.

    A summary that cannot be written must not turn a run that merely failed
    into a run that crashed while explaining itself. The dialog says so when
    this returns None, which leaves the operator with the exit code on screen
    rather than with a pointer to a file that is not there.
    """
    for candidate in (path, Path.cwd() / FALLBACK_SUMMARY_NAME):
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text(text, encoding="utf-8")
            return candidate
        except OSError:
            continue
    return None


def _dialog_body(
    code: int, family: str | None, summary: Path | None, site: str | None = None
) -> str:
    """The message box's detail text. Same closed vocabulary as the summary.

    It used to be the tail of the captured stream, which is how a signed URL
    reached the screen as well as the file. It is now built from the same
    closed values `_render` gets, plus the path of the file this module itself
    wrote.
    """
    parts = [f"photoflow exited {code}.", _outcome_for(code, site)]
    if family is not None:
        parts.append(f"It raised an exception of family: {family}")
    if summary is not None:
        parts.append(f"The report is at:\n{summary}")
    else:
        parts.append("photoflow could not write its report file either.")
    return "\n\n".join(parts)


# ----------------------------------------------------------------------
# The on-screen half of the documented contract
# ----------------------------------------------------------------------


def can_show_dialog() -> bool:
    """Would opening a Qt window work, or at least not abort the process?

    This has to be answered *before* touching `QApplication`, not by catching
    what it raises. Qt does not raise when it cannot reach a display: it calls
    `qFatal` and aborts, which on a headless CI runner would take the whole
    test process down rather than fail one assertion. So the check is on the
    environment.

    An existing `QApplication` settles it: something already connected. An
    explicit `QT_QPA_PLATFORM` settles it too, including `offscreen`, which is
    a working platform plugin and simply draws nowhere. Otherwise, on the
    platforms with a windowing server always present a window is assumed
    available, and on X11/Wayland it comes down to whether either display
    variable is set.
    """
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    if os.environ.get("QT_QPA_PLATFORM"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def show_failure(title: str, body: str) -> bool:
    'Put a failure in front of whoever launched the exe. Never raise.'
    if not can_show_dialog():
        return False
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
    except Exception:  # noqa: BLE001
        # Not only ImportError: a PySide6 whose native Qt libraries are absent
        # fails on import of the binding module with whatever the loader
        # raises.
        return False
    try:
        application = QApplication.instance() or QApplication(sys.argv[:1])
        application.setApplicationName("photoflow")
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("PhotoFlow")
        box.setText(title)
        box.setDetailedText(body)
        box.exec()
        return True
    except Exception:  # noqa: BLE001
        return False


#: `MB_ICONERROR | MB_SETFOREGROUND | MB_SYSTEMMODAL`. Written out rather than
#: imported because there is nothing to import them from: `ctypes` does not
#: define the `winuser.h` constants. Foreground and system-modal because this
#: is the surface of last resort, and a box behind another window is the same
#: silence it exists to end.
_MESSAGEBOX_STYLE = 0x00000010 | 0x00010000 | 0x00001000


def show_last_resort(title: str, body: str) -> bool:
    """Put a failure on screen without Qt and without the injected notifier. Never raise.

    `user32.MessageBoxW` through `ctypes`, which is stdlib: this adds no
    dependency and is available in the packaged exe whether or not the bundled
    Qt loads. That is the whole point of it. `show_failure` answers `False`
    when Qt is missing, when the binding will not import, and when the box
    itself throws, and on Windows `can_show_dialog` cannot see any of those
    coming; this is what happens next instead of nothing happening.

    Not a display check on other platforms, an outright decline: there is no
    second surface to reach for on Linux or macOS, and a caller that treats a
    `False` here as "so say so in the file" is correct on all three.

    `title` and `body` are the strings this module already built. Nothing is
    read from an exception here, and nothing is formatted that was not written
    in this file.

    Returns whether a box actually went up. `MessageBoxW` returns 0 on failure
    and the id of the button pressed otherwise.
    """
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes

        result = ctypes.windll.user32.MessageBoxW(  # type: ignore[attr-defined]
            None, f"{title}\n\n{body}", "PhotoFlow", _MESSAGEBOX_STYLE
        )
        return bool(result)
    except BaseException:  # noqa: BLE001
        # `windll` does not exist off Windows and the call can fail in ways a
        # foreign-function interface does not promise to raise politely. This
        # is the bottom of the stack: it declines, it does not propagate.
        return False
