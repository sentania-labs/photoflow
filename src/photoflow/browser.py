"""The Browser's rows: every file's place, date and marks, from the catalog alone. No Qt.

Roadmap slice 9, steering spec section 6.2. The Browser tab is a thumbnail
grid of the whole collection, library and staging alike, grouped by year
and month, newest first. Everything it shows comes from this module, and
this module reads only the catalog (`Catalog.browser_rows`): one query
for the rows, then the year and month of each chosen date read in the
configured zone exactly as `photoflow place` reads it, so a file sits in
the grid under the month it sits under on disk. Nothing here opens a
file, hashes anything or walks a folder; the thumbnail cache is the tab's
business, keyed by what these rows carry (`file_id` and `sha256`).

Slice 10 adds the filters and the grouping, both here and both without
Qt. A `BrowserFilter` names what the owner narrowed the collection to
(year and month, media type, source, state, date confidence, a name
search); `build_browser` applies it after the query and reports how many
rows matched out of how many there are. Then `group_items` folds what is
display-only: a Live Photo's video half into its still (one cell, with a
mark) and the copies of one set of bytes into one cell with a count. No
catalog row changes; the grouped cell carries the folded items so the
grid can expand a group and the inspector can name every copy.

`build_browser` is run by the GUI's engine on its worker thread, because
the catalog connection lives there (`photoflow.gui.engine`), and the
`BrowserIndex` it returns is a plain value the grid model lays out. The
same function is what the tests call against synthetic catalogs.

Slice 11 adds the variant groups `photoflow variants` recorded
(`BrowserRow.variant_group`): `group_items` folds the cells of one group
into the keeper's cell (else the first present) with the rest as
`variants`, a distinct badge in the grid, and the `variant` state filters
to them. Display only, as before; the evidence is the inspector's.

Slice 14 (batch review) adds what a selection needs: each item carries
the hold's reason (`review_reason`, and a `reason` filter so "every file
held for this reason" is one chip) and the candidate dates the batch
`accept` may choose from (`candidates_json`, parsed on demand by
`candidate_sources`, so the selection bar can offer only the sources
every selected file has).

Slice 16 (virtual albums) adds the albums each item is in (`albums`,
`(id, name)` pairs, book years first), an `album` filter that keeps the
members of one album (`#<id>` as the Browser's list sets it, or a name
as the console's `--filter album=NAME` gives it, the owner's album before
a book year of the same name; `find_album` is the one resolution), and
the album list itself on the index (`BrowserIndex.albums`, book years first then the owner's, each
with its count) for the tab's side panel. Display and filtering only:
membership is the catalog's (`photoflow.albums`), and nothing moves.

Slice 19 (search) adds `BrowserFilter.query`, the owner's words. A filter
that carries one is answered by `photoflow.search.run_search`
(`select_items` below is the one place that happens, for the Browser and
for the console's `--filter query=...` alike): the words are parsed into
structured terms that filter like the other fields and plain words that
match catalog words or, with AI on and an index built, rank by meaning.
The index then carries the parse (`BrowserIndex.parsed`, the chips),
whether its order is a ranking (`ranked`, one section "best match first"
instead of the months) and a note on the semantic layer; each item
carries `reason`, why it is in the result.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from photoflow.cloud_coverage import DEFAULT_MAX_AGE_DAYS, build_cloud_coverage
from photoflow.catalog import ALBUM_KIND_USER, AlbumRow, BrowserRow, Catalog, PersonRow
from photoflow.classify import KIND_DOCUMENT, KIND_PHOTO, KIND_SCREENSHOT, KIND_UNKNOWN
from photoflow.metadata import DateDecision
from photoflow.place import HOLD_REASONS, year_month
from photoflow.thumbnails import VIDEO_SUFFIXES, thumbnails_root_for

if TYPE_CHECKING:  # pragma: no cover - `search` imports this module; the type alone is wanted here
    from photoflow.search import ParsedQuery

__all__ = [
    "BrowserFilter",
    "BrowserIndex",
    "BrowserItem",
    "CONFIDENCES",
    "MEDIA_LABELS",
    "STATE_LABELS",
    "MEDIA_LIVE",
    "MEDIA_PHOTO",
    "MEDIA_TYPES",
    "MEDIA_VIDEO",
    "MONTH_NAMES",
    "STATES",
    "STATE_CORRECTED",
    "STATE_DAMAGED",
    "STATE_DUPLICATE",
    "STATE_NEEDS_REVIEW",
    "STATE_PLACED",
    "STATE_SET_ASIDE",
    "STATE_STAGING",
    "STATE_VARIANT",
    "CLOUD_FILTERS",
    "CLOUD_FILTER_LABELS",
    "CLOUD_NOT_VERIFIED",
    "KIND_FILTERS",
    "KIND_FILTER_LABELS",
    "KIND_NOT_PHOTO",
    "REASON_LABELS",
    "find_album",
    "resolve_album_filter",
    "resolve_person_filter",
    "REASONS",
    "Selection",
    "apply_filter",
    "flatten_cells",
    "select_items",
    "build_browser",
    "group_items",
    "item_from_row",
    "items_from_rows",
    "month_label",
]

MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

#: The media types the filter offers. A Live Photo is a still with a video
#: half beside it in the catalog (the same source asset, or a decision that
#: paired them); its two rows are both `live`, so the filter keeps the pair
#: whole and the grouping folds it into one cell. `video` is a real video,
#: `photo` a still with no half.
MEDIA_PHOTO = "photo"
MEDIA_VIDEO = "video"
MEDIA_LIVE = "live"
MEDIA_TYPES = (MEDIA_PHOTO, MEDIA_VIDEO, MEDIA_LIVE)
MEDIA_LABELS = {MEDIA_PHOTO: "Photo", MEDIA_VIDEO: "Video", MEDIA_LIVE: "Live Photo"}

#: The states the filter offers. `placed` is a file at the library path a
#: finished placement gave it; `staging` is every other file; `needs_review`
#: is a hold made from the current bytes; `duplicate` is a file whose bytes
#: another row also holds (a group) or one kept out of the library by a
#: mark; `damaged` is a file the last verify found missing or modified;
#: `variant` (slice 11) is a file whose bytes belong to a variant group;
#: `corrected` (slice 12) is a file whose date the owner corrected.
STATE_PLACED = "placed"
STATE_STAGING = "staging"
STATE_NEEDS_REVIEW = "needs_review"
STATE_DUPLICATE = "duplicate"
STATE_DAMAGED = "damaged"
STATE_VARIANT = "variant"
#: Slice 12: a file whose current date is the owner's correction.
STATE_CORRECTED = "corrected"
#: Slice 15: a file a consolidation moved into the set-aside folder. Not
#: `placed`, and not `staging` either.
STATE_SET_ASIDE = "set_aside"
STATES = (
    STATE_PLACED, STATE_STAGING, STATE_NEEDS_REVIEW, STATE_DUPLICATE, STATE_DAMAGED, STATE_VARIANT, STATE_CORRECTED,
    STATE_SET_ASIDE,
)
#: The kind filter's values (slice 13): each kind `photoflow classify`
#: gives, and one more, `not_photo`, for the Dashboard's "Screenshots and
#: documents" card: a screenshot or a document, either.
KIND_NOT_PHOTO = "not_photo"
#: The iCloud coverage filter's values (slice 24 and 25, the documented contract: the
#: four coverage words, and `not_verified` for all of them but `present`,
#: the "historical photos not verified in iCloud" list.
CLOUD_NOT_VERIFIED = "not_verified"
CLOUD_FILTERS = (CLOUD_NOT_VERIFIED, "present", "absent", "unknown", "unavailable")
CLOUD_FILTER_LABELS = {
    CLOUD_NOT_VERIFIED: "Not verified in iCloud",
    "present": "Verified in iCloud",
    "absent": "Verified not in iCloud",
    "unknown": "Not verified: unknown",
    "unavailable": "Not verified: sign in needed",
}
KIND_FILTERS = (KIND_PHOTO, KIND_SCREENSHOT, KIND_DOCUMENT, KIND_UNKNOWN, KIND_NOT_PHOTO)
KIND_FILTER_LABELS = {
    KIND_PHOTO: "Photos",
    KIND_SCREENSHOT: "Screenshots",
    KIND_DOCUMENT: "Documents",
    KIND_UNKNOWN: "Unknown kind",
    KIND_NOT_PHOTO: "Screenshots and documents",
}
STATE_LABELS = {
    STATE_PLACED: "Placed",
    STATE_STAGING: "Staging",
    STATE_NEEDS_REVIEW: "Needs Review",
    STATE_DUPLICATE: "Duplicate",
    STATE_DAMAGED: "Missing or modified",
    STATE_VARIANT: "Variants",
    STATE_CORRECTED: "Corrected by you",
    STATE_SET_ASIDE: "Removed",
}

#: The date confidences the filter offers (`photoflow.metadata` vocabulary).
CONFIDENCES = ("high", "medium", "low", "conflict")

#: The hold reasons the filter offers (slice 14; `photoflow.place.HOLD_REASONS`).
REASONS = HOLD_REASONS
REASON_LABELS = {reason: f"Held {reason}" for reason in REASONS}

#: Verify classes the `damaged` state covers (`icloud.reasons.VerifyClass`).
DAMAGED_CLASSES = frozenset({"missing", "modified"})


@dataclass(frozen=True)
class BrowserItem:
    """One cell of the grid.

    `year` and `month` are the `YYYY` and `MM` strings `place.year_month`
    gives, or None for a file with no usable date, which the grid files
    under "No date" after every month. `video` is what the name says the
    container is (`thumbnails.media_kind`): the corner mark and the
    generic poster. `name` is the file's own name, for the preview's
    caption.

    Slice 10: `media` is the filter's word (`photo`, `video`, `live`),
    `confidence` the current decision's, `verify_class` the last verify's,
    `copies` how many rows hold these bytes, `paired_with` the still a
    video half was judged with. After `group_items`, `pair` is the video
    half folded into this still and `members` the other copies folded
    into this cell; `member_of` is set on a copy shown expanded under its
    group's cell.

    Slice 11: `variant_group` is the catalog's group id for these bytes
    (None when none) and `variant_keeper` whether these bytes are its
    suggested keeper. After `group_items`, `variants` are the other
    members of the group folded into this cell (each still carrying its
    own exact copies in `members`); `member_of` is set on them too when
    shown expanded.
    """

    file_id: int
    account: str
    path: str
    name: str
    sha256: str
    chosen: str | None
    year: str | None
    month: str | None
    placed: bool
    needs_review: bool
    duplicate: bool
    video: bool
    asset_id: str = ""
    role: str = "original"
    media: str = MEDIA_PHOTO
    confidence: str | None = None
    verify_class: str | None = None
    copies: int = 1
    paired_with: int | None = None
    pair: BrowserItem | None = None
    members: tuple[BrowserItem, ...] = ()
    member_of: int | None = None
    variant_group: int | None = None
    variant_keeper: bool = False
    variants: tuple[BrowserItem, ...] = ()
    #: Slice 13: the file's kind (the owner's word, else the pass's
    #: judgement of the current bytes); None when not judged.
    kind: str | None = None
    #: The kind is a low-confidence judgement the owner has not confirmed.
    kind_guess: bool = False
    #: Slice 12: the current decision is the owner's correction.
    corrected: bool = False
    #: Slice 14: the hold's reason while the file is held; the candidate
    #: dates (the hold's, else the decision's) as stored JSON.
    review_reason: str | None = None
    candidates_json: str | None = None
    #: Slice 15: the file sits in the Removed folder (a consolidation's extra
    #: copy, or a file the owner removed: `photoflow.remove`).
    set_aside: bool = False
    #: The owner looked at this file's group of copies and said to keep them
    #: all (`photoflow.duplicates.dismiss`): it is no longer offered as a duplicate.
    kept_apart: bool = False
    #: Slice 16: the albums the file is in, `(album id, name)` each, book
    #: years first then the owner's.
    albums: tuple[tuple[int, str], ...] = ()
    #: Slice 18: the people whose faces are in the file, `(person id, label,
    #: link state)` each; a label only when the state is `approved`.
    people: tuple[tuple[int, str, str], ...] = ()

    @property
    def approved_people(self) -> tuple[tuple[int, str], ...]:
        return tuple((person_id, label) for person_id, label, state in self.people if state == "approved")
    #: Slice 19: why this item is in a search result (the caption line and
    #: the score for a semantic hit, where a plain word was found
    #: otherwise); None outside a search.
    reason: str | None = None
    #: Slice 20: the tags the owner accepted for the file.
    tags: tuple[str, ...] = ()
    #: Slice 24: the file's iCloud coverage word (`present`, `absent`,
    #: `unknown`, `unavailable`) and the accounts verified to hold its
    #: bytes; None when no coverage was computed.
    cloud: str | None = None
    cloud_accounts: tuple[str, ...] = ()
    #: The recorded byte size and, when the perceptual-hash pass read the
    #: header, the pixel size; None when unknown.
    byte_size: int | None = None
    width: int | None = None
    height: int | None = None
    export_excluded: bool = False

    @property
    def album_names(self) -> tuple[str, ...]:
        return tuple(name for _album_id, name in self.albums)

    @property
    def album_ids(self) -> tuple[int, ...]:
        return tuple(album_id for album_id, _name in self.albums)

    def candidate_sources(self) -> tuple[str, ...]:
        """The sources of this file's candidate dates, each once, in the reader's order.

        Parsed on demand: a selection of hundreds reads a few hundred JSON
        strings, a grid of a hundred thousand reads none.
        """
        out: list[str] = []
        for candidate in DateDecision.candidates_from_json(self.candidates_json):
            if candidate.source not in out:
                out.append(candidate.source)
        return tuple(out)

    @property
    def section_key(self) -> tuple[str, str] | None:
        if self.year is None or self.month is None:
            return None
        return (self.year, self.month)

    @property
    def live(self) -> bool:
        """This cell is a Live Photo pair: the still with its video half folded in."""
        return self.pair is not None

    @property
    def group_size(self) -> int:
        """How many copies this cell stands for (1 when it is not a group)."""
        return 1 + len(self.members)

    @property
    def damaged(self) -> bool:
        return self.verify_class in DAMAGED_CLASSES

    @property
    def waiting_copy(self) -> bool:
        """A second copy of a picture the library already holds, kept outside it on purpose.

        The placement pass marks it and leaves it in the waiting folder
        (`photoflow.place`, the cross-source duplicate rule). It takes no
        room in the library and there is nothing for the owner to decide
        about it, so it is not one of the copies a duplicate group offers.
        """
        return self.duplicate and not self.placed and not self.set_aside

    @property
    def in_duplicate_group(self) -> bool:
        return (self.copies > 1 or self.duplicate) and not self.kept_apart

    @property
    def in_variant_group(self) -> bool:
        return self.variant_group is not None

    @property
    def variant_size(self) -> int:
        """How many byte-sets this cell's variant badge stands for (1 when it is not a variant cell)."""
        return 1 + len(self.variants)

    @property
    def folded(self) -> tuple[BrowserItem, ...]:
        """Everything shown under this cell when it is expanded: the exact copies, then the variants."""
        return self.members + self.variants

    @property
    def is_group(self) -> bool:
        return bool(self.members or self.variants)


@dataclass(frozen=True)
class BrowserFilter:
    """What the owner narrowed the collection to. Every field None or empty means "any".

    The fields combine: a row matches when it matches every field that is
    set. `name` is a case-insensitive substring of the file's own name.
    """

    year: str | None = None
    month: str | None = None
    media: str | None = None
    source: str | None = None
    state: str | None = None
    confidence: str | None = None
    name: str = ""
    #: Slice 13: one of `KIND_FILTERS`.
    kind: str | None = None
    #: Slice 14: one of `REASONS`, the hold's reason; matches held files only.
    reason: str | None = None
    #: Slice 16: one album, as `#<id>` (what the Browser's list sets, so
    #: two albums of one name in different kinds stay apart) or a name
    #: (the console's form; the owner's album before a book year's,
    #: resolved to its id by `resolve_album_filter` before matching).
    album: str | None = None
    #: Slice 18: one approved person, as `#<id>` (what the Browser's People
    #: list sets) or a name (the console's form). Matches a file with an
    #: approved face of that person; a suggested face is not a label.
    person: str | None = None

    #: Slice 19: the owner's search words, read by `photoflow.search`
    #: (`select_items` applies them; `matches` does not, because a word may
    #: need the catalog's captions, people and vectors).
    query: str = ""
    #: Slice 20: one accepted tag, by name (case does not matter).
    tag: str | None = None
    #: Slice 24 and 25: one of `CLOUD_FILTERS`, the file's iCloud coverage.
    cloud: str | None = None

    #: A temporary Events preview, without creating an album or selecting unrelated photos.
    file_ids: frozenset[int] | None = None

    FIELDS = ("year", "month", "media", "source", "state", "confidence", "name", "kind", "reason", "album", "person", "query", "tag", "cloud")

    @property
    def active(self) -> bool:
        return any(self.chips())

    @property
    def album_id(self) -> int | None:
        """The album id when `album` is the `#<id>` form, else None."""
        match = _ALBUM_ID_RE.match(self.album.strip()) if self.album else None
        return int(match.group(1)) if match is not None else None

    @property
    def person_id(self) -> int | None:
        """The person id when `person` is the `#<id>` form, else None."""
        match = _ALBUM_ID_RE.match(self.person.strip()) if self.person else None
        return int(match.group(1)) if match is not None else None

    def chips(self, albums: Sequence[AlbumRow] = (), parsed: ParsedQuery | None = None, people: Sequence[PersonRow] = ()) -> tuple[tuple[str, str], ...]:
        """`(field, label)` per set field, in field order: what the chip row shows.

        `albums` (the index's list) names the album chip by the album's
        label; without it, or when the ref names no album in it, the
        chip shows the ref as given. `parsed` (the index's parse of the
        query) gives one chip per term read from the words, keyed `q:<n>`;
        without it the query is one chip. `people` names the person chip
        (slice 18) by the person's label.
        """
        out: list[tuple[str, str]] = []
        if self.file_ids is not None:
            out.append(("file_ids", f"Occasion: {len(self.file_ids):,} photos"))
        if self.year is not None and self.month is not None:
            out.append(("month", month_label(self.year, self.month)))
        elif self.year is not None:
            out.append(("year", f"Year {self.year}"))
        elif self.month is not None:
            out.append(("month", f"Month {_month_name(self.month)}"))
        if self.media is not None:
            out.append(("media", MEDIA_LABELS.get(self.media, self.media)))
        if self.source is not None:
            out.append(("source", f"Source {self.source}"))
        if self.state is not None:
            out.append(("state", STATE_LABELS.get(self.state, self.state)))
        if self.confidence is not None:
            out.append(("confidence", f"Date {self.confidence}"))
        if self.kind is not None:
            out.append(("kind", KIND_FILTER_LABELS.get(self.kind, self.kind)))
        if self.reason is not None:
            out.append(("reason", REASON_LABELS.get(self.reason, f"Held {self.reason}")))
        if self.cloud is not None:
            out.append(("cloud", CLOUD_FILTER_LABELS.get(self.cloud, f"iCloud {self.cloud}")))
        if self.album is not None:
            found = find_album(albums, self.album)
            out.append(("album", f"Album {found.label if found is not None else self.album}"))
        if self.person is not None:
            out.append(("person", f"Person {_person_chip_label(self.person, self.person_id, people)}"))
        if self.tag is not None and self.tag.strip():
            out.append(("tag", f"Tag {self.tag.strip()}"))
        if self.name.strip():
            out.append(("name", f"Name contains {self.name.strip()!r}"))
        if self.query.strip():
            if parsed is not None and parsed.text == self.query:
                out.extend(parsed.chips())
            else:
                out.append(("query", f"Search {self.query.strip()!r}"))
        return tuple(out)

    def without(self, chip: str, parsed: ParsedQuery | None = None) -> BrowserFilter:
        """The filter with one chip removed. Removing `month` clears the month only; `year` clears both.

        A `q:<n>` chip (one term of the query) takes its words out of the
        query when `parsed` is the parse that produced it; the whole query
        is cleared otherwise.
        """
        if chip == "file_ids":
            return replace(self, file_ids=None)
        if chip == "month":
            return replace(self, month=None) if self.year is None else replace(self, year=None, month=None)
        if chip == "year":
            return replace(self, year=None, month=None)
        if chip == "name":
            return replace(self, name="")
        if chip == "query":
            return replace(self, query="")
        if chip.startswith("q:"):
            if parsed is None or parsed.text != self.query:
                return replace(self, query="")
            try:
                return replace(self, query=parsed.without(int(chip[2:])))
            except ValueError:
                return replace(self, query="")
        if chip in self.FIELDS:
            return replace(self, **{chip: None})
        return self

    def matches(self, item: BrowserItem) -> bool:
        if self.file_ids is not None and item.file_id not in self.file_ids:
            return False
        if self.year is not None and item.year != self.year:
            return False
        if self.month is not None and item.month != self.month:
            return False
        if self.media is not None and item.media != self.media:
            return False
        if self.source is not None and item.account != self.source:
            return False
        if self.confidence is not None and item.confidence != self.confidence:
            return False
        if self.state is not None and not _state_matches(self.state, item):
            return False
        if self.kind is not None and not _kind_matches(self.kind, item):
            return False
        if self.reason is not None and not (item.needs_review and item.review_reason == self.reason):
            return False
        if self.cloud is not None and not _cloud_matches(self.cloud, item):
            return False
        if self.album is not None and not _album_matches(self.album, self.album_id, item):
            return False
        if self.person is not None and not _person_matches(self.person, self.person_id, item):
            return False
        if self.tag is not None and self.tag.strip():
            wanted = self.tag.strip().lower()
            if wanted not in {tag.lower() for tag in item.tags}:
                return False
        if self.name:
            needle = self.name.strip().lower()
            if needle and needle not in item.name.lower():
                return False
        return True


def _cloud_matches(wanted: str, item: BrowserItem) -> bool:
    """A file with no computed coverage is unknown, so it is not verified."""
    status = item.cloud or "unknown"
    if wanted == CLOUD_NOT_VERIFIED:
        return status != "present"
    return status == wanted


def _person_matches(ref: str, person_id: int | None, item: BrowserItem) -> bool:
    approved = item.approved_people
    if person_id is not None:
        return any(pid == person_id for pid, _label in approved)
    wanted = ref.strip()
    return any(label == wanted for _pid, label in approved)


def _person_chip_label(ref: str, person_id: int | None, people: Sequence[PersonRow]) -> str:
    for person in people:
        if (person_id is not None and person.id == person_id) or (person_id is None and person.name == ref.strip()):
            return person.label
    return ref


def _album_matches(ref: str, album_id: int | None, item: BrowserItem) -> bool:
    if album_id is not None:
        return album_id in item.album_ids
    return ref.strip() in item.album_names


_ALBUM_ID_RE = re.compile(r"^#(\d+)$")


def find_album(albums: Iterable[AlbumRow], ref: str | int | None) -> AlbumRow | None:
    """The album `ref` names among `albums`: an id, `#<id>`, or an exact name (the owner's album before a book year's)."""
    if ref is None:
        return None
    rows = list(albums)
    if isinstance(ref, int):
        wanted_id: int | None = ref
    else:
        text = ref.strip()
        if not text:
            return None
        match = _ALBUM_ID_RE.match(text)
        wanted_id = int(match.group(1)) if match is not None else None
        if wanted_id is None:
            named = [row for row in rows if row.name == text]
            return next((row for row in named if row.kind == ALBUM_KIND_USER), named[0] if named else None)
    return next((row for row in rows if row.id == wanted_id), None)


def resolve_person_filter(browser_filter: BrowserFilter, people: Iterable[PersonRow]) -> BrowserFilter:
    """The filter with a bare person name turned into `#<id>` (slice 18), so matching is by identity; an unknown name matches nothing."""
    if browser_filter.person is None or browser_filter.person_id is not None:
        return browser_filter
    wanted = browser_filter.person.strip()
    for person in people:
        if person.name == wanted:
            return replace(browser_filter, person=f"#{person.id}")
    return browser_filter


def resolve_album_filter(browser_filter: BrowserFilter, albums: Iterable[AlbumRow]) -> BrowserFilter:
    """The filter with a bare album name turned into `#<id>` (the owner's album first), so matching is by identity.

    A name that reaches no album stays as given and matches nothing.
    """
    if browser_filter.album is None or browser_filter.album_id is not None:
        return browser_filter
    found = find_album(albums, browser_filter.album)
    return browser_filter if found is None else replace(browser_filter, album=f"#{found.id}")


def _state_matches(state: str, item: BrowserItem) -> bool:
    if state == STATE_PLACED:
        return item.placed
    if state == STATE_STAGING:
        return not item.placed and not item.set_aside
    if state == STATE_SET_ASIDE:
        return item.set_aside
    if state == STATE_NEEDS_REVIEW:
        return item.needs_review
    if state == STATE_DUPLICATE:
        return item.in_duplicate_group
    if state == STATE_DAMAGED:
        return item.damaged
    if state == STATE_VARIANT:
        return item.in_variant_group
    if state == STATE_CORRECTED:
        return item.corrected
    return True


def _kind_matches(kind: str, item: BrowserItem) -> bool:
    if kind == KIND_NOT_PHOTO:
        return item.kind in (KIND_SCREENSHOT, KIND_DOCUMENT)
    return item.kind == kind


@dataclass(frozen=True)
class BrowserIndex:
    """What one read of the catalog gave the grid: the cells, newest first, and where the cache is.

    `items` are the cells after the filter and the grouping. `total` is
    how many rows the catalog holds, `matched` how many the filter kept
    (before grouping), `years` every year the collection spans, newest
    first, for the year filter's choices. `filter` is the filter applied.
    `albums` (slice 16) is every album in the catalog with its count,
    book years first then the owner's, for the side panel's list.
    """

    items: tuple[BrowserItem, ...]
    timezone: str
    thumbnails_root: Path
    total: int = -1
    matched: int = -1
    years: tuple[str, ...] = ()
    filter: BrowserFilter = field(default_factory=BrowserFilter)
    albums: tuple[AlbumRow, ...] = ()
    #: Slice 18: every approved person with its counts, for the People list.
    people: tuple[PersonRow, ...] = ()
    #: Slice 19: how the filter's `query` was read, None without one;
    #: whether `items` are in rank order (one section, best first) rather
    #: than by month; one line on the semantic layer for the summary.
    parsed: ParsedQuery | None = None
    ranked: bool = False
    note: str = ""
    #: Slice 20: every accepted tag with how many files carry it, most used
    #: first, for the filter bar's tag choices.
    tags: tuple[tuple[str, int], ...] = ()
    #: Every dated month of the whole collection, newest first, as
    #: `(year, month, file count)`, whatever the filter: the library tree's
    #: month nodes.
    months: tuple[tuple[str, str, int], ...] = ()
    queue_counts: dict[str, int] = field(default_factory=dict)
    #: How many files sit in Removed (`photoflow.remove`) and their bytes,
    #: whatever the filter: the library tree's Removed entry. They are not
    #: in `items`, `total` or `months` unless the filter's state asks for them.
    removed: int = 0
    removed_bytes: int = 0

    def __post_init__(self) -> None:
        if self.total < 0:
            object.__setattr__(self, "total", len(self.items))
        if self.matched < 0:
            object.__setattr__(self, "matched", len(self.items))
        if not self.years and self.items:
            # An index built by hand (the tests, the self-test's fixtures)
            # spans the years its items do.
            object.__setattr__(
                self, "years", tuple(sorted({item.year for item in self.items if item.year is not None}, reverse=True))
            )
        if not self.months and self.items:
            object.__setattr__(self, "months", month_counts(self.items))

    def __len__(self) -> int:
        return len(self.items)


def month_label(year: str | None, month: str | None) -> str:
    """`October 2026`, or `No date`."""
    if year is None or month is None:
        return "No date"
    return f"{_month_name(month)} {year}"


def chosen_moment(value: str | None, timezone: str = "UTC") -> datetime | None:
    """One chosen date as a wall clock in the configured zone, None when unreadable.

    The zone is applied the way `place.year_month` applies it, so the result
    agrees with the folder and the tree month.
    """
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(ZoneInfo(timezone)).replace(tzinfo=None)
    return moment


def friendly_date(value: str | None, timezone: str = "UTC", *, with_time: bool = True) -> str:
    """`Apr 1, 2026, 2:00 AM`, or `Apr 1, 2026` for a date-only value or `with_time=False`."""
    moment = chosen_moment(value, timezone)
    if moment is None:
        return "Date unknown"
    day_only = "T" not in value and " " not in value
    pattern = "%b %d, %Y" if day_only or not with_time else "%b %d, %Y, %I:%M %p"
    return moment.strftime(pattern).replace(" 0", " ")


def _month_name(month: str) -> str:
    try:
        return MONTH_NAMES[int(month) - 1]
    except (ValueError, IndexError):
        return month


def _name_of(path: str) -> str:
    """The file's own name, whichever separator the path uses. `pathlib` costs too much per row."""
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _is_video(path: str) -> bool:
    """`thumbnails.media_kind(path) == KIND_VIDEO`, without building a `Path` per row."""
    dot = path.rfind(".")
    return dot >= 0 and path[dot:].lower() in VIDEO_SUFFIXES


def item_from_row(
    row: BrowserRow,
    zone,
    *,
    media: str | None = None,
    copies: int = 1,
    people: tuple[tuple[int, str, str], ...] = (),
    verdict=None,
    export_excluded: bool = False,
) -> BrowserItem:
    year = month = None
    if row.chosen is not None:
        try:
            year, month = year_month(row.chosen, zone)
        except ValueError:
            year = month = None
    video = _is_video(row.path)
    return BrowserItem(
        file_id=row.file_id,
        account=row.account,
        path=row.path,
        name=_name_of(row.path),
        sha256=row.sha256,
        chosen=row.chosen,
        year=year,
        month=month,
        placed=row.placed,
        needs_review=row.needs_review,
        duplicate=row.duplicate,
        video=video,
        asset_id=row.asset_id,
        role=row.role,
        media=media if media is not None else (MEDIA_VIDEO if video else MEDIA_PHOTO),
        confidence=row.confidence,
        verify_class=row.verify_class,
        copies=copies,
        paired_with=row.paired_with,
        variant_group=row.variant_group,
        variant_keeper=row.variant_keeper,
        corrected=row.corrected,
        kind=row.kind,
        kind_guess=row.kind_guess,
        review_reason=row.review_reason,
        candidates_json=row.candidates_json,
        set_aside=row.set_aside,
        albums=row.albums,
        people=people,
        tags=row.tags,
        cloud=verdict.status if verdict is not None else None,
        cloud_accounts=verdict.accounts if verdict is not None else (),
        byte_size=row.byte_size,
        width=row.width,
        height=row.height,
        export_excluded=export_excluded,
    )


def items_from_rows(
    rows: Sequence[BrowserRow],
    zone,
    people: Mapping[int, tuple[tuple[int, str, str], ...]] | None = None,
    cloud=None,
    export_exclusions: set[int] | None = None,
) -> list[BrowserItem]:
    """Every row as an item, with the media type and the copy count that need the whole set.

    A video row is a Live Photo half when its decision pairs it with a
    still, or when it is the `complement` of a source asset with a still
    (the iCloud import's shape); that still is `live` too. The copy count
    is how many rows hold the same bytes.
    """
    by_id = {row.file_id: row for row in rows}
    videos = {row.file_id for row in rows if _is_video(row.path)}
    stills_by_asset: dict[tuple[str, str], int] = {}
    for row in rows:
        if row.role == "original" and row.file_id not in videos:
            stills_by_asset.setdefault((row.account, row.asset_id), row.file_id)
    live: set[int] = set()
    for row in rows:
        if row.file_id not in videos:
            continue
        still = _still_for(row, by_id, stills_by_asset)
        if still is not None:
            live.add(row.file_id)
            live.add(still)
    copies = Counter(row.sha256 for row in rows)
    faces = people or {}
    excluded = export_exclusions or set()
    return [
        item_from_row(
            row,
            zone,
            media=MEDIA_LIVE if row.file_id in live else None,
            copies=copies[row.sha256],
            people=faces.get(row.file_id, ()),
            verdict=cloud.verdict(row.sha256) if cloud is not None else None,
            export_excluded=row.file_id in excluded,
        )
        for row in rows
    ]


def _still_for(video: BrowserRow, by_id: dict[int, BrowserRow], stills_by_asset: dict[tuple[str, str], int]) -> int | None:
    if video.paired_with is not None and video.paired_with in by_id and video.paired_with != video.file_id:
        return video.paired_with
    if video.role == "complement":
        still = stills_by_asset.get((video.account, video.asset_id))
        if still is not None and still != video.file_id:
            return still
    return None


def flatten_cells(items: Sequence[BrowserItem]) -> list[BrowserItem]:
    """Each cell followed by everything folded into it (exact copies, variants, their copies), in grid order, each file once."""
    out: list[BrowserItem] = []
    seen: set[int] = set()

    def walk(item: BrowserItem) -> None:
        if item.file_id in seen:
            return
        seen.add(item.file_id)
        out.append(item)
        for folded in item.folded:
            walk(folded)

    for item in items:
        walk(item)
    return out


def apply_filter(items: Iterable[BrowserItem], browser_filter: BrowserFilter) -> list[BrowserItem]:
    """The items the filter keeps, in their order. The whole list when nothing is set."""
    if not browser_filter.active:
        return list(items)
    return [item for item in items if browser_filter.matches(item)]


def group_items(items: Sequence[BrowserItem]) -> list[BrowserItem]:
    """Fold what is present into display groups, keeping the list's order.

    A Live Photo's video half folds into its still when both are present
    (`pair`); a half on its own stays a cell. Then every set of bytes
    present more than once folds into one cell: the library copy if there
    is one, else the first in order, with the rest as `members`. The cell
    sits where its lead sorted, under the lead's own month, so the list
    stays in section order whatever months the other copies carry (an
    expanded member is shown under the lead's month). Then (slice 11) the
    cells of one variant group fold into the keeper's cell when it is
    present, else the first in order, as `variants`; a group with one
    cell present stays a plain cell with its mark. Display only: every
    item is still in the result, inside the cell it folded into.
    """
    by_id = {item.file_id: item for item in items}
    stills_by_asset: dict[tuple[str, str], int] = {}
    for item in items:
        if item.role == "original" and not item.video:
            stills_by_asset.setdefault((item.account, item.asset_id), item.file_id)
    pairs: dict[int, BrowserItem] = {}
    folded: set[int] = set()
    for item in items:
        if not item.video or item.media != MEDIA_LIVE:
            continue
        still = None
        if item.paired_with is not None and item.paired_with in by_id and item.paired_with != item.file_id:
            still = item.paired_with
        elif item.role == "complement":
            still = stills_by_asset.get((item.account, item.asset_id))
        if still is None or still in pairs or still == item.file_id:
            continue
        pairs[still] = item
        folded.add(item.file_id)

    paired: list[BrowserItem] = []
    for item in items:
        if item.file_id in folded:
            continue
        video = pairs.get(item.file_id)
        paired.append(replace(item, pair=video) if video is not None else item)

    groups: dict[str, list[BrowserItem]] = {}
    for item in paired:
        groups.setdefault(item.sha256, []).append(item)
    leads: dict[str, int] = {}
    for sha256, group in groups.items():
        if len(group) > 1:
            placed = [member for member in group if member.placed]
            leads[sha256] = (placed[0] if placed else group[0]).file_id
    out: list[BrowserItem] = []
    for item in paired:
        lead_id = leads.get(item.sha256)
        if lead_id is None:
            out.append(item)
        elif lead_id == item.file_id:
            members = tuple(member for member in groups[item.sha256] if member.file_id != lead_id)
            out.append(replace(item, members=members))
        # Any other copy is folded into the lead's cell, wherever the lead sits.

    variant_cells: dict[int, list[BrowserItem]] = {}
    for item in out:
        if item.variant_group is not None:
            variant_cells.setdefault(item.variant_group, []).append(item)
    variant_leads: dict[int, int] = {}
    for group_id, cells in variant_cells.items():
        if len(cells) > 1:
            keepers = [cell for cell in cells if cell.variant_keeper]
            variant_leads[group_id] = (keepers[0] if keepers else cells[0]).file_id
    if not variant_leads:
        return out
    folded_out: list[BrowserItem] = []
    for item in out:
        lead_id = variant_leads.get(item.variant_group) if item.variant_group is not None else None
        if lead_id is None:
            folded_out.append(item)
        elif lead_id == item.file_id:
            others = tuple(cell for cell in variant_cells[item.variant_group] if cell.file_id != lead_id)
            folded_out.append(replace(item, variants=others))
    return folded_out


@dataclass(frozen=True)
class Selection:
    """What a filter kept (slice 19): the items in order, and when it carried a query, how the words were read."""

    items: tuple[BrowserItem, ...]
    parsed: ParsedQuery | None = None
    ranked: bool = False
    note: str = ""


def select_items(
    config,
    catalog: Catalog,
    items: Sequence[BrowserItem],
    browser_filter: BrowserFilter,
    *,
    albums: Sequence[AlbumRow] | None = None,
    people: Sequence[PersonRow] | None = None,
    sink=None,
    credentials=None,
    now: datetime | None = None,
) -> Selection:
    """The items the filter keeps, in order: the plain fields, and the search when the filter carries words.

    One function for the Browser's read and the console's `--filter`, so
    `query=` means the same thing in both. `people` (slice 18) are the
    approved people a bare person name in the filter is resolved against;
    without them the catalog's are read. `sink` is where the gate's audit
    line goes when the semantic layer is tried; without one the search
    stays on the baseline.
    """
    album_rows = tuple(albums) if albums is not None else tuple(catalog.albums())
    people_rows = tuple(people) if people is not None else tuple(person for person in catalog.people() if person.approved)
    resolved = resolve_person_filter(resolve_album_filter(browser_filter, album_rows), people_rows)
    if not browser_filter.query.strip():
        kept = apply_filter(items, resolved)
        return Selection(tuple(kept))
    from photoflow.search import run_search

    result = run_search(config, catalog, items, resolved, sink=sink, credentials=credentials, now=now)
    with_reasons = tuple(
        replace(item, reason=result.reasons[item.file_id]) if item.file_id in result.reasons else item for item in result.items
    )
    return Selection(with_reasons, parsed=result.parsed, ranked=result.ranked, note=result.note)


def build_browser(
    config,
    catalog: Catalog,
    browser_filter: BrowserFilter | None = None,
    *,
    sink=None,
    credentials=None,
    now: datetime | None = None,
) -> BrowserIndex:
    """Every recorded file as a `BrowserItem`, newest first, undated last, filtered and grouped.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI; `period.timezone` and the thumbnails root are read.
    `sink` and `credentials` reach the search when the filter carries a
    query (slice 19): the gate's audit line and a cloud profile's key.
    """
    zone = ZoneInfo(config.period.timezone)
    rows = catalog.browser_rows()
    cloud = (
        build_cloud_coverage(
            catalog,
            config.account_names(),
            max_age_days=getattr(config, "coverage_max_age_days", DEFAULT_MAX_AGE_DAYS),
        )
        if config.account_names()
        else None
    )
    items = items_from_rows(
        rows, zone, catalog.file_people(), cloud, export_exclusions=catalog.export_excluded_ids()
    )
    # The catalog orders by the chosen value as text, which is the
    # instant's order within one offset; the section order a person sees
    # is by the year and month read in the configured zone, so sort again
    # on that, newest first, keeping the catalog's order inside a month.
    items.sort(key=_sort_key)
    chosen = browser_filter or BrowserFilter()
    # A removed file is out of the collection: not in the grid, the counts,
    # the months or the To do lists. Only the Removed view (the filter's
    # state) reads them, and then it reads nothing else.
    in_removed = [item for item in items if item.set_aside]
    removed_count = len(in_removed)
    removed_bytes = sum(int(item.byte_size or 0) for item in in_removed)
    if chosen.state == STATE_SET_ASIDE:
        items = in_removed
    else:
        from photoflow.duplicates import apply_dismissals

        present = Counter(item.sha256 for item in items if not item.set_aside)
        items = [
            item if item.copies == present[item.sha256] else replace(item, copies=present[item.sha256])
            for item in items
            if not item.set_aside
        ]
        items = apply_dismissals(items, catalog.dismissed_duplicate_groups())
    years = tuple(sorted({item.year for item in items if item.year is not None}, reverse=True))
    albums = tuple(catalog.albums())
    people = tuple(person for person in catalog.people() if person.approved)
    selection = select_items(
        config, catalog, items, chosen, albums=albums, people=people, sink=sink, credentials=credentials, now=now
    )
    grouped = group_items(selection.items)
    return BrowserIndex(
        items=tuple(grouped),
        timezone=config.period.timezone,
        thumbnails_root=thumbnails_root_for(config),
        total=len(items),
        matched=len(selection.items),
        years=years,
        filter=chosen,
        albums=albums,
        people=people,
        parsed=selection.parsed,
        ranked=selection.ranked,
        note=selection.note,
        tags=tuple(catalog.tag_counts()),
        months=month_counts(items),
        queue_counts=queue_counts_from_items(items),
        removed=removed_count,
        removed_bytes=removed_bytes,
    )


def queue_counts_from_items(items: Sequence[BrowserItem]) -> dict[str, int]:
    """Calculate the counts for each of the review queues across all recorded items."""
    dates = sum(1 for item in items if item.needs_review)
    missing = sum(1 for item in items if item.damaged)

    by_hash: dict[str, list[BrowserItem]] = {}
    for item in items:
        by_hash.setdefault(item.sha256, []).append(item)
    duplicates = sum(
        1
        for copies in by_hash.values()
        if len([c for c in copies if not c.set_aside and not c.kept_apart and not c.waiting_copy]) > 1
    )

    by_variant: dict[int, list[BrowserItem]] = {}
    for item in items:
        if item.variant_group is not None:
            by_variant.setdefault(item.variant_group, []).append(item)
    variants = sum(
        1 for group in by_variant.values() if len({m.sha256 for m in group if not m.set_aside and not m.waiting_copy}) > 1
    )

    return {
        "dates": dates,
        "missing": missing,
        "duplicates": duplicates,
        "variants": variants,
    }


def month_counts(items: Sequence[BrowserItem]) -> tuple[tuple[str, str, int], ...]:
    """`(year, month, count)` for every dated month of `items`, newest first."""
    counts: dict[tuple[str, str], int] = {}
    for item in items:
        if item.year is not None and item.month is not None:
            counts[(item.year, item.month)] = counts.get((item.year, item.month), 0) + 1
    return tuple((year, month, count) for (year, month), count in sorted(counts.items(), reverse=True))


def _sort_key(item: BrowserItem) -> tuple[int, int, int]:
    """Dated first, newest year and month first; `place.year_month` gives digit strings."""
    if item.year is None or item.month is None:
        return (1, 0, 0)
    try:
        return (0, -int(item.year), -int(item.month))
    except ValueError:
        return (0, 0, 0)
