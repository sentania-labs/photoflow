"""The grid's view model: sections by month, geometry, and what is in view. No Qt.

Roadmap slice 9. The Browser must stay responsive with a large library,
and the way it does is that nothing is ever built per item: there is no
widget per cell and no Qt item per row. The tab's view is a scroll area
whose `paintEvent` asks this model which cells intersect the viewport and
paints exactly those. So every method here is bounded by what is on
screen or by the number of months, never by the number of files, and that
is what `tests/gui/test_browser_model.py` measures with a hundred
thousand synthetic rows.

Geometry, top to bottom: for each section (one month, newest first; "No
date" last) a header of `HEADER_HEIGHT`, then rows of `columns` cells of
`CELL_SIZE` square with `SPACING` between them. The section tops are
computed once per `layout` call (one pass over the sections, of which a
twenty-year library has a few hundred) and `visible` bisects them.

Slice 10: a cell may stand for a group (`BrowserItem.members`, the other
copies of one set of bytes). `toggle_group` expands one group in place:
its members follow the group's cell in the same section, marked
`member_of`, until it is collapsed. The expansion is this model's state
alone; the index the engine read is untouched, and a new read collapses
everything. Slice 11: a variant group's cell (`BrowserItem.variants`)
expands the same way, its exact copies first and then the other
variants, each of which may itself be a copy group that expands under
it.

Slice 14: `SelectionModel` is the multi-selection the batch actions act
on. It holds file ids, never indexes, so a re-read or a group expansion
keeps the same files selected; click, ctrl-click and shift-click are the
file manager's (one, toggle one, the range from the anchor), and `select_all`
takes the items the grid shows, which are the items the filter kept.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace as _replace

from photoflow.browser import BrowserItem, flatten_cells, month_label

__all__ = [
    "CELL_SIZE",
    "HEADER_HEIGHT",
    "MARGIN",
    "SPACING",
    "Cell",
    "GridModel",
    "Header",
    "Section",
    "SelectionModel",
    "flatten_items",
]

#: A cell is square and holds the 256 grid thumbnail scaled to fit.
CELL_SIZE = 168
SPACING = 8
MARGIN = 8
HEADER_HEIGHT = 32


@dataclass(frozen=True)
class Section:
    """One month of the grid: where its items start in the index and how many."""

    key: tuple[str, str] | None
    label: str
    start: int
    count: int

    @property
    def end(self) -> int:
        return self.start + self.count


@dataclass(frozen=True)
class Header:
    section: int
    label: str
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Cell:
    index: int
    item: BrowserItem
    x: int
    y: int
    size: int


def flatten_items(items: Sequence[BrowserItem]) -> list[BrowserItem]:
    """Each item followed by everything folded into it (exact copies, variants, their copies), in grid order."""
    return flatten_cells(items)


class GridModel:
    """Items in section order, and the geometry of laying them out in columns."""

    def __init__(self, items: Sequence[BrowserItem] = ()) -> None:
        self._items: tuple[BrowserItem, ...] = ()
        self._base: tuple[BrowserItem, ...] = ()
        self._all: tuple[BrowserItem, ...] = ()
        self._expanded: set[int] = set()
        self._sections: list[Section] = []
        self._by_id: dict[int, int] = {}
        self._starts: list[int] = []
        self.columns = 1
        self.cell = CELL_SIZE
        self.spacing = SPACING
        self.header = HEADER_HEIGHT
        self.margin = MARGIN
        self._tops: list[int] = []
        self._height = 0
        self._section_label: str | None = None
        self.replace(items)

    # -- the items ---------------------------------------------------------

    def replace(self, items: Sequence[BrowserItem], *, section_label: str | None = None) -> None:
        """Take a new item list (already in section order, newest first). Every group collapsed.

        `section_label` (slice 19) puts every item under one section of
        that name instead of its month: a search result in rank order,
        where the months would scatter the ranking.
        """
        self._base = tuple(items)
        self._all = tuple(flatten_items(self._base))
        self._expanded = set()
        self._section_label = section_label
        self._materialise()

    @property
    def all_items(self) -> tuple[BrowserItem, ...]:
        """Every file the filter kept, shown or folded: each cell, then the copies and variants folded into it.

        What "select all" and a selection by id read (slice 14): a file
        inside a collapsed group is in the filter's result as much as the
        cell standing for it, and a batch over the filter must reach it.
        The Live Photo video half folded into its still's cell is not
        listed; the pair is one file to the grid, and the single actions
        answer both halves at once.
        """
        return self._all

    def _materialise(self) -> None:
        if self._expanded:
            shown: list[BrowserItem] = []
            for item in self._base:
                shown.append(item)
                if item.is_group and item.file_id in self._expanded:
                    # Under the group's cell, in its section whatever the
                    # copy's own date says: the copy is shown as a member.
                    for member in item.folded:
                        shown.append(_replace(member, year=item.year, month=item.month, member_of=item.file_id))
                        if member.members and member.file_id in self._expanded:
                            # A variant that is itself a copy group, expanded under the group.
                            shown.extend(
                                _replace(copy, year=item.year, month=item.month, member_of=member.file_id)
                                for copy in member.members
                            )
            self._items = tuple(shown)
        else:
            self._items = self._base
        if self._section_label is not None and self._items:
            self._sections = [Section(None, self._section_label, 0, len(self._items))]
        else:
            self._sections = list(_sections_of(self._items))
        self._starts = [section.start for section in self._sections]
        self._by_id = {item.file_id: index for index, item in enumerate(self._items)}
        self._relayout()

    # -- groups (slice 10) -------------------------------------------------

    @property
    def expanded(self) -> frozenset[int]:
        """The file ids of the group cells currently shown expanded."""
        return frozenset(self._expanded)

    def is_expanded(self, file_id: int) -> bool:
        return file_id in self._expanded

    def toggle_group(self, index: int) -> bool:
        """Expand or collapse the group at `index`. Answers whether it is now expanded.

        A member shown under a group toggles the group it belongs to,
        unless it is itself a copy group (a variant with exact copies),
        which toggles its own copies; anything else is left alone and
        False.
        """
        if not (0 <= index < len(self._items)):
            return False
        item = self._items[index]
        lead = item.file_id if item.is_group else item.member_of
        if lead is None:
            return False
        if lead in self._expanded:
            self._expanded.discard(lead)
        else:
            self._expanded.add(lead)
        self._materialise()
        return lead in self._expanded

    def __len__(self) -> int:
        return len(self._items)

    @property
    def items(self) -> tuple[BrowserItem, ...]:
        return self._items

    def item(self, index: int) -> BrowserItem:
        return self._items[index]

    def index_of(self, file_id: int) -> int | None:
        return self._by_id.get(file_id)

    @property
    def sections(self) -> list[Section]:
        return list(self._sections)

    def section_of(self, index: int) -> int:
        """Which section holds item `index`."""
        return max(0, bisect_right(self._starts, index) - 1)

    # -- geometry ----------------------------------------------------------

    def layout(self, viewport_width: int) -> None:
        """Fit as many columns as the width allows (at least one), and place every section."""
        usable = max(0, int(viewport_width) - 2 * self.margin)
        self.columns = max(1, (usable + self.spacing) // (self.cell + self.spacing))
        self._relayout()

    def _relayout(self) -> None:
        tops: list[int] = []
        y = self.margin
        for section in self._sections:
            tops.append(y)
            y += self.header + self.spacing + self._rows(section.count) * (self.cell + self.spacing)
        self._tops = tops
        self._height = y + self.margin

    def _rows(self, count: int) -> int:
        return (count + self.columns - 1) // self.columns

    @property
    def content_height(self) -> int:
        return self._height

    def section_top(self, section: int) -> int:
        """The scroll offset that puts a section's header at the top of the viewport."""
        if not self._tops:
            return 0
        section = max(0, min(section, len(self._tops) - 1))
        return self._tops[section]

    def section_at(self, scroll_y: int) -> int:
        """The section whose area contains `scroll_y` (the one a scroll position is 'in')."""
        if not self._tops:
            return 0
        return max(0, bisect_right(self._tops, scroll_y) - 1)

    def cell_rect(self, index: int) -> tuple[int, int, int, int]:
        """`(x, y, size, size)` of one item, in content coordinates."""
        section = self.section_of(index)
        offset = index - self._sections[section].start
        row, column = divmod(offset, self.columns)
        x = self.margin + column * (self.cell + self.spacing)
        y = self._tops[section] + self.header + self.spacing + row * (self.cell + self.spacing)
        return (x, y, self.cell, self.cell)

    def index_at(self, x: int, y: int) -> int | None:
        """The item under a content point, or None for a header, a gap or empty space."""
        if not self._sections:
            return None
        section = self.section_at(y)
        spec = self._sections[section]
        first_row_y = self._tops[section] + self.header + self.spacing
        if y < first_row_y:
            return None
        row, within_row = divmod(y - first_row_y, self.cell + self.spacing)
        if within_row >= self.cell:
            return None
        column, within_column = divmod(x - self.margin, self.cell + self.spacing)
        if x < self.margin or within_column >= self.cell or column >= self.columns:
            return None
        offset = row * self.columns + column
        if offset >= spec.count:
            return None
        return spec.start + offset

    def visible(self, scroll_y: int, viewport_height: int, viewport_width: int | None = None) -> Iterator[Header | Cell]:
        """Every header and cell intersecting `[scroll_y, scroll_y + viewport_height)`.

        Bounded by what fits in the viewport: the sections in view are
        found by bisection, and only the rows of each that intersect are
        walked.
        """
        if not self._sections:
            return
        bottom = scroll_y + viewport_height
        width = viewport_width if viewport_width is not None else self.margin * 2 + self.columns * (self.cell + self.spacing)
        first = max(0, bisect_right(self._tops, scroll_y) - 1)
        for section in range(first, len(self._sections)):
            top = self._tops[section]
            if top >= bottom:
                return
            spec = self._sections[section]
            if top + self.header > scroll_y:
                yield Header(section, spec.label, self.margin, top, width - 2 * self.margin, self.header)
            rows_top = top + self.header + self.spacing
            stride = self.cell + self.spacing
            rows = self._rows(spec.count)
            first_row = max(0, (scroll_y - rows_top) // stride)
            last_row = min(rows - 1, (bottom - rows_top) // stride)
            for row in range(first_row, last_row + 1):
                y = rows_top + row * stride
                if y >= bottom or y + self.cell <= scroll_y:
                    continue
                for column in range(self.columns):
                    offset = row * self.columns + column
                    if offset >= spec.count:
                        break
                    index = spec.start + offset
                    yield Cell(index, self._items[index], self.margin + column * stride, y, self.cell)


def _sections_of(items: Sequence[BrowserItem]) -> Iterator[Section]:
    start = 0
    current: tuple[str, str] | None = None
    seen_any = False
    for index, item in enumerate(items):
        key = item.section_key
        if not seen_any:
            current, start, seen_any = key, index, True
            continue
        if key != current:
            yield Section(current, month_label(*current) if current else month_label(None, None), start, index - start)
            current, start = key, index
    if seen_any:
        yield Section(current, month_label(*current) if current else month_label(None, None), start, len(items) - start)


class SelectionModel:
    """Which files are selected, as file ids in the order they were selected (slice 14).

    Every method that takes `items` is given the grid's item list: the
    cells shown (`GridModel.items`) for a click and a range, every file
    the filter kept, folded ones included (`GridModel.all_items`), for
    "select all", a selection by id and the prune after a new read. So a
    range and "select all" never reach past the filter, and a file inside
    a collapsed group is selected with its group. `primary` is the file
    the inspector shows: the one last clicked.
    """

    def __init__(self) -> None:
        self._ids: dict[int, None] = {}
        self._anchor: int | None = None
        self.primary: int | None = None

    # -- reading -----------------------------------------------------------

    @property
    def ids(self) -> frozenset[int]:
        return frozenset(self._ids)

    @property
    def ordered(self) -> tuple[int, ...]:
        """The selected ids in selection order."""
        return tuple(self._ids)

    @property
    def anchor(self) -> int | None:
        return self._anchor

    def __len__(self) -> int:
        return len(self._ids)

    def __contains__(self, file_id: object) -> bool:
        return file_id in self._ids

    def items_of(self, items: Sequence[BrowserItem]) -> list[BrowserItem]:
        """The selected items in grid order (what the selection bar reads)."""
        return [item for item in items if item.file_id in self._ids]

    # -- the clicks --------------------------------------------------------

    def click(self, items: Sequence[BrowserItem], index: int) -> None:
        """A plain click: this cell alone, and the anchor for the next shift-click."""
        file_id = items[index].file_id
        self._ids = {file_id: None}
        self._anchor = file_id
        self.primary = file_id

    def toggle(self, items: Sequence[BrowserItem], index: int) -> None:
        """Ctrl-click: add or remove this cell, leaving the rest as they were."""
        file_id = items[index].file_id
        if file_id in self._ids:
            del self._ids[file_id]
            if self.primary == file_id:
                self.primary = next(reversed(self._ids), None)
        else:
            self._ids[file_id] = None
            self.primary = file_id
        self._anchor = file_id

    def extend(self, items: Sequence[BrowserItem], index: int, *, add: bool = False) -> None:
        """Shift-click: every cell from the anchor to this one, in the grid's current order.

        Without an anchor (nothing clicked yet, or the anchor filtered
        away), the range starts at the first cell. `add` (ctrl and shift)
        keeps what was selected; otherwise the range is the selection.
        """
        positions = {item.file_id: position for position, item in enumerate(items)}
        start = positions.get(self._anchor, 0) if self._anchor is not None else 0
        low, high = sorted((start, index))
        chosen = [items[position].file_id for position in range(low, high + 1)]
        if not add:
            self._ids = {}
        for file_id in chosen:
            self._ids[file_id] = None
        self.primary = items[index].file_id

    def select_all(self, items: Sequence[BrowserItem]) -> None:
        """Every file in `items`: the filter's result, not the whole collection."""
        self._ids = {item.file_id: None for item in items}
        if self.primary not in self._ids:
            self.primary = items[0].file_id if items else None

    def set_ids(self, items: Sequence[BrowserItem], file_ids: Iterable[int]) -> int:
        """Select exactly these files, where the grid shows them. Answers how many it found."""
        wanted = {int(file_id) for file_id in file_ids}
        self._ids = {item.file_id: None for item in items if item.file_id in wanted}
        if self.primary not in self._ids:
            self.primary = next(iter(self._ids), None)
        self._anchor = self.primary
        return len(self._ids)

    def clear(self) -> None:
        self._ids = {}
        self._anchor = None
        self.primary = None

    def prune(self, items: Sequence[BrowserItem]) -> None:
        """After a new read: keep only the files the grid still shows."""
        shown = {item.file_id for item in items}
        self._ids = {file_id: None for file_id in self._ids if file_id in shown}
        if self._anchor is not None and self._anchor not in shown:
            self._anchor = None
        if self.primary is not None and self.primary not in shown:
            self.primary = next(reversed(self._ids), None)
