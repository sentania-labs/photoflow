"""The Windows toast an unattended run raises when a person has to act.

`photoflow sync` runs from Task Scheduler with nobody watching. When an
account needs a two-factor code the run cannot proceed for that account,
and the only useful thing it can do is tell the owner, once, in a way that
does not block: a modal dialog would hold the scheduled task open until
someone clicked it, which is the silent-forever failure the CLI docstring
warns about. A toast is fire-and-forget.

The toast is raised through `powershell.exe` and the Windows Runtime
notification API, which every supported Windows carries. No new native
dependency: the spec allows the existing GUI toolkit or a plain PowerShell
toast, and PowerShell needs no event loop and works from a windowed exe and
a console alike. The title and body travel to the script through
environment variables and become XML text nodes, never interpolated into
the script or the toast markup, so an account name cannot break or forge
either.

Off Windows there is nothing to raise. `raise_toast` answers `False` and the
caller writes the line to its log instead; the tests run there.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable

__all__ = ["raise_toast", "toast_command", "TOAST_SCRIPT"]

#: The PowerShell that puts the toast up. Reads the two environment
#: variables `raise_toast` sets and nothing else. The app id is PowerShell's
#: own registered AppUserModelId, which is what lets a toast from a script
#: show at all; the toast reads "Windows PowerShell" as its source, which is
#: honest, and the first text line names PhotoFlow.
TOAST_SCRIPT = r"""
$title = $env:PHOTOFLOW_TOAST_TITLE
$body = $env:PHOTOFLOW_TOAST_BODY
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$texts = $template.GetElementsByTagName('text')
$texts.Item(0).AppendChild($template.CreateTextNode($title)) | Out-Null
$texts.Item(1).AppendChild($template.CreateTextNode($body)) | Out-Null
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
""".strip()

#: How long the toast process may take. A toast is instant; a PowerShell
#: that hangs (a broken profile is excluded by `-NoProfile`, but a stuck
#: WinRT activation is not unheard of) must not hold the scheduled run.
TOAST_TIMEOUT_SECONDS = 30


def toast_command() -> list[str]:
    """The argv that raises the toast. Exposed so the tests can pin it."""
    return [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        TOAST_SCRIPT,
    ]


def raise_toast(
    title: str,
    body: str,
    *,
    runner: Callable[..., object] | None = None,
    platform: str | None = None,
) -> bool:
    """Show a Windows toast. Return whether one was requested successfully. Never raise.

    `runner` and `platform` are injection points for the tests: the default
    runner is `subprocess.run`, the default platform `sys.platform`. Off
    Windows this declines without running anything, and the caller logs the
    message instead.
    """
    system = platform if platform is not None else sys.platform
    if not system.startswith("win"):
        return False
    run = runner if runner is not None else subprocess.run
    env = {**os.environ, "PHOTOFLOW_TOAST_TITLE": title, "PHOTOFLOW_TOAST_BODY": body}
    try:
        completed = run(
            toast_command(),
            env=env,
            capture_output=True,
            timeout=TOAST_TIMEOUT_SECONDS,
            check=False,
            # `powershell.exe` is a console program; from the windowed exe it
            # would otherwise open a console window for the toast's lifetime.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:  # noqa: BLE001 - a toast that cannot be raised is a log line, not a crash
        return False
    return getattr(completed, "returncode", 1) == 0
