"""The Removed page and the dialogs of the Remove and Duplicates work.

`RemovedPage` lists what sits in Removed, one card per removal (and per
duplicate clean-up), with Put back and Delete forever on each and on the
whole. It draws from a `photoflow.gui.library_model.RemovedResult` and asks
for everything through one signal carrying a `RemovedRequest`; the worker
owns the catalog and the files.

Deleting is the one thing here that cannot simply be put back, so its
dialog says first which files exist nowhere else, its default button is
Cancel, and it offers to delete everything but those.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from photoflow.duplicates import HOW_KEEP_ALL, HOW_NOT_SAME, KIND_EXACT, DuplicateGroup
from photoflow.gui import library_model
from photoflow.gui.library_model import DELETE, RESTORE, RemovedRequest, RemovedResult
from photoflow.remove import Coverage, RemovedGroup

__all__ = [
    "CHOICE_ALL",
    "CHOICE_BUT_ONLY",
    "CHOICE_CANCEL",
    "CompareCopiesDialog",
    "ConfirmDialog",
    "DeleteForeverDialog",
    "FoundVideosDialog",
    "RemovedPage",
    "ask",
    "recycle_bin_here",
]

CHOICE_CANCEL, CHOICE_ALL, CHOICE_BUT_ONLY = 0, 1, 2

#: How many pictures a Removed card shows before "and N more".
STRIP = 6


def ask(dialog: QDialog) -> int:
    """Show a dialog and return its answer. One place, so a test can answer without a window."""
    return dialog.exec()


def recycle_bin_here(folder: str | None = None) -> bool:
    """Whether a delete from the Removed folder goes through the Windows Recycle Bin: a fixed local drive on Windows.

    The dialog promises the Recycle Bin only when this is true; on a
    network share or a drive without one it says the delete cannot be undone.
    """
    from pathlib import Path

    from photoflow.trash import has_recycle_bin

    return bool(folder) and has_recycle_bin(Path(folder))


def _title(text: str) -> QLabel:
    label = QLabel(text)
    label.setProperty("lattice", "subhead")
    label.setStyleSheet("font-weight: 600; font-size: 15px;")
    label.setWordWrap(True)
    return label


def _body(text: str) -> QLabel:
    label = QLabel(text)
    label.setProperty("lattice", "body")
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class ConfirmDialog(QDialog):
    """A question with one action and Cancel. Cancel is the default unless told the action is safe."""

    def __init__(self, title: str, body: str, action: str | None, *, danger: bool = False, cancel: str = "Cancel",
                 safe: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setFixedWidth(520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        self.title = _title(title)
        layout.addWidget(self.title)
        self.body = _body(body)
        layout.addWidget(self.body)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_button = QPushButton(cancel)
        self.cancel_button.setProperty("variant", "ghost")
        self.cancel_button.clicked.connect(self.reject)
        row.addWidget(self.cancel_button)
        self.action_button: QPushButton | None = None
        if action:
            self.action_button = QPushButton(action)
            self.action_button.setProperty("variant", "danger" if danger else "primary")
            self.action_button.clicked.connect(self.accept)
            row.addWidget(self.action_button)
        default = self.action_button if (safe and self.action_button is not None) else self.cancel_button
        default.setDefault(True)
        default.setFocus()
        layout.addLayout(row)


class DeleteForeverDialog(QDialog):
    """Delete forever: what cannot be got back first, Cancel as the default, and "all but the only copies"."""

    def __init__(self, count: int, size: int, coverage: Coverage | None, *, recycle: bool,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        title, body, only = library_model.delete_confirmation(count, size, coverage, recycle=recycle)
        self.setWindowTitle("Delete forever")
        self.setFixedWidth(540)
        self.choice = CHOICE_CANCEL
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        self.title = _title(title)
        layout.addWidget(self.title)
        self.body = _body(body)
        layout.addWidget(self.body)
        row = QHBoxLayout()
        row.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setProperty("variant", "ghost")
        self.cancel_button.clicked.connect(self.reject)
        row.addWidget(self.cancel_button)
        self.but_only_button: QPushButton | None = None
        if 0 < only < count:
            self.but_only_button = QPushButton(f"Delete all but those {only:,}")
            self.but_only_button.clicked.connect(lambda: self._choose(CHOICE_BUT_ONLY))
            row.addWidget(self.but_only_button)
        self.delete_button = QPushButton(f"Delete {count:,} forever")
        self.delete_button.setProperty("variant", "danger")
        self.delete_button.setAutoDefault(False)
        self.delete_button.clicked.connect(lambda: self._choose(CHOICE_ALL))
        row.addWidget(self.delete_button)
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus()
        layout.addLayout(row)

    def _choose(self, choice: int) -> None:
        self.choice = choice
        self.accept()


class FoundVideosDialog(QDialog):
    """The videos the folder scan moved out of the photos folder: their names, Put them back, or leave them."""

    def __init__(self, found: Sequence[tuple[int, str]], videos_root: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Videos moved to your videos folder")
        self.setFixedWidth(520)
        self.put_back = False
        count = len(found)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(_title(f"{library_model.count_words(count, 'video was', 'videos were')} moved to your videos folder"))
        names = "\n".join(name for _id, name in found[:12])
        if count > 12:
            names += f"\nand {count - 12:,} more"
        layout.addWidget(_body(
            f"You put {'it' if count == 1 else 'them'} in your photos folder, and videos go in:\n\n  {videos_root}\n\n{names}"
        ))
        row = QHBoxLayout()
        row.addStretch(1)
        self.back_button = QPushButton("Put them back" if count != 1 else "Put it back")
        self.back_button.clicked.connect(self._back)
        row.addWidget(self.back_button)
        self.ok_button = QPushButton("OK")
        self.ok_button.setProperty("variant", "primary")
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        row.addWidget(self.ok_button)
        layout.addLayout(row)

    def _back(self) -> None:
        self.put_back = True
        self.accept()


class CompareCopiesDialog(QDialog):
    """Two members of a duplicate group side by side, what differs between them, and the decision.

    The left side is the copy PhotoFlow suggests keeping; the right side
    steps through the others. `decision` is None (closed), `("keep", file
    id)` or `("dismiss", how)`. Keys: 1 keeps the left, 2 the right, N says
    they are not the same, the arrows step, Escape closes.
    """

    def __init__(self, group: DuplicateGroup, picture: Callable[[object, int], QWidget],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.group = group
        self._picture = picture
        self._other = 1
        self.decision: tuple[str, object] | None = None
        self.setWindowTitle("Compare")
        self.resize(860, 640)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        layout.addWidget(_title(group.reason))
        self.position = QLabel("")
        self.position.setProperty("lattice", "muted")
        layout.addWidget(self.position)
        self.sides = QGridLayout()
        self.sides.setHorizontalSpacing(16)
        layout.addLayout(self.sides, 1)
        self.table_host = QWidget()
        self.table = QGridLayout(self.table_host)
        self.table.setContentsMargins(0, 0, 0, 0)
        self.table.setHorizontalSpacing(16)
        layout.addWidget(self.table_host)
        row = QHBoxLayout()
        self.previous_button = QPushButton("Previous")
        self.previous_button.clicked.connect(lambda: self.step(-1))
        row.addWidget(self.previous_button)
        self.next_button = QPushButton("Next")
        self.next_button.clicked.connect(lambda: self.step(1))
        row.addWidget(self.next_button)
        row.addStretch(1)
        self.dismiss_button = QPushButton("Keep all of them" if group.kind == KIND_EXACT else "Not the same photo")
        self.dismiss_button.setToolTip("Leave these as they are. PhotoFlow will not suggest them again.")
        self.dismiss_button.clicked.connect(self._dismiss)
        row.addWidget(self.dismiss_button)
        self.keep_left = QPushButton("Keep left, remove the rest")
        self.keep_left.setProperty("variant", "primary")
        self.keep_left.clicked.connect(lambda: self._keep(0))
        row.addWidget(self.keep_left)
        self.keep_right = QPushButton("Keep right, remove the rest")
        self.keep_right.clicked.connect(lambda: self._keep(self._other))
        row.addWidget(self.keep_right)
        self.close_button = QPushButton("Close")
        self.close_button.setProperty("variant", "ghost")
        self.close_button.clicked.connect(self.reject)
        row.addWidget(self.close_button)
        layout.addLayout(row)
        self.hint = QLabel("Keys: 1 keeps the left one, 2 the right one, N leaves them all, arrows step, Esc closes.")
        self.hint.setProperty("lattice", "muted")
        layout.addWidget(self.hint)
        for key, slot in (("1", lambda: self._keep(0)), ("2", lambda: self._keep(self._other)), ("N", self._dismiss),
                          ("Left", lambda: self.step(-1)), ("Right", lambda: self.step(1))):
            QShortcut(QKeySequence(key), self, activated=slot)
        for button in (self.keep_left, self.keep_right):
            button.setEnabled(not group.blocked)
        self._draw()

    @property
    def other(self):
        return self.group.members[self._other]

    def step(self, by: int) -> None:
        others = len(self.group.members) - 1
        if others > 1:
            self._other = 1 + (self._other - 1 + by) % others
            self._draw()

    def _keep(self, position: int) -> None:
        if self.group.blocked:
            return
        self.decision = ("keep", self.group.members[position].file_id)
        self.accept()

    def _dismiss(self) -> None:
        self.decision = ("dismiss", HOW_KEEP_ALL if self.group.kind == KIND_EXACT else HOW_NOT_SAME)
        self.accept()

    def _clear(self, layout) -> None:
        while layout.count():
            child = layout.takeAt(0)
            if child.widget() is not None:
                child.widget().hide()
                child.widget().deleteLater()

    def _draw(self) -> None:
        members = self.group.members
        others = len(members) - 1
        self.position.setText(f"Comparing with copy {self._other} of {others}" if others > 1 else "")
        self.position.setVisible(others > 1)
        self.previous_button.setVisible(others > 1)
        self.next_button.setVisible(others > 1)
        self._clear(self.sides)
        for column, (member, heading) in enumerate((
            (members[0], "PhotoFlow would keep this one" if self.group.keeper_id == members[0].file_id else "Left"),
            (self.other, "Right"),
        )):
            head = QLabel(f"<b>{heading}</b>")
            self.sides.addWidget(head, 0, column)
            self.sides.addWidget(self._picture(member, 380), 1, column)
            name = QLabel(member.name)
            name.setTextFormat(Qt.TextFormat.PlainText)
            name.setWordWrap(True)
            self.sides.addWidget(name, 2, column)
        self._clear(self.table)
        shown = [(fact, (values[0], values[self._other])) for fact, values in self.group.differences]
        shown = [(fact, pair) for fact, pair in shown if pair[0] != pair[1]]
        if not shown:
            same = QLabel("These two are the same in every way PhotoFlow can see.")
            same.setProperty("lattice", "muted")
            self.table.addWidget(same, 0, 0, 1, 3)
        for line, (fact, (left, right)) in enumerate(shown):
            label = QLabel(fact)
            label.setProperty("lattice", "muted")
            self.table.addWidget(label, line, 0)
            for column, value in ((1, left), (2, right)):
                cell = QLabel(value)
                cell.setTextFormat(Qt.TextFormat.PlainText)
                cell.setWordWrap(True)
                self.table.addWidget(cell, line, column)
        self.table.setColumnStretch(1, 1)
        self.table.setColumnStretch(2, 1)


class RemovedPage(QWidget):
    """What is in Removed: one card per removal, with Put back and Delete forever. See the module docstring."""

    #: One click, as a `RemovedRequest` for the worker.
    requested = Signal(object)

    def __init__(self, picture: Callable[[int], QWidget | None], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._picture = picture
        self.result: RemovedResult | None = None
        self.timezone: str | None = None
        self._busy = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        text = QVBoxLayout()
        self.heading = QLabel("<b>Removed</b>")
        text.addWidget(self.heading)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        text.addWidget(self.summary)
        head.addLayout(text, 1)
        self.restore_all = QPushButton("Put all back")
        self.restore_all.clicked.connect(lambda: self._send(RemovedRequest(RESTORE, everything=True)))
        head.addWidget(self.restore_all)
        self.empty_button = QPushButton("Empty Removed…")
        self.empty_button.setProperty("variant", "danger")
        self.empty_button.clicked.connect(lambda: self.delete(None))
        head.addWidget(self.empty_button)
        outer.addLayout(head)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.hide()
        outer.addWidget(self.status)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.host = QWidget()
        self.cards = QVBoxLayout(self.host)
        self.scroll.setWidget(self.host)
        outer.addWidget(self.scroll, 1)
        self.show_result(None)

    # -- drawing -------------------------------------------------------------

    def show_result(self, result: RemovedResult | None, *, timezone: str | None = None) -> None:
        """Draw Removed as the worker last read it. None while the first read is out."""
        self.result = result
        self._busy = False
        if timezone is not None:
            self.timezone = timezone
        while self.cards.count():
            child = self.cards.takeAt(0)
            if child.widget() is not None:
                child.widget().hide()
                child.widget().deleteLater()
        if result is None:
            self.summary.setText("Reading…")
            self.restore_all.setEnabled(False)
            self.empty_button.setEnabled(False)
            return
        view = result.view
        self.summary.setText(library_model.removed_summary(view))
        self.restore_all.setEnabled(bool(view.files))
        self.empty_button.setEnabled(bool(view.files))
        words = library_model.removed_words(result)
        if words:
            self.say(words, bad=bool(result.refused or result.failed))
        for group in view.groups:
            self.cards.addWidget(self._card(group))
        if not view.groups:
            empty = QLabel("Photos you remove wait here, out of your photos, until you delete them or put them back.")
            empty.setWordWrap(True)
            empty.setProperty("lattice", "muted")
            self.cards.addWidget(empty)
        self.cards.addStretch(1)

    def _card(self, group: RemovedGroup) -> QWidget:
        card = QFrame()
        card.setFrameShape(QFrame.Shape.StyledPanel)
        card.setObjectName(f"removed-{group.ref}")
        layout = QVBoxLayout(card)
        row = QHBoxLayout()
        text = QVBoxLayout()
        title = QLabel(group.label)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setStyleSheet("font-weight: 600;")
        title.setWordWrap(True)
        text.addWidget(title)
        count = len(group.file_ids)
        detail = QLabel(
            f"{library_model.group_when(group, self.timezone)} · "
            f"{library_model.count_words(count, 'photo', 'photos')} · {library_model.size_words(group.bytes)}"
        )
        detail.setProperty("lattice", "muted")
        text.addWidget(detail)
        row.addLayout(text, 1)
        back = QPushButton("Put back")
        back.setObjectName(f"put-back-{group.ref}")
        back.clicked.connect(lambda _checked=False, ref=group.ref: self._send(RemovedRequest(RESTORE, group=ref)))
        row.addWidget(back)
        delete = QPushButton("Delete forever…")
        delete.setObjectName(f"delete-{group.ref}")
        delete.clicked.connect(lambda _checked=False, chosen=group: self.delete(chosen))
        row.addWidget(delete)
        layout.addLayout(row)
        strip = QHBoxLayout()
        for file_id in group.file_ids[:STRIP]:
            picture = self._picture(file_id)
            if picture is not None:
                strip.addWidget(picture)
        if count > STRIP:
            more = QLabel(f"and {count - STRIP:,} more")
            more.setProperty("lattice", "muted")
            strip.addWidget(more)
        strip.addStretch(1)
        layout.addLayout(strip)
        return card

    def say(self, text: str, *, bad: bool = False) -> None:
        self.status.setStyleSheet("color: #b3261e;" if bad else "")
        self.status.setText(text)
        self.status.setVisible(bool(text))

    # -- acting --------------------------------------------------------------

    def _send(self, request: RemovedRequest) -> None:
        if self._busy:
            return
        self._busy = True
        self.say("Working…")
        self.requested.emit(request)

    def delete(self, group: RemovedGroup | None) -> None:
        """Delete forever, one group or all of Removed, after the question. Cancel is the default answer."""
        if self.result is None or self._busy:
            return
        view = self.result.view
        ids = tuple(group.file_ids) if group is not None else tuple(i for g in view.groups for i in g.file_ids)
        if not ids:
            return
        size = group.bytes if group is not None else view.bytes
        coverage = self.result.coverage.get(group.ref if group is not None else "")
        dialog = DeleteForeverDialog(len(ids), size, coverage, recycle=recycle_bin_here(view.folder), parent=self)
        if ask(dialog) != QDialog.DialogCode.Accepted or dialog.choice == CHOICE_CANCEL:
            return
        if dialog.choice == CHOICE_BUT_ONLY and coverage is not None:
            only = set(coverage.only_copy)
            ids = tuple(file_id for file_id in ids if file_id not in only)
        # Always by file id: exactly the files the question was asked about,
        # never whatever the group has become since the page was drawn.
        self._send(RemovedRequest(DELETE, ids=ids))
