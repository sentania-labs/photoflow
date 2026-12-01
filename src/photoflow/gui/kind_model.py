"""The view model behind the inspector's kind block. No Qt.

Slice 13. Every file in the inspector shows its kind (the owner's word, else
what `photoflow classify` judged, with the evidence) and offers the owner
the four kinds and `auto` (withdraw the override) as a choice and a button.
This class is the part of that which can be wrong without Qt being
involved, so it is tested without a QApplication:

* what the action submits to the engine (a `CLASSIFY_SET` job, acting
  through `cli.run_classify_command` on the worker thread, never the CLI
  as a subprocess);
* what is refused before anything is submitted: a word that is not a kind,
  a file the pane does not hold, the choice the file already shows. The
  refusal is a `ClassifyError` with the CLI's own words.

The widget (`photoflow.gui.tabs.inspector.InspectorPane`) calls `set_kind`
from its button and shows `choices`.
"""

from __future__ import annotations

from collections.abc import Callable

from photoflow.classify import KIND_LABELS, KINDS, OWNER_CLEAR, ClassifyError
from photoflow.gui.engine import Job, JobKind
from photoflow.inspector import KindItem

__all__ = ["KindModel", "CHOICES"]

#: `(value, label)` for the pane's combo: the four kinds, then the withdrawal.
CHOICES: tuple[tuple[str, str], ...] = tuple((kind, KIND_LABELS[kind]) for kind in KINDS) + (
    (OWNER_CLEAR, "Let the pass decide (withdraw my word)"),
)


class KindModel:
    """One file's kind action, bound to one `submit` callable (`RunController.submit`)."""

    def __init__(self, submit: Callable[[Job], bool]) -> None:
        self._submit = submit
        self._item: KindItem | None = None

    def replace(self, item: KindItem | None) -> None:
        """Take the inspected file's `InspectorFacts.kind_item` (None when nothing is shown)."""
        self._item = item

    @property
    def item(self) -> KindItem | None:
        return self._item

    @property
    def choices(self) -> tuple[tuple[str, str], ...]:
        """The combo's rows: `auto` is offered only once the owner has spoken."""
        if self._item is None or self._item.owner_kind is None:
            return CHOICES[:-1]
        return CHOICES

    def set_kind(self, file_id: int, kind: str) -> Job:
        """`photoflow classify set <id> <kind>`, queued on the engine."""
        item = self._item
        if item is None or item.file_id != file_id:
            raise ClassifyError(f"file {file_id} is not the file in the inspector; select it first")
        word = kind.strip().lower()
        if word not in KINDS and word != OWNER_CLEAR:
            offered = ", ".join((*KINDS, OWNER_CLEAR))
            raise ClassifyError(f"{kind!r} is not a kind; use one of {offered}")
        if word == OWNER_CLEAR and item.owner_kind is None:
            raise ClassifyError(f"file {file_id} carries no word of yours to withdraw")
        if word == item.owner_kind:
            raise ClassifyError(f"file {file_id} is already {word} by your word")
        job = Job(JobKind.CLASSIFY_SET, item.source, file_id=file_id, value=word)
        if not self._submit(job):
            raise ClassifyError("photoflow is closing; the action was not queued")
        return job
