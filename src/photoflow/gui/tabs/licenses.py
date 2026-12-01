'The Licences tab: the LGPL discharge the user can actually reach.'

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from photoflow.runtime import LicenseResourceMissing, read_license_notice

__all__ = ["LicensesTab"]

_INTRO = (
    "photoflow bundles third-party open source software. The notice below is "
    "the one that ships with this build. It is also written to a file by "
    "<code>PhotoFlow.exe --licenses PATH</code>, and reproduced in the "
    "release notes."
)


class LicensesTab(QWidget):
    """Shows the bundled licence notice, read through the one helper.

    Takes `(controller, config, context)` like every other tab and uses none
    of them. The signature is the registry's contract rather than this tab's
    need, and matching it is what keeps `build_tabs` free of special cases.
    """

    def __init__(self, controller=None, config=None, context=None, parent=None) -> None:
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Third-party licences</b>"))

        intro = QLabel(_INTRO)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._status = QLabel()
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        self._text = QPlainTextEdit()
        self._text.setReadOnly(True)
        # Selectable and copyable: the LGPL's relinking and source-offer
        # directions are only useful to someone who can get them out of the
        # window and into a browser.
        self._text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        layout.addWidget(self._text, stretch=1)

        self._load()

    def _load(self) -> None:
        try:
            notice = read_license_notice()
        except LicenseResourceMissing as exc:
            self._text.setPlainText(
                "The licence notice did not ship with this build.\n\n"
                f"{exc}\n\n"
                "This is a packaging fault, not something you can fix here. "
                "The notice is also reproduced in this release's notes on "
                "GitHub."
            )
            self._status.setText(
                "<b style='color: #b00020;'>The bundled licence notice is missing.</b>"
            )
            return

        self._text.setPlainText(notice)
        self._status.setText("")
