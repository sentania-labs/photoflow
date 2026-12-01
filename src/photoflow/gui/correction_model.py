"""The view model behind the inspector's correction actions. No Qt.

Slice 12. A placed file in the inspector offers the two words a held file
does, "set a date" and "accept a candidate", as a correction of its date,
and a corrected file offers "undo". This class is the part of that which
can be wrong without Qt being involved, so it is tested without a
QApplication:

* what each action submits to the engine (a `REVIEW_SET`, `REVIEW_ACCEPT`
  or `REVIEW_UNDO` job, acting through `cli.run_review_command` on the
  worker thread, never the CLI as a subprocess; on a placed file the first
  two are `photoflow.correct.correct_date`);
* what is refused before anything is submitted: a date that is not ISO
  8601, a candidate the decision does not have, a file that is not placed
  or has no correction to undo. The refusal is a `ReviewError` with the
  CLI's own words.

The widget (`photoflow.gui.tabs.inspector.InspectorPane`) calls `set_date`,
`accept` and `undo` from its buttons and shows `item.candidate_labels`.
"""

from __future__ import annotations

from collections.abc import Callable

from photoflow.gui.engine import Job, JobKind
from photoflow.inspector import CorrectionItem
from photoflow.review import ReviewError, parse_review_date

__all__ = ["CorrectionModel"]


class CorrectionModel:
    """One placed file's correction actions, bound to one `submit` callable (`RunController.submit`)."""

    def __init__(self, submit: Callable[[Job], bool]) -> None:
        self._submit = submit
        self._item: CorrectionItem | None = None

    def replace(self, item: CorrectionItem | None) -> None:
        """Take the inspected file's `InspectorFacts.correction_item` (None for a file that is not placed)."""
        self._item = item

    @property
    def item(self) -> CorrectionItem | None:
        return self._item

    def candidates(self, file_id: int) -> tuple[str, ...]:
        item = self._item
        return item.candidate_labels if item is not None and item.file_id == file_id else ()

    def set_date(self, file_id: int, date_text: str) -> Job:
        """`photoflow review set <id> <date>` on a placed file: a correction, queued on the engine."""
        item = self._placed(file_id)
        value = parse_review_date(date_text)
        job = Job(JobKind.REVIEW_SET, item.source, file_id=file_id, value=value)
        self._queue(job)
        return job

    def accept(self, file_id: int, candidate: str) -> Job:
        """`photoflow review accept <id> <source:key>` on a placed file, queued on the engine."""
        item = self._placed(file_id)
        wanted = candidate.strip()
        if not item.candidates:
            raise ReviewError("this file has no candidate dates to accept; type a date instead")
        if wanted not in item.candidate_labels and wanted not in {s for s, _k, _v in item.candidates}:
            offered = ", ".join(item.candidate_labels)
            raise ReviewError(f"no candidate {candidate!r}; the candidates are {offered}")
        job = Job(JobKind.REVIEW_ACCEPT, item.source, file_id=file_id, value=wanted)
        self._queue(job)
        return job

    def undo(self, file_id: int) -> Job:
        """`photoflow review undo <id>`, queued on the engine."""
        item = self._placed(file_id)
        if not item.corrected:
            raise ReviewError(f"file {file_id} has no correction to undo")
        job = Job(JobKind.REVIEW_UNDO, item.source, file_id=file_id)
        self._queue(job)
        return job

    def _placed(self, file_id: int) -> CorrectionItem:
        item = self._item
        if item is None or item.file_id != file_id:
            raise ReviewError(
                f"file {file_id} is not a placed file with a date; a date can be corrected only "
                f"for a file in the library"
            )
        return item

    def _queue(self, job: Job) -> None:
        if not self._submit(job):
            raise ReviewError("photoflow is closing; the action was not queued")
