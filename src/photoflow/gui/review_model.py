"""The view model behind the Needs Review table. No Qt.

The table shows every file `photoflow place` held (`photoflow.dashboard.
ReviewItem`, read by the dashboard query) and offers the two actions
`photoflow review` has: set a date, or accept one of the candidates the
metadata reader saw. This class is the part of that which can be wrong
without Qt being involved, so it is tested without a QApplication:

* which rows the table shows and in what order (catalog order, the same as
  the `photoflow review` listing);
* what each action submits to the engine (a `REVIEW_SET` or `REVIEW_ACCEPT`
  job, acting through `cli.run_review_command` on the worker thread, never
  the CLI as a subprocess);
* what is refused before anything is submitted: a date that is not ISO 8601,
  a candidate the file does not have, a file that is no longer held. The
  refusal is a `ReviewError` with the same words the CLI prints, so the
  window and the console disagree about nothing.

The widget (`photoflow.gui.tabs.dashboard.NeedsReviewView`) renders `rows()`
and calls `set_date` and `accept` from its buttons; everything it shows about
an item comes from here.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from photoflow.dashboard import ReviewItem
from photoflow.gui.engine import Job, JobKind
from photoflow.review import ReviewError, parse_review_date

__all__ = ["NeedsReviewModel", "ReviewRowView", "COLUMNS"]

#: The table's columns, in order.
COLUMNS = ("id", "source", "reason", "file", "candidates")


@dataclass(frozen=True)
class ReviewRowView:
    """One table row, every cell already a string."""

    file_id: int
    cells: tuple[str, ...]
    #: The hold reason in a person's words, for the row's tooltip or detail.
    message: str
    note: str


class NeedsReviewModel:
    """Rows for the table and the two actions, bound to one `submit` callable.

    `submit` is `RunController.submit` in the window and a list's `append`
    in the tests. It takes a `Job` and answers whether the engine accepted
    it (False once the window is closing).
    """

    def __init__(self, submit: Callable[[Job], bool]) -> None:
        self._submit = submit
        self._items: dict[int, ReviewItem] = {}
        self._order: list[int] = []

    # -- what the table shows ----------------------------------------------

    def replace(self, items: Sequence[ReviewItem]) -> None:
        """Take the dashboard query's held items, in its order."""
        self._items = {item.file_id: item for item in items}
        self._order = [item.file_id for item in items]

    def __len__(self) -> int:
        return len(self._order)

    def items(self) -> tuple[ReviewItem, ...]:
        return tuple(self._items[file_id] for file_id in self._order)

    def item(self, file_id: int) -> ReviewItem | None:
        return self._items.get(file_id)

    def rows(self) -> tuple[ReviewRowView, ...]:
        return tuple(
            ReviewRowView(
                file_id=item.file_id,
                cells=(
                    str(item.file_id),
                    item.source,
                    item.reason,
                    item.path,
                    "; ".join(f"{s}:{k} {v}" for s, k, v in item.candidates) or "none",
                ),
                message=item.message,
                note=item.note,
            )
            for item in self.items()
        )

    def candidates(self, file_id: int) -> tuple[str, ...]:
        """`source:key` per candidate of one held file, the form `accept` takes."""
        item = self._items.get(file_id)
        return item.candidate_labels if item is not None else ()

    def with_reason(self, reason: str) -> tuple[int, ...]:
        """The ids of every held file with this reason, in table order (slice 14, the Browser shortcut)."""
        return tuple(file_id for file_id in self._order if self._items[file_id].reason == reason)

    # -- the two actions -----------------------------------------------------

    def set_date(self, file_id: int, date_text: str) -> Job:
        """`photoflow review set <id> <date>`, queued on the engine.

        The date is parsed here first, so a typo is refused with the CLI's
        own words before a job is queued, and the engine parses it again
        on the worker thread when it acts.
        """
        item = self._held(file_id)
        value = parse_review_date(date_text)
        job = Job(JobKind.REVIEW_SET, item.source, file_id=file_id, value=value)
        self._queue(job)
        return job

    def accept(self, file_id: int, candidate: str) -> Job:
        """`photoflow review accept <id> <source:key>`, queued on the engine."""
        item = self._held(file_id)
        wanted = candidate.strip()
        if not item.candidates:
            raise ReviewError("this file has no candidate dates to accept; set a date instead")
        if wanted not in item.candidate_labels and wanted not in {s for s, _k, _v in item.candidates}:
            offered = ", ".join(item.candidate_labels)
            raise ReviewError(f"no candidate {candidate!r}; the candidates are {offered}")
        job = Job(JobKind.REVIEW_ACCEPT, item.source, file_id=file_id, value=wanted)
        self._queue(job)
        return job

    def _held(self, file_id: int) -> ReviewItem:
        item = self._items.get(file_id)
        if item is None:
            raise ReviewError(
                f"file {file_id} is not held for review; refresh the dashboard to see what is"
            )
        return item

    def _queue(self, job: Job) -> None:
        if not self._submit(job):
            raise ReviewError("photoflow is closing; the action was not queued")
