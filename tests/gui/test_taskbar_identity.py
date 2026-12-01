"""The taskbar identity the app sets and the one the installer shortcut carries must match."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="the Qt runtime is unavailable")

from photoflow.gui import theme  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _icons_entries(script: str) -> list[dict[str, str]]:
    """Parse the Inno [Icons] section into one {parameter: value} dict per entry."""
    entries: list[dict[str, str]] = []
    in_icons = False
    for raw in script.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_icons = line.lower() == "[icons]"
            continue
        if not in_icons or not line or line.startswith(";"):
            continue
        params: dict[str, str] = {}
        for part in line.split(";"):
            key, _, value = part.partition(":")
            params[key.strip()] = value.strip().strip('"')
        entries.append(params)
    return entries


def test_installer_shortcut_carries_the_apps_user_model_id():
    # Contract: Inno's [Icons] AppUserModelID parameter is what Windows matches
    # against the process's explicit ID. A shortcut without it (the v0.7.6 bug)
    # or with a different one leaves the taskbar button unpaired.
    entries = _icons_entries((ROOT / "tools" / "installer.iss").read_text())
    start_menu = [e for e in entries if e.get("Name", "").startswith("{group}")]
    assert start_menu, "no Start menu shortcut in the installer"
    assert all(e.get("AppUserModelID") == theme.APP_USER_MODEL_ID for e in start_menu)


def test_set_taskbar_identity_gives_windows_the_shared_id(monkeypatch):
    seen: list[str] = []
    fake = types.SimpleNamespace(
        windll=types.SimpleNamespace(
            shell32=types.SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=seen.append)
        )
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "ctypes", fake)
    theme.set_taskbar_identity()
    assert seen == [theme.APP_USER_MODEL_ID]


def test_set_taskbar_identity_does_nothing_off_windows(monkeypatch):
    seen: list[str] = []
    fake = types.SimpleNamespace(
        windll=types.SimpleNamespace(
            shell32=types.SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=seen.append)
        )
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "ctypes", fake)
    theme.set_taskbar_identity()
    assert seen == []
