"""The view model behind the Browser's selection bar. No Qt.

Slice 14. The owner selects many cells in the Browser and the bar offers
the batch actions that fit the selection: accept the candidate from one
source (offered only when every selected file has a candidate from it),
set one date for all, set one kind for all, correct the date of the placed
files, undo their corrections. This class is the part of that which can be
wrong without Qt being involved, so it is tested without a QApplication:

* which actions the selection admits (`sources`, `held`, `placed`,
  `corrected`);
* what each action submits to the engine (one `BATCH` job carrying a
  `photoflow.batch.BatchRequest`, run by `photoflow.batch.run_batch` on
  the worker thread, never the CLI as a subprocess, never one job per
  file);
* what is refused before anything is submitted: an empty selection, a
  date that is not ISO 8601, a word that is not a kind, a source no
  selected file has. The refusal is a `BatchError` with the CLI's words.

The widget (`photoflow.gui.tabs.browser.SelectionBar`) calls `accept`,
`set_date`, `set_kind`, `correct` and `undo` from its buttons and shows
`sources` in its combo.

Slice 16 adds the album actions: `add_to_album(name)` (one `album_add`
batch; the worker creates the album when there is none of that name,
so "new or existing" is one box) and `remove_from_album()` for the album
the grid is filtered to (`active_album`, set by the tab from its filter
as `#<id>`, so a book year and an album of the owner's with one name
stay apart; offered only when that album is one of the owner's, since a
book year's members follow the files' dates). `album_choices` are the owner's albums
from the last read, for the box's drop-down.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from photoflow.batch import (
    ACTION_ACCEPT,
    ACTION_ALBUM_ADD,
    ACTION_ALBUM_REMOVE,
    ACTION_CONSOLIDATE,
    ACTION_CORRECT,
    ACTION_KIND,
    ACTION_SET,
    ACTION_UNDO,
    CANDIDATE_SOURCES,
    BatchError,
    BatchRequest,
    validate_request,
)
from photoflow.browser import BrowserItem, find_album
from photoflow.catalog import ALBUM_KIND_USER, AlbumRow
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind

__all__ = ["BatchModel"]


class BatchModel:
    """The selected items and the batch actions over them, bound to one `submit` callable (`RunController.submit`)."""

    def __init__(self, submit: Callable[[Job], bool]) -> None:
        self._submit = submit
        self._items: tuple[BrowserItem, ...] = ()
        self._albums: tuple[AlbumRow, ...] = ()
        self._active_album: str | None = None

    def replace(self, items: Sequence[BrowserItem]) -> None:
        """Take the selected items, in grid order."""
        self._items = tuple(items)

    @property
    def items(self) -> tuple[BrowserItem, ...]:
        return self._items

    @property
    def file_ids(self) -> tuple[int, ...]:
        return tuple(item.file_id for item in self._items)

    def __len__(self) -> int:
        return len(self._items)

    def set_albums(self, albums: Sequence[AlbumRow], active: str | None) -> None:
        """The albums the last read listed, and the grid's album filter (`#<id>` or a name; None for no album filter)."""
        self._albums = tuple(albums)
        self._active_album = active.strip() if active and active.strip() else None

    @property
    def album_choices(self) -> tuple[str, ...]:
        """The owner's albums by name, in the listing's order, for the box's drop-down."""
        return tuple(album.name for album in self._albums if album.kind == ALBUM_KIND_USER)

    @property
    def active_album_row(self) -> AlbumRow | None:
        """The album the grid is filtered to, whichever kind, as the listing knows it; None when the filter names none."""
        return find_album(self._albums, self._active_album)

    @property
    def active_album(self) -> str | None:
        """The album the grid is filtered to, when it is one of the owner's (what `remove_from_album` acts on)."""
        row = self.active_album_row
        return row.name if row is not None and row.kind == ALBUM_KIND_USER else None

    @property
    def active_album_is_book_year(self) -> bool:
        row = self.active_album_row
        return row is not None and row.kind != ALBUM_KIND_USER

    # -- what the selection admits ------------------------------------------

    @property
    def sources(self) -> tuple[str, ...]:
        """The candidate sources every selected held file has, in `CANDIDATE_SOURCES` order.

        Empty when nothing is selected, when a selected file is not held
        (a placed file takes `correct`, not `accept`), or when no one
        source runs through the whole selection.
        """
        held = [item for item in self._items if not item.placed]
        if not held or len(held) != len(self._items):
            return ()
        common = None
        for item in held:
            have = set(item.candidate_sources())
            common = have if common is None else common & have
            if not common:
                return ()
        assert common is not None
        return tuple(source for source in CANDIDATE_SOURCES if source in common) + tuple(
            sorted(source for source in common if source not in CANDIDATE_SOURCES)
        )

    @property
    def held(self) -> int:
        """How many selected files are held for review (what `set` and `accept` act on)."""
        return sum(1 for item in self._items if item.needs_review and not item.placed)

    @property
    def placed(self) -> int:
        """How many selected files are in the library (what `correct` acts on)."""
        return sum(1 for item in self._items if item.placed)

    @property
    def corrected(self) -> int:
        """How many selected files carry a correction (what `undo` acts on)."""
        return sum(1 for item in self._items if item.corrected)

    @property
    def grouped(self) -> int:
        """How many selected library files are in a duplicate or variant group (what `consolidate` acts on, slice 15).

        A held or staged copy in a group is not counted: a consolidation
        acts on library copies, and such a group is refused whole.
        """
        return sum(1 for item in self._items if item.placed and (item.in_duplicate_group or item.in_variant_group))

    # -- the actions -----------------------------------------------------------

    def accept(self, source: str) -> Job:
        """Accept the candidate from `source` for every selected file, as one batch job."""
        if source.strip() not in self.sources:
            offered = ", ".join(self.sources) or "none"
            raise BatchError(f"not every selected file has a {source.strip()!r} candidate; the sources they share are {offered}")
        return self._queue(validate_request(ACTION_ACCEPT, source, self.file_ids))

    def set_date(self, date_text: str) -> Job:
        """Set one date for every selected file, as one batch job (the placed ones are refused by the worker)."""
        return self._queue(validate_request(ACTION_SET, date_text, self.file_ids))

    def set_kind(self, kind: str) -> Job:
        return self._queue(validate_request(ACTION_KIND, kind, self.file_ids))

    def correct(self, date_text: str) -> Job:
        """Correct the date of every selected placed file (slice 12's path), as one batch job."""
        if self.placed == 0 and self._items:
            raise BatchError("no selected file is in the library; correct acts on placed files, set on held ones")
        return self._queue(validate_request(ACTION_CORRECT, date_text, self.file_ids))

    def undo(self) -> Job:
        if self.corrected == 0 and self._items:
            raise BatchError("no selected file carries a correction to undo")
        return self._queue(validate_request(ACTION_UNDO, None, self.file_ids))

    def consolidate(self) -> Job:
        """Keep the suggested keeper of every group the selected files belong to, as one batch job (slice 15)."""
        if self.grouped == 0 and self._items:
            raise BatchError("no selected file is in a duplicate or variant group; there is nothing to consolidate")
        return self._queue(validate_request(ACTION_CONSOLIDATE, None, self.file_ids))

    def add_to_album(self, name: str) -> Job:
        """Put every selected file in the album `name` (slice 16), as one batch job; the worker creates it when new.

        The name reaches the owner's album of that name first (the
        worker's `ensure_user_album` does the same), so an album of his
        that shares a book year's name is still his to add to; only a
        name that is a book year's alone is refused here.
        """
        word = " ".join(name.split())
        if self._items and word:
            named = find_album(self._albums, word)
            if named is not None and named.kind != ALBUM_KIND_USER:
                raise BatchError(f"{word!r} is a book year; its members follow the files' dates. Choose another album name")
        return self._queue(validate_request(ACTION_ALBUM_ADD, name, self.file_ids))

    def remove_from_album(self) -> Job:
        """Take every selected file out of the album the grid is filtered to (slice 16), as one batch job."""
        row = self.active_album_row
        if row is None or row.kind != ALBUM_KIND_USER:
            if row is not None:
                raise BatchError("a book year's members follow the files' dates; correct a file's date to move it")
            raise BatchError("no album filter is active; click an album in the Albums list first")
        # The name is enough here: names are unique within a kind and the
        # worker's `resolve_album` finds the owner's album of a name before
        # a book year's, so the request reaches this album and no other.
        return self._queue(validate_request(ACTION_ALBUM_REMOVE, row.name, self.file_ids))

    def _queue(self, request: BatchRequest) -> Job:
        job = Job(JobKind.BATCH, EVERY_SOURCE, batch=request)
        if not self._submit(job):
            raise BatchError("photoflow is closing; the batch was not queued")
        return job
