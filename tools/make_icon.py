"""Regenerate resources/photoflow.ico from resources/photoflow.svg.

Run from the repo root:  python tools/make_icon.py

Needs PySide6 (QtSvg, to rasterize) and Pillow (to write the ICO). Both are
already project dependencies, so nothing new is added to the app. The ICO is
committed; rerun this only when the SVG changes.
"""

from __future__ import annotations

import sys
from pathlib import Path

SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
RESOURCES = Path(__file__).resolve().parent.parent / "src" / "photoflow" / "gui" / "resources"


def main() -> int:
    from PIL import Image
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    _app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1] + ["-platform", "offscreen"])
    renderer = QSvgRenderer(str(RESOURCES / "photoflow.svg"))
    if not renderer.isValid():
        print("photoflow.svg did not load", file=sys.stderr)
        return 1

    frames = []
    for size in SIZES:
        image = QImage(size, size, QImage.Format.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
        painter.end()
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buf, "PNG")
        import io

        frames.append(Image.open(io.BytesIO(bytes(data))).convert("RGBA"))

    frames[-1].save(
        RESOURCES / "photoflow.ico",
        format="ICO",
        sizes=[(s, s) for s in SIZES],
        append_images=frames[:-1],
    )
    print(f"wrote {RESOURCES / 'photoflow.ico'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
