"""The generated lattice theme, following the operating system's appearance."""
import json
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPalette
from PySide6.QtWidgets import QApplication

RESOURCES = Path(__file__).with_name("resources")
APP_USER_MODEL_ID = "sentania.photoflow"


def app_icon() -> QIcon:
    """The PhotoFlow icon, from the bundled multi-size .ico (null if missing)."""
    return QIcon(str(RESOURCES / "photoflow.ico"))


def set_taskbar_identity() -> None:
    """Give Windows our own taskbar identity so the icon is ours, not python's."""
    import sys

    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001 - cosmetic only
        pass


def apply_theme(app: QApplication, mode: str | None = None) -> str:
    mode = mode or ("dark" if app.styleHints().colorScheme() == Qt.ColorScheme.Dark else "light")
    palettes = json.loads((RESOURCES / "lattice-palette.json").read_text())
    palette = QPalette()
    for group, roles in palettes[mode].items():
        for role, color in roles.items():
            palette.setColor(getattr(QPalette.ColorGroup, group), getattr(QPalette.ColorRole, role), QColor(color))
    app.setStyle("Fusion")
    app.setPalette(palette)
    app.setStyleSheet((RESOURCES / ("lattice-dark.qss" if mode == "dark" else "lattice.qss")).read_text())
    return mode


def follow_system(app: QApplication) -> None:
    if not getattr(app, "_lattice_connected", False):
        apply_theme(app)
        app.styleHints().colorSchemeChanged.connect(lambda _scheme: apply_theme(app))
        app._lattice_connected = True
