"`photoflow.gui.app:main`, the packaged exe's entry point."

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from photoflow import __version__, cli
from photoflow.icloud.adapter import AccountRef
from photoflow.period import SCHEDULED_DEFAULT
from photoflow.gui import delegate
from photoflow.gui.selftest import run_self_test

__all__ = ["main", "build_parser", "build_offline_config"]

#: Self-test exit codes. Not `photoflow.exit_codes.ExitCode` values, on
#: purpose: this reports on the packaged artifact rather than on a photoflow
#: run, and sharing the space would let a smoke test read "Qt is broken" as
#: "auth required", which is the one thing a packaging check must never do.
SELF_TEST_OK = 0
SELF_TEST_FAILED = 1
SELF_TEST_USAGE = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photoflow-gui", description="photoflow, windowed"
    )
    parser.add_argument("--version", action="version", version=f"photoflow {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="path to the photoflow config (default: config/config.toml)",
    )
    parser.add_argument(
        "--self-test",
        type=Path,
        metavar="PATH",
        help=(
            "check that this packaged build actually works, write a JSON report "
            "to PATH, and exit non-zero on failure. Never opens a dialog and "
            "never contacts Apple."
        ),
    )
    parser.add_argument(
        "--screenshot",
        type=Path,
        metavar="PATH",
        help="with --self-test, render the window to a PNG at PATH",
    )
    parser.add_argument(
        "--licenses",
        type=Path,
        metavar="PATH",
        help=(
            "write the bundled third-party licence notice to PATH and exit. "
            "Takes a path rather than printing, because a windowed build has "
            "no stdout to print to."
        ),
    )
    return parser


def build_offline_config() -> cli.Config:
    'A config that touches nothing on disk, for the self-test.'
    placeholder = (
        AccountRef(
            name="personal",
            apple_id="personal@example.invalid",
            session_dir=Path("self-test-session-personal"),
        ),
        AccountRef(
            name="family",
            apple_id="family@example.invalid",
            session_dir=Path("self-test-session-family"),
        ),
    )
    return cli.Config(
        accounts=placeholder,
        period=cli.PeriodConfig(
            timezone="UTC",
            book_year_start_month=4,
            book_year_start_day=1,
            default=SCHEDULED_DEFAULT,
        ),
        staging_root=Path("."),
        catalog_path=Path("photoflow-self-test.sqlite"),
        audit_log_dir=Path("."),
        check_for_updates=False,
    )


def emit(message: str) -> None:
    """Write a diagnostic line, or drop it if there is nowhere to write.

    PyInstaller's Windows `windowed`/`noconsole` bootloader sets `sys.stdin`,
    `sys.stdout`, and `sys.stderr` to `None`. That is a bootloader choice
    rather than merely the absence of a console, so a parent process that
    launched this exe with redirected handles does not restore them either.
    Passing `file=None` to `print` falls back to `sys.stdout`; when that is
    also `None`, CPython returns silently. This function therefore guards
    explicitly against unavailable stderr so the diagnostic does not
    accidentally target stdout.

    Dropping the message is the right failure here: every caller below has
    already decided the exit code, and the exit code is what CI and a
    scheduled task read. This is also why `--licenses` takes a path.
    """
    stream = sys.stderr
    if stream is None:
        return
    try:
        print(message, file=stream)
    except (AttributeError, ValueError, OSError):
        # ValueError covers a closed stream, OSError a broken pipe. Neither
        # is worth failing an otherwise-fine run over.
        pass


def main(argv: list[str] | None = None) -> int:
    tokens = list(sys.argv[1:] if argv is None else argv)
    if delegate.is_delegated(tokens):
        # the documented contract. `photoflow.spec` packages this module, so this is the
        # only entry point the exe has, and a command line meant for `cli.py`
        # arrives here. Routed before `parse_args`, because the failure being
        # fixed *is* `parse_args` rejecting `diagnose` and exiting 2 into a
        # stream a windowed build does not have.
        return delegate.run(tokens)

    args = build_parser().parse_args(tokens)

    if args.screenshot is not None and args.self_test is None:
        emit("photoflow: --screenshot only makes sense with --self-test")
        return SELF_TEST_USAGE

    if args.licenses is not None:
        return _write_licenses(args.licenses)

    if args.self_test is not None:
        return run_self_test(args.self_test, args.screenshot)

    return _run_gui(args.config)


def _write_licenses(path: Path) -> int:
    """Export the bundled licence notice to `path`. the documented contract settled item 6.

    A path rather than stdout, and this is the flag that would break most
    obviously under the `None`-stream behaviour `emit` documents: an export
    that writes to a stream which does not exist discharges nothing.

    Overwrites, unlike `write_starter_config`. The notice is photoflow's to
    produce and carries nothing the user typed, so replacing a stale export
    with a current one loses no work, and refusing would make "run it twice"
    an error for no reason.
    """
    from photoflow.runtime import LicenseResourceMissing, read_license_notice

    try:
        notice = read_license_notice()
    except LicenseResourceMissing as exc:
        emit(f"photoflow: {exc}")
        return SELF_TEST_FAILED

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(notice, encoding="utf-8")
    except OSError as exc:
        emit(f"photoflow: could not write {path}: {exc}")
        return SELF_TEST_FAILED
    return SELF_TEST_OK


def _run_gui(config_path: Path | None) -> int:
    """Open the window. A missing config is a state, not an exit.

    This used to return `CONFIG_ERROR` after a modal whenever the config
    failed to load, and the round-3 external review found what that costs: on
    a clean extraction there is no `config/config.toml`, so the first thing a
    new user saw was an error dialog and then nothing. No window, no template,
    no way forward. That defeats the download-and-double-click flow this round
    exists to deliver, and no amount of packaging fixes it from the outside if
    the app refuses to open.

    So the window opens either way and the Config tab reports what happened.
    "photoflow has no config yet, here is where it wants one, click to write a
    starter" is recoverable without a terminal, a text editor open to the right
    path, or a support conversation. A modal that exits is not.

    A *malformed* config takes the same path, deliberately. The user's next
    step is identical (open the file, fix it, restart), and the window can show
    them both the path and the parse error, which the modal could only do once
    before disappearing.
    """
    from PySide6.QtWidgets import QApplication

    from photoflow.gui.firstrun import default_config_path
    from photoflow.gui.main_window import MainWindow
    from photoflow.gui.tabs import LaunchContext

    from photoflow.gui.theme import app_icon, set_taskbar_identity

    set_taskbar_identity()
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("photoflow")
    app.setWindowIcon(app_icon())
    app.setApplicationVersion(__version__)

    resolved = config_path or default_config_path()
    try:
        config = cli.load_config(resolved)
        from photoflow.gui.legacy_move import at_launch as _legacy_move  # LEGACY-MOVE: temporary, see that module
        config = _legacy_move(resolved, config)  # LEGACY-MOVE
        context = LaunchContext(config_path=resolved)
    except Exception as exc:  # noqa: BLE001
        config = None
        context = LaunchContext(config_path=resolved, error=str(exc))

    window = MainWindow(config, context=context)
    window.show()
    return app.exec()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
