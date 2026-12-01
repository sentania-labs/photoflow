"""Virtual albums and book years: collections that move no file. No Qt.

Roadmap slice 16, Milestone 3 (steering spec sections 6.3 and 6.4). The
owner needs two kinds of collection that leave the physical library
exactly as `photoflow place` built it:

* **Albums he makes himself** (`albums.kind = user`): a name, and the
  files he put in it. A photo may be in many albums. Creating, renaming
  or deleting an album, and adding or removing a member, writes rows in
  the catalog's `albums` and `album_members` tables and nothing else:
  no path is read or written, and deleting an album deletes its member
  rows and never a file.
* **Book years** (`albums.kind = book_year`): the configurable year the
  owner already uses for his Shutterfly books (the `[period]` start month
  and day, April 1 by default). `rebuild_book_years` makes one album per
  book year from each file's chosen date: the owner's correction when
  there is one, else the date the file sits under in the library (the
  slice 4 decision or the owner's answer to a hold). The owner's word
  wins outright, even when a correction within one month moved nothing.
  It runs after `place` in every `sync`, and by hand as `photoflow albums
  rebuild-book-years`; it is idempotent, and the only thing that changes
  a book year's membership is a file's date. A file with no chosen date,
  a file held in Needs Review, and a file set aside by a consolidation
  are in no book year until they have a date the owner would put a book
  under. Book years are not edited by hand: a request to add a file to
  one, remove one from it, rename it or delete it is refused with the
  reason, because the next rebuild would undo it.

Every change is one audit line: `album.created`, `album.renamed`,
`album.deleted` (with the member count that went with it),
`album.member.added` and `album.member.removed` (the album, the file, its
account and path), and `album.book_years` per book year the rebuild
touched, with the file ids it added and removed. The batch forms (the
Browser's selection bar and the console's `albums add|remove ALBUM
--ids|--filter`) go through `photoflow.batch` (actions `album_add` and
`album_remove`), each file through `add_member` or `remove_member` here,
so a batch and a single call disagree about nothing.

An album is named by its name, or by `#<id>` when two albums of different
kinds share a name (the owner's album is found first by bare name).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.catalog import (
    ALBUM_KIND_BOOK_YEAR,
    ALBUM_KIND_EVENT,
    ALBUM_KIND_USER,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_KIND_ALBUMS,
    AlbumRow,
    Catalog,
    CatalogConflict,
)
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.ports import AuditSink

__all__ = [
    "ALBUMS_RUN_ACCOUNT",
    "DEFAULT_BOOK_YEAR_START",
    "AlbumError",
    "BookYearReport",
    "add_member",
    "book_year_label",
    "book_year_of",
    "book_year_span",
    "create_album",
    "delete_album",
    "ensure_user_album",
    "format_book_year_start",
    "list_albums",
    "parse_book_year_start",
    "rebuild_book_years",
    "remove_member",
    "rename_album",
    "resolve_album",
]

#: Default for standalone book-year helpers: the calendar year.
DEFAULT_BOOK_YEAR_START = (1, 1)
#: The `runs.account` a rebuild's row is filed under: not a source, so no
#: source card or status line counts it (as `batch` for the undo batch).
ALBUMS_RUN_ACCOUNT = "library"

_START_RE = re.compile(r"^\s*(\d{1,2})-(\d{1,2})\s*$")
_ID_RE = re.compile(r"^#(\d+)$")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


class AlbumError(Exception):
    """A request that changes nothing: no such album or file, a book year edited by hand, a name taken or empty."""


# ----------------------------------------------------------------------
# The book year boundary
# ----------------------------------------------------------------------


def parse_book_year_start(text: str) -> tuple[int, int]:
    """`"04-01"` into `(4, 1)`. A value that is not a day of the year is a `ValueError` with the reason.

    February 29 is refused: a boundary has to exist in every year.
    """
    match = _START_RE.match(str(text))
    if match is None:
        raise ValueError(f'{text!r} is not a book year start; write it as "MM-DD", for example "04-01"')
    month, day = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        raise ValueError(f"{text!r} is not a book year start; the month must be 01 to 12")
    if (month, day) == (2, 29):
        raise ValueError('"02-29" cannot start every book year; use "03-01"')
    try:
        date(2001, month, day)
    except ValueError as exc:
        raise ValueError(f"{text!r} is not a day of the year ({exc})") from exc
    return month, day


def format_book_year_start(month: int, day: int) -> str:
    return f"{month:02d}-{day:02d}"


def book_year_label(start_year: int, month: int, day: int) -> str:
    """`2024` for a calendar year, `2024-2025` for a year that starts on any other day."""
    if (month, day) == DEFAULT_BOOK_YEAR_START:
        return f"{start_year:04d}"
    return f"{start_year:04d}-{start_year + 1:04d}"


def book_year_span(start_year: int, month: int, day: int) -> tuple[date, date]:
    """The first and last day of one book year."""
    first = date(start_year, month, day)
    last = date(start_year + 1, month, day) - timedelta(days=1)
    return first, last


def book_year_of(chosen: str, zone, month: int, day: int) -> str:
    """The label of the book year one chosen date falls in, read as `place.year_month` reads it.

    A value with an offset is an instant and is converted to the
    configured zone; a wall clock without one is taken as written; a
    date-only value is a day. A moment on or after the boundary day is
    in the book year that starts that year; before it, the one that
    started the year before.
    """
    moment = datetime.fromisoformat(chosen)
    if moment.tzinfo is not None:
        moment = moment.astimezone(zone)
    start_year = moment.year if (moment.month, moment.day) >= (month, day) else moment.year - 1
    return book_year_label(start_year, month, day)


def _span_note(start_year: int, month: int, day: int) -> str:
    first, last = book_year_span(start_year, month, day)
    return f"{_MONTHS[first.month - 1]} {first.day}, {first.year} to {_MONTHS[last.month - 1]} {last.day}, {last.year}"


# ----------------------------------------------------------------------
# Albums the owner makes
# ----------------------------------------------------------------------


def resolve_album(catalog: Catalog, ref: str | int) -> AlbumRow:
    """The album `ref` names: an id, `#<id>`, or an exact name (the owner's album before a book year's)."""
    if isinstance(ref, int):
        row = catalog.album(ref)
        if row is None:
            raise AlbumError(f"no album with id {ref}")
        return row
    text = str(ref).strip()
    if not text:
        raise AlbumError("an album needs a name")
    match = _ID_RE.match(text)
    if match is not None:
        row = catalog.album(int(match.group(1)))
        if row is None:
            raise AlbumError(f"no album with id {match.group(1)}")
        return row
    row = catalog.album_by_name(text)
    if row is None:
        raise AlbumError(f"no album named {text!r}; photoflow albums list shows them, albums create NAME makes one")
    return row


def _clean_name(name: str) -> str:
    text = " ".join(str(name).split())
    if not text:
        raise AlbumError("an album needs a name")
    if _ID_RE.match(text):
        raise AlbumError(f"{text!r} reads as an album id; choose another name")
    return text


def _album_fields(album: AlbumRow) -> dict[str, object]:
    return {"album_id": album.id, "album": album.name, "kind": album.kind}


def create_album(name: str, *, catalog: Catalog, sink: AuditSink, stream: TextIO, note: str = "") -> AlbumRow:
    """`photoflow albums create NAME`: one new album of the owner's. A name already used by one of his is refused."""
    text = _clean_name(name)
    try:
        album = catalog.create_album(text, ALBUM_KIND_USER, note=note)
    except CatalogConflict as exc:
        raise AlbumError(f"you already have an album named {text!r}") from exc
    sink.emit("album.created", {**_album_fields(album), "note": note})
    print(f"albums create: album {album.id} {album.name!r} created; add files with albums add {album.name!r} --ids", file=stream)
    return album


def ensure_user_album(name: str, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> tuple[AlbumRow, bool]:
    """The owner's album named `name` (or `#<id>`), created when there is none yet: `(album, created)`.

    What "Add to album (new or existing)" means. A name that reaches a
    book year is refused here, before any file is touched.
    """
    text = str(name).strip()
    match = _ID_RE.match(text)
    if match is not None:
        return resolve_album(catalog, text), False
    existing = catalog.album_by_name(_clean_name(text), ALBUM_KIND_USER)
    if existing is not None:
        return existing, False
    book_year = catalog.album_by_name(_clean_name(text), ALBUM_KIND_BOOK_YEAR)
    if book_year is not None:
        raise AlbumError(
            f"{text!r} is a book year; its members follow the files' dates and are not added by hand. "
            "Correct the file's date instead, or choose another album name"
        )
    return create_album(text, catalog=catalog, sink=sink, stream=stream), True


def rename_album(ref: str | int, new_name: str, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> AlbumRow:
    """`photoflow albums rename ALBUM NEW_NAME`. A book year keeps its name; a taken name is refused."""
    album = resolve_album(catalog, ref)
    if album.book_year:
        raise AlbumError(f"{album.label} is a book year; its name follows [period] book_year_start_month and book_year_start_day, and is not renamed by hand")
    text = _clean_name(new_name)
    if text == album.name:
        print(f"albums rename: album {album.id} is already named {text!r}", file=stream)
        return album
    try:
        renamed = catalog.rename_album(album.id, text)
    except CatalogConflict as exc:
        raise AlbumError(f"you already have an album named {text!r}") from exc
    assert renamed is not None
    sink.emit("album.renamed", {**_album_fields(renamed), "was": album.name})
    print(f"albums rename: album {album.id} {album.name!r} is now {renamed.name!r}", file=stream)
    return renamed


def delete_album(ref: str | int, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> int:
    """`photoflow albums delete ALBUM`: the album and its member rows go; no file is touched. Returns the member count."""
    album = resolve_album(catalog, ref)
    if album.book_year:
        raise AlbumError(
            f"{album.label} is a book year; it is rebuilt from the files' dates. Change [period] book_year_start_month and book_year_start_day "
            "and run albums rebuild-book-years instead"
        )
    members = catalog.delete_album(album.id)
    sink.emit("album.deleted", {**_album_fields(album), "members": members})
    print(
        f"albums delete: album {album.id} {album.name!r} deleted with its {members} membership"
        f"{'s' if members != 1 else ''}; no file was touched",
        file=stream,
    )
    return members


def add_member(config, *, file_id: int, album: str | int, catalog: Catalog, sink: AuditSink, stream: TextIO) -> RunStatus:
    """Put one file in one of the owner's albums (the single action the batch `album_add` runs per file).

    Refuses, with `AlbumError` and nothing written, a file the catalog
    does not have, an album it does not have, and a book year. A file
    already in the album is said so and left as it is.
    """
    target = resolve_album(catalog, album)
    if target.book_year:
        raise AlbumError(f"{target.label} is a book year; membership follows the file's date, correct the date instead")
    copy = catalog.copy_by_id(file_id)
    if copy is None or copy.id is None:
        raise AlbumError(f"no file {file_id} in the catalog")
    if not catalog.add_album_member(target.id, copy.id):
        print(f"albums add: file {file_id} is already in {target.name!r}", file=stream)
        return RunStatus.OK
    sink.emit(
        "album.member.added",
        {**_album_fields(target), "file_id": copy.id, "account": copy.account, "asset_id": copy.asset_id, "path": copy.path},
    )
    print(f"albums add: file {file_id} added to {target.name!r}; nothing moves", file=stream)
    return RunStatus.OK


def remove_member(config, *, file_id: int, album: str | int, catalog: Catalog, sink: AuditSink, stream: TextIO) -> RunStatus:
    """Take one file out of one of the owner's albums (the single action the batch `album_remove` runs per file)."""
    target = resolve_album(catalog, album)
    if target.book_year:
        raise AlbumError(f"{target.label} is a book year; membership follows the file's date, correct the date instead")
    copy = catalog.copy_by_id(file_id)
    if copy is None or copy.id is None:
        raise AlbumError(f"no file {file_id} in the catalog")
    if not catalog.remove_album_member(target.id, copy.id):
        print(f"albums remove: file {file_id} is not in {target.name!r}", file=stream)
        return RunStatus.OK
    sink.emit(
        "album.member.removed",
        {**_album_fields(target), "file_id": copy.id, "account": copy.account, "asset_id": copy.asset_id, "path": copy.path},
    )
    print(f"albums remove: file {file_id} removed from {target.name!r}; the file stays where it is", file=stream)
    return RunStatus.OK


def list_albums(catalog: Catalog, stream: TextIO) -> list[AlbumRow]:
    """`photoflow albums list`: book years first, then the owner's albums, then the events (slice 20), each with its count."""
    rows = catalog.albums()
    if not rows:
        print("no albums yet: albums create NAME makes one, albums rebuild-book-years makes the book years", file=stream)
        return rows
    width = max(len(row.label) for row in rows)
    for row in rows:
        files = f"{row.count} file{'s' if row.count != 1 else ''}"
        tail = f"  {row.note}" if row.note else ""
        kind = "  (event)" if row.kind == ALBUM_KIND_EVENT else ""
        print(f"  {row.id:>4}  {row.label:<{width}}  {files}{kind}{tail}", file=stream)
    return rows


# ----------------------------------------------------------------------
# Book years
# ----------------------------------------------------------------------


@dataclass
class BookYearReport:
    """What one rebuild did: the book years in effect and what changed to get there."""

    start: str
    status: RunStatus = RunStatus.OK
    #: `label -> member count` after the rebuild, in label order.
    book_years: dict[str, int] = field(default_factory=dict)
    albums_created: int = 0
    albums_removed: int = 0
    #: Book years kept under their label whose span note followed a moved boundary.
    albums_respanned: int = 0
    members_added: int = 0
    members_removed: int = 0
    #: Files in some book year, and files in none (no date, held, set aside).
    files_assigned: int = 0
    files_unassigned: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return ExitCode.OK if self.status == RunStatus.OK else ExitCode.CONFIG_ERROR

    @property
    def changed(self) -> bool:
        return bool(
            self.albums_created or self.albums_removed or self.albums_respanned or self.members_added or self.members_removed
        )

    def counts(self) -> dict[str, object]:
        return {
            "book_year_start": self.start,
            "book_years": len(self.book_years),
            "albums_created": self.albums_created,
            "albums_removed": self.albums_removed,
            "albums_respanned": self.albums_respanned,
            "members_added": self.members_added,
            "members_removed": self.members_removed,
            "files_assigned": self.files_assigned,
            "files_unassigned": self.files_unassigned,
        }

    def summary_line(self) -> str:
        years = ", ".join(f"{label} {count}" for label, count in self.book_years.items()) or "none"
        return (
            f"book years (start {self.start}): {len(self.book_years)} album{'s' if len(self.book_years) != 1 else ''} "
            f"[{years}]; {self.members_added} added, {self.members_removed} removed, "
            f"{self.albums_created} created, {self.albums_removed} dropped"
            f"{f', {self.albums_respanned} respanned' if self.albums_respanned else ''}; "
            f"{self.files_unassigned} file{'s' if self.files_unassigned != 1 else ''} in no book year"
        )


def rebuild_book_years(config, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> BookYearReport:
    """`photoflow albums rebuild-book-years`, and the step after `place` in `sync`.

    One `book_year` album per year that holds a file, named by
    `book_year_label`, with the span in its note; every file with a
    chosen date (`Catalog.book_year_dates`, the owner's correction first)
    in exactly the one its date falls in. A book year album no file falls in any more (every file
    moved out by a correction, or the boundary changed and the labels
    with it) is dropped. Nothing else is read or written, and running it
    twice changes nothing the second time. One `runs` row (kind `albums`,
    account `library`) carries the counts; one `album.book_years` audit
    line per album touched carries the file ids added and removed.
    """
    month, day = config.book_year_start
    zone = ZoneInfo(config.period.timezone)
    start = format_book_year_start(month, day)
    report = BookYearReport(start=start)
    run_id = catalog.start_run(account=ALBUMS_RUN_ACCOUNT, period=f"book-year-start {start}", kind=RUN_KIND_ALBUMS)
    try:
        wanted: dict[str, set[int]] = {}
        unassigned = 0
        for file_id, chosen in catalog.book_year_dates():
            if chosen is None:
                unassigned += 1
                continue
            try:
                label = book_year_of(chosen, zone, month, day)
            except ValueError:
                # A chosen value that is not a date is not a book year's
                # business; the file counts as unassigned.
                unassigned += 1
                continue
            wanted.setdefault(label, set()).add(file_id)
        existing = {album.name: album for album in catalog.albums(ALBUM_KIND_BOOK_YEAR)}
        for name, album in sorted(existing.items()):
            if name in wanted:
                continue
            gone = catalog.album_member_ids(album.id)
            members = catalog.delete_album(album.id)
            report.albums_removed += 1
            report.members_removed += members
            sink.emit(
                "album.book_years",
                {**_album_fields(album), "dropped": True, "members": 0, "added_file_ids": [], "removed_file_ids": gone},
            )
            print(f"book years: {album.label} dropped, no file falls in it now ({members} membership{'s' if members != 1 else ''} removed)", file=stream)
        for label in sorted(wanted):
            ids = wanted[label]
            album = existing.get(label)
            created = False
            span = _span_note(int(label[:4]), month, day)
            respanned = False
            if album is None:
                album = catalog.create_album(label, ALBUM_KIND_BOOK_YEAR, note=span)
                created = True
                report.albums_created += 1
            elif album.note != span:
                # The boundary moved but the label did not (a start later in
                # the same year): the span the listing and the Browser show
                # follows the configured boundary, as the membership does.
                album = catalog.set_album_note(album.id, span) or album
                respanned = True
                report.albums_respanned += 1
            current = set(catalog.album_member_ids(album.id))
            added = sorted(ids - current)
            removed = sorted(current - ids)
            for file_id in added:
                catalog.add_album_member(album.id, file_id)
            for file_id in removed:
                catalog.remove_album_member(album.id, file_id)
            report.members_added += len(added)
            report.members_removed += len(removed)
            report.book_years[label] = len(ids)
            if created or respanned or added or removed:
                sink.emit(
                    "album.book_years",
                    {
                        **_album_fields(album),
                        "created": created,
                        "respanned": respanned,
                        "span": album.note,
                        "members": len(ids),
                        "added_file_ids": added,
                        "removed_file_ids": removed,
                    },
                )
                what = "created" if created else ("refreshed, span now " + album.note if respanned else "refreshed")
                print(f"book years: {album.label} {what}, {len(ids)} file{'s' if len(ids) != 1 else ''} (+{len(added)}, -{len(removed)})", file=stream)
        report.files_assigned = sum(len(ids) for ids in wanted.values())
        report.files_unassigned = unassigned
        report.message = report.summary_line()
        print(report.message, file=stream)
        catalog.finish_run(run_id, status=RUN_COMPLETE, counts=report.counts())
        return report
    except BaseException:
        catalog.finish_run(run_id, status=RUN_FAILED, counts=report.counts())
        raise
