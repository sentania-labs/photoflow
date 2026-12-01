"""The bundled app icon: the files exist, load in Qt, and reach the window."""

from __future__ import annotations

import os
import struct

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", reason="the Qt runtime is unavailable")

from PySide6.QtWidgets import QApplication  # noqa: E402

from photoflow.gui.theme import RESOURCES, app_icon  # noqa: E402

EXPECTED_SIZES = {16, 20, 24, 32, 40, 48, 64, 128, 256}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _ico_sizes(path):
    data = path.read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind) == (0, 1)
    sizes = set()
    for i in range(count):
        width = data[6 + 16 * i] or 256
        sizes.add(width)
    return sizes


def test_icon_files_are_bundled_and_complete():
    assert (RESOURCES / "photoflow.svg").is_file()
    assert _ico_sizes(RESOURCES / "photoflow.ico") == EXPECTED_SIZES


def test_icon_loads_in_qt(qapp):
    icon = app_icon()
    assert not icon.isNull()
    for size in (16, 32, 256):
        assert not icon.pixmap(size, size).isNull()


def test_main_window_carries_the_icon(qapp, tmp_path):
    from photoflow.gui.main_window import MainWindow
    from photoflow.gui.tabs import LaunchContext

    window = MainWindow(None, context=LaunchContext(config_path=tmp_path / "config.toml", error="no config"), check_sessions_on_launch=False)
    try:
        assert not window.windowIcon().isNull()
    finally:
        window.hide()
