"""Shutterfly book-year export, the headless core. No Qt.

Roadmap slice 22, the first of Milestone 5, steering spec section 9. The
owner builds one photo book per book year and uploads the photos for it
into Shutterfly by hand. This module makes the folder he hands to the
uploader, and nothing else:

* **A plan before anything is written** (`plan_export`). The selection is
  one book year (`ExportSelection.book_year`, the year it starts in, cut by
  `[period] book_year_start_month` and `book_year_start_day`), or a list of albums and events (slice 16
  and 20 albums, by name or `#<id>`; with a book year as well, each album
  is cut to that year), optionally intersected with a date range. Each
  candidate is either chosen or excluded with one reason from `REASONS`:
  the owner's own "leave this out" flag (`exclude_from_export`, set with
  `photoflow export exclude|include --ids`), a copy set aside by a
  consolidation (slice 15), a Needs Review hold without a decision, a
  screenshot or document (slice 13, the owner's word winning), a Live
  Photo's video half unless `include_live_video`, an exact duplicate (a
  staged copy whose bytes the library already holds, or bytes another
  chosen file already carries), a variant group member that is not the
  keeper (slice 11), a file not in the library yet, one with no date, one
  missing on disk. The plan holds every destination path, the counts and
  the total source bytes.
* **Destinations a person understands, never inside the library**
  (`<export root>/<book year or album name>/<YYYY-MM>/<name>.<ext>`). The
  export root is `[paths] export_root` (default: a `Shutterfly export`
  folder beside the staging root) and is refused when it is the library or
  the staging root, inside either, or around either; every destination is
  checked again before it is written. A name is the name the file has in
  the library (its path's own name, whatever `[library] name_format` it was
  placed under; `.jpg` for a converted HEIC or HEIF), the ordinal
  (`-2`, `-3`, ...) stepping only past a name an earlier file of the plan
  took (case-folded, for Windows) or one an earlier export wrote from other
  bytes, so the same plan names every file the same way every time.
* **Derived copies, verified** (`run_export`). HEIC and HEIF become JPEG at
  quality 92 through `pi-heif`, the EXIF carried over (the capture
  dates, the GPS block, and the orientation: `pi-heif` applies the
  HEIF rotation to the pixels and writes orientation 1, so the JPEG shows
  as the HEIC did), read back from the written JPEG and compared before it
  counts. Every other format is copied byte for byte. Each copy is written
  to `<dest>.partial`, the source hash checked as it is read, the partial
  hashed, moved into place and hashed again. The library and the staging
  tree are only ever opened for reading.
* **Resumable** (`exports` and `export_files`, catalog v18). A destination
  already holding the right bytes (the source's hash for a copy; for a
  conversion, a hash an earlier generation recorded for this source at
  this path) is `present` and left alone, so rerunning an interrupted
  plan finishes it without rewriting what is done. A file an earlier
  export wrote into one of the plan's folders that the plan no longer
  picks (marked unwanted since, say) is listed by the plan and removed by
  the run when it still holds the bytes that export recorded; anything
  else in the folder is left alone.
* **A manifest per folder that says what it is** (`manifest.json` and
  `manifest.csv` in each `<book year or album name>` folder): every
  file's source library path and hash, destination path and hash, the
  conversion, the capture date and the album, event or book year it came
  from, and a notice that the manifest records what PhotoFlow wrote and
  does not prove an upload.

One audit line per file (`export.file`, with its outcome), one per run
(`export.started`, `export.finished`), one per refused root
(`export.refused`) and one per flag change (`export.exclusion`). `sync`
never exports: an export happens only when the owner asks for one.
"""

from __future__ import annotations

from photoflow.stop import stop_requested

import csv
import hashlib
import io
import json
import os
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.albums import AlbumError, book_year_label, book_year_of, book_year_span, resolve_album
from photoflow.catalog import BrowserRow, Catalog, ExportFileRow, calculate_hash
from photoflow.exit_codes import ExitCode
from photoflow.icloud.ports import AuditSink
from photoflow.naming import ordinal_name
from photoflow.place import year_month

__all__ = [
    "CONVERSION_COPY",
    "CONVERSION_HEIC_TO_JPEG",
    "DEFAULT_EXPORT_DIR",
    "EXPORT_COMPLETE",
    "EXPORT_FAILED",
    "EXPORT_INCOMPLETE",
    "EXPORT_RUNNING",
    "JPEG_QUALITY",
    "MANIFEST_CSV",
    "MANIFEST_JSON",
    "MANIFEST_NOTICE",
    "OUTCOME_FAILED",
    "OUTCOME_KEPT",
    "OUTCOME_PRESENT",
    "OUTCOME_REMOVED",
    "OUTCOME_WRITTEN",
    "REASONS",
    "REASON_TEXT",
    "ExcludedFile",
    "ExportError",
    "ExportOptions",
    "ExportPlan",
    "ExportRefused",
    "ExportReport",
    "ExportSelection",
    "FileResult",
    "PlannedFile",
    "StaleFile",
    "check_export_root",
    "export_root_for",
    "list_history",
    "plan_export",
    "print_plan",
    "run_export",
    "set_excluded",
]

#: `[paths] export_root` when it is absent: this folder beside the staging root.
DEFAULT_EXPORT_DIR = "Shutterfly export"
#: The JPEG quality a HEIC or HEIF is converted at.
JPEG_QUALITY = 92
HEIC_SUFFIXES = frozenset({".heic", ".heif"})
PARTIAL_SUFFIX = ".partial"
MANIFEST_JSON = "manifest.json"
MANIFEST_CSV = "manifest.csv"
MANIFEST_NOTICE = (
    "This manifest records what PhotoFlow wrote to this folder and the library file each copy came from. "
    "It does not prove that anything was uploaded to Shutterfly: the upload is a manual step PhotoFlow cannot see."
)

#: What the run did to a file: written now, already there with the right bytes, or not written.
CONVERSION_COPY = "copy"
CONVERSION_HEIC_TO_JPEG = "heic_to_jpeg"
OUTCOME_WRITTEN = "written"
OUTCOME_PRESENT = "present"
OUTCOME_FAILED = "failed"
#: What the run did to a stale file: removed, or kept because its bytes are no longer the ones an export wrote.
OUTCOME_REMOVED = "removed"
OUTCOME_KEPT = "kept"

#: `exports.outcome`: born `running`, then how the generation ended.
EXPORT_RUNNING = "running"
EXPORT_COMPLETE = "complete"
EXPORT_INCOMPLETE = "incomplete"
EXPORT_FAILED = "failed"

#: Why a candidate is not exported, in the order they are tested.
REASON_OWNER = "owner_excluded"
REASON_SET_ASIDE = "set_aside"
REASON_NEEDS_REVIEW = "needs_review"
REASON_SCREENSHOT = "screenshot"
REASON_DOCUMENT = "document"
REASON_LIVE_VIDEO = "live_photo_video"
REASON_DUPLICATE = "duplicate"
REASON_VARIANT = "variant_not_keeper"
REASON_NOT_IN_LIBRARY = "not_in_library"
REASON_NO_DATE = "no_date"
REASON_MISSING = "missing_on_disk"
REASONS = (
    REASON_OWNER,
    REASON_SET_ASIDE,
    REASON_NEEDS_REVIEW,
    REASON_SCREENSHOT,
    REASON_DOCUMENT,
    REASON_LIVE_VIDEO,
    REASON_DUPLICATE,
    REASON_VARIANT,
    REASON_NOT_IN_LIBRARY,
    REASON_NO_DATE,
    REASON_MISSING,
)
REASON_TEXT = {
    REASON_OWNER: "you marked it to leave out of exports",
    REASON_SET_ASIDE: "a copy set aside by a consolidation",
    REASON_NEEDS_REVIEW: "in Needs Review without a decision",
    REASON_SCREENSHOT: "a screenshot",
    REASON_DOCUMENT: "a document or scan",
    REASON_LIVE_VIDEO: "a Live Photo's video half (--include-live-video exports them)",
    REASON_DUPLICATE: "an exact duplicate of a file the export already has",
    REASON_VARIANT: "a variant whose group keeper is another file",
    REASON_NOT_IN_LIBRARY: "not in the library yet (photoflow place moves it there)",
    REASON_NO_DATE: "no capture date",
    REASON_MISSING: "not on disk where the catalog says",
}

_KIND_REASONS = {"screenshot": REASON_SCREENSHOT, "document": REASON_DOCUMENT}
_UNSAFE_FOLDER = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))})
_CHUNK = 1024 * 1024
#: EXIF tags whose values must survive a conversion: IFD0 DateTime and
#: Orientation, the Exif IFD's capture dates and offsets, and the GPS IFD.
_IFD0_TAGS = {0x0132: "DateTime", 0x0112: "Orientation"}
_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_EXIF_TAGS = {0x9003: "DateTimeOriginal", 0x9004: "DateTimeDigitized", 0x9010: "OffsetTime", 0x9011: "OffsetTimeOriginal"}


class ExportError(Exception):
    """A request that writes nothing: no selection, an unknown album or file, a bad date range."""


class ExportRefused(ExportError):
    """The export root, or a destination, is inside the library or staging (or around either)."""


# ----------------------------------------------------------------------
# The request and the plan
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ExportSelection:
    """What to export: one book year (the year it starts in), or albums and events, optionally a date range."""

    book_year: int | None = None
    albums: tuple[str, ...] = ()
    date_from: date | None = None
    date_to: date | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "book_year": self.book_year,
            "albums": list(self.albums),
            "date_from": self.date_from.isoformat() if self.date_from else None,
            "date_to": self.date_to.isoformat() if self.date_to else None,
        }


@dataclass(frozen=True)
class ExportOptions:
    """How to export: the root, whether Live Photo video halves go too, the JPEG quality."""

    root: Path
    include_live_video: bool = False
    quality: int = JPEG_QUALITY
    leave_out_screenshots: bool = True
    convert_heic: bool = True

    def as_dict(self) -> dict[str, object]:
        return {
            "root": Path(self.root).as_posix(),
            "include_live_video": self.include_live_video,
            "quality": self.quality,
            "leave_out_screenshots": self.leave_out_screenshots,
            "convert_heic": self.convert_heic,
        }


@dataclass(frozen=True)
class PlannedFile:
    """One file the export will write: where from, where to, how, and which group it came from."""

    file_id: int
    source_path: str
    source_sha256: str
    byte_size: int
    dest_path: Path
    relative: str
    folder: str
    conversion: str
    capture_date: str
    came_from: str


@dataclass(frozen=True)
class ExcludedFile:
    """One candidate left out, with the reason (`REASONS`)."""

    file_id: int
    path: str
    reason: str
    folder: str
    came_from: str

    @property
    def why(self) -> str:
        return REASON_TEXT.get(self.reason, self.reason)


@dataclass(frozen=True)
class StaleFile:
    """A file an earlier export wrote into one of the plan's folders that the plan no longer picks."""

    dest_path: Path
    relative: str
    folder: str
    hashes: frozenset[str]


@dataclass
class ExportPlan:
    """Everything `run_export` will do, decided before anything is written."""

    selection: ExportSelection
    options: ExportOptions
    library_root: Path
    staging_root: Path
    zone: str
    items: list[PlannedFile] = field(default_factory=list)
    excluded: list[ExcludedFile] = field(default_factory=list)
    #: `(folder name, came-from label)` in selection order.
    folders: list[tuple[str, str]] = field(default_factory=list)
    #: Files earlier exports wrote into these folders that this plan does
    #: not pick (excluded since, or out of the selection now); the run
    #: removes each one that still holds the bytes an export recorded.
    stale: list[StaleFile] = field(default_factory=list)

    @property
    def root(self) -> Path:
        return Path(self.options.root)

    @property
    def total_bytes(self) -> int:
        return sum(item.byte_size for item in self.items)

    def excluded_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.excluded:
            counts[item.reason] = counts.get(item.reason, 0) + 1
        return {reason: counts[reason] for reason in REASONS if reason in counts}

    def counts(self) -> dict[str, object]:
        return {
            "chosen": len(self.items),
            "converted": sum(1 for item in self.items if item.conversion == CONVERSION_HEIC_TO_JPEG),
            "excluded": len(self.excluded),
            "excluded_by_reason": self.excluded_counts(),
            "stale": len(self.stale),
            "total_bytes": self.total_bytes,
        }


@dataclass(frozen=True)
class FileResult:
    item: PlannedFile
    outcome: str
    dest_sha256: str = ""
    error: str = ""
    replaced: bool = False


@dataclass
class ExportReport:
    export_id: int
    plan: ExportPlan
    results: list[FileResult] = field(default_factory=list)
    outcome: str = EXPORT_RUNNING
    message: str = ""
    removed: list[tuple[StaleFile, str]] = field(default_factory=list)

    def count(self, outcome: str) -> int:
        return sum(1 for result in self.results if result.outcome == outcome)

    def counts(self) -> dict[str, object]:
        return {
            **self.plan.counts(),
            OUTCOME_WRITTEN: self.count(OUTCOME_WRITTEN),
            OUTCOME_PRESENT: self.count(OUTCOME_PRESENT),
            OUTCOME_FAILED: self.count(OUTCOME_FAILED),
            OUTCOME_REMOVED: sum(1 for _stale, outcome in self.removed if outcome == OUTCOME_REMOVED),
        }

    @property
    def exit_code(self) -> ExitCode:
        return ExitCode.OK if self.outcome == EXPORT_COMPLETE else ExitCode.INCOMPLETE


# ----------------------------------------------------------------------
# Where an export may go
# ----------------------------------------------------------------------


def export_root_for(config) -> Path:
    """`[paths] export_root`, or the documented default: `Shutterfly export` beside the staging root."""
    root = getattr(config, "export_root", None)
    if root is not None:
        return Path(root)
    return Path(config.staging_root).parent / DEFAULT_EXPORT_DIR


def _real_form(path: Path) -> str:
    """One path's location as a case-folded POSIX string, resolved where the host can.

    The same normalisation the config loader applies to its folders: a
    Windows drive path on a POSIX host is collapsed lexically, every other
    path is resolved (symlinks followed) so two spellings of one folder
    compare equal; case-folded because the target filesystem is Windows.
    """
    text = Path(path).as_posix()
    if os.name != "nt" and (re.match(r"^[A-Za-z]:/", text) or text.startswith("//")):
        return posixpath.normpath(text).casefold()
    try:
        resolved = Path(path).resolve()
    except (OSError, RuntimeError):
        resolved = Path(os.path.abspath(posixpath.normpath(text)))
    return resolved.as_posix().casefold()


def _inside(inner: Path, outer: Path) -> bool:
    a = _real_form(inner).rstrip("/") + "/"
    b = _real_form(outer).rstrip("/") + "/"
    return a == b or a.startswith(b)


def check_export_root(root: Path, *, library_root: Path, staging_root: Path) -> None:
    """Refuse an export root that is the library or staging, inside either, or holds either.

    Inside is the case that would write into the owner's library; around is
    refused too, because a folder name under the root could then be the
    library's own.
    """
    for other, label in ((Path(library_root), "the library"), (Path(staging_root), "the staging folder")):
        if _inside(root, other) or _inside(other, root):
            raise ExportRefused(
                f"the export root ({Path(root).as_posix()}) and {label} ({other.as_posix()}) must be separate "
                "folders, neither inside the other; an export never writes into the library or staging"
            )


def _check_destination(dest: Path, plan: ExportPlan) -> None:
    if not _inside(dest, plan.root):
        raise ExportRefused(f"{dest.as_posix()} is not under the export root {plan.root.as_posix()}")
    for other in (plan.library_root, plan.staging_root):
        if _inside(dest, other):
            raise ExportRefused(f"{dest.as_posix()} is inside {Path(other).as_posix()}; nothing is written there")


# ----------------------------------------------------------------------
# Planning
# ----------------------------------------------------------------------


def folder_name(label: str) -> str:
    """A label as a folder name Windows accepts: no reserved characters, no trailing dot or space."""
    text = _UNSAFE_FOLDER.sub("_", " ".join(str(label).split())).rstrip(". ")
    if not text:
        text = "Export"
    if text.split(".")[0].casefold() in _RESERVED:
        text = f"_{text}"
    return text


def _local_day(chosen: str, zone: ZoneInfo) -> date:
    moment = datetime.fromisoformat(chosen)
    if moment.tzinfo is not None:
        moment = moment.astimezone(zone)
    return moment.date()


def _groups(
    selection: ExportSelection,
    *,
    config,
    catalog: Catalog,
    when: dict[int, str | None],
) -> list[tuple[str, list[int]]]:
    """`(came-from label, candidate file ids)` per group, in selection order."""
    month, day = config.book_year_start
    zone = ZoneInfo(config.period.timezone)
    if selection.albums:
        groups: list[tuple[str, list[int]]] = []
        seen: set[int] = set()
        for ref in selection.albums:
            try:
                album = resolve_album(catalog, ref)
            except AlbumError as exc:
                raise ExportError(str(exc)) from exc
            if album.id in seen:
                continue
            seen.add(album.id)
            groups.append((album.label, catalog.album_member_ids(album.id)))
        return groups
    if selection.book_year is None:
        raise ExportError("an export needs a book year or at least one album or event")
    label = book_year_label(selection.book_year, month, day)
    members = []
    for file_id, chosen in when.items():
        if chosen is None:
            continue
        try:
            if book_year_of(chosen, zone, month, day) == label:
                members.append(file_id)
        except ValueError:
            continue
    return [(f"Book year {label}", members)]


def _in_range(chosen: str | None, selection: ExportSelection, *, config) -> bool:
    """Whether a candidate's date is inside the book year (with albums) and the date range."""
    if selection.date_from is None and selection.date_to is None and not (selection.albums and selection.book_year is not None):
        return True
    if chosen is None:
        return False
    zone = ZoneInfo(config.period.timezone)
    try:
        day = _local_day(chosen, zone)
    except ValueError:
        return False
    if selection.albums and selection.book_year is not None:
        first, last = book_year_span(selection.book_year, *config.book_year_start)
        if not first <= day <= last:
            return False
    if selection.date_from is not None and day < selection.date_from:
        return False
    if selection.date_to is not None and day > selection.date_to:
        return False
    return True


def _reason(row: BrowserRow, options: ExportOptions, owner_excluded: set[int], chosen: str | None) -> str | None:
    if row.file_id in owner_excluded:
        return REASON_OWNER
    if row.set_aside:
        return REASON_SET_ASIDE
    if row.needs_review:
        return REASON_NEEDS_REVIEW
    if options.leave_out_screenshots:
        kind_reason = _KIND_REASONS.get(row.kind or "")
        if kind_reason is not None:
            return kind_reason
    # A Live Photo's video half: the iCloud adapter stages it as the asset's
    # `complement`; a local source's half is an `original` the dates pass
    # paired with its still, the same two tests the Browser folds by.
    live_half = row.role == "complement" or (row.paired_with is not None and row.paired_with != row.file_id)
    if live_half and not options.include_live_video:
        return REASON_LIVE_VIDEO
    if row.duplicate:
        return REASON_DUPLICATE
    if row.variant_group is not None and not row.variant_keeper:
        return REASON_VARIANT
    if not row.placed:
        return REASON_NOT_IN_LIBRARY
    if chosen is None:
        return REASON_NO_DATE
    if not Path(row.path).is_file():
        return REASON_MISSING
    return None


def plan_export(selection: ExportSelection, options: ExportOptions, *, config, catalog: Catalog) -> ExportPlan:
    """Decide what an export writes and what it leaves out, writing nothing.

    Raises `ExportRefused` for a root inside (or around) the library or
    staging and `ExportError` for a selection that names nothing.
    """
    if selection.date_from and selection.date_to and selection.date_from > selection.date_to:
        raise ExportError("the date range ends before it starts")
    check_export_root(options.root, library_root=config.library_root, staging_root=config.staging_root)
    zone = ZoneInfo(config.period.timezone)
    rows = {row.file_id: row for row in catalog.browser_rows()}
    # The date a book year files each file under (the owner's correction
    # first); for a file with none (a hold, a set-aside copy) the grid's
    # date, so the plan can say why it is left out rather than not see it.
    book_dates = dict(catalog.book_year_dates())
    when = {file_id: book_dates.get(file_id) or row.chosen for file_id, row in rows.items()}
    groups = _groups(selection, config=config, catalog=catalog, when=when)
    owner_excluded = catalog.export_excluded_ids()
    plan = ExportPlan(
        selection=selection,
        options=options,
        library_root=Path(config.library_root),
        staging_root=Path(config.staging_root),
        zone=config.period.timezone,
    )
    used_folders: set[str] = set()
    handled: set[int] = set()
    chosen_bytes: set[str] = set()
    taken: set[str] = set()
    for came_from, member_ids in groups:
        name = folder_name(came_from)
        if name.casefold() in used_folders:
            ordinal = 2
            while f"{name} ({ordinal})".casefold() in used_folders:
                ordinal += 1
            name = f"{name} ({ordinal})"
        used_folders.add(name.casefold())
        plan.folders.append((name, came_from))
        candidates = [
            file_id for file_id in member_ids
            if file_id in rows and file_id not in handled and _in_range(when.get(file_id), selection, config=config)
        ]
        candidates.sort(key=lambda file_id: (when.get(file_id) is None, when.get(file_id) or "", file_id))
        for file_id in candidates:
            handled.add(file_id)
            row = rows[file_id]
            chosen = when.get(file_id)
            reason = _reason(row, options, owner_excluded, chosen)
            if reason is None and row.sha256 in chosen_bytes:
                reason = REASON_DUPLICATE
            if reason is not None:
                plan.excluded.append(ExcludedFile(file_id=file_id, path=row.path, reason=reason, folder=name, came_from=came_from))
                continue
            assert chosen is not None
            chosen_bytes.add(row.sha256)
            library_file = Path(row.path)
            stem, suffix = library_file.stem, library_file.suffix
            source_suffix = suffix.lower()
            conversion = CONVERSION_HEIC_TO_JPEG if (source_suffix in HEIC_SUFFIXES and options.convert_heic) else CONVERSION_COPY
            if conversion == CONVERSION_HEIC_TO_JPEG:
                suffix = ".jpg"
            year, month = year_month(chosen, zone)
            folder = Path(options.root) / name / f"{year}-{month}"
            dest = _free_name(folder, stem, suffix, row.sha256, conversion, catalog, taken)
            plan.items.append(
                PlannedFile(
                    file_id=file_id,
                    source_path=row.path,
                    source_sha256=row.sha256,
                    byte_size=int(row.byte_size or 0),
                    dest_path=dest,
                    relative=dest.relative_to(Path(options.root)).as_posix(),
                    folder=name,
                    conversion=conversion,
                    capture_date=chosen,
                    came_from=came_from,
                )
            )
    planned = {item.dest_path.as_posix().casefold() for item in plan.items}
    for name, _came_from in plan.folders:
        folder = Path(options.root) / name
        recorded: dict[str, tuple[str, set[str]]] = {}
        for dest_path, dest_sha256 in catalog.exported_under(folder.as_posix() + "/"):
            key = dest_path.casefold()
            if key in planned:
                continue
            recorded.setdefault(key, (dest_path, set()))[1].add(dest_sha256)
        for _key, (dest_path, hashes) in sorted(recorded.items()):
            dest = Path(dest_path)
            if dest.is_file():
                plan.stale.append(
                    StaleFile(dest_path=dest, relative=dest.relative_to(Path(options.root)).as_posix(), folder=name, hashes=frozenset(hashes))
                )
    return plan


def _free_name(
    folder: Path, stem: str, suffix: str, sha256: str, conversion: str, catalog: Catalog, taken: set[str]
) -> Path:
    """The first `<stem>[-n].<ext>` in `folder` this file may have, `stem` being its name in the library.

    A path is skipped when an earlier file of the plan took it, when an
    export wrote it from other bytes, or when a file sits at it that is not
    this file's own export (bytes an export recorded writing there from this
    source, or for a copy these very bytes). A file edited after an export
    is the owner's and is kept. A verified earlier output keeps its name,
    so a rerun resumes rather than renaming.
    """
    ordinal = 1
    while True:
        candidate = folder / ordinal_name(stem, "", suffix, ordinal, with_id=True)
        key = candidate.as_posix().casefold()
        others = catalog.exported_sources(candidate.as_posix()) - {sha256}
        if key not in taken and not others and _ours_or_empty(candidate, sha256, conversion, catalog):
            taken.add(key)
            return candidate
        ordinal += 1


def _ours_or_empty(candidate: Path, sha256: str, conversion: str, catalog: Catalog) -> bool:
    """True when nothing sits at `candidate`, or what sits there is this source's own export."""
    try:
        if not os.path.lexists(candidate):
            return True
        if candidate.is_symlink() or not candidate.is_file():
            return False
    except OSError:
        return False
    try:
        digest = calculate_hash(candidate)
    except OSError:
        return False
    if conversion == CONVERSION_COPY and digest == sha256:
        return True
    return digest in catalog.exported_hashes(candidate.as_posix(), sha256)


# ----------------------------------------------------------------------
# Running
# ----------------------------------------------------------------------


class _Failed(Exception):
    """One file could not be exported; the reason is the message."""


def _open_partial(partial: Path, mode: str = "wb", **kwargs):
    """A new file at `partial`, never an existing one: whatever sits at the name is unlinked first.

    A link left at the temporary name (a symlink, or a hard link to a
    library file) is only a name in the export folder; unlinking it drops
    the name and leaves the file it pointed at alone. The open then makes
    a fresh file and refuses to follow a link that appears in between.
    """
    try:
        os.unlink(partial)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(partial, flags, 0o666)
    try:
        return os.fdopen(descriptor, mode, **kwargs)
    except BaseException:
        os.close(descriptor)
        raise


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _copy_bytes(source: Path, partial: Path, sha256: str) -> None:
    """Copy `source` to `partial`, hashing as it reads; the source must still be the planned bytes."""
    digest = hashlib.sha256()
    with open(source, "rb") as src, _open_partial(partial) as out:
        for chunk in iter(lambda: src.read(_CHUNK), b""):
            digest.update(chunk)
            out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    if digest.hexdigest() != sha256:
        raise _Failed("the library file's bytes changed since the plan; run the export again")


def _norm(value: object) -> object:
    if isinstance(value, tuple):
        return tuple(_norm(v) for v in value)
    if isinstance(value, bytes):
        return value
    if isinstance(value, (int, str)) or value is None:
        return value
    try:
        return round(float(value), 6)  # an IFDRational
    except (TypeError, ValueError):
        return str(value)


def carried_metadata(exif) -> dict[str, object]:
    """The EXIF values a conversion must keep: the capture dates, the orientation, the GPS block."""
    out: dict[str, object] = {}
    for tag, name in _IFD0_TAGS.items():
        if tag in exif:
            out[name] = _norm(exif[tag])
    out.setdefault("Orientation", 1)
    sub = exif.get_ifd(_EXIF_IFD)
    for tag, name in _EXIF_TAGS.items():
        if tag in sub:
            out[name] = _norm(sub[tag])
    gps = exif.get_ifd(_GPS_IFD)
    if gps:
        out["GPS"] = {int(tag): _norm(value) for tag, value in sorted(gps.items())}
    return out


def _convert_heic(source: Path, partial: Path, sha256: str, quality: int) -> None:
    """Decode a HEIC or HEIF, write it as JPEG to `partial`, read it back and compare the metadata.

    `pi-heif` hands over the pixels already turned by the HEIF's
    rotation, with the EXIF orientation set to 1 to match, so the JPEG
    keeps both and shows as the HEIC did.
    """
    from PIL import Image

    from photoflow.thumbnails import HEIC_SUPPORTED

    data = source.read_bytes()
    if _sha256_bytes(data) != sha256:
        raise _Failed("the library file's bytes changed since the plan; run the export again")
    if not HEIC_SUPPORTED:
        raise _Failed("this build has no HEIC decoder (pi-heif), so it cannot convert to JPEG")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            wanted = carried_metadata(image.getexif())
            size = image.size
            kwargs: dict[str, object] = {"quality": quality}
            if image.info.get("exif"):
                kwargs["exif"] = image.info["exif"]
            if image.info.get("icc_profile"):
                kwargs["icc_profile"] = image.info["icc_profile"]
            rgb = image if image.mode == "RGB" else image.convert("RGB")
            with _open_partial(partial) as out:
                rgb.save(out, format="JPEG", **kwargs)
                out.flush()
                os.fsync(out.fileno())
        with Image.open(partial) as written:
            if written.format != "JPEG" or written.size != size:
                raise _Failed(f"the JPEG read back as {written.format} {written.size}, expected JPEG {size}")
            got = carried_metadata(written.getexif())
    except _Failed:
        raise
    except Exception as exc:  # noqa: BLE001 - any decoder or encoder fault is this file's failure
        raise _Failed(f"could not convert to JPEG: {exc}") from exc
    if got != wanted:
        missing = sorted(key for key in set(wanted) | set(got) if wanted.get(key) != got.get(key))
        raise _Failed(f"the JPEG did not keep {', '.join(missing)} from the HEIC")


def _present(item: PlannedFile, catalog: Catalog) -> str | None:
    """The destination's hash when it already holds the right bytes for this item, else None."""
    dest = item.dest_path
    if not dest.is_file():
        return None
    try:
        digest = calculate_hash(dest)
    except OSError:
        return None
    if item.conversion == CONVERSION_COPY:
        return digest if digest == item.source_sha256 else None
    return digest if digest in catalog.exported_hashes(dest.as_posix(), item.source_sha256) else None


def _export_one(item: PlannedFile, plan: ExportPlan, catalog: Catalog) -> FileResult:
    _check_destination(item.dest_path, plan)
    dest = item.dest_path
    present = _present(item, catalog)
    if present is not None:
        return FileResult(item=item, outcome=OUTCOME_PRESENT, dest_sha256=present)
    replaced = os.path.lexists(dest)
    if replaced and not _ours_or_empty(dest, item.source_sha256, item.conversion, catalog):
        return FileResult(
            item=item,
            outcome=OUTCOME_FAILED,
            error="a file no export wrote from this source now sits at the name; it is kept, plan the export again",
        )
    partial = dest.with_name(dest.name + PARTIAL_SUFFIX)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        source = Path(item.source_path)
        if item.conversion == CONVERSION_HEIC_TO_JPEG:
            _convert_heic(source, partial, item.source_sha256, plan.options.quality)
        else:
            _copy_bytes(source, partial, item.source_sha256)
        digest = calculate_hash(partial)
        if item.conversion == CONVERSION_COPY and digest != item.source_sha256:
            raise _Failed("the copy's bytes differ from the library file's")
        os.replace(partial, dest)
        if calculate_hash(dest) != digest:
            raise _Failed("the file read back with other bytes after it was moved into place")
    except (_Failed, OSError) as exc:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        return FileResult(item=item, outcome=OUTCOME_FAILED, error=str(exc))
    return FileResult(item=item, outcome=OUTCOME_WRITTEN, dest_sha256=digest, replaced=replaced)


def _remove_stale(stale: StaleFile, plan: ExportPlan) -> str:
    """Remove one stale export file when it still holds bytes an export recorded; otherwise keep it."""
    _check_destination(stale.dest_path, plan)
    try:
        if calculate_hash(stale.dest_path) not in stale.hashes:
            return OUTCOME_KEPT
        stale.dest_path.unlink()
    except FileNotFoundError:
        return OUTCOME_REMOVED
    except OSError:
        return OUTCOME_KEPT
    return OUTCOME_REMOVED


def run_export(plan: ExportPlan, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> ExportReport:
    """Write the plan: every chosen file copied or converted, verified, then a manifest per folder.

    One `exports` row for the generation and one `export_files` row per
    file written or found present. A file that fails is reported and the
    rest still run (the generation is then `incomplete`, exit 3); rerunning
    the same plan skips what is already there with the right hash.
    """
    try:
        check_export_root(plan.root, library_root=plan.library_root, staging_root=plan.staging_root)
    except ExportRefused as exc:
        sink.emit("export.refused", {"root": plan.root.as_posix(), "reason": str(exc)})
        raise
    export_id = catalog.start_export(selection=plan.selection.as_dict(), options=plan.options.as_dict(), root=plan.root.as_posix())
    report = ExportReport(export_id=export_id, plan=plan)
    sink.emit("export.started", {"export_id": export_id, "root": plan.root.as_posix(), **plan.selection.as_dict(), **plan.counts()})
    try:
        for item in plan.items:
            if stop_requested():
                break
            result = _export_one(item, plan, catalog)
            report.results.append(result)
            if result.outcome != OUTCOME_FAILED:
                catalog.record_export_file(
                    ExportFileRow(
                        export_id=export_id,
                        file_id=item.file_id,
                        source_path=item.source_path,
                        source_sha256=item.source_sha256,
                        dest_path=item.dest_path.as_posix(),
                        dest_sha256=result.dest_sha256,
                        conversion=item.conversion,
                        capture_date=item.capture_date,
                        came_from=item.came_from,
                        outcome=result.outcome,
                    )
                )
            sink.emit(
                "export.file",
                {
                    "export_id": export_id,
                    "file_id": item.file_id,
                    "source_path": item.source_path,
                    "source_sha256": item.source_sha256,
                    "dest_path": item.dest_path.as_posix(),
                    "dest_sha256": result.dest_sha256,
                    "conversion": item.conversion,
                    "outcome": result.outcome,
                    "replaced": result.replaced,
                    "error": result.error,
                },
            )
            tail = f": {result.error}" if result.error else (" (HEIC to JPEG)" if item.conversion == CONVERSION_HEIC_TO_JPEG and result.outcome == OUTCOME_WRITTEN else "")
            print(f"  {result.outcome:<7} #{item.file_id} {item.relative}{tail}", file=stream)
        for stale in plan.stale:
            if stop_requested():
                break
            outcome = _remove_stale(stale, plan)
            report.removed.append((stale, outcome))
            sink.emit(
                "export.file",
                {"export_id": export_id, "dest_path": stale.dest_path.as_posix(), "outcome": outcome, "stale": True},
            )
            why = "no longer chosen" if outcome == OUTCOME_REMOVED else "no longer chosen, but its bytes are not the ones an export wrote"
            print(f"  {outcome:<7} {stale.relative} ({why})", file=stream)
        written = _write_manifests(report, catalog)
        report.outcome = EXPORT_INCOMPLETE if report.count(OUTCOME_FAILED) else "stopped" if stop_requested() else EXPORT_COMPLETE
        report.message = (
            f"export {export_id}: {report.count(OUTCOME_WRITTEN)} written, {report.count(OUTCOME_PRESENT)} already present, "
            f"{report.count(OUTCOME_FAILED)} failed, {len(plan.excluded)} excluded, "
            f"{sum(1 for _s, o in report.removed if o == OUTCOME_REMOVED)} removed from an earlier export; "
            f"manifest{'s' if len(written) != 1 else ''} in {', '.join(p.parent.as_posix() for p in written) or 'no folder'}"
        )
        print(report.message, file=stream)
        print("The manifest records what PhotoFlow wrote; it does not prove an upload. Upload the folder to Shutterfly yourself.", file=stream)
        catalog.finish_export(export_id, outcome=report.outcome, counts=report.counts())
        sink.emit("export.finished", {"export_id": export_id, "outcome": report.outcome, **report.counts()})
        return report
    except BaseException:
        report.outcome = EXPORT_FAILED
        catalog.finish_export(export_id, outcome=EXPORT_FAILED, counts=report.counts())
        sink.emit("export.finished", {"export_id": export_id, "outcome": EXPORT_FAILED, **report.counts()})
        raise


# ----------------------------------------------------------------------
# The manifest
# ----------------------------------------------------------------------

_CSV_FIELDS = (
    "file_id",
    "source_path",
    "source_sha256",
    "dest_path",
    "dest_sha256",
    "conversion",
    "capture_date",
    "came_from",
    "outcome",
)


def _write_atomic(path: Path, text: str) -> None:
    partial = path.with_name(path.name + PARTIAL_SUFFIX)
    with _open_partial(partial, "w", encoding="utf-8", newline="") as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    os.replace(partial, path)


def _write_manifests(report: ExportReport, catalog: Catalog) -> list[Path]:
    """`manifest.json` and `manifest.csv` in each folder of the plan, this generation's, even when no file went; the JSON paths returned."""
    plan = report.plan
    rows = catalog.export_files(report.export_id)
    failed = [result for result in report.results if result.outcome == OUTCOME_FAILED]
    generated = datetime.now(ZoneInfo(plan.zone)).isoformat(timespec="seconds")
    written: list[Path] = []
    for name, came_from in plan.folders:
        folder = plan.root / name
        files = [row for row in rows if row.came_from == came_from and _inside(Path(row.dest_path), folder)]
        _check_destination(folder / MANIFEST_JSON, plan)
        entries = [
            {
                "file_id": row.file_id,
                "source_path": row.source_path,
                "source_sha256": row.source_sha256,
                "dest_path": Path(row.dest_path).relative_to(plan.root).as_posix() if _inside(Path(row.dest_path), plan.root) else row.dest_path,
                "dest_sha256": row.dest_sha256,
                "conversion": row.conversion,
                "capture_date": row.capture_date,
                "came_from": row.came_from,
                "outcome": row.outcome,
            }
            for row in files
        ]
        document = {
            "notice": MANIFEST_NOTICE,
            "photoflow_version": __version__,
            "export_id": report.export_id,
            "generated_at": generated,
            "folder": name,
            "came_from": came_from,
            "selection": plan.selection.as_dict(),
            "options": plan.options.as_dict(),
            "files": entries,
            "failed": [
                {"file_id": r.item.file_id, "source_path": r.item.source_path, "dest_path": r.item.relative, "error": r.error}
                for r in failed if r.item.folder == name
            ],
            "excluded": [
                {"file_id": e.file_id, "source_path": e.path, "reason": e.reason, "why": e.why}
                for e in plan.excluded if e.folder == name
            ],
        }
        folder.mkdir(parents=True, exist_ok=True)
        _write_atomic(folder / MANIFEST_JSON, json.dumps(document, indent=2, ensure_ascii=False) + "\n")
        buffer = io.StringIO()
        buffer.write(f"# {MANIFEST_NOTICE}\n")
        writer = csv.DictWriter(buffer, fieldnames=_CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        for entry in entries:
            writer.writerow({key: ("" if entry[key] is None else entry[key]) for key in _CSV_FIELDS})
        _write_atomic(folder / MANIFEST_CSV, buffer.getvalue())
        written.append(folder / MANIFEST_JSON)
    return written


# ----------------------------------------------------------------------
# The console's other words
# ----------------------------------------------------------------------


def _size(total: int) -> str:
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if total >= scale:
            return f"{total / scale:.1f} {unit}"
    return f"{total} bytes"


def print_plan(plan: ExportPlan, stream: TextIO, *, files: bool = True) -> None:
    """The plan as the console shows it: what goes where, what is left out and why, the totals."""
    print(f"export plan to {plan.root.as_posix()}", file=stream)
    for name, came_from in plan.folders:
        going = [item for item in plan.items if item.folder == name]
        out = [item for item in plan.excluded if item.folder == name]
        print(f"{name}/ ({came_from}): {len(going)} to export, {len(out)} excluded", file=stream)
        if files:
            for item in going:
                how = " (HEIC to JPEG)" if item.conversion == CONVERSION_HEIC_TO_JPEG else ""
                print(f"  go   #{item.file_id} {item.relative}{how} from {item.source_path}", file=stream)
            for item in out:
                print(f"  out  #{item.file_id} {item.reason}: {item.why} ({item.path})", file=stream)
            for stale in plan.stale:
                if stale.folder == name:
                    print(f"  old  {stale.relative}: an earlier export wrote it and it is no longer chosen; the run removes it", file=stream)
    by_reason = plan.excluded_counts()
    reasons = ", ".join(f"{count} {reason}" for reason, count in by_reason.items()) or "none"
    converted = sum(1 for item in plan.items if item.conversion == CONVERSION_HEIC_TO_JPEG)
    print(
        f"{len(plan.items)} file{'s' if len(plan.items) != 1 else ''} to export ({_size(plan.total_bytes)} of library files, "
        f"{converted} HEIC to JPEG); {len(plan.excluded)} excluded ({reasons})"
        + (f"; {len(plan.stale)} file{'s' if len(plan.stale) != 1 else ''} from an earlier export to remove" if plan.stale else "")
        + ". "
        + ("Nothing has been written." if files else "Writing now."),
        file=stream,
    )


def set_excluded(file_ids: Sequence[int], excluded: bool, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> int:
    """`photoflow export exclude|include --ids`: the owner's per-file flag. Every id is checked before any changes."""
    ids = list(dict.fromkeys(int(i) for i in file_ids))
    if not ids:
        raise ExportError("give the file ids with --ids")
    unknown = [file_id for file_id in ids if catalog.copy_by_id(file_id) is None]
    if unknown:
        raise ExportError(f"no file with id {', '.join(str(i) for i in unknown)}; nothing changed")
    changed = 0
    for file_id in ids:
        copy = catalog.copy_by_id(file_id)
        assert copy is not None
        flipped = catalog.set_export_excluded(file_id, excluded)
        changed += int(flipped)
        sink.emit(
            "export.exclusion",
            {"file_id": file_id, "account": copy.account, "path": copy.path, "excluded": excluded, "changed": flipped},
        )
        word = "left out of exports" if excluded else "back in exports"
        print(f"#{file_id} {word}{'' if flipped else ' (already)'}: {copy.path}", file=stream)
    return changed


def _local(stamp: str | None, zone: ZoneInfo) -> str:
    if not stamp:
        return "-"
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def _describe(selection: dict) -> str:
    parts = []
    if selection.get("albums"):
        parts.append("albums " + ", ".join(str(a) for a in selection["albums"]))
    if selection.get("book_year") is not None:
        parts.append(f"book year {selection['book_year']}")
    if selection.get("date_from") or selection.get("date_to"):
        parts.append(f"{selection.get('date_from') or '...'} to {selection.get('date_to') or '...'}")
    return "; ".join(parts) or "-"


def list_history(catalog: Catalog, stream: TextIO, *, zone: str) -> list:
    """`photoflow export history`: every generation, newest first, its selection, counts, root and outcome."""
    rows = catalog.exports()
    tz = ZoneInfo(zone)
    if not rows:
        print("no exports yet; photoflow export plan --book-year YEAR shows what one would write", file=stream)
        return rows
    for row in rows:
        counts = dict(row.counts)
        print(
            f"export {row.id} {row.outcome}: {_describe(dict(row.selection))}; started {_local(row.started_at, tz)}, "
            f"finished {_local(row.finished_at, tz)}; {counts.get(OUTCOME_WRITTEN, 0)} written, "
            f"{counts.get(OUTCOME_PRESENT, 0)} present, {counts.get(OUTCOME_FAILED, 0)} failed, "
            f"{counts.get('excluded', 0)} excluded; {row.root}",
            file=stream,
        )
    return rows
