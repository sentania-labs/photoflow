"""The view model behind the inspector's consolidation block. No Qt.

Slice 15. A placed file in a duplicate or variant group offers "Keep this
file, set the others aside"; a file whose group is consolidated offers
"Undo consolidation". This class is the part of that which can be wrong
without Qt being involved, so it is tested without a QApplication:

* what each action submits to the engine (a `CONSOLIDATE` job carrying
  the group id and the keeper, or a `CONSOLIDATE_UNDO` job carrying the
  group id, acting through `cli.run_consolidate_command` on the worker
  thread, never the CLI as a subprocess);
* what is refused before anything is submitted: a file in no group, a
  group with a copy still in staging (the inspector's facts carry the
  reason), a group already consolidated, nothing to undo. The refusal is
  a `ConsolidateError` with the CLI's own words.

The widget (`photoflow.gui.tabs.inspector.InspectorPane`) calls
`consolidate` and `undo` from its buttons.
"""

from __future__ import annotations

from collections.abc import Callable

from photoflow.consolidate import ConsolidateError
from photoflow.gui.engine import Job, JobKind
from photoflow.inspector import GroupItem

__all__ = ["ConsolidationModel"]


class ConsolidationModel:
    """One file's group and its consolidation actions, bound to one `submit` callable (`RunController.submit`)."""

    def __init__(self, submit: Callable[[Job], bool]) -> None:
        self._submit = submit
        self._item: GroupItem | None = None

    def replace(self, item: GroupItem | None) -> None:
        """Take the inspected file's `InspectorFacts.consolidation_item` (None for a file in no group)."""
        self._item = item

    @property
    def item(self) -> GroupItem | None:
        return self._item

    def can_consolidate(self, file_id: int) -> bool:
        item = self._item
        return (
            item is not None and item.file_id == file_id and item.placed
            and item.refusal is None and item.consolidation_id is None and item.others > 0
        )

    def can_undo(self, file_id: int) -> bool:
        item = self._item
        return item is not None and item.file_id == file_id and item.consolidation_id is not None and item.undoable

    def consolidate(self, file_id: int) -> Job:
        """`photoflow consolidate --group G --keep <file_id>`, queued on the engine."""
        item = self._in_group(file_id)
        if item.consolidation_id is not None:
            raise ConsolidateError(
                f"{item.group_kind} group {item.group_id} is already consolidated keeping file {item.keeper_file_id} "
                f"(consolidation {item.consolidation_id}); undo it first"
            )
        if not item.placed:
            raise ConsolidateError(f"file {file_id} is not in the library; the keeper must be a placed copy")
        if item.refusal is not None:
            raise ConsolidateError(item.refusal)
        if item.others == 0:
            raise ConsolidateError(f"nothing to set aside: file {file_id} is the only copy in {item.group_kind} group {item.group_id}")
        job = Job(JobKind.CONSOLIDATE, item.source, file_id=file_id, value=item.group_id)
        self._queue(job)
        return job

    def undo(self, file_id: int) -> Job:
        """`photoflow consolidate undo c<n>` for the consolidation in effect on the file, queued on the engine."""
        item = self._in_group(file_id)
        if item.consolidation_id is None:
            raise ConsolidateError(f"{item.group_kind} group {item.group_id} is not consolidated; there is nothing to undo")
        if not item.undoable:
            raise ConsolidateError(f"set-aside copy gone: consolidation {item.consolidation_id} has nothing left to put back")
        # The consolidation itself, not the file's group of the moment: the
        # variants pass may have put the bytes into a variant group since,
        # and the undo is of the decision that was made.
        job = Job(JobKind.CONSOLIDATE_UNDO, item.source, file_id=file_id, value=f"c{item.consolidation_id}")
        self._queue(job)
        return job

    def _in_group(self, file_id: int) -> GroupItem:
        item = self._item
        if item is None or item.file_id != file_id:
            raise ConsolidateError(f"file {file_id} is not in a duplicate or variant group; there is nothing to consolidate")
        return item

    def _queue(self, job: Job) -> None:
        if not self._submit(job):
            raise ConsolidateError("photoflow is closing; the action was not queued")
