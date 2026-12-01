"""Variant recognition: a perceptual hash per file and the groups it finds. No Qt.

Roadmap slice 11, steering spec sections 4.1 ("equivalent content" and
"edited variants", kept apart from exact duplicates) and 4.2 (evaluate
likely image equivalence, group related files for review, show the
differences, suggest which files may be redundant). Exact-byte duplicates
are already grouped by their SHA-256. This module finds the rest of what
the owner's library holds twice: the same picture at another size or
quality, a HEIC and the JPEG exported from it, a Live Photo still and its
export. It finds them without an AI provider, from the thumbnail cache,
and it moves nothing: the groups are evidence for the consolidation slice,
where the owner chooses.

**The hash.** A 64-bit difference hash (dHash) over the grid thumbnail
(`thumbnails.SIZE_GRID`, long edge 256): the entry is decoded by Pillow,
reduced to greyscale and to nine columns by eight rows, and each bit says
whether a pixel is darker than its right-hand neighbour. The arithmetic
after the decode is pure Python; there is no new native dependency. The
hash is a function of the picture, not of the bytes, so a resize, a
re-encode, a format change or a small crop move only a few bits, while a
different picture moves about half of them. The hash is stored in the
catalog (`perceptual_hashes`) keyed by `files.id` and remembering the
`sha256` the thumbnail was made from, so a file whose bytes change is
hashed again and the old hash counts for nothing. A file with no
thumbnail to read (a video, a HEIC with no decoder, bytes Pillow
rejected, a file the thumbnail pass has not reached) is skipped with the
reason, one audit line per file like every other pass.

**The grouping.** Two byte-sets are variants when their hashes are within
`[variants] max_distance` bits (default `DEFAULT_MAX_DISTANCE`) and their
dates agree within the slice 4 tolerance (`[dates] tolerance_seconds`,
the same number `photoflow dates` uses to call two sources agreeing). The
date guard compares the chosen date of each file when that date is a
capture date: from the file's own metadata or the source's asset date
(confidence `high` or `medium`), or the owner's own review answer. A
`low` date is the staged file's modification time, which says nothing
about when the picture was taken, so a file with a `low` date, or with
no date yet, has no date that can agree and joins no group: the hash
alone is never enough (the spec asks for both). Such a file is hashed
and settled all the same, and the next `photoflow dates` or review
answer that gives it a capture date marks it pending again through the
catalog, so it is judged then. A variant group is a connected set of
such pairs. A group never splits an exact-duplicate group:
every copy of one set of bytes is one member, keyed by `sha256`. Each
member carries the evidence (its Hamming distance to the keeper, pixel
size, format, byte size), and the group names a suggested keeper: the
most pixels, then the original format over an export (HEIC, DNG, TIFF
before PNG before JPEG), then the earliest row. A suggestion only; nothing
here or anywhere in this slice acts on it.

The grouping is incremental. A hash row is `pending` when it is new or
changed, and a pass starts from the pending rows and the groups that lost
a member, follows every match (an in-memory index of every hash, four
16-bit chunks, so a neighbour within six bits shares a chunk within one
bit of one of the query's: `HashIndex`) and every existing group it
reaches, and recomputes that closure from the current hashes alone, so a
group whose connecting member changed or left is judged afresh rather
than kept by its old links. Only the groups in the closure are rewritten,
in one transaction. A hundred thousand rows group in seconds on the first
pass and a handful of new files in a fraction of one after it.

Two entry points. `run_variants` is the pass `photoflow variants` and
`sync` (last step, after thumbnails) run: one source's files hashed, then
every pending hash of every source grouped, one `variants.item` audit line
per file, one `variants.group` line per group written or dissolved, one
run row of kind `variants`. `group_hashes` is the grouping alone, over
plain rows, which is what the tests measure at a hundred thousand rows.
"""

from __future__ import annotations

import contextlib
import io
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_VARIANTS,
    RUN_STOPPED,
    Catalog,
    CopyRecord,
    PerceptualHashRow,
    VariantGroupRow,
    VariantMemberRow,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import DEFAULT_TOLERANCE
from photoflow.pool import SERIAL, Pool, SerialPool
from photoflow.stop import stop_requested
from photoflow.thumbnails import (
    LOOKUP_PLACEHOLDER,
    LOOKUP_READY,
    SIZE_GRID,
    VIDEO_SUFFIXES,
    ThumbnailCache,
    thumbnails_root_for,
)

__all__ = [
    "DEFAULT_MAX_DISTANCE",
    "FORMAT_RANK",
    "HASH_BITS",
    "MAX_DISTANCE_LIMIT",
    "OUTCOME_HASHED",
    "OUTCOME_PRESENT",
    "OUTCOME_SKIPPED",
    "SKIP_NO_THUMBNAIL",
    "SKIP_READ_FAILED",
    "SKIP_THUMBNAIL_UNREADABLE",
    "SKIP_UNREADABLE",
    "SKIP_UNSUPPORTED",
    "SKIP_VIDEO",
    "TRUSTED_CONFIDENCES",
    "VARIANTS_SCOPE",
    "HASH_BATCH",
    "GroupChange",
    "Grouping",
    "HashIndex",
    "VariantsReport",
    "dates_agree",
    "dhash",
    "format_label",
    "group_hashes",
    "hamming",
    "hash_page",
    "image_dimensions",
    "max_distance_for",
    "next_pending",
    "pending",
    "regroup",
    "run_variants",
    "suggest_keeper",
    "summary_line",
]

HASH_BITS = 64
#: Bits of difference two hashes may show and still be one picture.
#: Six of sixty-four is the usual dHash threshold: a resize or a re-encode
#: moves none to three, a small crop up to six, a different picture about
#: thirty. `[variants] max_distance` overrides it.
DEFAULT_MAX_DISTANCE = 6
#: The largest distance the config accepts. Past a quarter of the bits the
#: index degenerates into comparing everything with everything, and the
#: groups would be guesses.
MAX_DISTANCE_LIMIT = 16

#: The `runs.period` text for a variants pass.
VARIANTS_SCOPE = "every hashed file"

#: How many hashes the pass writes per transaction. One commit per file is
#: an fsync per file, minutes over a large library; one commit per batch
#: keeps an interrupted pass from losing more than this many.
HASH_BATCH = 500

#: What one item came to. `hashed` is a hash computed and stored (new or
#: changed bytes); `present` a row already made from these bytes (the
#: resume path); `skipped` nothing stored, with the reason.
OUTCOME_HASHED = "hashed"
OUTCOME_PRESENT = "present"
OUTCOME_SKIPPED = "skipped"
SKIP_VIDEO = "video"
SKIP_UNSUPPORTED = "unsupported"
SKIP_UNREADABLE = "unreadable"
SKIP_NO_THUMBNAIL = "no_thumbnail"
SKIP_THUMBNAIL_UNREADABLE = "thumbnail_unreadable"
SKIP_READ_FAILED = "read_failed"
#: Skips the next pass can improve on (the thumbnail pass has not reached
#: the file, or the entry could not be read this time). The others are
#: settled until the bytes change.
RETRY_SKIPS = frozenset({SKIP_NO_THUMBNAIL, SKIP_READ_FAILED, SKIP_THUMBNAIL_UNREADABLE})

#: Date confidences whose chosen date is a capture time the guard can
#: compare (`photoflow.metadata` vocabulary), and the placement reasons
#: that carry the owner's own answer to a review (`photoflow.place`),
#: which is a capture date the owner vouched for. `low` is a file date.
TRUSTED_CONFIDENCES = frozenset({"high", "medium", "review_set", "review_accepted"})

#: The original format over an export: lower ranks first. A HEIC, a raw
#: or a TIFF is what the camera wrote; a PNG is lossless; a JPEG is the
#: usual export. Unknown suffixes rank last.
FORMAT_RANK: Mapping[str, int] = {
    "HEIC": 0,
    "HEIF": 0,
    "HIF": 0,
    "AVIF": 0,
    "DNG": 0,
    "TIFF": 0,
    "RAW": 0,
    "PNG": 1,
    "JPEG": 2,
    "WEBP": 3,
    "GIF": 4,
    "BMP": 4,
}
_FORMAT_LABELS = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".jpe": "JPEG",
    ".tif": "TIFF",
    ".tiff": "TIFF",
}

#: Four chunks of sixteen bits. Two hashes within `d` bits differ in at
#: most `d // 4` bits of some chunk (pigeonhole), so a query probes each
#: of its chunks and every value within that radius of it.
_CHUNKS = 4
_CHUNK_BITS = HASH_BITS // _CHUNKS
_CHUNK_MASK = (1 << _CHUNK_BITS) - 1


# ----------------------------------------------------------------------
# The hash
# ----------------------------------------------------------------------


def dhash(jpeg: bytes) -> int:
    """The 64-bit difference hash of one picture's bytes (the grid thumbnail). Pure.

    Greyscale, nine by eight, then one bit per pair of horizontal
    neighbours: set when the left pixel is darker than the right. Rows
    run top to bottom and the first bit is the most significant. Raises
    `ValueError` when Pillow cannot read the bytes.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(jpeg)) as image:
            image.load()
            small = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = small.tobytes()
    except (UnidentifiedImageError, OSError, ValueError, TypeError, SyntaxError, EOFError) as exc:
        raise ValueError(f"{type(exc).__name__}: {exc}") from exc
    bits = 0
    for row in range(8):
        base = row * 9
        for column in range(8):
            bits = (bits << 1) | (1 if pixels[base + column] < pixels[base + column + 1] else 0)
    return bits


def hamming(a: int, b: int) -> int:
    """How many of the 64 bits differ."""
    return (a ^ b).bit_count()


def image_dimensions(path: str | Path) -> tuple[int, int] | None:
    """`(width, height)` of the original from its header, or None when it cannot be read.

    Pillow reads the header only (`open` is lazy) so this costs a few
    kilobytes per file. A missing file, a video, a HEIC with no decoder:
    None, and the evidence says "unknown".
    """
    try:
        from PIL import Image

        with Image.open(Path(path)) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 - any failure is "unknown"
        return None
    return (int(width), int(height))


def format_label(path: str) -> str:
    """`HEIC`, `JPEG`, `PNG`, ... from the file's suffix; the suffix upper-cased when unknown."""
    dot = path.rfind(".")
    if dot < 0:
        return ""
    suffix = path[dot:].lower()
    return _FORMAT_LABELS.get(suffix, suffix[1:].upper())


def max_distance_for(config) -> int:
    """`[variants] max_distance`, or the documented default."""
    table = getattr(config, "variants", None)
    value = getattr(table, "max_distance", None)
    return DEFAULT_MAX_DISTANCE if value is None else int(value)


# ----------------------------------------------------------------------
# The index
# ----------------------------------------------------------------------


class HashIndex:
    """Every hash keyed by its four 16-bit chunks, for near-neighbour queries within a distance.

    `near(value, d)` returns every stored key whose hash is within `d`
    bits, with the distance. Exact: the chunk probes find every candidate
    within `d` (a hash within `d` of the query differs by at most `d // 4`
    bits in at least one chunk) and each candidate is verified by the
    full distance.
    """

    def __init__(self) -> None:
        self._buckets: list[dict[int, list[tuple[str, int]]]] = [{} for _ in range(_CHUNKS)]
        self._hashes: dict[str, int] = {}
        self._probes: dict[int, tuple[int, ...]] = {}

    def __len__(self) -> int:
        return len(self._hashes)

    def __contains__(self, key: str) -> bool:
        return key in self._hashes

    def hash_of(self, key: str) -> int:
        return self._hashes[key]

    def add(self, key: str, value: int) -> None:
        value &= (1 << HASH_BITS) - 1
        self._hashes[key] = value
        for chunk in range(_CHUNKS):
            part = (value >> (chunk * _CHUNK_BITS)) & _CHUNK_MASK
            self._buckets[chunk].setdefault(part, []).append((key, value))

    def near(self, value: int, max_distance: int) -> list[tuple[str, int]]:
        """`(key, distance)` for every stored hash within `max_distance` of `value`, nearest first."""
        value &= (1 << HASH_BITS) - 1
        flips = self._flips(max_distance // _CHUNKS)
        found: dict[str, int] = {}
        for chunk in range(_CHUNKS):
            get = self._buckets[chunk].get
            part = (value >> (chunk * _CHUNK_BITS)) & _CHUNK_MASK
            for flip in flips:
                entries = get(part ^ flip)
                if entries:
                    for key, stored in entries:
                        distance = (stored ^ value).bit_count()
                        if distance <= max_distance:
                            found[key] = distance
        return sorted(found.items(), key=lambda item: (item[1], item[0]))

    def _flips(self, radius: int) -> tuple[int, ...]:
        """Every XOR mask of at most `radius` bits within one chunk (0 first)."""
        cached = self._probes.get(radius)
        if cached is not None:
            return cached
        masks = [0]
        for count in range(1, radius + 1):
            for bits in combinations(range(_CHUNK_BITS), count):
                mask = 0
                for bit in bits:
                    mask |= 1 << bit
                masks.append(mask)
        self._probes[radius] = tuple(masks)
        return self._probes[radius]


# ----------------------------------------------------------------------
# The guard and the keeper
# ----------------------------------------------------------------------


def trusted_moment(row: PerceptualHashRow) -> datetime | None:
    """The row's chosen date, when it is a capture date the guard can compare.

    An instant keeps its offset; a wall clock without one is returned
    naive, as the camera showed it (`place.year_month` reads it the same
    way).
    """
    if row.chosen is None or row.confidence not in TRUSTED_CONFIDENCES:
        return None
    try:
        return datetime.fromisoformat(row.chosen)
    except ValueError:
        return None


def dates_agree(a: PerceptualHashRow, b: PerceptualHashRow, tolerance: timedelta, zone=None) -> bool:
    """True only when both rows carry a trusted capture date and the two are within `tolerance`.

    A row with no date, or a `low` one (a file date), has nothing that
    can agree, so the pair is refused whatever the hashes say. Two wall
    clocks compare as written and two instants as instants. A wall clock
    against an instant is read in `zone` (the configured `[period]
    timezone`); with no zone the two cannot be compared and are refused.
    """
    first = trusted_moment(a)
    second = trusted_moment(b)
    if first is None or second is None:
        return False
    if (first.tzinfo is None) != (second.tzinfo is None):
        if zone is None:
            return False
        first = first if first.tzinfo is not None else first.replace(tzinfo=zone)
        second = second if second.tzinfo is not None else second.replace(tzinfo=zone)
    return abs(first - second) <= tolerance


def suggest_keeper(members: Sequence[VariantMemberRow]) -> VariantMemberRow:
    """The member to keep, as a suggestion: most pixels, then the original format, then the earliest row."""
    if not members:
        raise ValueError("a group needs at least one member")
    return min(members, key=lambda m: (-m.pixels, FORMAT_RANK.get(m.format, len(FORMAT_RANK)), m.file_id))


# ----------------------------------------------------------------------
# The grouping
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class GroupChange:
    """One group a grouping pass writes or dissolves.

    `group_id` is None for a new group. `members` is empty for a dissolved
    one. `previous` are the member byte-sets the group had before.
    """

    group_id: int | None
    keeper: VariantMemberRow | None
    members: tuple[VariantMemberRow, ...]
    previous: tuple[str, ...] = ()

    @property
    def dissolved(self) -> bool:
        return not self.members


@dataclass
class Grouping:
    """What one grouping pass decided: the changes to write and the rows it settled."""

    changes: list[GroupChange] = field(default_factory=list)
    settled: list[int] = field(default_factory=list)
    #: How many pending byte-sets were looked at and how many candidates
    #: the index returned for them, for the audit line.
    pending: int = 0
    candidates: int = 0
    #: Pairs the index found within the distance but the date guard
    #: refused: dates apart, or a side with no capture date to compare.
    refused: int = 0

    @property
    def written(self) -> list[GroupChange]:
        return [change for change in self.changes if not change.dissolved]

    @property
    def dissolved(self) -> list[GroupChange]:
        return [change for change in self.changes if change.dissolved]


class GroupingStopped(Exception):
    """A stop request ended `group_hashes` before it had a grouping to return.

    The function is pure, so abandoning it writes nothing: the pending rows
    stay pending and the next run groups them.
    """


def group_hashes(
    rows: Sequence[PerceptualHashRow],
    existing: Sequence[VariantGroupRow],
    *,
    max_distance: int = DEFAULT_MAX_DISTANCE,
    tolerance: timedelta = DEFAULT_TOLERANCE,
    zone=None,
    only_pending: bool = True,
) -> Grouping:
    """Regroup every byte-set the pending rows reach, keeping the groups they do not. Pure.

    `rows` are every current hash row (one per file; copies of one set of
    bytes collapse to the lowest id). `existing` are the groups already
    recorded. The closure starts at the pending byte-sets and at the
    survivors of any group that lost a member, and follows every match
    (within `max_distance`, dates agreeing) and every existing group a
    reached byte-set belongs to. The closure is then grouped from scratch
    by its matches alone (a byte-set without a capture date matches
    nothing, so it never joins or bridges a group). A component of two
    or more keeps the oldest group id its members had, the other ids
    dissolve; a byte-set left alone leaves its group, and a group left
    with one member dissolves. With `only_pending` False every row is
    pending (a rebuild).
    """
    by_sha: dict[str, PerceptualHashRow] = {}
    pending: set[str] = set()
    for row in rows:
        first = by_sha.get(row.sha256)
        if first is None or row.file_id < first.file_id:
            by_sha[row.sha256] = row
        if row.pending or not only_pending:
            pending.add(row.sha256)

    index = HashIndex()
    for sha256, row in by_sha.items():
        index.add(sha256, row.phash)

    grouping = Grouping(pending=len(pending))
    neighbours_cache: dict[str, list[tuple[str, int]]] = {}

    def neighbours(sha256: str) -> list[tuple[str, int]]:
        """Every other byte-set within the distance whose date agrees, nearest first."""
        cached = neighbours_cache.get(sha256)
        if cached is not None:
            return cached
        row = by_sha[sha256]
        found: list[tuple[str, int]] = []
        for other, distance in index.near(row.phash, max_distance):
            if other == sha256:
                continue
            if sha256 in pending:
                grouping.candidates += 1
            if not dates_agree(row, by_sha[other], tolerance, zone):
                if sha256 in pending:
                    grouping.refused += 1
                continue
            found.append((other, distance))
        neighbours_cache[sha256] = found
        return found

    # The groups as they stand: which byte-sets survive in each.
    group_of: dict[str, int] = {}
    survivors: dict[int, list[str]] = {}
    previous: dict[int, tuple[str, ...]] = {}
    seeds: set[str] = set(pending)
    for group in existing:
        previous[group.id] = tuple(member.sha256 for member in group.members)
        kept = [member.sha256 for member in group.members if member.sha256 in by_sha]
        survivors[group.id] = kept
        for sha256 in kept:
            group_of[sha256] = group.id
        if len(kept) != len(group.members):
            seeds.update(kept)

    # The closure: every byte-set a seed reaches through a match or a group.
    affected: set[str] = set()
    queue = sorted(seeds, key=lambda key: by_sha[key].file_id)
    while queue:
        if stop_requested():
            raise GroupingStopped
        sha256 = queue.pop()
        if sha256 in affected:
            continue
        affected.add(sha256)
        for other, _distance in neighbours(sha256):
            if other not in affected:
                queue.append(other)
        group_id = group_of.get(sha256)
        if group_id is not None:
            queue.extend(member for member in survivors[group_id] if member not in affected)

    # The closure grouped afresh from the current hashes.
    parent: dict[str, str] = {sha256: sha256 for sha256 in affected}

    def find(key: str) -> str:
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != root:
            parent[key], key = root, parent[key]
        return root

    def attach(key: str, to: str) -> None:
        parent[find(key)] = find(to)

    by_id = lambda key: by_sha[key].file_id  # noqa: E731 - a sort key
    for sha256 in sorted(affected, key=by_id):
        if stop_requested():
            raise GroupingStopped
        for other, _distance in neighbours(sha256):
            attach(other, sha256)

    components: dict[str, list[str]] = {}
    for sha256 in affected:
        components.setdefault(find(sha256), []).append(sha256)
    involved = {group_of[sha256] for sha256 in affected if sha256 in group_of}
    involved.update(group_id for group_id, kept in survivors.items() if len(kept) < 2)
    kept_ids: set[int] = set()
    for members in sorted(components.values(), key=lambda keys: min(by_id(key) for key in keys)):
        if len(members) < 2:
            continue
        ids = sorted({group_of[sha256] for sha256 in members if sha256 in group_of} - kept_ids)
        keep_id = ids[0] if ids else None
        if keep_id is not None:
            kept_ids.add(keep_id)
        member_rows = [_member_of(by_sha[sha256], 0) for sha256 in members]
        keeper = suggest_keeper(member_rows)
        keeper_hash = by_sha[keeper.sha256].phash
        member_rows = sorted(
            (
                _member_of(by_sha[member.sha256], hamming(by_sha[member.sha256].phash, keeper_hash))
                for member in member_rows
            ),
            key=lambda m: (m.sha256 != keeper.sha256, m.distance, m.file_id),
        )
        keeper = next(m for m in member_rows if m.sha256 == keeper.sha256)
        grouping.changes.append(
            GroupChange(
                group_id=keep_id,
                keeper=keeper,
                members=tuple(member_rows),
                previous=previous.get(keep_id, ()) if keep_id is not None else (),
            )
        )
    for group_id in sorted(involved - kept_ids):
        grouping.changes.append(GroupChange(group_id=group_id, keeper=None, members=(), previous=previous[group_id]))

    grouping.settled = sorted(row.file_id for row in rows if row.sha256 in pending)
    return grouping


def _member_of(row: PerceptualHashRow, distance: int) -> VariantMemberRow:
    return VariantMemberRow(
        sha256=row.sha256,
        group_id=0,
        file_id=row.file_id,
        distance=distance,
        width=row.width,
        height=row.height,
        format=format_label(row.path),
        byte_size=row.byte_size,
    )


# ----------------------------------------------------------------------
# The pass
# ----------------------------------------------------------------------


@dataclass
class VariantsReport:
    """The numeric outcome of one `photoflow variants` pass, as the run row carries it."""

    status: RunStatus
    account: str = ""
    files: int = 0
    hashed: int = 0
    present: int = 0
    skipped: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    #: The grouping that closed the pass: pending byte-sets grouped, groups
    #: written (new or rewritten), groups dissolved, groups in the catalog
    #: after it.
    grouped: int = 0
    groups_written: int = 0
    groups_dissolved: int = 0
    groups: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "files": self.files,
            "hashed": self.hashed,
            "present": self.present,
            "skipped": self.skipped,
            "skipped_by_reason": dict(self.skipped_by_reason),
            "grouped": self.grouped,
            "groups_written": self.groups_written,
            "groups_dissolved": self.groups_dissolved,
            "groups": self.groups,
        }


def run_variants(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
) -> VariantsReport:
    """The pass over one source, then the grouping over every pending hash. One run row.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI it is called from; `source`, the thumbnails root,
    `[variants] max_distance`, `[dates] tolerance_seconds` and `[period]
    timezone` are read. Resumable: a file whose hash was made from its
    current bytes is one dictionary lookup. The run row is opened before
    the walk and closed from the outcome, or as interrupted or failed if
    the process escapes, the contract the other passes keep.
    """
    account = config.source(account_name)
    cache = ThumbnailCache(thumbnails_root_for(config))
    max_distance = max_distance_for(config)
    tolerance = getattr(getattr(config, "dates", None), "tolerance", DEFAULT_TOLERANCE)
    run_id = catalog.start_run(account=account.name, period=VARIANTS_SCOPE, kind=RUN_KIND_VARIANTS)
    sink.emit(
        "variants.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "thumbnails_root": str(cache.root),
            "max_distance": max_distance,
            "tolerance_seconds": int(tolerance.total_seconds()),
            "run_row": run_id,
        },
    )
    try:
        report = VariantsReport(status=RunStatus.OK, account=account.name)
        catalog.drop_stale_perceptual_hashes()
        known = {row.file_id: row for row in catalog.perceptual_hash_rows()}
        batch: list[tuple[int, str, int, int | None, int | None]] = []
        stopped = False
        for copy in catalog.copies_for_account(account.name):
            if copy.id is None:
                continue
            if stop_requested():
                # Between files: the hashes made so far are written below and
                # the rest wait for the next run (a hashed row is `present`).
                stopped = True
                break
            existing = known.get(copy.id)
            if existing is not None and existing.sha256 == copy.sha256:
                report.files += 1
                report.present += 1
                _emit_item(sink, copy, OUTCOME_PRESENT, phash=existing.phash)
                continue
            row, _reason = _hash_copy(cache, copy, sink=sink, report=report)
            if row is not None:
                batch.append(row)
                if len(batch) >= HASH_BATCH:
                    catalog.record_perceptual_hashes(batch)
                    batch = []
        if batch:
            catalog.record_perceptual_hashes(batch)

        if not stopped:
            stopped = not regroup(config, catalog=catalog, sink=sink, report=report)
        report.groups = len(catalog.variant_member_counts())
        retry = sum(count for reason, count in report.skipped_by_reason.items() if reason in RETRY_SKIPS)
        if retry:
            report.status = RunStatus.INCOMPLETE
            report.message = (
                f"{retry} file(s) have no thumbnail to hash yet. "
                f"Run: photoflow thumbnails --account {account.name}, then photoflow variants"
            )
        if stopped:
            report.status = RunStatus.STOPPED
            report.message = "Stopped after the current photo. Run it again to continue."
        return _finish(sink, report, stream, catalog, run_id)
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


def _hash_copy(
    cache: ThumbnailCache, copy: CopyRecord, *, sink: AuditSink, report: VariantsReport
) -> tuple[tuple[int, str, int, int | None, int | None] | None, str]:
    """Hash one file not yet hashed, with its audit line. `(row to record or None, skip reason or "")`.

    The one definition of the per-file work, for the pass over a source and
    for the background preparation's pages (which run `_hash_one` on a pool
    and `_record_hash` here).
    """
    return _record_hash(copy, _hash_one(cache, copy), sink=sink, report=report)


def _record_hash(
    copy: CopyRecord,
    hashed: tuple[str, str, str, int | None, tuple[int, int] | None],
    *,
    sink: AuditSink,
    report: VariantsReport,
) -> tuple[tuple[int, str, int, int | None, int | None] | None, str]:
    """Count and audit what `_hash_one` found. The owner thread's half."""
    assert copy.id is not None
    report.files += 1
    outcome, reason, message, phash, size = hashed
    if outcome == OUTCOME_HASHED:
        assert phash is not None
        width, height = size if size is not None else (None, None)
        report.hashed += 1
        _emit_item(sink, copy, outcome, phash=phash, width=width, height=height)
        return (copy.id, copy.sha256, phash, width, height), ""
    report.skipped += 1
    report.skipped_by_reason[reason] = report.skipped_by_reason.get(reason, 0) + 1
    _emit_item(sink, copy, outcome, reason=reason, message=message)
    return None, reason


def regroup(config, *, catalog: Catalog, sink: AuditSink, report: VariantsReport) -> bool:
    """Group every pending hash and write the groups. False when a stop request ended it before anything was written.

    Global by nature (a transitive closure over every hash), so it is one
    step on one thread after the hashing, whoever did the hashing.
    """
    max_distance = max_distance_for(config)
    tolerance = getattr(getattr(config, "dates", None), "tolerance", DEFAULT_TOLERANCE)
    zone = _zone(getattr(getattr(config, "period", None), "timezone", None))
    rows = catalog.perceptual_hash_rows()
    try:
        grouping = group_hashes(rows, catalog.variant_groups(), max_distance=max_distance, tolerance=tolerance, zone=zone)
    except GroupingStopped:
        # The grouping is pure and nothing was written: the rows stay
        # pending and the next run groups them.
        return False
    _apply(catalog, sink, grouping, max_distance)
    report.grouped += grouping.pending
    report.groups_written += len(grouping.written)
    report.groups_dissolved += len(grouping.dissolved)
    return True


# ----------------------------------------------------------------------
# The background preparation's side the documented contract
# ----------------------------------------------------------------------


def pending(config, catalog: Catalog, accounts: Sequence[str]) -> int:
    """How many pictures of these sources have no hash made from their current bytes. A video is never hashed."""
    return catalog.pending_count("variants", accounts, skip_suffixes=VIDEO_SUFFIXES)


def next_pending(config, catalog: Catalog, accounts: Sequence[str], *, before_id: int | None, limit: int) -> list[CopyRecord]:
    """The next page of the files `pending` counts, newest first below `before_id`."""
    return catalog.pending_page("variants", accounts, before_id=before_id, limit=limit, skip_suffixes=VIDEO_SUFFIXES)


def hash_page(
    config,
    copies: Iterable[CopyRecord],
    *,
    catalog: Catalog,
    sink: AuditSink,
    report: VariantsReport,
    pool: Pool | SerialPool = SERIAL,
) -> tuple[list[int], list[int], bool]:
    """Hash these files and record the hashes in one transaction. `(settled without a hash, to try again later, stopped)`.

    A file whose thumbnail is a placeholder has nothing to hash and is
    settled until its bytes change; one with no thumbnail yet is tried
    again once the thumbnail pass has reached it. With a `pool`, its threads
    read each thumbnail, hash it and read the original's header; this thread
    counts, audits and records what comes back, in the order given. The
    grouping that follows is global and stays on one thread (`regroup`).
    """
    cache = ThumbnailCache(thumbnails_root_for(config))
    batch: list[tuple[int, str, int, int | None, int | None]] = []
    settled: list[int] = []
    retry: list[int] = []
    stopped = False

    def handed_over() -> Iterable[CopyRecord]:
        nonlocal stopped
        for copy in copies:
            if copy.id is None:
                continue
            if stop_requested():
                stopped = True
                return
            yield copy

    with contextlib.closing(pool.map_ordered(lambda copy: _hash_one(cache, copy), handed_over())) as hashed:
        for copy, found in hashed:
            assert copy.id is not None
            row, reason = _record_hash(copy, found, sink=sink, report=report)
            if row is not None:
                batch.append(row)
            elif reason in RETRY_SKIPS:
                retry.append(copy.id)
            else:
                settled.append(copy.id)
    if batch:
        catalog.record_perceptual_hashes(batch)
    return settled, retry, stopped


def _hash_one(
    cache: ThumbnailCache, copy: CopyRecord
) -> tuple[str, str, str, int | None, tuple[int, int] | None]:
    """Hash one file's grid thumbnail. `(outcome, reason, message, hash, dimensions)`."""
    assert copy.id is not None
    lookup = cache.lookup(copy.id, copy.sha256, SIZE_GRID)
    if lookup.status == LOOKUP_PLACEHOLDER:
        reason = lookup.reason or SKIP_UNREADABLE
        return OUTCOME_SKIPPED, reason, f"the thumbnail cache holds a {reason} placeholder", None, None
    if lookup.status != LOOKUP_READY or lookup.path is None:
        return OUTCOME_SKIPPED, SKIP_NO_THUMBNAIL, "no grid thumbnail yet; run photoflow thumbnails", None, None
    try:
        data = lookup.path.read_bytes()
    except OSError as exc:
        return OUTCOME_SKIPPED, SKIP_READ_FAILED, f"{type(exc).__name__}: {exc}", None, None
    try:
        value = dhash(data)
    except ValueError as exc:
        return OUTCOME_SKIPPED, SKIP_THUMBNAIL_UNREADABLE, str(exc), None, None
    return OUTCOME_HASHED, "", "", value, image_dimensions(copy.path)


def _apply(catalog: Catalog, sink: AuditSink, grouping: Grouping, max_distance: int) -> None:
    """Write the grouping in one transaction, then one audit line per group changed."""
    to_write = [
        (change.group_id, change.keeper.sha256, change.keeper.file_id, max_distance, change.members)
        for change in grouping.written
        if change.keeper is not None
    ]
    ids = catalog.replace_variant_groups(
        dissolved=[change.group_id for change in grouping.dissolved if change.group_id is not None],
        groups=to_write,
        settled=grouping.settled,
    )
    for change, group_id in zip(grouping.written, ids, strict=True):
        assert change.keeper is not None
        sink.emit(
            "variants.group",
            {
                "group_id": group_id,
                "action": "created" if change.group_id is None else "updated",
                "keeper_file_id": change.keeper.file_id,
                "members": [member.file_id for member in change.members],
                "distances": [member.distance for member in change.members],
                "max_distance": max_distance,
            },
        )
    for change in grouping.dissolved:
        sink.emit(
            "variants.group",
            {
                "group_id": change.group_id,
                "action": "dissolved",
                "keeper_file_id": None,
                "members": [],
                "distances": [],
                "max_distance": max_distance,
            },
        )


def _emit_item(
    sink: AuditSink,
    copy: CopyRecord,
    outcome: str,
    *,
    reason: str = "",
    message: str = "",
    phash: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> None:
    sink.emit(
        "variants.item",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "sha256": copy.sha256,
            "outcome": outcome,
            "reason": reason,
            "message": message,
            "phash": f"{phash:016x}" if phash is not None else "",
            "width": width,
            "height": height,
        },
    )


def _finish(
    sink: AuditSink,
    report: VariantsReport,
    stream: TextIO,
    catalog: Catalog,
    run_id: int,
) -> VariantsReport:
    status = RUN_STOPPED if report.status is RunStatus.STOPPED else RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE
    catalog.finish_run(run_id, status=status, counts=report.counts())
    sink.emit(
        "variants.finished",
        {
            "account": report.account,
            "status": report.status,
            "exit_code": int(report.exit_code),
            **report.counts(),
        },
    )
    print(summary_line(report), file=stream)
    return report


def summary_line(report: VariantsReport) -> str:
    skipped = ""
    if report.skipped_by_reason:
        skipped = " (" + ", ".join(f"{reason} {count}" for reason, count in sorted(report.skipped_by_reason.items())) + ")"
    line = (
        f"variants {report.account}: {report.status}; {report.files} file(s), "
        f"{report.hashed} hashed, {report.present} present, {report.skipped} skipped{skipped}; "
        f"{report.grouped} grouped, {report.groups_written} group(s) written, "
        f"{report.groups_dissolved} dissolved, {report.groups} variant group(s) in the catalog"
    )
    if report.message:
        line += f". {report.message}"
    return line


def _zone(name: str | None):
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        return None
