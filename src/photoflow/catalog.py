'The SQLite catalog: every physical file photoflow has staged, by source,'

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from photoflow.metadata import AMBIGUOUS_ZONE_NOTE

__all__ = [
    "SCHEMA_VERSION",
    "LayoutChangeRow",
    "LIBRARY_SOURCE",
    "PLACEMENT_REASON_ADOPTED",
    "RUN_KIND_LIBRARY",
    "LibraryFile",
    "LibraryMismatch",
    "BUSY_TIMEOUT_SECONDS",
    "PREPARE_ACCOUNT",
    "JOURNAL_ROLLBACK",
    "JOURNAL_WAL",
    "checkpoint_file",
    "wal_is_safe",
    "RUN_COMPLETE",
    "RUN_INCOMPLETE",
    "run_was_interrupted",
    "RUN_FAILED",
    "RUN_KIND_ALBUMS",
    "RUN_KIND_COMPARE",
    "RUN_KIND_COVERAGE",
    "IcloudHashRow",
    "ExportFileRow",
    "ExportRow",
    "RUN_KIND_INDEX",
    "RUN_KIND_BATCH",
    "RUN_KIND_CLASSIFY",
    "RUN_KIND_DATES",
    "RUN_KIND_DOWNLOAD",
    "RUN_KIND_LOCAL",
    "RUN_KIND_PLACE",
    "RUN_KIND_SYNC",
    "RUN_TRIGGERS",
    "RUN_TRIGGER_MANUAL",
    "RUN_TRIGGER_SCHEDULED",
    "RUN_KIND_THUMBNAILS",
    "RUN_KIND_VARIANTS",
    "RUN_KIND_VERIFY",
    "RUN_NEEDS_SIGN_IN",
    "SYNC_ACCOUNT",
    "PLACEMENT_COPIED",
    "PLACEMENT_DONE",
    "PLACEMENT_INTENT",
    "PLACEMENT_OPEN_STATES",
    "PLACEMENT_RECORDED",
    "PLACEMENT_ROLLED_BACK",
    "PLACEMENT_REASON_RESTORED",
    "PLACEMENT_REASON_SET_ASIDE",
    "CONSOLIDATION_GONE",
    "REMOVAL_REMOVED",
    "REMOVAL_RESTORED",
    "REMOVAL_GONE",
    "REMOVAL_DELETED",
    "RemovalRow",
    "RemovalMemberRow",
    "CONSOLIDATION_RESTORED",
    "CONSOLIDATION_SET_ASIDE",
    "Catalog",
    "CatalogConflict",
    "CopyRecord",
    "DateRow",
    "DateTotals",
    "DuplicateRow",
    "InventoryRow",
    "InventoryTotals",
    "LocalEntry",
    "LocalTotals",
    "PlacementRow",
    "PlacementTotals",
    "ReviewRow",
    "RunRecord",
    "StorageTotals",
    "ALBUM_KIND_BOOK_YEAR",
    "ALBUM_KIND_USER",
    "ALBUM_KINDS",
    "AlbumRow",
    "AI_PAYLOAD_KINDS",
    "FACE_LINK_APPROVED",
    "FACE_LINK_SUGGESTED",
    "PERSON_APPROVED",
    "PERSON_SUGGESTED",
    "RUN_KIND_FACES",
    "FaceRow",
    "FaceScanRow",
    "NewFace",
    "PeopleCounts",
    "PersonRow",
    "REMOVAL_ALL",
    "REMOVAL_PERSON",
    "FaceCardRow",
    "FaceDismissalRow",
    "FaceLeadRow",
    "FaceMatchState",
    "FaceRemovalRow",
    "FacesChange",
    "NamedPersonRow",
    "PeopleConflict",
    "PeopleTotals",
    "PeopleUndoRow",
    "PersonPhotoRow",
    "AiCaptionRow",
    "AiEmbeddingRow",
    "COMPARISON_TARGET_EVENT",
    "COMPARISON_TARGET_FILE",
    "COMPARISON_TARGET_KINDS",
    "RESULT_ANSWERED",
    "RESULT_FAILED",
    "RESULT_OUTCOMES",
    "RESULT_REFUSED",
    "RESULT_SKIPPED",
    "ComparisonResultRow",
    "ComparisonRow",
    "AiIndexCounts",
    "AiAuthorizationRow",
    "AiProfileRow",
    "AiValidationRow",
    "BrowserRow",
    "ClassificationRow",
    "ConsolidationMemberRow",
    "ConsolidationRow",
    "SetAsideTotals",
    "VerifyResultRow",
    "PerceptualHashRow",
    "VariantGroupRow",
    "VariantMemberRow",
    "calculate_hash",
    "move_with_verify",
]

SCHEMA_VERSION = 29

#: The reserved source name the library scan files hand-placed photos under
#: (`files.account`, `local_inventory.source`). Not `library`, which already
#: names the albums run row's account. Config refuses an account or a local
#: source called this.
LIBRARY_SOURCE = "library-folder"

#: How a sync run was started (`runs.trigger`, schema v22). Only a scheduled
#: (standing) sync moves the `since-last-sync` anchor; a manual one (Home
#: "Check now" or "Get earlier photos", the first run's "Another period", `sync --period`) stays in
#: history and never does. NULL on rows written before v22 and on every
#: non-sync run: unknown, so never an anchor.
RUN_TRIGGER_SCHEDULED = "scheduled"
RUN_TRIGGER_MANUAL = "manual"
RUN_TRIGGERS = frozenset({RUN_TRIGGER_SCHEDULED, RUN_TRIGGER_MANUAL})

#: Suffix appended to the database filename for the pre-migration copy.
BACKUP_SUFFIX_V1 = ".bak-v1"
BACKUP_SUFFIX_V2 = ".bak-v2"
BACKUP_SUFFIX_V3 = ".bak-v3"
BACKUP_SUFFIX_V4 = ".bak-v4"
BACKUP_SUFFIX_V5 = ".bak-v5"
BACKUP_SUFFIX_V6 = ".bak-v6"
BACKUP_SUFFIX_V7 = ".bak-v7"

#: The closed vocabulary of `runs.kind`. An import walks iCloud and stages
#: files; a verify walks the catalog and re-hashes them. They share the table
#: because they share the shape (start, finish, status, counts), and they
#: are kept apart by this column because they must never share a "last
#: successful run" answer.
RUN_KIND_DOWNLOAD = "download"
RUN_KIND_VERIFY = "verify"
#: The metadata pass that fills `dates` (slice 4). Reads files, talks to
#: nobody, and is kept apart from imports and verifies by this value.
RUN_KIND_DATES = "dates"
#: The placement pass that moves decided files into the managed library
#: (slice 5). Talks to nobody; kept apart from the other kinds by this value.
RUN_KIND_PLACE = "place"
#: The local folder import (slice 6): walks a folder on this machine, hashes
#: every photo and video and stages a copy. Talks to nobody.
RUN_KIND_LOCAL = "local"
#: The unattended chain (slice 7): one row per `photoflow sync` invocation,
#: under the account `SYNC_ACCOUNT`, whose counts carry every step's outcome.
#: The steps themselves keep their own rows under their own kinds.
RUN_KIND_SYNC = "sync"
#: The thumbnail pass (slice 9): reads every recorded file once and writes
#: the JPEG cache beside the catalog. Talks to nobody, changes no row but
#: its own.
RUN_KIND_THUMBNAILS = "thumbnails"
#: Slice 11: the perceptual-hash pass and the variant grouping it ends with.
RUN_KIND_VARIANTS = "variants"
#: A `photoflow classify` pass (slice 13): one row per source per pass.
RUN_KIND_CLASSIFY = "classify"
#: Slice 14: an undo batch (`photoflow.batch`), the one batch whose answer
#: (the corrections it undoes) is not in its request. The row's `period`
#: is the batch's identity as JSON (action, file ids, the pinned
#: correction ids), open until the batch ends, so a rerun of the same
#: selection resumes with the same pins. Account `batch`. No schema change.
RUN_KIND_BATCH = "batch"
#: Slice 16: a `photoflow albums rebuild-book-years` pass, one row per
#: pass under account `library` (the pass is over the whole catalog, not
#: one source), with the counts of albums and members it changed.
RUN_KIND_ALBUMS = "albums"
#: Slice 18: `photoflow faces`, the face detection and grouping pass, one row per source.
RUN_KIND_FACES = "faces"
#: Slice 19: the semantic index pass (`photoflow index`): captions and embeddings.
RUN_KIND_INDEX = "index"
#: Slice 20: a `photoflow suggest run` pass, under account `library`: the
#: event candidates and, behind the gate, the names, tags and albums.
RUN_KIND_SUGGEST = "suggest"
#: Slice 21: a `photoflow compare` run, under account `library`: one task
#: over several profiles and a few targets, every result a suggestion.
RUN_KIND_COMPARE = "compare"
#: Slice 24: a `photoflow coverage hash` pass over one iCloud account: a
#: whole-library walk that downloads each original not yet hashed, hashes it
#: and keeps nothing (`icloud_hashes`). A complete walk counts as a current
#: enumeration exactly as an import's does.
RUN_KIND_COVERAGE = "coverage"
#: A library scan (`photoflow.library_scan`): one walk of the library folder
#: itself, under account `LIBRARY_SOURCE`. Talks to nobody, moves nothing.
RUN_KIND_LIBRARY = "library"
RUN_KINDS = frozenset(
    {
        RUN_KIND_LIBRARY,
        RUN_KIND_ALBUMS,
        RUN_KIND_SUGGEST,
        RUN_KIND_COMPARE,
        RUN_KIND_COVERAGE,
        RUN_KIND_BATCH,
        RUN_KIND_DOWNLOAD,
        RUN_KIND_VERIFY,
        RUN_KIND_DATES,
        RUN_KIND_PLACE,
        RUN_KIND_LOCAL,
        RUN_KIND_SYNC,
        RUN_KIND_THUMBNAILS,
        RUN_KIND_VARIANTS,
        RUN_KIND_CLASSIFY,
        RUN_KIND_FACES,
        RUN_KIND_INDEX,
    }
)

#: The `runs.account` a sync row is filed under. A sync covers every source,
#: so it belongs to none of them; `*` is not a legal local source name and
#: no account could sensibly be called it, so the rows cannot collide with a
#: source's own.
SYNC_ACCOUNT = "*"
#: The account the background preparation's run rows are filed under
#: the documented contract; `photoflow.prepare`). The same word the book years use:
#: these passes are over the whole library, not one source, and no
#: per-source reader looks at a row under this name.
PREPARE_ACCOUNT = "library"

#: The closed vocabulary of `placements.state`, the journal of one move from
#: staging into the library. A row is born `intent` (nothing on disk yet),
#: becomes `copied` once the library copy exists and re-hashed to the
#: source, `recorded` once `files.dest_path` names the library copy, and
#: `done` once the staging copy is gone. `rolled_back` is a move that was
#: abandoned with the staging copy intact. Any other state found on the next
#: run is an interrupted move that `photoflow place` finishes or rolls back.
#: The `dates.source` of a decision the owner made (slice 12): never
#: overwritten by a `dates` pass. The same word `photoflow.metadata` uses.
DATE_SOURCE_OWNER = "owner"
#: Why a `date_history` row was superseded (slice 12).
HISTORY_CORRECTION = "correction"
HISTORY_UNDO = "undo"

PLACEMENT_INTENT = "intent"
PLACEMENT_COPIED = "copied"
PLACEMENT_RECORDED = "recorded"
PLACEMENT_DONE = "done"
PLACEMENT_ROLLED_BACK = "rolled_back"
PLACEMENT_STATES = frozenset(
    {PLACEMENT_INTENT, PLACEMENT_COPIED, PLACEMENT_RECORDED, PLACEMENT_DONE, PLACEMENT_ROLLED_BACK}
)
PLACEMENT_OPEN_STATES = (PLACEMENT_INTENT, PLACEMENT_COPIED, PLACEMENT_RECORDED)
#: Slice 15: the journal reason of a move from the library into the
#: set-aside folder, and of the move back. A file whose finished move to
#: its current path carries the first is set aside, not in the library,
#: and every "in the library" query in this module excludes it by it. The
#: same words as `photoflow.place.PLACED_SET_ASIDE` and `PLACED_RESTORED`.
PLACEMENT_REASON_SET_ASIDE = "set_aside"
PLACEMENT_REASON_RESTORED = "set_aside_restored"
#: Schema v25: the journal reason of a file the library scan found in the
#: library folder (or found moved there by hand) and adopted where it sits.
#: A finished placement with this reason counts as placed: `place` leaves
#: the file alone and every "in the library" query includes it.
PLACEMENT_REASON_ADOPTED = "adopted"
#: Slice 15: the states of a `consolidation_members` row. `set_aside` is
#: the owner's standing decision; `restored` means an undo put the copy
#: back; `gone` means the set-aside copy was not on disk when an undo looked.
CONSOLIDATION_SET_ASIDE = "set_aside"
CONSOLIDATION_RESTORED = "restored"
CONSOLIDATION_GONE = "gone"
#: Schema v28: the states of a `removal_members` row. `removed` is the
#: owner's standing decision (the file sits in the Removed folder);
#: `restored` means he put it back; `gone` means the removed copy was not on
#: disk when a put-back looked; `deleted` means he deleted it for good.
REMOVAL_REMOVED = "removed"
REMOVAL_RESTORED = "restored"
REMOVAL_GONE = "gone"
REMOVAL_DELETED = "deleted"
REMOVAL_STATES = frozenset({REMOVAL_REMOVED, REMOVAL_RESTORED, REMOVAL_GONE, REMOVAL_DELETED})

#: The closed vocabulary of `runs.status`. A row is born `incomplete` and is
#: upgraded to `complete` only by `finish_run` when the run earned it. There
#: is deliberately no `running` value: a process that dies leaves a row that
#: already says the truth about its run.
RUN_COMPLETE = "complete"
RUN_INCOMPLETE = "incomplete"
RUN_FAILED = "failed"
#: An import that got no session because iCloud wants a two-factor code and
#: no person was there to type one (slice 7). Kept apart from `failed` so an
#: unattended run's status says what the owner has to do: sign in through
#: the window or `photoflow auth`, then let the next run proceed.
RUN_NEEDS_SIGN_IN = "needs_sign_in"
RUN_STOPPED = "stopped"
RUN_STATUSES = frozenset({RUN_COMPLETE, RUN_INCOMPLETE, RUN_FAILED, RUN_NEEDS_SIGN_IN, RUN_STOPPED})


class CatalogConflict(Exception):
    """A row could not be written because another row already owns its path.

    Raised rather than swallowed: the v1 `record` silently ignored an
    integrity error, which is how a file could land on disk with no row to
    vouch for it.
    """


@dataclass(frozen=True)
class CopyRecord:
    """One physical file the catalog knows about."""

    account: str
    asset_id: str
    role: str
    path: str
    sha256: str
    byte_size: int | None
    #: The `files.id`, so a caller that re-reads the catalog after a write
    #: can find this same row again even if its path or hash moved. None only
    #: for a record built without one.
    id: int | None = None


@dataclass(frozen=True)
class RunRecord:
    """One `download` or `verify` invocation as the `runs` table remembers it.

    `finished_at` is None for a run that never reached its end: the process
    died, or is still going. `counts` is the decoded `counts_json`, empty for
    a run that never finished. `kind` is one of `RUN_KINDS`; for a verify,
    `period` holds the verify's scope rather than a date range.
    """

    id: int
    account: str
    period: str
    started_at: str
    finished_at: str | None
    status: str
    counts: dict[str, object]
    kind: str = RUN_KIND_DOWNLOAD
    #: `RUN_TRIGGER_SCHEDULED` or `RUN_TRIGGER_MANUAL` for a sync run; None otherwise.
    trigger: str | None = None

    @property
    def finished(self) -> bool:
        return self.finished_at is not None


@dataclass(frozen=True)
class PriorPosition:
    """What the catalog holds about one asset before this walk's batch overwrites it (recording only)."""

    first_seen_run: int
    full_run: int | None
    full_rank: int | None
    full_record_id: str | None


@dataclass(frozen=True)
class ListingState:
    """What the latest walk that ran to its end looked like as a whole (`icloud_listing_state`)."""

    full_run: int
    read: int
    first_rank: int | None
    last_rank: int | None
    server_count: int | None
    token_last: str | None


@dataclass(frozen=True)
class InventoryRow:
    """What one enumeration walk said about one iCloud asset.

    Plain fields rather than the adapter's `AssetObservation`, so the catalog
    does not import the iCloud package. The CLI projects one into the other.
    `apple_checksum` is Apple's own checksum, not a sha256, and is never
    compared with one.
    """

    asset_id: str
    apple_checksum: str | None
    byte_size: int | None
    filename: str | None
    item_type: str | None
    asset_date: str | None
    added_date: str | None
    #: Slice 24: whether the asset has a Live Photo video half. None for a
    #: row no walk has described since v20, and for a local file.
    has_complement: bool | None = None
    #: What identifies the still's bytes and the video half's as iCloud shows
    #: them now (`AssetObservation.content_version`): Apple's checksum, or a
    #: size-and-dates stamp when the record has none. A recorded copy or hash
    #: is current only while it was made under the same one. NULL for a row
    #: no walk has described since v20, and for a local file.
    original_version: str | None = None
    complement_version: str | None = None
    #: Schema v24, recording only: where the walk found this asset in iCloud's
    #: list (CloudKit's `startRank`, the "slot") and the id of the asset record
    #: that sat there, so the next walk can say whether positions and ids stayed
    #: put. NULL from a source that reports no position.
    walk_rank: int | None = None
    walk_record_id: str | None = None


@dataclass(frozen=True)
class IcloudHashRow:
    """The SHA-256 of one iCloud original (or its video half), made for matching only (slice 24).

    `version` is what identified this role's bytes (the still's for the
    original, the video half's for the complement) when they were hashed,
    Apple's checksum or a size-and-dates stamp: a row is current only while
    the inventory still shows the same, so an asset iCloud has since replaced
    is hashed again. No bytes are kept.
    """

    account: str
    asset_id: str
    role: str
    sha256: str
    byte_size: int
    version: str | None
    hashed_at: str
    run_id: int | None


@dataclass(frozen=True)
class DateRow:
    """One `dates` row: the date decision for one `files` row.

    `candidates_json` is the JSON list `photoflow.metadata.DateDecision`
    writes; the catalog stores it and never interprets it. `sha256` is the
    bytes the decision was made from, so a re-staged file with new bytes
    counts as undecided. `chosen` and `source` are None for a `conflict`.
    """

    file_id: int
    sha256: str
    confidence: str
    chosen: str | None
    source: str | None
    candidates_json: str
    content_identifier: str | None = None
    paired_with: int | None = None
    note: str = ""
    decided_at: str | None = None


@dataclass(frozen=True)
class DateTotals:
    """Date decision counts for one account, for `photoflow status`.

    `undecided` is every `files` row with no current `dates` row (none at
    all, or one made from other bytes).
    """

    high: int
    medium: int
    low: int
    conflict: int
    none: int
    undecided: int

    @property
    def decided(self) -> int:
        return self.high + self.medium + self.low + self.conflict + self.none


@dataclass(frozen=True)
class PlacementRow:
    """One `placements` row: one attempt to move one file into the library.

    `source_path` is where the file was when the move began (its staging
    path) and `dest_path` where it was going. `reason` says why it was
    eligible (`high`, `medium`, `review_set`, `review_accepted`) and
    `chosen` the date the library path was derived from.
    """

    id: int
    file_id: int
    sha256: str
    source_path: str
    dest_path: str
    state: str
    reason: str
    chosen: str
    started_at: str
    finished_at: str | None = None
    note: str = ""


@dataclass(frozen=True)
class ReviewRow:
    """One `needs_review` row: a file held in staging for a person to decide.

    `reason` is why it was held (`low`, `conflict`, `ambiguous`,
    `unreadable`, `no_evidence`); `candidates_json` is every candidate date
    the metadata reader saw, so the review listing can show them. `sha256`
    is the bytes the hold was made from: a file re-staged with other bytes
    is judged afresh. `resolved_date` and `resolved_how` are set by
    `photoflow review set` or `review accept`; a resolved row is what the
    next place run acts on.
    """

    file_id: int
    sha256: str
    reason: str
    confidence: str | None
    candidates_json: str
    note: str = ""
    held_at: str | None = None
    resolved_date: str | None = None
    resolved_how: str | None = None
    resolved_at: str | None = None

    @property
    def resolved(self) -> bool:
        return self.resolved_date is not None


@dataclass(frozen=True)
class DateHistoryRow:
    """One `date_history` row: a `dates` row a correction or an undo replaced (slice 12).

    The decision's own fields are the `dates` row as it stood;
    `superseded_by` is `correction` (the owner corrected the date) or
    `undo` (the owner undid a correction and this owner decision gave way);
    `correction_id` names the `date_corrections` row that did it.
    """

    id: int
    file_id: int
    sha256: str
    confidence: str
    chosen: str | None
    source: str | None
    candidates_json: str
    content_identifier: str | None
    paired_with: int | None
    note: str
    decided_at: str
    superseded_at: str
    superseded_by: str
    correction_id: int

    def as_date_row(self) -> "DateRow":
        """The decision as it stood, ready to be the current decision again."""
        return DateRow(
            file_id=self.file_id,
            sha256=self.sha256,
            confidence=self.confidence,
            chosen=self.chosen,
            source=self.source,
            candidates_json=self.candidates_json,
            content_identifier=self.content_identifier,
            paired_with=self.paired_with,
            note=self.note,
            decided_at=self.decided_at,
        )


@dataclass(frozen=True)
class CorrectionRow:
    """One `date_corrections` row: one owner correction and every file it covered (slice 12).

    `file_id` is the file the owner named; `member_ids` every file whose
    decision the correction replaced (the named file, its Live Photo half,
    the group members that shared the decision). Whether it is in effect
    is a question per file (`active_correction_for`): a member corrected
    again on its own is undone separately from the rest. `undone_at` is
    set once no member carries it any more.
    """

    id: int
    file_id: int
    chosen: str
    how: str
    member_ids: tuple[int, ...]
    created_at: str
    undone_at: str | None = None

    @property
    def active(self) -> bool:
        return self.undone_at is None


@dataclass(frozen=True)
class PlacementTotals:
    """Library counts for one account, for `photoflow status`.

    `placed` is every file whose current path is the library path a
    finished placement gave it. `held` is every file with an unresolved
    hold made from its current bytes. `pending` is everything else: decided
    and waiting for a place run, resolved and waiting, or not yet decided.
    `duplicates` is every file left out of the library because another row
    with the same bytes is already there (slice 6); it is not pending.
    """

    placed: int
    held: int
    pending: int
    duplicates: int = 0
    #: Slice 15: files a consolidation moved into the set-aside folder, and
    #: their bytes. Neither placed nor pending.
    set_aside: int = 0
    set_aside_bytes: int = 0


@dataclass(frozen=True)
class LocalEntry:
    """What the last local walk recorded for one path under one local source.

    `relative_path` is POSIX-style, relative to the source folder, so the
    catalog reads the same on Windows and on the Linux CI box. `asset_id`
    is the file's sha256, which is its identity: the same bytes at another
    path are the same asset, other bytes at this path are a new one.
    """

    source: str
    relative_path: str
    asset_id: str
    byte_size: int | None
    mtime: str | None
    first_seen_run: int
    last_seen_run: int
    gone_at: str | None = None


@dataclass(frozen=True)
class LocalTotals:
    """Local source counts for one source, for `photoflow status`.

    `seen` is every path the last walks have shown and no complete walk has
    since lost; `assets` the distinct files (by bytes) among them; `staged`
    how many of those have a recorded copy; `gone` the paths a complete
    walk no longer showed; `local_only` the assets no iCloud account's copy
    matches; `shared` the assets some other source also holds.
    """

    seen: int
    assets: int
    staged: int
    gone: int
    local_only: int
    shared: int


@dataclass(frozen=True)
class LibraryFile:
    """One recorded file whose current path is under the library folder, for the library scan (schema v25).

    `placed` is a finished placement at the current path that is not a
    set-aside move (the catalog's word that the file is in the library),
    `adopted` that the finished placement is the scan's own, and `removed`
    that a scan found it gone from the folder and the owner's deletion is
    remembered (`library_removed`).
    """

    copy: CopyRecord
    placed: bool
    adopted: bool
    removed: bool


@dataclass(frozen=True)
class LibraryMismatch:
    """One file sitting in a folder that clearly does not match it (schema v25).

    `folder_year` and `folder_month` are the year and month folders the file
    sits in, `decided_year` and `decided_month` the month of its confident
    date decision. `left_at` is set when the owner chose "Leave here": the
    file is then never mentioned again, until it is moved or dated again (the
    row is then replaced and judged afresh). Nothing here moves a file.
    """

    file_id: int
    sha256: str
    path: str
    folder_year: str
    folder_month: str
    decided_year: str
    decided_month: str
    chosen: str
    noted_at: str
    run_id: int | None
    left_at: str | None = None


@dataclass(frozen=True)
class DuplicateRow:
    """One `duplicates` row: a file the library holds through another row's copy.

    `sha256` is the bytes the mark was made from, so a file re-staged with
    other bytes is judged afresh; `duplicate_of` the `files.id` whose copy
    is in the library and `library_path` where that copy was when the mark
    was made.
    """

    file_id: int
    sha256: str
    duplicate_of: int
    library_path: str
    marked_at: str | None = None


@dataclass(frozen=True)
class StorageTotals:
    """Byte and file counts for the Dashboard's storage card (slice 8).

    `staging` is every recorded file not sitting at the library path a
    finished placement gave it (staged, held, pending and marked duplicates
    alike); `library` is every file that is. Bytes are summed from
    `files.byte_size`, so a row recorded without a size counts as a file and
    as zero bytes. Nothing here reads the disk.
    """

    staging_files: int
    staging_bytes: int
    library_files: int
    library_bytes: int


@dataclass(frozen=True)
class LayoutChangeRow:
    """One applied change of the folder layout or file name format (schema v29)."""

    id: int
    folder_layout: str
    name_format: str
    prev_folder_layout: str
    prev_name_format: str
    started_at: str
    finished_at: str | None = None
    moved: int = 0
    note: str = ""


@dataclass(frozen=True)
class BrowserRow:
    """One file as the Browser grid sees it (slice 9): where it is, when, and its marks.

    `chosen` is the current date decision's chosen value (made from the
    file's current bytes), or the placement's when the file is in the
    library, or None for a file with no usable date. `placed` says whether
    `path` is a library copy. `needs_review` and `duplicate` are the marks
    made from the file's current bytes, the same tests the Dashboard's
    queries apply.

    Slice 10 adds what the filters and the grouping read: `asset_id` (a
    Live Photo's two halves share it), `confidence` (the current decision's,
    None when undecided), `paired_with` (the still a video half was judged
    with, from the current decision) and `verify_class` (the last verify's
    word on the file, None when never verified or verified as other bytes).
    """

    file_id: int
    account: str
    role: str
    path: str
    sha256: str
    byte_size: int | None
    chosen: str | None
    placed: bool
    needs_review: bool
    duplicate: bool
    asset_id: str = ""
    confidence: str | None = None
    paired_with: int | None = None
    verify_class: str | None = None
    variant_group: int | None = None
    variant_keeper: bool = False
    #: Slice 12: the current decision is the owner's correction.
    corrected: bool = False
    #: Slice 13: the file's kind (`photoflow.classify.KINDS`): the owner's
    #: word when there is one, else the judgement made from the current
    #: bytes; None when the file has not been judged.
    kind: str | None = None
    #: The kind is the rules' low-confidence judgement and the owner has not
    #: confirmed it. Never true for an unknown kind, which claims nothing.
    kind_guess: bool = False
    #: Slice 14: the hold's reason when the file is held (`place.HOLD_REASONS`),
    #: for the Browser's reason filter; None otherwise.
    review_reason: str | None = None
    #: Slice 14: the candidate dates the batch `accept` may choose from, as
    #: the JSON the reader stored: the hold's when the file is held, else
    #: the current decision's. None when neither exists.
    candidates_json: str | None = None
    #: Slice 15: the file sits in the set-aside folder, moved there by a
    #: consolidation the owner approved. Never `placed` at the same time.
    set_aside: bool = False
    #: Slice 16: the albums the file is in, `(album id, name)` each, book
    #: years first then the owner's albums, by name. Empty for none.
    albums: tuple[tuple[int, str], ...] = ()
    #: Slice 20: the tags the owner accepted for the file, by name. Empty for none.
    tags: tuple[str, ...] = ()
    #: The original's pixel size when the perceptual-hash pass read its
    #: header from these bytes, else None.
    width: int | None = None
    height: int | None = None


#: `albums.kind` (slice 16): an album the owner made, or a book year the
#: rebuild pass maintains from the files' chosen dates.
ALBUM_KIND_USER = "user"
ALBUM_KIND_BOOK_YEAR = "book_year"
#: Slice 20: an event the owner accepted from a suggestion. Edited like one
#: of his own albums (renamed, deleted, members added or removed); the
#: Browser lists events under their own heading.
ALBUM_KIND_EVENT = "event"
ALBUM_KINDS = (ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_USER, ALBUM_KIND_EVENT)


@dataclass(frozen=True)
class AlbumRow:
    """One album (slice 16): a collection that moves no file.

    `count` is how many files are in it, when the query counted (the
    listing); a row read alone carries 0.
    """

    id: int
    name: str
    kind: str
    created_at: str
    note: str = ""
    count: int = 0

    @property
    def book_year(self) -> bool:
        return self.kind == ALBUM_KIND_BOOK_YEAR

    @property
    def event(self) -> bool:
        """Slice 20: an accepted event suggestion."""
        return self.kind == ALBUM_KIND_EVENT

    @property
    def label(self) -> str:
        """`Book year 2024-2025` or the album's own name (an event is named by its name too)."""
        return f"Book year {self.name}" if self.book_year else self.name


#: What an authorization may cover (slice 17): the four shapes of a photograph
#: or its facts that an AI call could transmit. Fixed here because the gate,
#: the console, the dialog and the catalog must agree on the words.
AI_PAYLOAD_KINDS = ("metadata", "thumbnail", "crop", "full_image")


@dataclass(frozen=True)
class AiProfileRow:
    """One saved AI provider profile (slice 17). Carries no credential, ever.

    `capabilities` are the declared ones (`text`, `vision`, `embeddings`,
    `face`); `cloud_override` is the owner's word that the profile is cloud
    whatever its address says. The locality itself is decided by
    `photoflow.providers.locality_for` from `base_url` and this flag.
    """

    id: int
    name: str
    type: str
    model: str
    base_url: str
    capabilities: tuple[str, ...]
    cloud_override: bool
    created_at: str


#: Slice 18: a person is `suggested` by the grouping until the owner names
#: or approves it; a face's link to a person is `suggested` by the grouping
#: until the owner approves it. Nothing is a label until it is `approved`.
PERSON_SUGGESTED = "suggested"
PERSON_APPROVED = "approved"
FACE_LINK_SUGGESTED = "suggested"
FACE_LINK_APPROVED = "approved"


@dataclass(frozen=True)
class FaceScanRow:
    """One file `photoflow faces` has looked at (slice 18), and with what."""

    file_id: int
    sha256: str
    provider: str
    model: str
    version: str
    faces: int
    scanned_at: str


@dataclass(frozen=True)
class NewFace:
    """A face the pass found, before it has a row: what `record_file_faces` takes."""

    box: tuple[float, float, float, float]
    landmarks: tuple[tuple[float, float], ...]
    score: float
    embedding: bytes
    crop_key: str
    description: str = ""
    described_by: str = ""


@dataclass(frozen=True)
class FaceRow:
    """One face (slice 18) with its file, its person link and its state. The embedding is read separately."""

    id: int
    file_id: int
    sha256: str
    provider: str
    model: str
    version: str
    box: tuple[float, float, float, float]
    landmarks: tuple[tuple[float, float], ...]
    score: float
    crop_key: str
    description: str
    described_by: str
    detected_at: str
    rejected_at: str | None
    person_id: int | None
    link_state: str | None
    account: str = ""
    path: str = ""
    file_sha256: str = ""

    @property
    def rejected(self) -> bool:
        return self.rejected_at is not None

    @property
    def stale(self) -> bool:
        """Found in other bytes than the file now has."""
        return bool(self.file_sha256) and self.file_sha256 != self.sha256

    @property
    def approved(self) -> bool:
        return self.link_state == FACE_LINK_APPROVED


@dataclass(frozen=True)
class PersonRow:
    """One suggested or approved person (slice 18) with the counts of its faces."""

    id: int
    name: str | None
    state: str
    created_at: str
    updated_at: str
    faces: int = 0
    approved_faces: int = 0
    suggested_faces: int = 0

    @property
    def approved(self) -> bool:
        return self.state == PERSON_APPROVED

    @property
    def label(self) -> str:
        return self.name if self.name else f"Person {self.id}"


@dataclass(frozen=True)
class PeopleCounts:
    """The Dashboard's People card numbers (slice 18)."""

    suggested_people: int = 0
    approved_people: int = 0
    faces: int = 0
    approved_faces: int = 0
    suggested_faces: int = 0
    unsorted_faces: int = 0
    rejected_faces: int = 0
    scanned_files: int = 0


#: What a removal of face data covers: one named person's faces, or every face.
REMOVAL_PERSON = "person"
REMOVAL_ALL = "all"
#: How many ids one statement takes (SQLite's own limit on parameters is far above this).
_ID_CHUNK = 400
#: The `faces` columns, in the order `removed_faces` keeps them.
_FACE_COLUMNS = (
    "id, file_id, sha256, provider, model, version, box_json, landmarks_json, score, embedding, "
    "crop_key, description, described_by, detected_at, rejected_at, dismissal_id"
)


class PeopleConflict(Exception):
    """A change to the people that was refused with nothing written: no such person, a name taken, or more faces than the number shown."""


@dataclass(frozen=True)
class FaceMatchState:
    """Whether the units and the questions are current (v26). `edits` counts the owner's changes."""

    stale: bool
    edits: int
    matched_at: str | None
    faces: int


@dataclass(frozen=True)
class FaceCardRow:
    """One face as the People page draws it: its crop, and how far it is from its unit's lead."""

    face_id: int
    file_id: int
    crop_key: str
    distance: float = 0.0


@dataclass(frozen=True)
class FaceLeadRow:
    """One unit: the face that stands for it, how many faces it holds, and the named person it looks a bit like."""

    face_id: int
    faces: int
    person_id: int | None
    person_distance: float | None
    file_id: int
    crop_key: str


@dataclass(frozen=True)
class NamedPersonRow:
    id: int
    name: str
    faces: int
    cover: FaceCardRow | None = None


@dataclass(frozen=True)
class FaceDismissalRow:
    id: int
    faces: int
    dismissed_at: str
    face: FaceCardRow


@dataclass(frozen=True)
class FaceRemovalRow:
    id: int
    scope: str
    name: str | None
    faces: int
    photos: int
    removed_at: str
    erase_after: str


@dataclass(frozen=True)
class PeopleUndoRow:
    id: int
    action: str
    summary: str
    faces: int
    created_at: str


@dataclass(frozen=True)
class PersonPhotoRow:
    file_id: int
    sha256: str
    path: str
    chosen: str | None


@dataclass(frozen=True)
class PeopleTotals:
    """The People page's numbers (v26), each read from an index."""

    faces: int = 0
    named_faces: int = 0
    dismissed_faces: int = 0
    people: int = 0
    units: int = 0
    open_faces: int = 0
    scanned_files: int = 0
    removals: int = 0


@dataclass(frozen=True)
class FacesChange:
    """What one change to the people did. `faces` is how many faces it touched: 0 means nothing was there to change."""

    action: str
    faces: int = 0
    face_ids: tuple[int, ...] = ()
    person_id: int | None = None
    person_name: str | None = None
    created: bool = False
    summary: str = ""
    undo_id: int | None = None
    dismissal_id: int | None = None
    removal_id: int | None = None
    photos: int = 0
    undone: str = ""


@dataclass(frozen=True)
class AiValidationRow:
    """One validation of a profile (slice 17): what the server answered to the smallest possible request."""

    id: int
    profile_id: int
    checked_at: str
    ok: bool
    provider_type: str
    model: str
    version: str
    #: Capability name to `ok`, `missing`, `failed` or `declared` (not checked).
    capabilities: dict[str, str]
    message: str


@dataclass(frozen=True)
class AiAuthorizationRow:
    """One authorization the owner recorded (slice 17) for a profile to receive one payload kind.

    `wording` is the exact text shown before the owner confirmed. A revoked
    row stays, with `revoked_at` set; `active` is the question the gate asks.
    """

    id: int
    profile_id: int
    payload_kind: str
    wording: str
    granted_at: str
    via: str
    revoked_at: str | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True)
class VerifyResultRow:
    """One `verify_results` row: what the last verify walk found for one file (slice 10).

    `verify_class` is `ok`, `missing` or `modified` (`icloud.reasons.VerifyClass`),
    `reason` the `Reason` the walk gave, `sha256` the bytes the row
    described when it was checked. A repair that restores the file
    rewrites the row as `ok` with reason `repaired`.
    """

    file_id: int
    sha256: str
    verify_class: str
    reason: str
    run_id: int
    checked_at: str | None = None


@dataclass(frozen=True)
class PerceptualHashRow:
    """One `perceptual_hashes` row: a file's 64-bit difference hash from its grid thumbnail (slice 11).

    `sha256` is the bytes the thumbnail was made from, so `thumbnail_key`
    (`<id>-<h16>`, `thumbnails.cache_key`) names the cache entry the hash
    was read from; a file whose bytes changed has a stale row and is
    hashed again. `width` and `height` are the original's pixel size when
    its header could be read, else None. `pending` is set when the hash is
    new or changed since the last grouping, which is what makes the
    grouping incremental. `chosen` and `confidence` ride along from the
    current date decision (or the placement) for the date guard; `path`,
    `byte_size` and `account` for the evidence.
    """

    file_id: int
    sha256: str
    phash: int
    width: int | None
    height: int | None
    pending: bool
    computed_at: str | None = None
    account: str = ""
    path: str = ""
    byte_size: int | None = None
    chosen: str | None = None
    confidence: str | None = None

    @property
    def thumbnail_key(self) -> str:
        return f"{self.file_id}-{self.sha256[:16]}"


@dataclass(frozen=True)
class VariantMemberRow:
    """One `variant_members` row: one set of bytes inside a variant group, with the evidence.

    Every exact copy of `sha256` is this one member: a variant group never
    splits an exact-duplicate group. `file_id` is the representative row
    (the lowest id holding the bytes); `distance` is the Hamming distance
    of its hash to the keeper's (0 for the keeper itself).
    """

    sha256: str
    group_id: int
    file_id: int
    distance: int
    width: int | None
    height: int | None
    format: str
    byte_size: int | None
    keeper: bool = False

    @property
    def pixels(self) -> int:
        return (self.width or 0) * (self.height or 0)


@dataclass(frozen=True)
class VariantGroupRow:
    """One `variant_groups` row with its members, keeper first."""

    id: int
    keeper_sha256: str
    keeper_file_id: int
    max_distance: int
    members: tuple[VariantMemberRow, ...] = ()
    created_at: str | None = None
    updated_at: str | None = None

    @property
    def size(self) -> int:
        return len(self.members)


@dataclass(frozen=True)
class ClassificationRow:
    """One `classifications` row: what `photoflow classify` made of a file, and the owner's word (slice 13).

    `kind` and `confidence` are the rules' judgement of the bytes `sha256`
    (the grid thumbnail key `<id>-<h16>` it read, like a hash row; empty
    on a row the owner made before any pass, see `judged`); `evidence` is
    the list of `{rule, kind, points, detail}` records the judgement rests
    on. `owner_kind` is the owner's override when set; it
    is kept whatever the bytes, and `effective_kind` is what the Browser,
    the inspector and the Dashboard show.
    """

    file_id: int
    sha256: str
    kind: str
    confidence: str
    evidence: tuple[Mapping[str, object], ...] = ()
    judged_at: str | None = None
    owner_kind: str | None = None
    owner_set_at: str | None = None
    #: The rule inputs the judgement was made under (`classify.rules_key`:
    #: the rules' version and the device screen table). A row made under
    #: other inputs is judged again by the next pass, so a screen added to
    #: the config reaches the files already judged.
    rules: str = ""

    @property
    def effective_kind(self) -> str:
        return self.owner_kind or self.kind

    @property
    def judged(self) -> bool:
        """Whether a pass has judged any bytes of this file (False on a row made by the owner's word alone)."""
        return bool(self.sha256)

    @property
    def thumbnail_key(self) -> str:
        return f"{self.file_id}-{self.sha256[:16]}"


@dataclass(frozen=True)
class ConsolidationMemberRow:
    """One `consolidation_members` row: a copy a consolidation moved aside (slice 15).

    `library_path` is where the copy sat in the library, `set_aside_path`
    where the consolidation put it; `state` is one of
    `CONSOLIDATION_SET_ASIDE`, `CONSOLIDATION_RESTORED`, `CONSOLIDATION_GONE`.
    Whether the file is actually at either path is the journal's word
    (`Catalog.is_set_aside`, `is_placed`), not this row's.
    """

    id: int
    consolidation_id: int
    file_id: int
    sha256: str
    library_path: str
    set_aside_path: str
    state: str
    moved_at: str | None = None
    restored_at: str | None = None
    note: str = ""


@dataclass(frozen=True)
class ConsolidationRow:
    """One `consolidations` row with its members (slice 15): the owner's decision to keep one copy.

    `group_kind` is `duplicate` or `variant`, `group_key` the bytes (sha256)
    of a duplicate group or the `variant_groups.id` as text; `who` and
    `via` say who decided and from where (inspector, batch, cli);
    `evidence` is what the decision was shown. `undone_at` is set once the
    owner undid it; `note` records what an undo could not do.
    """

    id: int
    group_kind: str
    group_key: str
    keeper_file_id: int
    who: str
    via: str
    created_at: str
    undone_at: str | None = None
    note: str = ""
    evidence: tuple[Mapping[str, object], ...] = ()
    members: tuple[ConsolidationMemberRow, ...] = ()

    @property
    def active(self) -> bool:
        return self.undone_at is None

    @property
    def set_aside_members(self) -> tuple[ConsolidationMemberRow, ...]:
        return tuple(member for member in self.members if member.state == CONSOLIDATION_SET_ASIDE)


@dataclass(frozen=True)
class RemovalMemberRow:
    """One `removal_members` row (schema v28): one file a removal moved out of the library."""

    id: int
    removal_id: int
    file_id: int
    sha256: str
    library_path: str
    removed_path: str
    state: str
    moved_at: str | None = None
    restored_at: str | None = None
    deleted_at: str | None = None
    note: str = ""


@dataclass(frozen=True)
class RemovalRow:
    """One `removals` row with its members (schema v28): the owner's decision to remove some files.

    `label` is the owner's words for what was removed ("1,284 screenshots
    from 2025"); `who` and `via` say who decided and from where. A removal
    is `active` while any member still sits in the Removed folder.
    """

    id: int
    label: str
    who: str
    via: str
    created_at: str
    note: str = ""
    members: tuple[RemovalMemberRow, ...] = ()

    @property
    def removed_members(self) -> tuple[RemovalMemberRow, ...]:
        return tuple(member for member in self.members if member.state == REMOVAL_REMOVED)

    @property
    def active(self) -> bool:
        return bool(self.removed_members)


@dataclass(frozen=True)
class SetAsideTotals:
    """How many files sit in the set-aside folder by the journal, and their bytes (slice 15)."""

    files: int
    bytes: int


@dataclass(frozen=True)
class InventoryTotals:
    """Inventory counts for one account, for `photoflow status`.

    `observed` is every asset currently held, that is, seen by a walk and not
    since marked gone. `imported` is how many of those have at least one
    recorded file. `not_imported` is the remainder. `gone` is the count of
    assets a complete walk no longer showed.
    """

    observed: int
    imported: int
    not_imported: int
    gone: int


@dataclass(frozen=True)
class AiCaptionRow:
    """One file's caption (slice 19): a short description from a vision model, with where it came from.

    `sha256` is the bytes the caption was made from; a row whose hash is not
    the file's current one is stale and the index pass remakes it.
    `provider` is the profile's name, `provider_type` its type. `accepted`
    (slice 21) marks a caption the owner chose from a comparison: the index
    pass keeps it, whatever model it is configured with, unless asked to
    refresh.
    """

    file_id: int
    sha256: str
    caption: str
    provider: str
    provider_type: str
    model: str
    version: str
    created_at: str
    accepted: bool = False


@dataclass(frozen=True)
class AiEmbeddingRow:
    """One file's text embedding (slice 19): the vector of its caption and catalog words.

    `text` is exactly what was embedded, so a changed caption or a new
    album name is seen as a change and the pass embeds again. `vector` is
    the raw little-endian float32 bytes (`dims` of them); the search ranks
    by cosine over rows made by the current embedding model only.
    """

    file_id: int
    sha256: str
    text: str
    vector: bytes
    dims: int
    provider: str
    provider_type: str
    model: str
    version: str
    created_at: str


@dataclass(frozen=True)
class AiIndexCounts:
    """What the Dashboard's Indexed card shows (slice 19): how much of the index exists and who made it."""

    files: int
    captioned: int
    embedded: int
    #: `(profile name, model)` pairs that made the rows, most rows first.
    caption_models: tuple[tuple[str, str], ...] = ()
    embedding_models: tuple[tuple[str, str], ...] = ()


SUGGESTION_KIND_EVENT = "event"
SUGGESTION_KIND_TAG = "tag"
SUGGESTION_KIND_ALBUM = "album"
SUGGESTION_KINDS = (SUGGESTION_KIND_EVENT, SUGGESTION_KIND_TAG, SUGGESTION_KIND_ALBUM)
SUGGESTION_SUGGESTED = "suggested"
SUGGESTION_ACCEPTED = "accepted"
SUGGESTION_DECLINED = "declined"
SUGGESTION_STATES = (SUGGESTION_SUGGESTED, SUGGESTION_ACCEPTED, SUGGESTION_DECLINED)


@dataclass(frozen=True)
class AiSuggestionRow:
    """One suggestion (slice 20): a proposed event, tag or album, who made it, what from, and the owner's answer.

    `key` is the suggestion's identity across runs (an event: the member
    set; a tag: the file and the word; an album: the name), so a declined
    suggestion is recognised and not shown again. `provider` and `model`
    are empty for an event candidate the clustering alone produced; its
    `text` is empty until a model names it or the owner does. `members`
    are the files of an event or album suggestion; a tag's one target is
    `file_id`. `evidence` is the decoded `evidence_json`.
    """

    id: int
    kind: str
    key: str
    file_id: int | None
    text: str
    confidence: float | None
    provider: str
    provider_type: str
    model: str
    version: str
    created_at: str
    state: str
    decided_at: str | None
    evidence: dict
    applied_album_id: int | None
    members: tuple[int, ...] = ()

    @property
    def count(self) -> int:
        """How many files the suggestion is about: a tag's one, an event's or album's members."""
        return 1 if self.kind == SUGGESTION_KIND_TAG else len(self.members)

    @property
    def made_by(self) -> str:
        return f"{self.provider} ({self.model})" if self.provider else "time and place"


@dataclass(frozen=True)
class AiSuggestionCounts:
    """What the Dashboard's Suggestions card shows (slice 20): open suggestions per kind, and the accepted ones."""

    events: int = 0
    tags: int = 0
    albums: int = 0
    accepted_events: int = 0
    accepted_tags: int = 0
    accepted_albums: int = 0
    declined: int = 0
    #: `(profile name, model)` pairs that made the open suggestions, most rows first.
    models: tuple[tuple[str, str], ...] = ()

    @property
    def open(self) -> int:
        return self.events + self.tags + self.albums


COMPARISON_TARGET_FILE = "file"
COMPARISON_TARGET_EVENT = "event"
COMPARISON_TARGET_KINDS = (COMPARISON_TARGET_FILE, COMPARISON_TARGET_EVENT)
RESULT_ANSWERED = "answered"
RESULT_REFUSED = "refused"
RESULT_FAILED = "failed"
RESULT_SKIPPED = "skipped"
RESULT_OUTCOMES = (RESULT_ANSWERED, RESULT_REFUSED, RESULT_FAILED, RESULT_SKIPPED)


@dataclass(frozen=True)
class ComparisonRow:
    """One comparison run (slice 21): one task, the settings every profile was given, when, and how it ended.

    `settings` is the decoded `settings_json`: the prompt wording, the
    token limit, the timeout, the payload kind and whether logprobs were
    asked for, so a result can be read later with exactly what produced
    it. `profiles` and `targets` are what the owner picked, in order.
    """

    id: int
    task: str
    settings: dict
    profiles: tuple[str, ...]
    targets: tuple[int, ...]
    created_at: str
    finished_at: str | None
    status: str


@dataclass(frozen=True)
class ComparisonResultRow:
    """One cell of a comparison (slice 21): one profile's answer for one target, and the owner's word on it.

    `usage` is the provider's reported usage object as it came, decoded,
    or None when the provider reported none. `confidence` is None unless
    the provider returned a logprob or an explicit confidence field; when
    present it is named: `{"name": "logprob", "per_token": [...], "tokens": N,
    "token_texts": [...]}` with the provider's numbers as returned, or
    `{"name": "confidence", "value": ...}` with the model's own value,
    never summed, rounded or made into a probability. `outcome` says whether the
    cell holds an answer, a gate refusal, a failed request or a skip, with
    `error` the reason; `state` is the owner's decision on an answer.
    """

    id: int
    run_id: int
    profile: str
    provider_type: str
    model: str
    version: str
    locality: str
    target_kind: str
    target_id: int
    prompt: str
    output: str
    ms: int
    usage: dict | None
    confidence: dict | None
    outcome: str
    error: str
    state: str
    decided_at: str | None

    @property
    def answered(self) -> bool:
        return self.outcome == RESULT_ANSWERED

    @property
    def made_by(self) -> str:
        return f"{self.profile} ({self.model})"


@dataclass(frozen=True)
class ExportRow:
    """One export generation (slice 22): what was asked, where it went, how it ended."""

    id: int
    selection: Mapping[str, object]
    options: Mapping[str, object]
    root: str
    started_at: str
    finished_at: str | None
    counts: Mapping[str, object]
    outcome: str


@dataclass(frozen=True)
class ExportFileRow:
    """One file an export generation wrote or found already present (slice 22)."""

    export_id: int
    file_id: int
    source_path: str
    source_sha256: str
    dest_path: str
    dest_sha256: str
    conversion: str
    capture_date: str | None
    came_from: str
    outcome: str
    written_at: str = ""


# `PRAGMA optimize=0x10002` only gathers statistics on SQLite 3.46 and later.
_OPTIMIZE_CAN_GATHER = sqlite3.sqlite_version_info >= (3, 46, 0)

#: How long one connection waits for another's write to finish before it
#: gives up with "database is locked" the documented contract. SQLite's own default is
#: 5 seconds, which a second writer in the same window (the background
#: preparation beside a check) can outlast; thirty makes it wait instead.
BUSY_TIMEOUT_SECONDS = 30.0
#: How long an open waits to change the journal mode. The change needs the
#: file to itself for a moment; when another connection holds it the mode
#: that connection chose stays, which is the mode this one would have chosen.
_MODE_CHANGE_TIMEOUT_MS = 2000
#: How long an open or a close waits to refresh the planner's statistics.
#: They are a courtesy, and with a second connection in the same window an
#: open must never sit behind somebody else's write for the full timeout.
_STATISTICS_TIMEOUT_MS = 250

#: The two journal modes a catalog is opened in the documented contract. Write-ahead
#: logging on a local disk, so a reader never waits for a writer; the
#: rollback journal on a network share or in a folder a sync client uploads,
#: where the write-ahead log's shared-memory file cannot be trusted.
JOURNAL_WAL = "wal"
JOURNAL_ROLLBACK = "delete"

#: Folder names that mean "a sync client uploads what is in here". A catalog
#: under one keeps the rollback journal: the client would upload the main
#: file without its `-wal` and `-shm` companions, and may hold them open.
_SYNC_FOLDER_PREFIXES = ("onedrive", "dropbox", "google drive", "googledrive", "icloud drive", "iclouddrive", "nextcloud")
_SYNC_FOLDER_NAMES = frozenset({"mobile documents", "box", "box sync", "my drive", "pcloud drive", "syncthing"})
#: The environment variables OneDrive sets to its folders on Windows.
_ONEDRIVE_VARIABLES = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")
#: Linux mount types that are another machine's disk.
_NETWORK_FILESYSTEMS = frozenset(
    {"nfs", "nfs4", "cifs", "smb", "smb3", "smbfs", "9p", "afs", "ncpfs", "davfs", "glusterfs", "ceph", "lustre", "fuse.sshfs", "fuse.rclone"}
)
_DRIVE_REMOTE = 4

#: One open at a time in this process. Two threads that open the same new or
#: older catalog together would both read "not migrated yet"; the second now
#: waits and reads what the first one left.
_OPEN_LOCK = threading.Lock()


def _under(path: Path, folder: Path) -> bool:
    try:
        path.relative_to(folder)
    except ValueError:
        return False
    return True


def _mount_type(path: Path, mountinfo: Path = Path("/proc/self/mountinfo")) -> str | None:
    """The filesystem type of the mount `path` sits on, from Linux's mount table; None when it cannot be read."""
    try:
        lines = mountinfo.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    best, kind = -1, None
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields = left.split()
        if not sep or len(fields) < 5 or not right.split():
            continue
        mount = Path(fields[4].replace("\\040", " "))
        if (path == mount or _under(path, mount)) and len(mount.parts) > best:
            best, kind = len(mount.parts), right.split()[0]
    return kind


def _windows_drive_is_remote(path: Path) -> bool:
    """A mapped network drive, by Windows' own word. False when Windows cannot be asked."""
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(f"{path.drive}\\")) == _DRIVE_REMOTE  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - an unanswerable question is "not known to be remote"
        return False


def wal_is_safe(db_path: Path | str) -> bool:
    """Whether a catalog at `db_path` may use write-ahead logging the documented contract.

    False for a network share (a UNC path, a mapped network drive, a Linux
    network mount) and for a folder a sync client uploads (OneDrive, Dropbox,
    Google Drive, iCloud Drive and the like, by OneDrive's own environment
    variables and by folder name). SQLite's write-ahead log needs every
    connection on one machine sharing memory through the `-shm` file, which
    a network filesystem does not give, and a sync client uploads the main
    file without the log beside it. Such a catalog keeps the rollback
    journal, which is correct everywhere and only slower: a reader then
    waits for a writer instead of reading past it.
    """
    if str(db_path).startswith(("\\\\", "//")):
        return False
    path = Path(db_path)
    with contextlib.suppress(OSError, RuntimeError):
        path = path.resolve()
    if str(path).startswith(("\\\\", "//")):
        return False
    for part in path.parts:
        name = part.strip().casefold()
        if name in _SYNC_FOLDER_NAMES or name.startswith(_SYNC_FOLDER_PREFIXES):
            return False
    for variable in _ONEDRIVE_VARIABLES:
        folder = os.environ.get(variable)
        if not folder:
            continue
        root = Path(folder)
        with contextlib.suppress(OSError, RuntimeError):
            root = root.resolve()
        if path == root or _under(path, root):
            return False
    if sys.platform == "win32":
        return not (path.drive and _windows_drive_is_remote(path))
    kind = _mount_type(path)
    return kind is None or kind not in _NETWORK_FILESYSTEMS


def _checkpoint(conn: sqlite3.Connection, *, restore_timeout_ms: int | None = None) -> bool:
    """Fold the write-ahead log into the main file. True when nothing is left in the log.

    A catalog in rollback mode has no log and answers True. False means a
    reader or a writer on another connection held the log open, so the main
    file alone is still not the whole catalog. It waits `_MODE_CHANGE_TIMEOUT_MS`
    for such a connection, not the connection's whole busy timeout;
    `restore_timeout_ms` is the busy timeout to put back afterwards.
    """
    try:
        if restore_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout={_MODE_CHANGE_TIMEOUT_MS}")
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            if restore_timeout_ms is not None:
                conn.execute(f"PRAGMA busy_timeout={restore_timeout_ms}")
    except sqlite3.Error:
        return False
    return row is None or int(row[0]) == 0


def checkpoint_file(db_path: Path | str) -> bool:
    """Fold a catalog file's write-ahead log into it, through a connection of its own the documented contract.

    Called before the catalog file is copied or renamed by anything other
    than SQLite (moving PhotoFlow's records, the one-time move out of the
    old working folder), so the file that travels is the whole catalog and
    not the catalog minus what was still in its `-wal` companion. True when
    the file is whole; a missing file is whole. Never creates one.
    """
    path = Path(db_path)
    if not path.exists():
        return True
    try:
        conn = sqlite3.connect(path, timeout=_MODE_CHANGE_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return False
    try:
        return _checkpoint(conn)
    finally:
        conn.close()


class Catalog:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit at the driver level, transactions issued explicitly:
        # Python's default mode commits DDL on its own, which would leave a
        # migration half done if a statement failed between two of them.
        #
        # One connection per thread, never shared the documented contract: sqlite3's
        # own thread check stays on, so a connection used from a second
        # thread raises instead of racing. Every connection waits
        # `BUSY_TIMEOUT_SECONDS` for another's write.
        self.conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS)
        self.conn.row_factory = sqlite3.Row
        #: The journal mode this connection found or set: `JOURNAL_WAL` or `JOURNAL_ROLLBACK`.
        self.journal_mode = JOURNAL_ROLLBACK
        #: True only for a connection made by `Catalog.reader`: it can read and nothing else.
        self.read_only = False
        try:
            with _OPEN_LOCK:
                self._init_db()
        except BaseException:
            self.conn.close()
            raise

    @classmethod
    def reader(cls, db_path: Path | str) -> "Catalog":
        """A connection to an existing catalog that can only read the documented contract.

        For a thread that reads beside the ones that write (the window's
        page reads). It never creates the file, never changes the schema,
        the journal mode or the planner's statistics, and SQLite itself
        refuses any statement on it that would write (`query_only`). The
        catalog must already be at this version's schema, which it is once
        any ordinary `Catalog(db_path)` has opened it. One connection per
        thread, never shared, like every other.
        """
        path = Path(db_path)
        if not path.is_file():
            raise FileNotFoundError(f"no catalog at {path}")
        self = cls.__new__(cls)
        self.db_path = path
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS)
        self.conn.row_factory = sqlite3.Row
        self.journal_mode = JOURNAL_ROLLBACK
        self.read_only = True
        try:
            self.conn.execute("PRAGMA query_only=ON")
            self.journal_mode = str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        except BaseException:
            self.conn.close()
            raise
        return self

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _gather_statistics(self) -> None:
        """Give the query planner fresh statistics on every open.

        With missing or stale `sqlite_stat1` the planner picks the
        `placements_state` index for the correlated placement subqueries,
        which returns every row for every file and makes the status reads
        quadratic in the catalog size. `optimize` only re-analyzes tables that
        have changed enough, so it is cheap when the statistics are current.
        Best effort: a read-only or locked catalog just goes without, and a
        catalog another connection is writing is not waited for beyond
        `_STATISTICS_TIMEOUT_MS` the documented contract: the window opens a second
        connection while the first may be mid-write).
        """
        try:
            self.conn.execute(f"PRAGMA busy_timeout={_STATISTICS_TIMEOUT_MS}")
            self.conn.execute("PRAGMA analysis_limit=1000")
            if _OPTIMIZE_CAN_GATHER:
                self.conn.execute("PRAGMA optimize=0x10002")
            else:
                # Older SQLite builds (the Windows Python 3.12 may bundle
                # one) do not gather statistics for the 0x10002 form, so
                # run a plain ANALYZE, bounded by analysis_limit.
                self.conn.execute("ANALYZE")
        except sqlite3.Error:
            pass
        finally:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_SECONDS * 1000)}")

    def _init_db(self) -> None:
        self._init_schema()
        self.journal_mode = self._choose_journal_mode()
        self._gather_statistics()

    def _choose_journal_mode(self) -> str:
        """Put the catalog in the journal mode its folder allows, and say which it is in the documented contract.

        Write-ahead logging where `wal_is_safe`, the rollback journal
        elsewhere, so a catalog moved onto a network share or into a synced
        folder goes back to the rollback journal on its next open. The mode
        is a property of the file: when another connection holds the file
        and the change cannot be made, the mode it is in stays, and that is
        the mode the other connection chose from the same path.
        """
        wanted = JOURNAL_WAL if wal_is_safe(self.db_path) else JOURNAL_ROLLBACK
        try:
            current = str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if current == wanted:
                return current
            self.conn.execute(f"PRAGMA busy_timeout={_MODE_CHANGE_TIMEOUT_MS}")
            try:
                current = str(self.conn.execute(f"PRAGMA journal_mode={wanted}").fetchone()[0]).lower()
            finally:
                self.conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_SECONDS * 1000)}")
        except sqlite3.Error:
            current = JOURNAL_ROLLBACK
        return current

    def checkpoint(self) -> bool:
        """Fold the write-ahead log into the main file. True when the main file is then the whole catalog."""
        return _checkpoint(self.conn, restore_timeout_ms=int(BUSY_TIMEOUT_SECONDS * 1000))

    def _backup_copy(self, backup: Path) -> None:
        """Copy the catalog as it was found to `backup`, complete even when a write-ahead log sits beside it.

        A catalog left in write-ahead mode by a process that was killed
        still has rows in its `-wal` file, and a copy of the main file
        alone would leave them out. The log is folded in first. When it
        cannot be (another connection holds it), SQLite makes the copy
        itself, which reads through the log.
        """
        if self.checkpoint():
            shutil.copy2(self.db_path, backup)
            return
        partial = backup.with_name(backup.name + ".partial")
        partial.unlink(missing_ok=True)
        target = sqlite3.connect(partial)
        try:
            self.conn.backup(target)
        finally:
            target.close()
        os.replace(partial, backup)

    def _init_schema(self) -> None:
        version = self._current_version()
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"catalog {self.db_path} is schema version {version}, newer than this "
                f"photoflow understands ({SCHEMA_VERSION}); refusing to open it"
            )
        if version == 0:
            self._create_fresh()
            return
        # One backup, of the state the catalog was found in. A v1 catalog
        # walks through v2 to v3 on this one open and leaves only `.bak-v1`;
        # an intermediate `.bak-v2` of a state that existed for milliseconds
        # would describe nothing the owner ever had.
        backup = self.db_path.with_name(self.db_path.name + f".bak-v{version}")
        if not backup.exists():
            self._backup_copy(backup)
        while version < SCHEMA_VERSION:
            if version == 1:
                self._migrate_v1_to_v2()
            elif version == 2:
                self._migrate_v2_to_v3()
            elif version == 3:
                self._migrate_v3_to_v4()
            elif version == 4:
                self._migrate_v4_to_v5()
            elif version == 5:
                self._migrate_v5_to_v6()
            elif version == 6:
                self._migrate_v6_to_v7()
            elif version == 7:
                self._migrate_v7_to_v8()
            elif version == 8:
                self._migrate_v8_to_v9()
            elif version == 9:
                self._migrate_v9_to_v10()
            elif version == 10:
                self._migrate_v10_to_v11()
            elif version == 11:
                self._migrate_v11_to_v12()
            elif version == 12:
                self._migrate_v12_to_v13()
            elif version == 13:
                self._migrate_v13_to_v14()
            elif version == 14:
                self._migrate_v14_to_v15()
            elif version == 15:
                self._migrate_v15_to_v16()
            elif version == 16:
                self._migrate_v16_to_v17()
            elif version == 17:
                self._migrate_v17_to_v18()
            elif version == 18:
                self._migrate_v18_to_v19()
            elif version == 19:
                self._migrate_v19_to_v20()
            elif version == 20:
                self._migrate_v20_to_v21()
            elif version == 21:
                self._migrate_v21_to_v22()
            elif version == 22:
                self._migrate_v22_to_v23()
            elif version == 23:
                self._migrate_v23_to_v24()
            elif version == 24:
                self._migrate_v24_to_v25()
            elif version == 25:
                self._migrate_v25_to_v26()
            elif version == 26:
                self._migrate_v26_to_v27()
            elif version == 27:
                self._migrate_v27_to_v28()
            elif version == 28:
                self._migrate_v28_to_v29()
            version = self._current_version()

    def _current_version(self) -> int:
        """0 for an empty database, 1 for the pre-version `files` table.

        A leftover `files_v1` table is a migration that did not finish, and
        the catalog is still version 1: the data is in that table and the
        migration starts over from it.
        """
        tables = self._tables()
        if "files_v1" in tables:
            return 1
        if "schema_version" in tables:
            row = self.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        if "files" in tables:
            return 1
        return 0

    def _tables(self) -> set[str]:
        return {
            row[0]
            for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    def _create_fresh(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._create_v2_tables()
            self._create_v3_tables()
            self._add_v4_columns()
            self._create_v5_tables()
            self._create_v6_tables()
            self._create_v7_tables()
            self._create_v8_tables()
            self._create_v9_tables()
            self._create_v10_tables()
            self._create_v11_tables()
            self._create_v12_tables()
            self._create_v13_tables()
            self._create_v14_tables()
            self._create_v15_tables()
            self._create_v16_tables()
            self._create_v17_tables()
            self._create_v18_tables()
            self._create_v19_tables()
            self._create_v20_tables()
            self._create_v21_tables()
            self._add_v22_columns()
            self._add_v24_columns()
            self._create_v25_tables()
            self._create_v26_tables()
            self._create_v27_tables()
            self._create_v28_tables()
            self._create_v29_tables()
            self._set_version(SCHEMA_VERSION)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _set_version(self, version: int) -> None:
        self.conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))

    def _create_v29_tables(self) -> None:
        """The v29 DDL (`layout_changes`), inside the caller's transaction.

        One row per change of the folder layout or the file name format
        the owner applied: what it changed from and to, and whether the
        reorganize it started has finished. The newest row without
        `finished_at` is a reorganize still owed; the rows together are the
        earlier layouts the owner can go back to.
        """
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS layout_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_layout TEXT NOT NULL,
                name_format TEXT NOT NULL,
                prev_folder_layout TEXT NOT NULL,
                prev_name_format TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                moved INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )

    def _migrate_v28_to_v29(self) -> None:
        """Add the layout changes table. Nothing else moves."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 29:
                self._create_v29_tables()
                self._set_version(29)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v28_tables(self) -> None:
        """The v28 DDL (`removals`, `removal_members`, `duplicate_dismissals`), inside the caller's transaction.

        `removals` is one row per removal the owner asked for and
        `removal_members` one per file it moved into the Removed folder,
        the shape of `consolidations` without a keeper. Rows are only ever
        appended or have their state advanced, so what was removed, put
        back and deleted for good can always be read back.
        `duplicate_dismissals` is the owner saying a group PhotoFlow
        proposed is not one picture (or that he is keeping every copy): the
        group is keyed by the bytes of its members, so the same group is not
        offered again and a group that gains a member is.
        """
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS removals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL DEFAULT '',
                who TEXT NOT NULL,
                via TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS removal_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                removal_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                library_path TEXT NOT NULL,
                removed_path TEXT NOT NULL,
                state TEXT NOT NULL,
                moved_at TEXT,
                restored_at TEXT,
                deleted_at TEXT,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS removal_members_file ON removal_members (file_id, id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS removal_members_owner ON removal_members (removal_id)")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS duplicate_dismissals (
                signature TEXT PRIMARY KEY,
                group_kind TEXT NOT NULL,
                how TEXT NOT NULL,
                members_json TEXT NOT NULL DEFAULT '[]',
                who TEXT NOT NULL,
                decided_at TEXT NOT NULL
            )
            """
        )
        # A video the folder scan found in the photos folder and moved to
        # the videos folder: Home mentions it until the owner has seen it.
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS video_notices (
                file_id INTEGER PRIMARY KEY,
                noticed_at TEXT NOT NULL,
                acknowledged_at TEXT
            )
            """
        )

    def _migrate_v27_to_v28(self) -> None:
        """Add the removal tables and the dismissals table. Nothing else moves.

        One transaction; the backup copy was taken by `_init_schema`.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 28:
                self._create_v28_tables()
                self._set_version(28)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v27_tables(self) -> None:
        self.conn.execute("CREATE TABLE IF NOT EXISTS event_days (day TEXT PRIMARY KEY, data TEXT NOT NULL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS event_occasions (key TEXT PRIMARY KEY, days TEXT NOT NULL, reason TEXT NOT NULL, category TEXT NOT NULL, score REAL NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'waiting', shown REAL NOT NULL DEFAULT 0, album INTEGER)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS event_queue ON event_occasions(state, shown)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS event_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS event_undo (id INTEGER PRIMARY KEY, before_json TEXT NOT NULL, after_json TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0)")

    def _migrate_v26_to_v27(self) -> None:
        """Apply pending photo words while preserving previous decisions."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO tags (file_id, tag, created_at, suggestion_id) "
                "SELECT file_id, text, created_at, id FROM ai_suggestions "
                "WHERE kind = 'tag' AND state = 'suggested' AND file_id IS NOT NULL AND text <> ''"
            )
            self.conn.execute(
                "UPDATE ai_suggestions SET state = 'accepted', decided_at = ? "
                "WHERE kind = 'tag' AND state = 'suggested' AND file_id IS NOT NULL AND text <> ''", (_now(),)
            )
            self._create_v27_tables()
            self._set_version(27)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v21_tables(self) -> None:
        """Connection names and model aliases wrap, rather than replace, profiles."""
        self.conn.execute("CREATE TABLE ai_connections (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        self.conn.execute(
            "CREATE TABLE ai_connection_models (connection_id INTEGER NOT NULL, "
            "profile_id INTEGER NOT NULL UNIQUE, short_name TEXT NOT NULL, "
            "capability_origins TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (connection_id, profile_id))"
        )
        self.conn.execute(
            "CREATE TABLE ai_preferences (task TEXT PRIMARY KEY, profile_name TEXT NOT NULL)"
        )
        self.conn.execute("CREATE TABLE ai_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def _migrate_v20_to_v21(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 21:
                self._create_v21_tables()
                for profile in self.ai_profiles():
                    cursor = self.conn.execute("INSERT INTO ai_connections (name) VALUES (?)", (profile.name,))
                    self.conn.execute(
                        "INSERT INTO ai_connection_models (connection_id, profile_id, short_name) VALUES (?, ?, ?)",
                        (cursor.lastrowid, profile.id, profile.name),
                    )
                # Keys are not available to the catalog migration. Finish
                # grouping when a real credential store is first available.
                self.conn.execute("INSERT INTO ai_settings (key, value) VALUES ('connections_migrated', 'pending')")
                self._set_version(21)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _add_v22_columns(self) -> None:
        """`runs.trigger`: how a run was started. Nullable on purpose, no backfill.

        Rows from before v22 cannot say whether a person or the schedule
        started them, so they stay NULL and are never a since-last-sync anchor.
        """
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(runs)")}
        if "trigger" not in columns:  # a retried migration finds the column already there
            self.conn.execute("ALTER TABLE runs ADD COLUMN trigger TEXT")

    def _migrate_v21_to_v22(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 22:
                self._add_v22_columns()
                self._set_version(22)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _add_v24_columns(self) -> None:
        """Where each asset sat in iCloud's list, and the last full walk's answer. Recording only.

        `icloud_inventory.walk_*` is the position (`walk_rank`, CloudKit's
        `startRank`) and asset record id the latest walk that saw the asset
        found it at; `full_*` is the same as of the latest walk that ran to its
        end, so an interrupted walk never replaces what the next comparison
        reads. `icloud_listing_state` holds, per account, what that last full
        walk looked like as a whole. All NULL until a walk records them, and
        nothing here changes what a walk lists, downloads or skips.
        """
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(icloud_inventory)")}
        for column, kind in (
            ("walk_run", "INTEGER"), ("walk_rank", "INTEGER"), ("walk_record_id", "TEXT"),
            ("full_run", "INTEGER"), ("full_rank", "INTEGER"), ("full_record_id", "TEXT"),
        ):
            if column not in columns:  # a retried migration finds the column already there
                self.conn.execute(f"ALTER TABLE icloud_inventory ADD COLUMN {column} {kind}")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS icloud_inventory_full_record ON icloud_inventory (account, full_record_id)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS icloud_listing_state (
                account TEXT PRIMARY KEY,
                full_run INTEGER NOT NULL,
                read INTEGER NOT NULL,
                first_rank INTEGER,
                last_rank INTEGER,
                server_count INTEGER,
                token_last TEXT,
                recorded_at TEXT NOT NULL
            )
            """
        )

    def _migrate_v23_to_v24(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 24:
                self._add_v24_columns()
                self._set_version(24)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v22_to_v23(self) -> None:
        """Forget the ambiguous-zone decisions so the next `dates` pass judges them again.

        Before v23 an EXIF offset of "Z" (what iOS writes for Greenwich
        time) read as no zone recorded, so a still whose camera time
        agreed with iCloud only under UTC was held `ambiguous`. The reader
        now takes "Z" as UTC, but a held file's decision is kept until its
        bytes change, so those rows are dropped here and `undecided_files`
        picks them up again. The owner's own corrections are never touched.
        The `needs_review` rows stay: they leave the Needs Review section
        once the file is placed, and the next hold replaces them.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 23:
                self.conn.execute(
                    "DELETE FROM dates WHERE confidence = ? AND source IS NOT ? AND note LIKE ?",
                    ("medium", DATE_SOURCE_OWNER, f"%{AMBIGUOUS_ZONE_NOTE}%"),
                )
                self._set_version(23)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v25_tables(self) -> None:
        """The v25 DDL (`superseded_hashes`, `library_removed`, `library_mismatches`), inside the caller's transaction.

        The library scan's three memories. `superseded_hashes` keeps the
        bytes a file held before the owner edited it in place, with the
        source asset they came from, so the downloader does not fetch the
        original again as if it were new. `library_removed` is the owner's
        deletion by hand: the `files` row stays (its hash stays remembered)
        and the file leaves Photos. `library_mismatches` is a file sitting
        in a folder that clearly does not match its date.
        """
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS superseded_hashes (
                sha256 TEXT NOT NULL,
                account TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                file_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                superseded_at TEXT NOT NULL,
                run_id INTEGER,
                PRIMARY KEY (sha256, file_id)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS superseded_hashes_source ON superseded_hashes (account, asset_id)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS library_removed (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                removed_at TEXT NOT NULL,
                run_id INTEGER
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS library_mismatches (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                path TEXT NOT NULL,
                folder_year TEXT NOT NULL,
                folder_month TEXT NOT NULL,
                decided_year TEXT NOT NULL,
                decided_month TEXT NOT NULL,
                chosen TEXT NOT NULL,
                noted_at TEXT NOT NULL,
                run_id INTEGER,
                left_at TEXT
            )
            """
        )

    def _migrate_v24_to_v25(self) -> None:
        """Add the library scan's three tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_schema`.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 25:
                self._create_v25_tables()
                self._set_version(25)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v26_tables(self) -> None:
        """The v26 DDL the documented contract, the faces-first People page), inside the caller's transaction.

        Two columns and eight tables. Nothing here is a group PhotoFlow
        made that lasts: `face_twins` and `face_leads` are worked out again
        from the faces themselves whenever they are stale, and the only
        people are the ones the owner named.
        """
        for table, column in (("faces", "dismissal_id"), ("people", "cover_face_id")):
            if column not in {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}:  # a retried migration finds it there
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")
        self.conn.execute("CREATE INDEX IF NOT EXISTS faces_dismissal ON faces (dismissal_id) WHERE dismissal_id IS NOT NULL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS face_twins (
                face_id INTEGER PRIMARY KEY,
                lead_id INTEGER NOT NULL,
                distance REAL NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS face_twins_lead ON face_twins (lead_id, distance)")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS face_leads (
                face_id INTEGER PRIMARY KEY,
                faces INTEGER NOT NULL DEFAULT 1,
                person_id INTEGER,
                person_distance REAL,
                offer_rank INTEGER
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS face_leads_size ON face_leads (offer_rank, faces DESC, face_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS face_leads_person ON face_leads (person_id, faces DESC, face_id)")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS face_not_person (
                face_id INTEGER NOT NULL,
                person_id INTEGER NOT NULL,
                set_at TEXT NOT NULL,
                PRIMARY KEY (face_id, person_id)
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS face_not_person_person ON face_not_person (person_id)")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS face_dismissals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL,
                faces INTEGER NOT NULL DEFAULT 0,
                dismissed_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS people_undo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                summary TEXT NOT NULL,
                faces INTEGER NOT NULL DEFAULT 0,
                detail_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS face_removals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                name TEXT,
                faces INTEGER NOT NULL DEFAULT 0,
                photos INTEGER NOT NULL DEFAULT 0,
                removed_at TEXT NOT NULL,
                erase_after TEXT NOT NULL,
                detail_json TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS removed_faces (
                removal_id INTEGER NOT NULL,
                id INTEGER PRIMARY KEY,
                file_id INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                box_json TEXT NOT NULL,
                landmarks_json TEXT NOT NULL DEFAULT '[]',
                score REAL NOT NULL DEFAULT 0,
                embedding BLOB NOT NULL,
                crop_key TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                described_by TEXT NOT NULL DEFAULT '',
                detected_at TEXT NOT NULL,
                rejected_at TEXT,
                dismissal_id INTEGER
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS removed_faces_removal ON removed_faces (removal_id)")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS face_match_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                stale INTEGER NOT NULL DEFAULT 1,
                edits INTEGER NOT NULL DEFAULT 0,
                matched_at TEXT,
                faces INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.execute("INSERT OR IGNORE INTO face_match_state (id, stale, edits) VALUES (1, 1, 0)")

    def _migrate_v25_to_v26(self) -> None:
        """Add the faces-first tables, and drop the groups PhotoFlow made on its own the documented contract.

        Up to v25 the face pass strung faces into "suggested" people, and
        a name given to one of those went on every face in it. From v26
        the only people are the ones the owner named, holding only the
        faces the owner confirmed. An old approval was a click on a whole
        chained group, so it is not the owner's word for each face. This
        step keeps the name of every person who has one, drops every face
        link (approved or suggested) and every person with no name. Every
        face stays, in no person, and is offered again under the new rules. A face the owner rejected becomes a dismissal of
        its own, so it shows in the Dismissed list and can be brought
        back. No face, embedding or crop is deleted. One transaction; the
        `.bak-v25` copy was taken by `_init_schema`.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() < 26:
                self._create_v26_tables()
                self.conn.execute("DELETE FROM person_faces")
                self.conn.execute("DELETE FROM people WHERE name IS NULL OR name = ''")
                self.conn.execute("UPDATE people SET state = ?", (PERSON_APPROVED,))
                rejected = self.conn.execute("SELECT id, rejected_at FROM faces WHERE rejected_at IS NOT NULL ORDER BY id").fetchall()
                for face_id, stamp in rejected:
                    cursor = self.conn.execute(
                        "INSERT INTO face_dismissals (lead_id, faces, dismissed_at) VALUES (?, 1, ?)", (int(face_id), str(stamp))
                    )
                    self.conn.execute("UPDATE faces SET dismissal_id = ? WHERE id = ?", (int(cursor.lastrowid), int(face_id)))
                self._set_version(26)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v2_tables(self) -> None:
        """The v2 DDL (the `files` table), inside the caller's transaction.

        Does not write the version row: the caller decides which version the
        catalog is once every table it needs exists.
        """
        self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        self.conn.execute(
            """
            CREATE TABLE files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT NOT NULL,
                account TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'original',
                dest_path TEXT NOT NULL UNIQUE,
                byte_size INTEGER,
                recorded_at TEXT
            )
            """
        )
        self.conn.execute("CREATE INDEX files_sha256 ON files (sha256)")
        self.conn.execute("CREATE INDEX files_source ON files (account, asset_id, role)")

    def _create_v3_tables(self) -> None:
        """The v3 DDL (`runs` and `icloud_inventory`), inside the caller's transaction."""
        self.conn.execute(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                period TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                counts_json TEXT
            )
            """
        )
        self.conn.execute("CREATE INDEX runs_account ON runs (account, id)")
        self.conn.execute(
            """
            CREATE TABLE icloud_inventory (
                account TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                apple_checksum TEXT,
                byte_size INTEGER,
                filename TEXT,
                item_type TEXT,
                asset_date TEXT,
                added_date TEXT,
                first_seen_run INTEGER NOT NULL,
                last_seen_run INTEGER NOT NULL,
                gone_at TEXT,
                PRIMARY KEY (account, asset_id)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX icloud_inventory_last_seen ON icloud_inventory (account, last_seen_run)"
        )

    def _add_v4_columns(self) -> None:
        """The v4 DDL (`runs.kind`), inside the caller's transaction.

        A default rather than a backfill: every row that exists before this
        column does was written by `download`, so the default is the truth
        about them and no UPDATE is needed.
        """
        self.conn.execute(
            f"ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT '{RUN_KIND_DOWNLOAD}'"
        )
        self.conn.execute("CREATE INDEX runs_account_kind ON runs (account, kind, id)")

    def _create_v5_tables(self) -> None:
        """The v5 DDL (`dates`), inside the caller's transaction."""
        self.conn.execute(
            """
            CREATE TABLE dates (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                confidence TEXT NOT NULL,
                chosen TEXT,
                source TEXT,
                candidates_json TEXT NOT NULL,
                content_identifier TEXT,
                paired_with INTEGER,
                note TEXT NOT NULL DEFAULT '',
                decided_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX dates_confidence ON dates (confidence)")
        self.conn.execute("CREATE INDEX dates_content_identifier ON dates (content_identifier)")

    def _create_v6_tables(self) -> None:
        """The v6 DDL (`placements` and `needs_review`), inside the caller's transaction."""
        self.conn.execute(
            """
            CREATE TABLE placements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                source_path TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                state TEXT NOT NULL,
                reason TEXT NOT NULL,
                chosen TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute("CREATE INDEX placements_file ON placements (file_id, id)")
        self.conn.execute("CREATE INDEX placements_state ON placements (state, id)")
        self.conn.execute(
            """
            CREATE TABLE needs_review (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                reason TEXT NOT NULL,
                confidence TEXT,
                candidates_json TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                held_at TEXT NOT NULL,
                resolved_date TEXT,
                resolved_how TEXT,
                resolved_at TEXT
            )
            """
        )

    def _create_v7_tables(self) -> None:
        """The v7 DDL (`local_inventory` and `duplicates`), inside the caller's transaction."""
        self.conn.execute(
            """
            CREATE TABLE local_inventory (
                source TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                byte_size INTEGER,
                mtime TEXT,
                first_seen_run INTEGER NOT NULL,
                last_seen_run INTEGER NOT NULL,
                gone_at TEXT,
                PRIMARY KEY (source, relative_path)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX local_inventory_asset ON local_inventory (source, asset_id)"
        )
        self.conn.execute(
            """
            CREATE TABLE duplicates (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                duplicate_of INTEGER NOT NULL,
                library_path TEXT NOT NULL,
                marked_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX duplicates_sha256 ON duplicates (sha256)")

    def _create_v8_tables(self) -> None:
        """The v8 DDL (`verify_results`), inside the caller's transaction."""
        self.conn.execute(
            """
            CREATE TABLE verify_results (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                class TEXT NOT NULL,
                reason TEXT NOT NULL,
                run_id INTEGER NOT NULL,
                checked_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX verify_results_class ON verify_results (class)")

    def _create_v9_tables(self) -> None:
        """The v9 DDL (`perceptual_hashes`, `variant_groups`, `variant_members`), inside the caller's transaction."""
        self.conn.execute(
            """
            CREATE TABLE perceptual_hashes (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                phash INTEGER NOT NULL,
                width INTEGER,
                height INTEGER,
                pending INTEGER NOT NULL DEFAULT 1,
                computed_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX perceptual_hashes_pending ON perceptual_hashes (pending)")
        self.conn.execute("CREATE INDEX perceptual_hashes_sha256 ON perceptual_hashes (sha256)")
        self.conn.execute(
            """
            CREATE TABLE variant_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keeper_sha256 TEXT NOT NULL,
                keeper_file_id INTEGER NOT NULL,
                max_distance INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE variant_members (
                sha256 TEXT PRIMARY KEY,
                group_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                distance INTEGER NOT NULL,
                width INTEGER,
                height INTEGER,
                format TEXT NOT NULL DEFAULT '',
                byte_size INTEGER
            )
            """
        )
        self.conn.execute("CREATE INDEX variant_members_group ON variant_members (group_id)")

    def _create_v10_tables(self) -> None:
        """The v10 DDL (`date_history`, `date_corrections`), inside the caller's transaction.

        Slice 12. `date_history` keeps every `dates` row a correction or an
        undo replaced, verbatim, with what replaced it; `date_corrections`
        is one row per owner correction naming every file it covered. Rows
        are only ever appended, so the chain of decisions for a file is
        never lost.
        """
        self.conn.execute(
            """
            CREATE TABLE date_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                confidence TEXT NOT NULL,
                chosen TEXT,
                source TEXT,
                candidates_json TEXT NOT NULL,
                content_identifier TEXT,
                paired_with INTEGER,
                note TEXT NOT NULL DEFAULT '',
                decided_at TEXT NOT NULL,
                superseded_at TEXT NOT NULL,
                superseded_by TEXT NOT NULL,
                correction_id INTEGER NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX date_history_file ON date_history (file_id, id)")
        self.conn.execute(
            """
            CREATE TABLE date_corrections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                chosen TEXT NOT NULL,
                how TEXT NOT NULL,
                member_ids_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                undone_at TEXT
            )
            """
        )
        self.conn.execute("CREATE INDEX date_corrections_file ON date_corrections (file_id, id)")

    def _create_v11_tables(self) -> None:
        """The v11 DDL (`classifications`), inside the caller's transaction.

        Slice 13. One row per judged file: the kind the rules gave with its
        confidence and evidence, made from `sha256` (the bytes and the grid
        thumbnail judged), and the owner's kind when the owner has spoken,
        which outlives a change of bytes and is never written by a pass.
        """
        self.conn.execute(
            """
            CREATE TABLE classifications (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                kind TEXT NOT NULL,
                confidence TEXT NOT NULL,
                evidence_json TEXT NOT NULL DEFAULT '[]',
                judged_at TEXT NOT NULL,
                owner_kind TEXT,
                owner_set_at TEXT,
                rules TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute("CREATE INDEX classifications_kind ON classifications (kind)")

    def _create_v12_tables(self) -> None:
        """The v12 DDL (`consolidations`, `consolidation_members`), inside the caller's transaction.

        Slice 15. One row per consolidation the owner approved, and one per
        copy it moved aside. Rows are only ever appended or have their state
        advanced; a consolidation that is undone keeps its row with
        `undone_at` set, so the chain of decisions for a group is never lost.
        """
        self.conn.execute(
            """
            CREATE TABLE consolidations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_kind TEXT NOT NULL,
                group_key TEXT NOT NULL,
                keeper_file_id INTEGER NOT NULL,
                who TEXT NOT NULL,
                via TEXT NOT NULL DEFAULT '',
                evidence_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                undone_at TEXT,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute("CREATE INDEX consolidations_group ON consolidations (group_kind, group_key, id)")
        self.conn.execute(
            """
            CREATE TABLE consolidation_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                consolidation_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                library_path TEXT NOT NULL,
                set_aside_path TEXT NOT NULL,
                state TEXT NOT NULL,
                moved_at TEXT,
                restored_at TEXT,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute("CREATE INDEX consolidation_members_file ON consolidation_members (file_id, id)")
        self.conn.execute("CREATE INDEX consolidation_members_owner ON consolidation_members (consolidation_id)")

    def _create_v13_tables(self) -> None:
        """The v13 DDL (`albums`, `album_members`), inside the caller's transaction.

        Slice 16. An album is a name and a kind; a membership is one
        `(album, file)` pair, once. Neither table names a path, and no
        other table reads them: a file is in an album or it is not, and
        where it sits on disk is the journal's business, not this one's.
        """
        self.conn.execute(
            """
            CREATE TABLE albums (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                created_at TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                UNIQUE (kind, name)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE album_members (
                album_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                added_at TEXT NOT NULL,
                PRIMARY KEY (album_id, file_id)
            )
            """
        )
        self.conn.execute("CREATE INDEX album_members_file ON album_members (file_id, album_id)")

    def _create_v14_tables(self) -> None:
        """The v14 DDL (`ai_profiles`, `ai_validations`, `ai_authorizations`), inside the caller's transaction.

        Slice 17. A profile names a provider, a model and an address and
        never a key; a validation is what the server said once; an
        authorization is the owner's recorded word, with the wording shown,
        kept after revocation so the record of what was allowed when
        survives.
        """
        self.conn.execute(
            """
            CREATE TABLE ai_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL,
                model TEXT NOT NULL,
                base_url TEXT NOT NULL,
                capabilities_json TEXT NOT NULL DEFAULT '[]',
                cloud_override INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE ai_validations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                checked_at TEXT NOT NULL,
                ok INTEGER NOT NULL,
                provider_type TEXT NOT NULL,
                model TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                capabilities_json TEXT NOT NULL DEFAULT '{}',
                message TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self.conn.execute("CREATE INDEX ai_validations_profile ON ai_validations (profile_id, id)")
        self.conn.execute(
            """
            CREATE TABLE ai_authorizations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                payload_kind TEXT NOT NULL,
                wording TEXT NOT NULL,
                granted_at TEXT NOT NULL,
                via TEXT NOT NULL DEFAULT '',
                revoked_at TEXT
            )
            """
        )
        self.conn.execute("CREATE INDEX ai_authorizations_profile ON ai_authorizations (profile_id, payload_kind, id)")

    def _create_v15_tables(self) -> None:
        """The v15 DDL (`ai_captions`, `ai_embeddings`), inside the caller's transaction.

        Slice 19. A caption is a short description of one file's current
        bytes from a vision model; an embedding is the vector of its caption
        and catalog words. Both name the profile, provider type, model and
        version that made them, so a stale row can be told from a fresh one
        and "Forget AI index" has exactly two tables to empty.
        """
        self.conn.execute(
            """
            CREATE TABLE ai_captions (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                caption TEXT NOT NULL,
                provider TEXT NOT NULL,
                provider_type TEXT NOT NULL,
                model TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                accepted INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE ai_embeddings (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                text TEXT NOT NULL,
                vector BLOB NOT NULL,
                dims INTEGER NOT NULL,
                provider TEXT NOT NULL,
                provider_type TEXT NOT NULL,
                model TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )

    def _create_v16_tables(self) -> None:
        """The v16 DDL (`ai_suggestions`, `ai_suggestion_members`, `tags`), inside the caller's transaction.

        Slice 20. A suggestion is a proposal and never an action: it names
        who made it (or nobody, for a time and distance cluster), what it
        was made from, and the owner's answer once he gives one. A tag row
        exists only because the owner accepted a tag suggestion.
        """
        self.conn.execute(
            """
            CREATE TABLE ai_suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                key TEXT NOT NULL UNIQUE,
                file_id INTEGER,
                text TEXT NOT NULL DEFAULT '',
                confidence REAL,
                provider TEXT NOT NULL DEFAULT '',
                provider_type TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'suggested',
                decided_at TEXT,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                applied_album_id INTEGER
            )
            """
        )
        self.conn.execute("CREATE INDEX ai_suggestions_state ON ai_suggestions (state, kind, id)")
        self.conn.execute("CREATE INDEX ai_suggestions_file ON ai_suggestions (file_id)")
        self.conn.execute(
            """
            CREATE TABLE ai_suggestion_members (
                suggestion_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                PRIMARY KEY (suggestion_id, file_id)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE tags (
                file_id INTEGER NOT NULL,
                tag TEXT NOT NULL,
                created_at TEXT NOT NULL,
                suggestion_id INTEGER,
                PRIMARY KEY (file_id, tag)
            )
            """
        )
        self.conn.execute("CREATE INDEX tags_tag ON tags (tag, file_id)")

    def _create_v17_tables(self) -> None:
        """The v17 DDL (`comparisons`, `comparison_results`), inside the caller's transaction.

        Slice 21. A comparison is one task asked of several profiles over a
        few targets; every cell keeps the exact prompt, the raw output, the
        time, the usage the provider reported and a confidence only when
        the provider gave one, and stays a suggestion until the owner
        accepts or declines it.
        """
        self.conn.execute(
            """
            CREATE TABLE comparisons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task TEXT NOT NULL,
                settings_json TEXT NOT NULL DEFAULT '{}',
                profiles_json TEXT NOT NULL DEFAULT '[]',
                targets_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL DEFAULT 'running'
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE comparison_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                profile TEXT NOT NULL,
                provider_type TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL DEFAULT '',
                locality TEXT NOT NULL DEFAULT '',
                target_kind TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                prompt TEXT NOT NULL DEFAULT '',
                output TEXT NOT NULL DEFAULT '',
                ms INTEGER NOT NULL DEFAULT 0,
                usage_json TEXT,
                confidence_json TEXT,
                outcome TEXT NOT NULL DEFAULT 'answered',
                error TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'suggested',
                decided_at TEXT
            )
            """
        )
        self.conn.execute("CREATE INDEX comparison_results_run ON comparison_results (run_id, target_kind, target_id, id)")

    def _create_v18_tables(self) -> None:
        """The v18 DDL (`exports`, `export_files`, `export_exclusions`), inside the caller's transaction.

        Slice 22. An export is a derived copy of chosen library files under
        an export root; these rows are its history, the files each
        generation wrote, and the owner's per-file flag to leave a file out.
        """
        self.conn.execute(
            """
            CREATE TABLE exports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                selection_json TEXT NOT NULL DEFAULT '{}',
                options_json TEXT NOT NULL DEFAULT '{}',
                root TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                counts_json TEXT NOT NULL DEFAULT '{}',
                outcome TEXT NOT NULL DEFAULT 'running'
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE export_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                export_id INTEGER NOT NULL,
                file_id INTEGER NOT NULL,
                source_path TEXT NOT NULL,
                source_sha256 TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                dest_sha256 TEXT NOT NULL,
                conversion TEXT NOT NULL,
                capture_date TEXT,
                came_from TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                written_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX export_files_dest ON export_files (dest_path, source_sha256)")
        self.conn.execute("CREATE INDEX export_files_export ON export_files (export_id, id)")
        self.conn.execute(
            """
            CREATE TABLE export_exclusions (
                file_id INTEGER PRIMARY KEY,
                marked_at TEXT NOT NULL
            )
            """
        )

    def _migrate_v17_to_v18(self) -> None:
        """Add the three export tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 18:
                self.conn.execute("COMMIT")
                return
            self._create_v18_tables()
            self._set_version(18)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _create_v19_tables(self) -> None:
        """The v19 DDL (`face_scans`, `faces`, `people`, `person_faces`), inside the caller's transaction.

        Slice 18. A scan says a file was looked at and by what; a face is a
        box, an embedding and a crop key; a person is a group the owner may
        name; a link is a face in a person, suggested or approved. No path
        is stored and nothing moves because of these rows.
        """
        self.conn.execute(
            """
            CREATE TABLE face_scans (
                file_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                faces INTEGER NOT NULL DEFAULT 0,
                scanned_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE faces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                version TEXT NOT NULL DEFAULT '',
                box_json TEXT NOT NULL,
                landmarks_json TEXT NOT NULL DEFAULT '[]',
                score REAL NOT NULL DEFAULT 0,
                embedding BLOB NOT NULL,
                crop_key TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                described_by TEXT NOT NULL DEFAULT '',
                detected_at TEXT NOT NULL,
                rejected_at TEXT
            )
            """
        )
        self.conn.execute("CREATE INDEX faces_file ON faces (file_id, id)")
        self.conn.execute(
            """
            CREATE TABLE people (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT,
                state TEXT NOT NULL DEFAULT 'suggested',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE person_faces (
                face_id INTEGER PRIMARY KEY,
                person_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'suggested',
                set_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute("CREATE INDEX person_faces_person ON person_faces (person_id, state)")

    def _create_v20_tables(self) -> None:
        """The v20 DDL (`icloud_hashes`, `files.version`, `icloud_inventory.has_complement`, `original_version` and `complement_version`), inside the caller's transaction.

        Slice 24. A hash is the SHA-256 of an iCloud original PhotoFlow
        downloaded only to compare, with the content version of those bytes
        (`AssetObservation.content_version`). `files.version` is the same for
        a downloaded copy (NULL for a copy recorded before v20, which is
        therefore never current).
        `has_complement` is NULL until a walk describes the asset again: the
        coverage layer will not call an account fully hashed while it does
        not know whether a video half exists.
        """
        if "icloud_hashes" not in self._tables():
            self.conn.execute(
                """
                CREATE TABLE icloud_hashes (
                    account TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'original',
                    sha256 TEXT NOT NULL,
                    byte_size INTEGER NOT NULL,
                    version TEXT,
                    hashed_at TEXT NOT NULL,
                    run_id INTEGER,
                    PRIMARY KEY (account, asset_id, role)
                )
                """
            )
            self.conn.execute("CREATE INDEX icloud_hashes_sha256 ON icloud_hashes (sha256)")
        if "version" not in {row[1] for row in self.conn.execute("PRAGMA table_info(icloud_hashes)")}:
            self.conn.execute("ALTER TABLE icloud_hashes ADD COLUMN version TEXT")
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(icloud_inventory)")}
        if "has_complement" not in columns:
            self.conn.execute("ALTER TABLE icloud_inventory ADD COLUMN has_complement INTEGER")
        for column in ("original_version", "complement_version"):
            if column not in columns:
                self.conn.execute(f"ALTER TABLE icloud_inventory ADD COLUMN {column} TEXT")
        if "version" not in {row[1] for row in self.conn.execute("PRAGMA table_info(files)")}:
            self.conn.execute("ALTER TABLE files ADD COLUMN version TEXT")

    def _migrate_v19_to_v20(self) -> None:
        """Add `icloud_hashes`, `files.version` and the inventory's `has_complement`, `original_version`, `complement_version`. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 20:
                self.conn.execute("COMMIT")
                return
            self._create_v20_tables()
            self._set_version(20)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v18_to_v19(self) -> None:
        """Add the four face tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 19:
                self.conn.execute("COMMIT")
                return
            self._create_v19_tables()
            self._set_version(19)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v16_to_v17(self) -> None:
        """Add the two comparison tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 17:
                self.conn.execute("COMMIT")
                return
            self._create_v17_tables()
            columns = {row[1] for row in self.conn.execute("PRAGMA table_info(ai_captions)")}
            if "accepted" not in columns:
                self.conn.execute("ALTER TABLE ai_captions ADD COLUMN accepted INTEGER NOT NULL DEFAULT 0")
            self._set_version(17)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v15_to_v16(self) -> None:
        """Add the suggestion and tag tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 16:
                self.conn.execute("COMMIT")
                return
            self._create_v16_tables()
            self._set_version(16)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v14_to_v15(self) -> None:
        """Add the two semantic index tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 15:
                self.conn.execute("COMMIT")
                return
            self._create_v15_tables()
            self._set_version(15)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v13_to_v14(self) -> None:
        """Add the three AI tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 14:
                self.conn.execute("COMMIT")
                return
            self._create_v14_tables()
            self._set_version(14)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v12_to_v13(self) -> None:
        """Add the two album tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 13:
                self.conn.execute("COMMIT")
                return
            self._create_v13_tables()
            self._set_version(13)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v11_to_v12(self) -> None:
        """Add the two consolidation tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 12:
                self.conn.execute("COMMIT")
                return
            self._create_v12_tables()
            self._set_version(12)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v10_to_v11(self) -> None:
        """Add the classifications table. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the table already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 11:
                self.conn.execute("COMMIT")
                return
            self._create_v11_tables()
            self._set_version(11)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v9_to_v10(self) -> None:
        """Add the two correction tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 10:
                self.conn.execute("COMMIT")
                return
            self._create_v10_tables()
            self._set_version(10)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v8_to_v9(self) -> None:
        """Add the three variant tables. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 9:
                self.conn.execute("COMMIT")
                return
            self._create_v9_tables()
            self._set_version(9)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v7_to_v8(self) -> None:
        """Add `verify_results`. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the table already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 8:
                self.conn.execute("COMMIT")
                return
            self._create_v8_tables()
            self._set_version(8)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v6_to_v7(self) -> None:
        """Add `local_inventory` and `duplicates`. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 7:
                self.conn.execute("COMMIT")
                return
            self._create_v7_tables()
            self._set_version(7)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v5_to_v6(self) -> None:
        """Add `placements` and `needs_review`. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the tables already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 6:
                self.conn.execute("COMMIT")
                return
            self._create_v6_tables()
            self._set_version(6)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v4_to_v5(self) -> None:
        """Add `dates`. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the table already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 5:
                self.conn.execute("COMMIT")
                return
            self._create_v5_tables()
            self._set_version(5)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v3_to_v4(self) -> None:
        """Add `runs.kind`. Nothing else moves.

        One transaction; the backup copy was taken by `_init_db`. A second
        connection that finds the column already there has nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 4:
                self.conn.execute("COMMIT")
                return
            self._add_v4_columns()
            self._set_version(4)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v2_to_v3(self) -> None:
        """Add `runs` and `icloud_inventory`. Nothing in `files` moves.

        One transaction, like the v1 step: a crash inside it leaves a v2
        catalog and the next open runs this again. The backup copy was taken
        by `_init_db` before the first step.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self._current_version() >= 3:
                # Another connection (the GUI opens one per thread) got here
                # first while this one was waiting for the lock. Its work is
                # this work; nothing to redo.
                self.conn.execute("COMMIT")
                return
            self._create_v3_tables()
            self._set_version(3)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _migrate_v1_to_v2(self) -> None:
        """Rebuild `files` without the sha256 uniqueness, keeping every row.

        The file copy (`_init_db`) comes first and is never removed by
        photoflow. The rebuild itself is one transaction (SQLite DDL is transactional), so a
        failure or a crash anywhere inside it leaves the v1 table exactly as
        it was, and the next open starts the migration again. A `files_v1`
        table left behind by an interrupted run is picked up and finished.

        Two things v1 allowed have to be resolved here:

        * Two v1 rows could name the same `dest_path` (a staged file deleted,
          then different bytes installed under the same name). Only the
          newest row can describe the file on disk, so it is the one kept;
          the older ones survive in the backup copy.
        * Role is not stored in v1. For two rows sharing `(account,
          asset_id)`, the one whose path carries the video suffix the adapter
          gives a Live Photo's motion half is the complement; when that does
          not decide it, the later row is. A lone row is called `original`.
          A wrong label is corrected by the next download that matches the
          row's bytes, because matching is by `(account, asset_id, sha256)`
          and never by role.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            tables = self._tables()
            if "files_v1" not in tables:
                self.conn.execute("ALTER TABLE files RENAME TO files_v1")
            elif "files" in tables:
                # An earlier attempt got past the rename and died. Nothing in
                # that half-built table is trusted; rebuild from `files_v1`.
                self.conn.execute("DROP TABLE files")
            self.conn.execute("DROP INDEX IF EXISTS files_sha256")
            self.conn.execute("DROP INDEX IF EXISTS files_source")
            self._create_v2_tables()
            self._set_version(2)
            self.conn.execute(
                """
                INSERT INTO files (id, sha256, account, asset_id, role, dest_path, byte_size)
                SELECT id, sha256, COALESCE(account, ''), COALESCE(asset_id, ''),
                       'original', dest_path, byte_size
                FROM files_v1
                WHERE dest_path IS NOT NULL
                  AND id = (
                    SELECT MAX(id) FROM files_v1 AS newest
                    WHERE newest.dest_path = files_v1.dest_path
                  )
                ORDER BY id
                """
            )
            for complement_id in self._infer_complement_ids():
                self.conn.execute("UPDATE files SET role = 'complement' WHERE id = ?", (complement_id,))
            self.conn.execute("DROP TABLE files_v1")
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _infer_complement_ids(self) -> list[int]:
        """Which migrated rows are a Live Photo's video half.

        Decided per `(account, asset_id)` pair with exactly two rows. The row
        whose path ends in the adapter's video suffix is the complement when
        exactly one of the pair does; otherwise the later row is, because v1
        staged the still before its sidecar whenever both landed in one run.
        """
        rows = self.conn.execute(
            "SELECT id, account, asset_id, dest_path FROM files ORDER BY account, asset_id, id"
        ).fetchall()
        groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for row in rows:
            groups.setdefault((row["account"], row["asset_id"]), []).append(row)
        complements: list[int] = []
        for pair in groups.values():
            if len(pair) != 2:
                continue
            video = [row for row in pair if row["dest_path"].upper().endswith(".MOV")]
            chosen = video[0] if len(video) == 1 else pair[1]
            complements.append(int(chosen["id"]))
        return complements

    @property
    def schema_version(self) -> int:
        return self._current_version()

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def has_hash(self, sha256: str) -> bool:
        """Whether any recorded file, from any source, has these bytes.

        Also true for bytes a recorded file held before the owner edited it
        in place (`superseded_hashes`, schema v25): the catalog still
        remembers them, so the original is not new.
        """
        cursor = self.conn.execute("SELECT 1 FROM files WHERE sha256 = ? LIMIT 1", (sha256,))
        if cursor.fetchone() is not None:
            return True
        cursor = self.conn.execute("SELECT 1 FROM superseded_hashes WHERE sha256 = ? LIMIT 1", (sha256,))
        return cursor.fetchone() is not None

    def owner_settled_copy(self, account: str, asset_id: str, sha256: str) -> CopyRecord | None:
        """The row for these bytes of one source asset when the owner's own act on the library settled them (schema v25).

        Either the owner deleted the file from the library folder by hand
        (`library_removed`) or edited it in place so the original bytes are
        `superseded_hashes`. The downloader treats a fetch of such bytes as
        already recorded: the decision was the owner's, and it is not put
        back. None when the owner did neither.
        """
        row = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files JOIN library_removed AS lr ON lr.file_id = files.id
            WHERE files.account = ? AND files.asset_id = ? AND files.sha256 = ?
            ORDER BY files.id LIMIT 1
            """,
            (account, asset_id, sha256),
        ).fetchone()
        if row is None:
            row = self.conn.execute(
                """
                SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                       files.sha256, files.byte_size
                FROM superseded_hashes AS s JOIN files ON files.id = s.file_id
                WHERE s.account = ? AND s.asset_id = ? AND s.sha256 = ?
                ORDER BY files.id LIMIT 1
                """,
                (account, asset_id, sha256),
            ).fetchone()
        return _copy_record(row) if row else None

    def hash_for_path(self, path: str) -> str | None:
        cursor = self.conn.execute("SELECT sha256 FROM files WHERE dest_path = ?", (path,))
        row = cursor.fetchone()
        return row[0] if row else None

    def copy_for_path(self, path: str) -> CopyRecord | None:
        """The recorded file at this path, with the source asset that owns it."""
        row = self.conn.execute(
            "SELECT id, account, asset_id, role, dest_path, sha256, byte_size "
            "FROM files WHERE dest_path = ?",
            (path,),
        ).fetchone()
        return _copy_record(row) if row else None

    def copy_by_id(self, file_id: int) -> CopyRecord | None:
        """The recorded file with this `files.id`, or None."""
        row = self.conn.execute(
            "SELECT id, account, asset_id, role, dest_path, sha256, byte_size "
            "FROM files WHERE id = ?",
            (file_id,),
        ).fetchone()
        return _copy_record(row) if row else None

    def copies_of(self, sha256: str) -> list[CopyRecord]:
        """Every recorded file with these bytes, oldest first."""
        rows = self.conn.execute(
            "SELECT id, account, asset_id, role, dest_path, sha256, byte_size "
            "FROM files WHERE sha256 = ? ORDER BY id",
            (sha256,),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def copies_for_source(self, account: str, asset_id: str) -> list[CopyRecord]:
        """Every recorded file for one source asset, both roles, oldest first."""
        rows = self.conn.execute(
            "SELECT id, account, asset_id, role, dest_path, sha256, byte_size "
            "FROM files WHERE account = ? AND asset_id = ? ORDER BY id",
            (account, asset_id),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def copies_for_account(self, account: str) -> list[CopyRecord]:
        """Every recorded file for one account, both roles, oldest first.

        The verify walk. Ordered by row id so an interrupted walk and its
        rerun visit the same rows in the same order.
        """
        rows = self.conn.execute(
            "SELECT id, account, asset_id, role, dest_path, sha256, byte_size "
            "FROM files WHERE account = ? "
            "AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id) "
            "ORDER BY id",
            (account,),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def recorded_paths(self) -> set[str]:
        """Every `dest_path` the catalog holds, for any account.

        Across accounts on purpose: a file in one account's staging folder
        that another account's row vouches for is recorded, whatever folder
        it sits in, and reporting it as unrecorded would be false.
        """
        return {
            row[0] for row in self.conn.execute("SELECT dest_path FROM files")
        }

    def duplicate_groups(self) -> list[list[CopyRecord]]:
        """Exact-duplicate groups: every hash recorded for more than one file."""
        hashes = [
            row[0]
            for row in self.conn.execute(
                "SELECT sha256 FROM files GROUP BY sha256 HAVING COUNT(*) > 1 ORDER BY MIN(id)"
            )
        ]
        removed = self.library_removed_ids()
        groups = [
            [copy for copy in self.copies_of(sha256) if copy.id not in removed] for sha256 in hashes
        ]
        return [group for group in groups if len(group) > 1]

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def record(
        self,
        *,
        sha256: str,
        path: str,
        account: str,
        asset_id: str,
        byte_size: int,
        role: str = "original",
        version: str | None = None,
    ) -> None:
        """Record one physical file for one source asset.

        `version` is the content version of these bytes when the adapter
        downloaded them (`AssetObservation.content_version`); it is what lets
        the coverage layer know the copy still matches what iCloud holds.

        Idempotent per source asset and content: a row already holding these
        bytes for this `(account, asset_id)` is moved to `path` (and given
        `role`, which corrects a label a v1 migration had to guess) rather
        than duplicated. That is how a managed file that went missing is
        re-staged under the same identity. A different source asset with the
        same bytes gets its own row (spec 3.3).

        A path already owned by a different row is a conflict, with one
        exception: the owner is this same source asset and role with other
        bytes, which means the asset's content changed at the source and its
        old file is no longer on disk (the adapter never reaches here while
        a verified file sits at `path`). The row is updated to the new bytes;
        the old hash remains in the audit trail and the backup. That holds
        even when another of this asset's rows already records the new
        bytes at a second path: a library staged by several versions of this
        tool can hold one asset under two names, and restoring the file one
        row describes must not be refused because the other row is intact.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.conn.execute(
                "SELECT id FROM files WHERE account = ? AND asset_id = ? AND sha256 = ? "
                "ORDER BY id",
                (account, asset_id, sha256),
            ).fetchone()
            owner = self.conn.execute(
                "SELECT id, account, asset_id, role FROM files WHERE dest_path = ?", (path,)
            ).fetchone()
            now = datetime.now(UTC).isoformat(timespec="seconds")
            owner_is_this_file = owner is not None and (
                owner["account"], owner["asset_id"], owner["role"]
            ) == (account, asset_id, role)
            if existing is not None and (owner is None or owner["id"] == existing["id"]):
                # The row that already holds these bytes for this asset: it
                # moves to `path` and takes `role` (its bytes decide its
                # label, never a guess a migration made).
                self.conn.execute(
                    "UPDATE files SET dest_path = ?, role = ?, byte_size = ?, recorded_at = ?, "
                    "version = COALESCE(?, version) WHERE id = ?",
                    (path, role, byte_size, now, version, existing["id"]),
                )
            elif owner_is_this_file:
                # This asset's own row at this path, re-staged with bytes it
                # did not hold before. The row keeps its id and path.
                self.conn.execute(
                    "UPDATE files SET sha256 = ?, byte_size = ?, recorded_at = ?, version = ? "
                    "WHERE id = ?",
                    (sha256, byte_size, now, version, owner["id"]),
                )
            elif owner is not None:
                raise CatalogConflict(f"another recorded file already owns {path}")
            else:
                self.conn.execute(
                    "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size, "
                    "recorded_at, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (sha256, account, asset_id, role, path, byte_size, now, version),
                )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # Import runs
    # ------------------------------------------------------------------

    def start_run(
        self, *, account: str, period: str, kind: str = RUN_KIND_DOWNLOAD, trigger: str | None = None
    ) -> int:
        """Record that a run began. Returns its id.

        The row is born `incomplete` with no `finished_at`. That is the
        fail-closed reading of spec 3.4: until `finish_run` says otherwise,
        the catalog's record of this run is that it did not complete, which
        is exactly right for a process that dies before reaching it.

        `kind` must be one of `RUN_KINDS`; the default is the import.
        `trigger`, for a sync, is one of `RUN_TRIGGERS`: how it was started.
        """
        if kind not in RUN_KINDS:
            raise ValueError(f"run kind {kind!r} is not one of {sorted(RUN_KINDS)}")
        if trigger is not None and trigger not in RUN_TRIGGERS:
            raise ValueError(f"run trigger {trigger!r} is not one of {sorted(RUN_TRIGGERS)}")
        cursor = self.conn.execute(
            "INSERT INTO runs (account, period, started_at, status, kind, trigger) VALUES (?, ?, ?, ?, ?, ?)",
            (account, period, _now(), RUN_INCOMPLETE, kind, trigger),
        )
        return int(cursor.lastrowid)

    def forget_run(self, run_id: int) -> None:
        """Delete a run row that said nothing (a quiet library scan): the background looks every few minutes."""
        self.conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def finish_run(self, run_id: int, *, status: str, counts: Mapping[str, object]) -> None:
        """Close a run with its final status and counts.

        `status` must be one of the closed vocabulary. The caller decides it
        from the run's actual outcome; this method only refuses a value
        outside the vocabulary and never infers one.
        """
        if status not in RUN_STATUSES:
            raise ValueError(f"run status {status!r} is not one of {sorted(RUN_STATUSES)}")
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, counts_json = ? WHERE id = ?",
            (_now(), status, json.dumps(dict(counts), sort_keys=True), run_id),
        )

    def run(self, run_id: int) -> RunRecord | None:
        row = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _run_record(row) if row else None

    def runs_for(self, account: str, kind: str | None = RUN_KIND_DOWNLOAD) -> list[RunRecord]:
        """Every run of one kind for one account, newest first. The import history.

        `kind=None` returns every kind, for tooling that wants the whole table.
        """
        if kind is None:
            rows = self.conn.execute(
                "SELECT * FROM runs WHERE account = ? ORDER BY id DESC", (account,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM runs WHERE account = ? AND kind = ? ORDER BY id DESC",
                (account, kind),
            ).fetchall()
        return [_run_record(row) for row in rows]

    def last_run(self, account: str, kind: str = RUN_KIND_DOWNLOAD) -> RunRecord | None:
        """The newest run of one kind, whatever its outcome."""
        row = self.conn.execute(
            "SELECT * FROM runs WHERE account = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (account, kind),
        ).fetchone()
        return _run_record(row) if row else None

    def last_successful_run(
        self, account: str, kind: str = RUN_KIND_DOWNLOAD, *, trigger: str | None = None
    ) -> RunRecord | None:
        """The newest run of one kind that finished `complete`. The last successful scan.

        By kind, so a clean verify never stands in for a successful import.
        `trigger` narrows to runs started that way (the since-last-sync anchor
        asks for `RUN_TRIGGER_SCHEDULED`).
        """
        row = self.conn.execute(
            "SELECT * FROM runs WHERE account = ? AND kind = ? AND status = ? "
            "AND finished_at IS NOT NULL AND (? IS NULL OR trigger = ?) ORDER BY id DESC LIMIT 1",
            (account, kind, RUN_COMPLETE, trigger, trigger),
        ).fetchone()
        return _run_record(row) if row else None

    def first_run(
        self, account: str, kind: str = RUN_KIND_DOWNLOAD, *, trigger: str | None = None
    ) -> RunRecord | None:
        """The oldest run of one kind, finished or not. What a window counts from when none ever succeeded.

        `trigger` narrows to runs started that way, as for `last_successful_run`.
        """
        row = self.conn.execute(
            "SELECT * FROM runs WHERE account = ? AND kind = ? AND (? IS NULL OR trigger = ?) "
            "ORDER BY id ASC LIMIT 1",
            (account, kind, trigger, trigger),
        ).fetchone()
        return _run_record(row) if row else None

    def last_finished_run(self, account: str, kind: str = RUN_KIND_DOWNLOAD) -> RunRecord | None:
        """The newest run of one kind that reached its own end, whatever its status.

        The newest run that reported: one that never reached `finish_run`
        recorded nothing, and one the interrupt path closed (Ctrl-C,
        shutdown, a crash: `interrupted` or `crashed` in its counts) recorded
        only that marker, so neither says anything about the files. A reader
        that wants the last known outcome of a step (the dashboard's verify
        card) asks for this and reads `last_run` only to see whether a newer
        attempt was cut short.
        """
        for row in self.conn.execute(
            "SELECT * FROM runs WHERE account = ? AND kind = ? AND finished_at IS NOT NULL "
            "ORDER BY id DESC",
            (account, kind),
        ):
            record = _run_record(row)
            if not run_was_interrupted(record.counts):
                return record
        return None

    def unfinished_runs(self, account: str, kind: str | None = RUN_KIND_DOWNLOAD) -> int:
        """Runs that never reached `finish_run`: the process died or is still going.

        By kind, defaulting to imports, so the status line that counts them
        among the import lines does not count a verify that was killed hard.
        `kind=None` counts every kind.
        """
        if kind is None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE account = ? AND finished_at IS NULL", (account,)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE account = ? AND kind = ? AND finished_at IS NULL",
                (account, kind),
            ).fetchone()
        return int(row[0])

    # ------------------------------------------------------------------
    # iCloud inventory
    # ------------------------------------------------------------------

    def observe_inventory(self, run_id: int, account: str, rows: Iterable[InventoryRow]) -> None:
        """Upsert what one walk saw, in one transaction.

        A new asset gets `first_seen_run = last_seen_run = run_id`. A known
        asset keeps its `first_seen_run`, takes the walk's current reading of
        every other field, moves `last_seen_run` forward, and loses any
        `gone_at`: an asset the walk shows is, by definition, not gone.
        Batched by the caller, because one commit per asset over a library
        of tens of thousands would add minutes of fsync to every run.

        Runs can overlap on one account (a scheduled CLI run and a GUI run),
        and their batches land in whatever order the two walks reach them.
        A batch from an older run never moves a row backwards: if a newer
        run has already seen the asset, the older run's reading of it
        (metadata and `last_seen_run` alike) is dropped, so `mark_gone` by
        the newer run cannot be tricked into calling present evidence stale.
        """
        params = [
            (
                account,
                row.asset_id,
                row.apple_checksum,
                row.byte_size,
                row.filename,
                row.item_type,
                row.asset_date,
                row.added_date,
                None if row.has_complement is None else int(row.has_complement),
                row.original_version,
                row.complement_version,
                run_id,
                run_id,
                None if row.walk_rank is None else run_id,
                row.walk_rank,
                row.walk_record_id,
            )
            for row in rows
        ]
        if not params:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO icloud_inventory (
                    account, asset_id, apple_checksum, byte_size, filename, item_type,
                    asset_date, added_date, has_complement, original_version, complement_version,
                    first_seen_run, last_seen_run, walk_run, walk_rank, walk_record_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (account, asset_id) DO UPDATE SET
                    apple_checksum = excluded.apple_checksum,
                    byte_size = excluded.byte_size,
                    filename = excluded.filename,
                    item_type = excluded.item_type,
                    asset_date = excluded.asset_date,
                    added_date = excluded.added_date,
                    has_complement = excluded.has_complement,
                    original_version = excluded.original_version,
                    complement_version = excluded.complement_version,
                    last_seen_run = excluded.last_seen_run,
                    walk_run = excluded.walk_run,
                    walk_rank = excluded.walk_rank,
                    walk_record_id = excluded.walk_record_id,
                    gone_at = NULL
                WHERE excluded.last_seen_run >= icloud_inventory.last_seen_run
                """,
                params,
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def mark_gone(self, run_id: int, account: str) -> int:
        """Mark every asset a complete walk did not show. Returns how many.

        The caller is responsible for the precondition: `run_id` walked the
        whole library and ran to its natural end. An incomplete walk must not
        reach here, because "not seen by a walk that stopped early" is not
        "gone", and a wrong `gone_at` would tell spec section 8 that iCloud
        lost a photo it still holds.

        Only rows last seen by an *earlier* run are marked. A row a later run
        has already seen (a scheduled CLI run and a GUI run can overlap on
        one account) is present by that run's evidence, whatever this walk
        saw.
        """
        cursor = self.conn.execute(
            "UPDATE icloud_inventory SET gone_at = ? "
            "WHERE account = ? AND last_seen_run < ? AND gone_at IS NULL",
            (_now(), account, run_id),
        )
        return int(cursor.rowcount)

    # ------------------------------------------------------------------
    # Listing positions (schema v24, recording only)
    # ------------------------------------------------------------------

    def listing_state(self, account: str) -> ListingState | None:
        """The latest full walk of one account's library, or None before there has been one."""
        row = self.conn.execute(
            "SELECT full_run, read, first_rank, last_rank, server_count, token_last "
            "FROM icloud_listing_state WHERE account = ?",
            (account,),
        ).fetchone()
        return None if row is None else ListingState(*tuple(row))

    def positions_before(self, account: str, asset_ids: Sequence[str]) -> dict[str, PriorPosition]:
        """What the inventory holds for these assets, for a batch the walk is about to write."""
        found: dict[str, PriorPosition] = {}
        for start in range(0, len(asset_ids), 500):
            chunk = list(asset_ids[start : start + 500])
            marks = ",".join("?" * len(chunk))
            for row in self.conn.execute(
                "SELECT asset_id, first_seen_run, full_run, full_rank, full_record_id "
                f"FROM icloud_inventory WHERE account = ? AND asset_id IN ({marks})",
                (account, *chunk),
            ):
                found[row[0]] = PriorPosition(row[1], row[2], row[3], row[4])
        return found

    def masters_at_records(self, account: str, full_run: int, record_ids: Sequence[str]) -> dict[str, str]:
        """For asset record ids the last full walk showed: the asset (master) id each one named then."""
        found: dict[str, str] = {}
        for start in range(0, len(record_ids), 500):
            chunk = list(record_ids[start : start + 500])
            marks = ",".join("?" * len(chunk))
            for row in self.conn.execute(
                "SELECT full_record_id, asset_id FROM icloud_inventory "
                f"WHERE account = ? AND full_run = ? AND full_record_id IN ({marks})",
                (account, full_run, *chunk),
            ):
                found[row[0]] = row[1]
        return found

    def absent_from_walk(self, account: str, full_run: int, run_id: int, *, sample: int) -> tuple[int, list[tuple[str, int | None]]]:
        """How many assets the last full walk showed that this complete walk did not, and a few of them with their old position."""
        where = "account = ? AND full_run = ? AND last_seen_run < ?"
        count = self.conn.execute(f"SELECT COUNT(*) FROM icloud_inventory WHERE {where}", (account, full_run, run_id)).fetchone()[0]
        rows = self.conn.execute(
            f"SELECT asset_id, full_rank FROM icloud_inventory WHERE {where} ORDER BY full_rank LIMIT ?",
            (account, full_run, run_id, sample),
        ).fetchall()
        return int(count), [(row[0], row[1]) for row in rows]

    def promote_walk(self, run_id: int, account: str, *, first_rank: int | None, last_rank: int | None,
                     server_count: int | None, token_last: str | None) -> int:
        """Make this full read the one the next walk is compared with. Returns how many positions it holds.

        One transaction, so the positions and the whole-walk row never
        disagree. Only a full read gets here: a walk that reached the end of
        the list with read plus skipped equal to iCloud's total, whatever
        iCloud's readiness check said (`listing_positions`).
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.conn.execute(
                "UPDATE icloud_inventory SET full_run = walk_run, full_rank = walk_rank, full_record_id = walk_record_id "
                "WHERE account = ? AND walk_run = ?",
                (account, run_id),
            )
            held = int(cursor.rowcount)
            self.conn.execute(
                "INSERT INTO icloud_listing_state (account, full_run, read, first_rank, last_rank, server_count, token_last, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (account) DO UPDATE SET full_run = excluded.full_run, "
                "read = excluded.read, first_rank = excluded.first_rank, last_rank = excluded.last_rank, "
                "server_count = excluded.server_count, token_last = excluded.token_last, recorded_at = excluded.recorded_at "
                "WHERE excluded.full_run >= icloud_listing_state.full_run",
                (account, run_id, held, first_rank, last_rank, server_count, token_last, _now()),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return held

    def inventory_present(self, account: str, asset_id: str) -> bool:
        """Whether a walk has seen this asset and no complete walk has since lost it.

        The repair precondition: a file can be re-staged only from a source
        asset iCloud was last seen to hold.
        """
        row = self.conn.execute(
            "SELECT 1 FROM icloud_inventory WHERE account = ? AND asset_id = ? AND gone_at IS NULL",
            (account, asset_id),
        ).fetchone()
        return row is not None

    def inventory_for(self, account: str) -> list[sqlite3.Row]:
        """Every inventory row for one account, by asset id. For tests and tooling."""
        return self.conn.execute(
            "SELECT * FROM icloud_inventory WHERE account = ? ORDER BY asset_id", (account,)
        ).fetchall()

    def inventory_totals(self, account: str) -> InventoryTotals:
        """Spec section 8 for one account: held, imported, not yet imported, gone.

        Imported means at least one `files` row for the same `(account,
        asset_id)`, either role. Presence in the inventory with no file is
        "present in iCloud but not yet imported".
        """
        present = self.conn.execute(
            "SELECT COUNT(*) FROM icloud_inventory WHERE account = ? AND gone_at IS NULL",
            (account,),
        ).fetchone()[0]
        imported = self.conn.execute(
            """
            SELECT COUNT(*) FROM icloud_inventory AS inv
            WHERE inv.account = ? AND inv.gone_at IS NULL
              AND EXISTS (
                SELECT 1 FROM files
                WHERE files.account = inv.account AND files.asset_id = inv.asset_id
              )
            """,
            (account,),
        ).fetchone()[0]
        gone = self.conn.execute(
            "SELECT COUNT(*) FROM icloud_inventory WHERE account = ? AND gone_at IS NOT NULL",
            (account,),
        ).fetchone()[0]
        return InventoryTotals(
            observed=int(present),
            imported=int(imported),
            not_imported=int(present) - int(imported),
            gone=int(gone),
        )

    # ------------------------------------------------------------------
    # Date decisions (slice 4)
    # ------------------------------------------------------------------

    def record_dates(self, rows: Iterable[DateRow]) -> None:
        """Write date decisions, in one transaction.

        One transaction so the two halves of a Live Photo pair land
        together or not at all: an interruption between them would leave a
        video half that shares a still decision the catalog does not hold.
        A row already present for the file is replaced; the previous
        decision stays in the audit log. The one exception is the owner's
        own correction (slice 12, source `owner`, made from the same bytes):
        the owner wins, and a later `dates` pass leaves it standing.
        """
        params = [
            (
                row.file_id,
                row.sha256,
                row.confidence,
                row.chosen,
                row.source,
                row.candidates_json,
                row.content_identifier,
                row.paired_with,
                row.note,
                row.decided_at or _now(),
            )
            for row in rows
        ]
        if not params:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO dates (
                    file_id, sha256, confidence, chosen, source, candidates_json,
                    content_identifier, paired_with, note, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (file_id) DO UPDATE SET
                    sha256 = excluded.sha256,
                    confidence = excluded.confidence,
                    chosen = excluded.chosen,
                    source = excluded.source,
                    candidates_json = excluded.candidates_json,
                    content_identifier = excluded.content_identifier,
                    paired_with = excluded.paired_with,
                    note = excluded.note,
                    decided_at = excluded.decided_at
                WHERE dates.source IS NOT ? OR dates.sha256 IS NOT excluded.sha256
                """,
                [(*row, DATE_SOURCE_OWNER) for row in params],
            )
            # A new date is new evidence for the variant date guard (slice
            # 11): the file's hash row is judged again on the next pass.
            self.conn.executemany(
                "UPDATE perceptual_hashes SET pending = 1 WHERE file_id = ?", [(row[0],) for row in params]
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def date_for(self, file_id: int) -> DateRow | None:
        """The decision for one file, whatever bytes it was made from."""
        row = self.conn.execute("SELECT * FROM dates WHERE file_id = ?", (file_id,)).fetchone()
        return _date_row(row) if row else None

    def current_date_for(self, copy: CopyRecord) -> DateRow | None:
        """The decision for one file if it was made from the file's current bytes."""
        if copy.id is None:
            return None
        decision = self.date_for(copy.id)
        if decision is None or decision.sha256 != copy.sha256:
            return None
        return decision

    def decided_with_identifier(self, account: str, content_identifier: str) -> list[CopyRecord]:
        """Every file of one account whose current decision carries this Content Identifier.

        The Live Photo lookup across passes and across source assets: a
        still and a video half that iCloud delivered as two assets, or that
        were decided on different runs, are found by the identifier the
        bytes carry, not by the catalog's grouping or its role labels.
        Only current decisions (made from the file's recorded bytes) count.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files JOIN dates ON dates.file_id = files.id
            WHERE files.account = ? AND dates.content_identifier = ?
              AND dates.sha256 = files.sha256
            ORDER BY files.id
            """,
            (account, content_identifier),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def undecided_files(self, account: str) -> list[CopyRecord]:
        """Every file of one account with no current date decision, oldest first.

        No `dates` row at all, or one made from bytes the row no longer
        holds. Ordered by row id so an interrupted pass and its rerun walk
        the same rows in the same order.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files LEFT JOIN dates ON dates.file_id = files.id
            WHERE files.account = ?
              AND (dates.file_id IS NULL OR dates.sha256 != files.sha256)
              AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            ORDER BY files.id
            """,
            (account,),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def dates_for_account(self, account: str, confidence: str | None = None) -> list[DateRow]:
        """Every current decision for one account, optionally of one confidence.

        The Needs Review query is `confidence="conflict"`.
        """
        sql = (
            "SELECT dates.* FROM dates JOIN files ON files.id = dates.file_id "
            "WHERE files.account = ? AND dates.sha256 = files.sha256"
        )
        params: list[object] = [account]
        if confidence is not None:
            sql += " AND dates.confidence = ?"
            params.append(confidence)
        rows = self.conn.execute(sql + " ORDER BY dates.file_id", params).fetchall()
        return [_date_row(row) for row in rows]

    def date_totals(self, account: str) -> DateTotals:
        """Counts by confidence, plus how many files have no current decision."""
        counts = {
            row[0]: int(row[1])
            for row in self.conn.execute(
                """
                SELECT dates.confidence, COUNT(*) FROM dates
                JOIN files ON files.id = dates.file_id
                WHERE files.account = ? AND dates.sha256 = files.sha256
                GROUP BY dates.confidence
                """,
                (account,),
            )
        }
        undecided = self.conn.execute(
            """
            SELECT COUNT(*) FROM files LEFT JOIN dates ON dates.file_id = files.id
            WHERE files.account = ? AND (dates.file_id IS NULL OR dates.sha256 != files.sha256)
            """,
            (account,),
        ).fetchone()[0]
        return DateTotals(
            high=counts.get("high", 0),
            medium=counts.get("medium", 0),
            low=counts.get("low", 0),
            conflict=counts.get("conflict", 0),
            none=counts.get("none", 0),
            undecided=int(undecided),
        )

    # ------------------------------------------------------------------
    # Placement journal and Needs Review (slice 5)
    # ------------------------------------------------------------------

    def unplaced_files(self, account: str) -> list[CopyRecord]:
        """Every file of one account not sitting at the library path a finished move gave it.

        A file whose finished placement named a path it no longer sits at
        (re-staged by a repair) is unplaced again. A file marked a duplicate
        for its current bytes (slice 6) is not unplaced: the library holds
        its bytes through another row. Ordered by row id so an interrupted
        pass and its rerun walk the same rows in the same order.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE files.account = ?
              AND NOT EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
              )
              AND NOT EXISTS (
                SELECT 1 FROM duplicates AS d
                WHERE d.file_id = files.id AND d.sha256 = files.sha256
              )
            ORDER BY files.id
            """,
            (account, PLACEMENT_DONE),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def open_placements(self, account: str) -> list[PlacementRow]:
        """Every journal row of one account's files that is neither done nor rolled back.

        These are moves a process did not finish. Oldest first.
        """
        marks = ", ".join("?" for _ in PLACEMENT_OPEN_STATES)
        rows = self.conn.execute(
            f"""
            SELECT p.* FROM placements AS p JOIN files ON files.id = p.file_id
            WHERE files.account = ? AND p.state IN ({marks})
            ORDER BY p.id
            """,
            (account, *PLACEMENT_OPEN_STATES),
        ).fetchall()
        return [_placement_row(row) for row in rows]

    def start_placement(
        self, *, file_id: int, sha256: str, source_path: str, dest_path: str, reason: str, chosen: str
    ) -> int:
        """Journal the intent to move one file. Returns the journal row id.

        Written and committed before anything touches the disk, so a crash
        at any later step leaves a row that says what was being attempted.
        """
        cursor = self.conn.execute(
            "INSERT INTO placements (file_id, sha256, source_path, dest_path, state, reason, "
            "chosen, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (file_id, sha256, source_path, dest_path, PLACEMENT_INTENT, reason, chosen, _now()),
        )
        return int(cursor.lastrowid)

    def set_placement_state(self, placement_id: int, state: str, *, note: str | None = None) -> None:
        """Advance (or abandon) one journal row. Terminal states get `finished_at`."""
        if state not in PLACEMENT_STATES:
            raise ValueError(f"placement state {state!r} is not one of {sorted(PLACEMENT_STATES)}")
        finished = _now() if state in (PLACEMENT_DONE, PLACEMENT_ROLLED_BACK) else None
        if note is None:
            self.conn.execute(
                "UPDATE placements SET state = ?, finished_at = ? WHERE id = ?",
                (state, finished, placement_id),
            )
        else:
            self.conn.execute(
                "UPDATE placements SET state = ?, finished_at = ?, note = ? WHERE id = ?",
                (state, finished, note, placement_id),
            )
        if state == PLACEMENT_DONE:
            # A finished placement may carry the owner's review answer, a
            # capture date the variant date guard reads (slice 11): the
            # file's hash row is judged again on the next pass.
            self.conn.execute(
                "UPDATE perceptual_hashes SET pending = 1 WHERE file_id = (SELECT file_id FROM placements WHERE id = ?)",
                (placement_id,),
            )

    def record_placed(self, placement_id: int, *, file_id: int, dest_path: str) -> None:
        """Point the file's row at its library copy and mark the journal `recorded`, atomically.

        The two writes are one transaction so the catalog can never say the
        file is at the library path without the journal knowing the move got
        that far, or the reverse. A path another row already owns is a
        `CatalogConflict`; the caller rolls the move back.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                self.conn.execute(
                    "UPDATE files SET dest_path = ?, recorded_at = ? WHERE id = ?",
                    (dest_path, _now(), file_id),
                )
            except sqlite3.IntegrityError as exc:
                raise CatalogConflict(f"another recorded file already owns {dest_path}") from exc
            self.conn.execute(
                "UPDATE placements SET state = ? WHERE id = ?", (PLACEMENT_RECORDED, placement_id)
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def revert_placed(self, placement_id: int, *, file_id: int, source_path: str, note: str) -> None:
        """Undo `record_placed`: the row names its staging copy again and the journal is rolled back."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "UPDATE files SET dest_path = ?, recorded_at = ? WHERE id = ?",
                (source_path, _now(), file_id),
            )
            self.conn.execute(
                "UPDATE placements SET state = ?, finished_at = ?, note = ? WHERE id = ?",
                (PLACEMENT_ROLLED_BACK, _now(), note, placement_id),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def placement(self, placement_id: int) -> PlacementRow | None:
        row = self.conn.execute("SELECT * FROM placements WHERE id = ?", (placement_id,)).fetchone()
        return _placement_row(row) if row else None

    def placements_for_file(self, file_id: int) -> list[PlacementRow]:
        """Every journal row for one file, oldest first. The file's move history."""
        rows = self.conn.execute(
            "SELECT * FROM placements WHERE file_id = ? ORDER BY id", (file_id,)
        ).fetchall()
        return [_placement_row(row) for row in rows]

    def hold_for_review(self, row: ReviewRow) -> None:
        """Hold one file for review, replacing any earlier hold.

        An earlier hold's resolution is kept only when it was made for the
        same bytes; a file re-staged with other bytes starts over, because a
        date the owner set for one set of bytes says nothing about another.
        """
        self.conn.execute(
            """
            INSERT INTO needs_review (
                file_id, sha256, reason, confidence, candidates_json, note, held_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (file_id) DO UPDATE SET
                reason = excluded.reason,
                confidence = excluded.confidence,
                candidates_json = excluded.candidates_json,
                note = excluded.note,
                held_at = excluded.held_at,
                resolved_date = CASE WHEN needs_review.sha256 = excluded.sha256
                                     THEN needs_review.resolved_date ELSE NULL END,
                resolved_how = CASE WHEN needs_review.sha256 = excluded.sha256
                                    THEN needs_review.resolved_how ELSE NULL END,
                resolved_at = CASE WHEN needs_review.sha256 = excluded.sha256
                                   THEN needs_review.resolved_at ELSE NULL END,
                sha256 = excluded.sha256
            """,
            (
                row.file_id,
                row.sha256,
                row.reason,
                row.confidence,
                row.candidates_json,
                row.note,
                row.held_at or _now(),
            ),
        )

    def review_for(self, file_id: int) -> ReviewRow | None:
        """The hold for one file, whatever bytes it was made from."""
        row = self.conn.execute(
            "SELECT * FROM needs_review WHERE file_id = ?", (file_id,)
        ).fetchone()
        return _review_row(row) if row else None

    def current_review_for(self, copy: CopyRecord) -> ReviewRow | None:
        """The hold for one file if it was made from the file's current bytes."""
        if copy.id is None:
            return None
        review = self.review_for(copy.id)
        if review is None or review.sha256 != copy.sha256:
            return None
        return review

    def resolve_review(self, file_id: int, *, date: str, how: str) -> None:
        """Record the owner's direction for one held file.

        The answer is a capture date the variant date guard reads (slice
        11), so the file's hash row is marked pending and judged again on
        the next `photoflow variants` pass.
        """
        self.conn.execute(
            "UPDATE needs_review SET resolved_date = ?, resolved_how = ?, resolved_at = ? "
            "WHERE file_id = ?",
            (date, how, _now(), file_id),
        )
        self.conn.execute("UPDATE perceptual_hashes SET pending = 1 WHERE file_id = ?", (file_id,))

    # ------------------------------------------------------------------
    # Date corrections (slice 12)
    # ------------------------------------------------------------------

    def record_correction(
        self, *, file_id: int, chosen: str, how: str, replaced: Sequence[tuple[DateRow, DateRow]]
    ) -> int:
        """Replace the decisions of every file a correction covers, keeping each old one, in one transaction.

        `replaced` pairs each file's current decision (copied verbatim to
        `date_history`, superseded by this correction) with the owner's new
        one, written over it. Returns the `date_corrections` id. Nothing is
        deleted: the chain of decisions for every file stays readable, and
        `undo_correction` restores from it. The new dates are new evidence
        for the variant date guard, so the hash rows are marked pending.
        """
        now = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.conn.execute(
                "INSERT INTO date_corrections (file_id, chosen, how, member_ids_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (file_id, chosen, how, json.dumps([new.file_id for _old, new in replaced]), now),
            )
            correction_id = int(cursor.lastrowid)
            for old, new in replaced:
                self._supersede(old, by=HISTORY_CORRECTION, correction_id=correction_id, at=now)
                self._write_date(new, decided_at=new.decided_at or now)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return correction_id

    def extend_correction(self, correction_id: int, replaced: Sequence[tuple[DateRow, DateRow]]) -> None:
        """Bring more files under an existing correction, in one transaction.

        A Live Photo video half arriving after its still was corrected takes
        the owner's date (`photoflow.dates`); it joins the correction so an
        undo restores it with the still. `replaced` pairs the decision the
        half would have had on its own (kept in `date_history`) with the
        owner's row written over it; the member list grows by those files.
        """
        correction = self.correction(correction_id)
        if correction is None:
            raise ValueError(f"no correction {correction_id}")
        now = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for old, new in replaced:
                self._supersede(old, by=HISTORY_CORRECTION, correction_id=correction_id, at=now)
                self._write_date(new, decided_at=new.decided_at or now)
            members = list(correction.member_ids) + [new.file_id for _old, new in replaced if new.file_id not in correction.member_ids]
            self.conn.execute(
                "UPDATE date_corrections SET member_ids_json = ? WHERE id = ?", (json.dumps(members), correction_id)
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def undo_correction(self, correction_id: int, restored: Sequence[tuple[DateRow, DateRow]]) -> None:
        """Put back the decisions a correction replaced, keeping the owner's, in one transaction.

        `restored` pairs each file's current owner decision (kept in
        `date_history`, superseded by the undo) with the decision to make
        current again (from `date_history_for`, as it stood). The undo row
        in `date_history` is what records the undo for that file; the
        correction row is marked undone only once no member carries it
        any more, so a member left out (corrected again on its own) keeps
        its own undo for later.
        """
        correction = self.correction(correction_id)
        if correction is None:
            raise ValueError(f"no correction {correction_id}")
        now = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for current, previous in restored:
                self._supersede(current, by=HISTORY_UNDO, correction_id=correction_id, at=now)
                self._write_date(previous, decided_at=previous.decided_at or now)
            if not any(
                self._carries_correction(member_id, correction_id) for member_id in correction.member_ids
            ):
                self.conn.execute(
                    "UPDATE date_corrections SET undone_at = ? WHERE id = ?", (now, correction_id)
                )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _supersede(self, row: DateRow, *, by: str, correction_id: int, at: str) -> None:
        self.conn.execute(
            """
            INSERT INTO date_history (
                file_id, sha256, confidence, chosen, source, candidates_json, content_identifier,
                paired_with, note, decided_at, superseded_at, superseded_by, correction_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row.file_id, row.sha256, row.confidence, row.chosen, row.source, row.candidates_json,
                row.content_identifier, row.paired_with, row.note, row.decided_at or at, at, by, correction_id,
            ),
        )

    def _write_date(self, row: DateRow, *, decided_at: str) -> None:
        self.conn.execute(
            """
            INSERT INTO dates (
                file_id, sha256, confidence, chosen, source, candidates_json,
                content_identifier, paired_with, note, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (file_id) DO UPDATE SET
                sha256 = excluded.sha256, confidence = excluded.confidence, chosen = excluded.chosen,
                source = excluded.source, candidates_json = excluded.candidates_json,
                content_identifier = excluded.content_identifier, paired_with = excluded.paired_with,
                note = excluded.note, decided_at = excluded.decided_at
            """,
            (
                row.file_id, row.sha256, row.confidence, row.chosen, row.source, row.candidates_json,
                row.content_identifier, row.paired_with, row.note, decided_at,
            ),
        )
        self.conn.execute("UPDATE perceptual_hashes SET pending = 1 WHERE file_id = ?", (row.file_id,))

    def date_history_for(self, file_id: int) -> list[DateHistoryRow]:
        """Every decision this file had before the current one, oldest first. The chain."""
        rows = self.conn.execute(
            "SELECT * FROM date_history WHERE file_id = ? ORDER BY id", (file_id,)
        ).fetchall()
        return [_history_row(row) for row in rows]

    def correction(self, correction_id: int) -> CorrectionRow | None:
        row = self.conn.execute(
            "SELECT * FROM date_corrections WHERE id = ?", (correction_id,)
        ).fetchone()
        return _correction_row(row) if row else None

    def active_correction_for(self, copy: CopyRecord) -> CorrectionRow | None:
        """The correction in effect for this file, or None.

        The current decision must be the owner's, made from the file's
        bytes. The correction in effect is then the newest one in the
        file's history that has not been undone for this file: after a
        second correction is undone, the first is in effect again, and
        this names it. Undone is judged per file, from the undo rows in
        the file's own history, so a group correction undone for the other
        members while this file was under a newer one is still this file's
        to undo once the newer one goes.
        """
        decision = self.current_date_for(copy)
        if decision is None or decision.source != DATE_SOURCE_OWNER or copy.id is None:
            return None
        return self._correction_in_effect(copy.id)

    def _correction_in_effect(self, file_id: int) -> CorrectionRow | None:
        history = self.date_history_for(file_id)
        undone = {row.correction_id for row in history if row.superseded_by == HISTORY_UNDO}
        for row in reversed(history):
            if row.superseded_by != HISTORY_CORRECTION or row.correction_id in undone:
                continue
            correction = self.correction(row.correction_id)
            if correction is not None:
                return correction
        return None

    def _carries_correction(self, file_id: int, correction_id: int) -> bool:
        """Whether this correction is still one file's to undo: in effect, or waiting under a newer one.

        The file's current decision is the owner's, made from its bytes,
        and its history has this correction's row with no undo row for it.
        """
        copy = self.copy_by_id(file_id)
        decision = self.current_date_for(copy) if copy is not None else None
        if decision is None or decision.source != DATE_SOURCE_OWNER:
            return False
        history = self.date_history_for(file_id)
        if any(row.correction_id == correction_id and row.superseded_by == HISTORY_UNDO for row in history):
            return False
        return any(row.correction_id == correction_id and row.superseded_by == HISTORY_CORRECTION for row in history)

    def replaced_by_correction(self, file_id: int, correction_id: int) -> DateHistoryRow | None:
        """The decision one correction replaced for one file: what an undo restores."""
        for row in self.date_history_for(file_id):
            if row.correction_id == correction_id and row.superseded_by == HISTORY_CORRECTION:
                return row
        return None

    def corrected_count(self, account: str | None = None) -> int:
        """How many files currently carry the owner's correction (slice 12), for one source or all."""
        sql = (
            "SELECT COUNT(*) FROM dates JOIN files ON files.id = dates.file_id "
            "WHERE dates.source = ? AND dates.sha256 = files.sha256"
        )
        params: list[object] = [DATE_SOURCE_OWNER]
        if account is not None:
            sql += " AND files.account = ?"
            params.append(account)
        return int(self.conn.execute(sql, params).fetchone()[0])

    def files_with_date_history(self, account: str) -> list[CopyRecord]:
        """Every placed file of one account whose decision the owner has ever changed, in row order.

        The files whose library folder must follow their current decision
        (slice 12): `place` moves one whose folder disagrees, which is how
        a correction interrupted before its move began is finished.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE files.account = ?
              AND EXISTS (SELECT 1 FROM date_history AS h WHERE h.file_id = files.id)
              AND EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                  AND p.reason <> ?
              )
            ORDER BY files.id
            """,
            (account, PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def is_placed(self, copy: CopyRecord) -> bool:
        """Whether the file sits at the library path a finished move gave it."""
        if copy.id is None:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM placements WHERE file_id = ? AND state = ? AND dest_path = ? AND reason <> ? LIMIT 1",
            (copy.id, PLACEMENT_DONE, copy.path, PLACEMENT_REASON_SET_ASIDE),
        ).fetchone()
        return row is not None

    def is_set_aside(self, copy: CopyRecord) -> bool:
        """Whether the file sits at the set-aside path a finished consolidation move gave it (slice 15)."""
        if copy.id is None:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM placements WHERE file_id = ? AND state = ? AND dest_path = ? AND reason = ? LIMIT 1",
            (copy.id, PLACEMENT_DONE, copy.path, PLACEMENT_REASON_SET_ASIDE),
        ).fetchone()
        return row is not None

    def held_for_review(self, account: str) -> list[tuple[CopyRecord, ReviewRow]]:
        """Every file of one account with an unresolved hold made from its current bytes.

        The Needs Review section, in row order. A file placed by a later run
        (a hold whose decision improved, or a transient read failure that
        cleared) has left the section even though its hold row remains.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM needs_review AS nr JOIN files ON files.id = nr.file_id
            WHERE files.account = ? AND nr.sha256 = files.sha256 AND nr.resolved_date IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
              )
              AND NOT EXISTS (
                SELECT 1 FROM duplicates AS d
                WHERE d.file_id = files.id AND d.sha256 = files.sha256
              )
            ORDER BY files.id
            """,
            (account, PLACEMENT_DONE),
        ).fetchall()
        out: list[tuple[CopyRecord, ReviewRow]] = []
        for row in rows:
            copy = _copy_record(row)
            review = self.review_for(int(row["id"]))
            if review is not None:
                out.append((copy, review))
        return out

    def placement_totals(self, account: str) -> PlacementTotals:
        """Placed, held and pending counts for one account."""
        total = self.conn.execute(
            "SELECT COUNT(*) FROM files WHERE account = ? "
            "AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)",
            (account,),
        ).fetchone()[0]
        placed = self.conn.execute(
            """
            SELECT COUNT(*) FROM files
            WHERE files.account = ?
              AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
              AND EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                  AND p.reason <> ?
              )
            """,
            (account, PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE),
        ).fetchone()[0]
        set_aside = self.set_aside_totals(account)
        held = self.conn.execute(
            """
            SELECT COUNT(*) FROM needs_review AS nr JOIN files ON files.id = nr.file_id
            WHERE files.account = ? AND nr.sha256 = files.sha256 AND nr.resolved_date IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
              )
              AND NOT EXISTS (
                SELECT 1 FROM duplicates AS d
                WHERE d.file_id = files.id AND d.sha256 = files.sha256
              )
            """,
            (account, PLACEMENT_DONE),
        ).fetchone()[0]
        duplicates = self.conn.execute(
            """
            SELECT COUNT(*) FROM duplicates AS d JOIN files ON files.id = d.file_id
            WHERE files.account = ? AND d.sha256 = files.sha256
              AND NOT EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
              )
            """,
            (account, PLACEMENT_DONE),
        ).fetchone()[0]
        return PlacementTotals(
            placed=int(placed),
            held=int(held),
            pending=int(total) - int(placed) - int(held) - int(duplicates) - set_aside.files,
            duplicates=int(duplicates),
            set_aside=set_aside.files,
            set_aside_bytes=set_aside.bytes,
        )

    def held_by_reason(self, account: str) -> dict[str, int]:
        """The Needs Review count for one account, by hold reason (slice 8).

        The same rows `held_for_review` lists, counted in SQL so the
        Dashboard never pulls every held file to show a number. Reasons
        with no held file are absent.
        """
        rows = self.conn.execute(
            """
            SELECT nr.reason, COUNT(*) FROM needs_review AS nr JOIN files ON files.id = nr.file_id
            WHERE files.account = ? AND nr.sha256 = files.sha256 AND nr.resolved_date IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
              )
              AND NOT EXISTS (
                SELECT 1 FROM duplicates AS d
                WHERE d.file_id = files.id AND d.sha256 = files.sha256
              )
            GROUP BY nr.reason ORDER BY nr.reason
            """,
            (account, PLACEMENT_DONE),
        ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def assets_imported_since(self, stamp: str) -> int:
        """Source assets the import runs started at or after `stamp` brought in (slice 8).

        Summed from the run rows (`downloaded` for a download, `staged` for
        a local import), not from `files.recorded_at`: a placement rewrites
        `recorded_at` when it moves a file into the library, so a file
        answered in Needs Review and placed this week would otherwise read
        as imported this week. `stamp` is a UTC ISO 8601 instant in the
        form `_now` writes, so the comparison is SQLite's string comparison.
        A run that never finished has no counts and adds nothing.
        """
        rows = self.conn.execute(
            "SELECT kind, counts_json FROM runs WHERE kind IN (?, ?) AND started_at >= ? "
            "AND counts_json IS NOT NULL",
            (RUN_KIND_DOWNLOAD, RUN_KIND_LOCAL, stamp),
        ).fetchall()
        total = 0
        for row in rows:
            counts = json.loads(row["counts_json"]) if row["counts_json"] else {}
            value = counts.get("downloaded" if row["kind"] == RUN_KIND_DOWNLOAD else "staged")
            if isinstance(value, int):
                total += value
        return total

    def interrupted_runs(self, account: str, kind: str | None = None) -> int:
        """Runs that did not reach their end and have not been run past since (slice 8).

        A run counts when it never reached `finish_run` (the process died,
        or it is still going), when it finished `incomplete` (the step ran
        to its end but left work undone: files it could not download or
        stage, a verify that found damage), or when it was closed by the
        interrupt path every pass shares (`counts` carrying `interrupted`
        or `crashed`), and only while no later run of the same account and
        kind has finished `complete`: the next run of a step picks up where
        the incomplete one stopped, so once it completes the shortfall is
        history. A run that finished `failed` for its own reasons without
        the crash marker is an outcome the source card reports, not an
        incomplete run. `kind=None` covers every kind.
        """
        if kind is None:
            rows = self.conn.execute(
                "SELECT id, kind, status, finished_at, counts_json FROM runs WHERE account = ? ORDER BY id",
                (account,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT id, kind, status, finished_at, counts_json FROM runs WHERE account = ? AND kind = ? "
                "ORDER BY id",
                (account, kind),
            ).fetchall()
        last_complete: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT kind, MAX(id) AS id FROM runs WHERE account = ? AND status = ? "
            "AND finished_at IS NOT NULL GROUP BY kind",
            (account, RUN_COMPLETE),
        ):
            last_complete[str(row["kind"])] = int(row["id"])
        count = 0
        for row in rows:
            if int(row["id"]) < last_complete.get(str(row["kind"]), 0):
                continue
            if row["finished_at"] is None or row["status"] == RUN_INCOMPLETE:
                count += 1
                continue
            counts = json.loads(row["counts_json"]) if row["counts_json"] else {}
            if run_was_interrupted(counts):
                count += 1
        return count

    def storage_totals(self) -> StorageTotals:
        """Files and bytes in staging against the library, from the catalog alone (slice 8)."""
        row = self.conn.execute(
            """
            SELECT
              SUM(CASE WHEN placed THEN 0 ELSE 1 END),
              SUM(CASE WHEN placed THEN 0 ELSE COALESCE(byte_size, 0) END),
              SUM(CASE WHEN placed THEN 1 ELSE 0 END),
              SUM(CASE WHEN placed THEN COALESCE(byte_size, 0) ELSE 0 END)
            FROM (
              SELECT files.byte_size,
                     EXISTS (
                       SELECT 1 FROM placements AS p
                       WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                     ) AS placed
              FROM files
              WHERE NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            )
            """,
            (PLACEMENT_DONE,),
        ).fetchone()
        return StorageTotals(
            staging_files=int(row[0] or 0),
            staging_bytes=int(row[1] or 0),
            library_files=int(row[2] or 0),
            library_bytes=int(row[3] or 0),
        )

    def library_dates(self) -> list[str]:
        """The chosen date of every file in the library, one per placed file (slice 8).

        The date the library path was derived from, so a caller counting
        by year with `place.year_month` in the configured zone gets the
        year the file sits under. One row per file: a file corrected and
        then restored (slice 12) has two finished moves to its path, and
        the newest is the one it sits under.
        """
        rows = self.conn.execute(
            """
            SELECT p.chosen FROM placements AS p JOIN files ON files.id = p.file_id
            WHERE p.state = ? AND p.dest_path = files.dest_path AND p.reason <> ?
              AND p.chosen <> ''
              AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
              AND p.id = (SELECT MAX(q.id) FROM placements AS q
                          WHERE q.file_id = files.id AND q.state = ? AND q.dest_path = files.dest_path)
            ORDER BY p.id
            """,
            (PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE, PLACEMENT_DONE),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def browser_rows(self) -> list[BrowserRow]:
        """Every recorded file with its date and marks, for the Browser grid (slice 9).

        One query over every source: the grid shows the whole collection,
        library and staging alike, and reads nothing from disk. Newest
        first by the chosen date, with undated files last, then by row id
        so two runs agree on the order. The date is the current decision's
        (`dates.sha256 = files.sha256`) or the placement's when the file is
        in the library; the marks are a hold or a duplicate mark made from
        the current bytes, which is what `held_for_review` and
        `duplicate_marks` test. Slice 10 reads the decision's confidence
        and pairing and the last verify's class from the same query, each
        only when made from the current bytes.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size,
                   d.chosen AS decided, d.confidence AS confidence, d.paired_with AS paired_with,
                   COALESCE(
                     d.chosen,
                     (SELECT p.chosen FROM placements AS p
                      WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                      ORDER BY p.id DESC LIMIT 1)
                   ) AS chosen,
                   EXISTS (
                     SELECT 1 FROM placements AS p
                     WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                       AND p.reason <> ?
                   ) AS placed,
                   EXISTS (
                     SELECT 1 FROM placements AS p
                     WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                       AND p.reason = ?
                   ) AS set_aside,
                   EXISTS (
                     SELECT 1 FROM needs_review AS nr
                     WHERE nr.file_id = files.id AND nr.sha256 = files.sha256
                       AND nr.resolved_date IS NULL
                   ) AS held,
                   EXISTS (
                     SELECT 1 FROM duplicates AS dup
                     WHERE dup.file_id = files.id AND dup.sha256 = files.sha256
                   ) AS duplicate,
                   (SELECT vr.class FROM verify_results AS vr
                    WHERE vr.file_id = files.id AND vr.sha256 = files.sha256) AS verify_class,
                   vm.group_id AS variant_group,
                   (vg.keeper_sha256 = files.sha256) AS variant_keeper,
                   (d.source = ?) AS corrected,
                   COALESCE(c.owner_kind, CASE WHEN c.sha256 = files.sha256 THEN c.kind END) AS kind,
                   (c.owner_kind IS NULL AND c.sha256 = files.sha256
                    AND c.confidence = 'low' AND c.kind <> 'unknown') AS kind_guess,
                   CASE WHEN nr.resolved_date IS NULL THEN nr.reason END AS review_reason,
                   CASE WHEN nr.resolved_date IS NULL THEN nr.candidates_json END AS review_candidates,
                   d.candidates_json AS decision_candidates,
                   (SELECT group_concat(pair, char(31)) FROM (
                      SELECT a.id || char(30) || a.name AS pair
                      FROM album_members AS am JOIN albums AS a ON a.id = am.album_id
                      WHERE am.file_id = files.id
                      ORDER BY (a.kind <> ?), (a.kind = ?), a.name, a.id)) AS albums,
                   (SELECT group_concat(t.tag, char(31)) FROM (
                      SELECT tag FROM tags WHERE tags.file_id = files.id ORDER BY tag) AS t) AS tags,
                   ph.width AS width, ph.height AS height
            FROM files
            LEFT JOIN dates AS d ON d.file_id = files.id AND d.sha256 = files.sha256
            LEFT JOIN perceptual_hashes AS ph ON ph.file_id = files.id AND ph.sha256 = files.sha256
            LEFT JOIN variant_members AS vm ON vm.sha256 = files.sha256
            LEFT JOIN variant_groups AS vg ON vg.id = vm.group_id
            LEFT JOIN classifications AS c ON c.file_id = files.id
            LEFT JOIN needs_review AS nr ON nr.file_id = files.id AND nr.sha256 = files.sha256
            WHERE NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
              -- A copy still waiting outside the library whose bytes the owner
              -- removed is not shown: the picture was taken out, and the
              -- placement pass will not file this copy of it either.
              AND NOT (
                EXISTS (
                  SELECT 1 FROM removal_members AS rm
                  WHERE rm.sha256 = files.sha256 AND rm.file_id <> files.id AND rm.state IN (?, ?, ?)
                )
                AND NOT EXISTS (
                  SELECT 1 FROM placements AS p
                  WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                )
              )
            ORDER BY (chosen IS NULL), chosen DESC, files.id DESC
            """,
            (
                PLACEMENT_DONE, PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE,
                PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE, DATE_SOURCE_OWNER, ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_EVENT,
                REMOVAL_REMOVED, REMOVAL_DELETED, REMOVAL_GONE, PLACEMENT_DONE,
            ),
        ).fetchall()
        return [
            BrowserRow(
                file_id=int(row["id"]),
                account=str(row["account"]),
                role=str(row["role"]),
                path=str(row["dest_path"]),
                sha256=str(row["sha256"]),
                byte_size=int(row["byte_size"]) if row["byte_size"] is not None else None,
                chosen=str(row["chosen"]) if row["chosen"] is not None else None,
                placed=bool(row["placed"]),
                needs_review=(
                    bool(row["held"]) and not bool(row["placed"]) and not bool(row["duplicate"])
                    and not bool(row["set_aside"])
                ),
                duplicate=bool(row["duplicate"]),
                set_aside=bool(row["set_aside"]),
                asset_id=str(row["asset_id"]),
                confidence=str(row["confidence"]) if row["confidence"] is not None else None,
                paired_with=int(row["paired_with"]) if row["paired_with"] is not None else None,
                verify_class=str(row["verify_class"]) if row["verify_class"] is not None else None,
                variant_group=int(row["variant_group"]) if row["variant_group"] is not None else None,
                variant_keeper=bool(row["variant_keeper"]),
                corrected=bool(row["corrected"]),
                kind=str(row["kind"]) if row["kind"] is not None else None,
                kind_guess=bool(row["kind_guess"]),
                review_reason=(
                    str(row["review_reason"])
                    if row["review_reason"] is not None and bool(row["held"]) and not bool(row["placed"])
                    else None
                ),
                candidates_json=_browser_candidates(row),
                albums=_browser_albums(row["albums"]),
                tags=_browser_tags(row["tags"]),
                width=int(row["width"]) if row["width"] is not None else None,
                height=int(row["height"]) if row["height"] is not None else None,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Verify results (slice 10)
    # ------------------------------------------------------------------

    def record_verify_results(self, rows: Iterable[VerifyResultRow]) -> None:
        """Write what a verify walk found, one row per file, in one transaction.

        A row already present for the file is replaced: the table holds the
        last word, and the history is in the audit log.
        """
        params = [
            (row.file_id, row.sha256, row.verify_class, row.reason, row.run_id, row.checked_at or _now())
            for row in rows
        ]
        if not params:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO verify_results (file_id, sha256, class, reason, run_id, checked_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (file_id) DO UPDATE SET
                    sha256 = excluded.sha256,
                    class = excluded.class,
                    reason = excluded.reason,
                    run_id = excluded.run_id,
                    checked_at = excluded.checked_at
                """,
                params,
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def verify_result_for(self, file_id: int) -> VerifyResultRow | None:
        """The last verify's word on one file, whatever bytes it was made from."""
        row = self.conn.execute("SELECT * FROM verify_results WHERE file_id = ?", (file_id,)).fetchone()
        if row is None:
            return None
        return VerifyResultRow(
            file_id=int(row["file_id"]),
            sha256=str(row["sha256"]),
            verify_class=str(row["class"]),
            reason=str(row["reason"]),
            run_id=int(row["run_id"]),
            checked_at=row["checked_at"],
        )

    def paired_file_ids(self, file_id: int) -> list[int]:
        """Every file whose current decision names `file_id` as its still (the video halves)."""
        rows = self.conn.execute(
            """
            SELECT d.file_id FROM dates AS d JOIN files ON files.id = d.file_id
            WHERE d.paired_with = ? AND d.sha256 = files.sha256 ORDER BY d.file_id
            """,
            (file_id,),
        ).fetchall()
        return [int(row[0]) for row in rows]

    # ------------------------------------------------------------------
    # Perceptual hashes and variant groups (slice 11)
    # ------------------------------------------------------------------

    def perceptual_hash_for(self, file_id: int) -> PerceptualHashRow | None:
        """The stored hash of one file, whatever bytes it was made from."""
        row = self.conn.execute("SELECT * FROM perceptual_hashes WHERE file_id = ?", (file_id,)).fetchone()
        return _hash_row(row) if row is not None else None

    def record_perceptual_hash(
        self, *, file_id: int, sha256: str, phash: int, width: int | None, height: int | None
    ) -> None:
        """Write one file's hash, replacing a row made from other bytes, and mark it pending."""
        self.record_perceptual_hashes([(file_id, sha256, phash, width, height)])

    def record_perceptual_hashes(self, rows: Iterable[tuple[int, str, int, int | None, int | None]]) -> None:
        """Write many hashes in one transaction: `(file_id, sha256, phash, width, height)` each.

        A row already present for the file is replaced (other bytes, or
        the same bytes hashed again) and marked pending either way.
        """
        stamp = _now()
        params = [
            (file_id, sha256, _signed64(phash), width, height, stamp)
            for file_id, sha256, phash, width, height in rows
        ]
        if not params:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO perceptual_hashes (file_id, sha256, phash, width, height, pending, computed_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT (file_id) DO UPDATE SET
                    sha256 = excluded.sha256,
                    phash = excluded.phash,
                    width = excluded.width,
                    height = excluded.height,
                    pending = 1,
                    computed_at = excluded.computed_at
                """,
                params,
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def perceptual_hash_rows(self) -> list[PerceptualHashRow]:
        """Every hash row made from its file's current bytes, with the date and the facts the grouping reads.

        One query across every source, in `files.id` order. A row whose
        `sha256` is no longer the file's is stale and left out (the next
        pass replaces it). The date is the owner's review answer for the
        current bytes when there is one (`review set` or `review accept`,
        with `confidence` `review_set` or `review_accepted`, the words the
        placement carries), else a finished placement made from such an
        answer, else the current decision's, else the placement's, read
        the way `browser_rows` reads it; `confidence` is
        then the decision's, or the placement's reason when only that is
        left. The review answer wins because a held file keeps its `low`,
        `none` or `conflict` decision row as evidence (`photoflow review`
        never rewrites it) and the answer is the capture date the variant
        date guard needs.
        """
        rows = self.conn.execute(
            """
            SELECT ph.file_id, ph.sha256, ph.phash, ph.width, ph.height, ph.pending, ph.computed_at,
                   files.account, files.dest_path, files.byte_size,
                   COALESCE(
                     nr.resolved_date,
                     CASE WHEN p.reason IN ('review_set', 'review_accepted') THEN p.chosen END,
                     d.chosen,
                     p.chosen
                   ) AS chosen,
                   CASE
                     WHEN nr.resolved_date IS NOT NULL AND nr.resolved_how LIKE 'accepted%' THEN 'review_accepted'
                     WHEN nr.resolved_date IS NOT NULL THEN 'review_set'
                     WHEN p.reason IN ('review_set', 'review_accepted') THEN p.reason
                     ELSE COALESCE(d.confidence, p.reason)
                   END AS confidence
            FROM perceptual_hashes AS ph
            JOIN files ON files.id = ph.file_id AND files.sha256 = ph.sha256
            LEFT JOIN dates AS d ON d.file_id = files.id AND d.sha256 = files.sha256
            LEFT JOIN needs_review AS nr
                ON nr.file_id = files.id AND nr.sha256 = files.sha256 AND nr.resolved_date IS NOT NULL
            LEFT JOIN placements AS p ON p.id = (
                SELECT p2.id FROM placements AS p2
                WHERE p2.file_id = files.id AND p2.state = ? AND p2.dest_path = files.dest_path
                ORDER BY p2.id DESC LIMIT 1
            )
            ORDER BY ph.file_id
            """,
            (PLACEMENT_DONE,),
        ).fetchall()
        return [_hash_row(row) for row in rows]

    def has_pending_hashes(self) -> bool:
        """Whether any hash made from its file's current bytes still waits for the grouping."""
        row = self.conn.execute(
            "SELECT 1 FROM perceptual_hashes AS ph JOIN files ON files.id = ph.file_id AND files.sha256 = ph.sha256 "
            "WHERE ph.pending = 1 LIMIT 1"
        ).fetchone()
        return row is not None

    def drop_stale_perceptual_hashes(self) -> int:
        """Delete hash rows of files the catalog no longer has. Returns how many."""
        cursor = self.conn.execute(
            "DELETE FROM perceptual_hashes WHERE file_id NOT IN (SELECT id FROM files)"
        )
        return int(cursor.rowcount or 0)

    def variant_group(self, group_id: int) -> VariantGroupRow | None:
        row = self.conn.execute("SELECT * FROM variant_groups WHERE id = ?", (group_id,)).fetchone()
        if row is None:
            return None
        return self._group_with_members(row)

    def variant_group_of(self, sha256: str) -> VariantGroupRow | None:
        """The group these bytes belong to, or None."""
        row = self.conn.execute(
            "SELECT vg.* FROM variant_groups AS vg JOIN variant_members AS vm ON vm.group_id = vg.id "
            "WHERE vm.sha256 = ?",
            (sha256,),
        ).fetchone()
        if row is None:
            return None
        return self._group_with_members(row)

    def variant_groups(self) -> list[VariantGroupRow]:
        """Every group with its members, keeper first inside each, newest group last."""
        groups = self.conn.execute("SELECT * FROM variant_groups ORDER BY id").fetchall()
        members = self.conn.execute(
            "SELECT vm.*, vg.keeper_sha256 FROM variant_members AS vm "
            "JOIN variant_groups AS vg ON vg.id = vm.group_id ORDER BY vm.group_id, vm.distance, vm.file_id"
        ).fetchall()
        by_group: dict[int, list[VariantMemberRow]] = {}
        for row in members:
            by_group.setdefault(int(row["group_id"]), []).append(_member_row(row, row["keeper_sha256"]))
        return [_group_row(row, tuple(_keeper_first(by_group.get(int(row["id"]), [])))) for row in groups]

    def variant_member_counts(self) -> dict[int, int]:
        """`group id` to member count, one query, for the Dashboard's card."""
        rows = self.conn.execute(
            "SELECT group_id, COUNT(*) FROM variant_members GROUP BY group_id"
        ).fetchall()
        return {int(row[0]): int(row[1]) for row in rows}

    def _group_with_members(self, row: sqlite3.Row) -> VariantGroupRow:
        members = self.conn.execute(
            "SELECT * FROM variant_members WHERE group_id = ? ORDER BY distance, file_id", (int(row["id"]),)
        ).fetchall()
        return _group_row(row, tuple(_keeper_first([_member_row(m, row["keeper_sha256"]) for m in members])))

    def replace_variant_groups(
        self,
        *,
        dissolved: Iterable[int],
        groups: Iterable[tuple[int | None, str, int, int, Sequence[VariantMemberRow]]],
        settled: Iterable[int],
    ) -> list[int]:
        """Apply one grouping pass in one transaction. Returns the ids of the groups written, in order.

        `dissolved` are group ids whose members are removed (merged into
        another group, or left with one member); `groups` are
        `(group id or None for a new one, keeper sha256, keeper file id,
        max distance, members)` to write whole, their old members replaced;
        `settled` are the hash rows (`file_id`) whose `pending` flag clears.
        """
        written: list[int] = []
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            stamp = _now()
            for group_id in dissolved:
                self.conn.execute("DELETE FROM variant_members WHERE group_id = ?", (group_id,))
                self.conn.execute("DELETE FROM variant_groups WHERE id = ?", (group_id,))
            for group_id, keeper_sha256, keeper_file_id, max_distance, members in groups:
                if group_id is None:
                    cursor = self.conn.execute(
                        "INSERT INTO variant_groups (keeper_sha256, keeper_file_id, max_distance, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (keeper_sha256, keeper_file_id, max_distance, stamp, stamp),
                    )
                    group_id = int(cursor.lastrowid)
                else:
                    self.conn.execute(
                        "UPDATE variant_groups SET keeper_sha256 = ?, keeper_file_id = ?, max_distance = ?, updated_at = ? "
                        "WHERE id = ?",
                        (keeper_sha256, keeper_file_id, max_distance, stamp, group_id),
                    )
                    self.conn.execute("DELETE FROM variant_members WHERE group_id = ?", (group_id,))
                for member in members:
                    self.conn.execute(
                        "DELETE FROM variant_members WHERE sha256 = ?", (member.sha256,)
                    )
                    self.conn.execute(
                        "INSERT INTO variant_members (sha256, group_id, file_id, distance, width, height, format, byte_size) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            member.sha256, group_id, member.file_id, member.distance,
                            member.width, member.height, member.format, member.byte_size,
                        ),
                    )
                written.append(group_id)
            self.conn.executemany(
                "UPDATE perceptual_hashes SET pending = 0 WHERE file_id = ?", [(file_id,) for file_id in settled]
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return written

    def remove_variant_member(self, sha256: str) -> int | None:
        """Take these bytes out of their group (the bytes left the catalog). Returns the group id touched."""
        row = self.conn.execute("SELECT group_id FROM variant_members WHERE sha256 = ?", (sha256,)).fetchone()
        if row is None:
            return None
        self.conn.execute("DELETE FROM variant_members WHERE sha256 = ?", (sha256,))
        return int(row[0])

    # ------------------------------------------------------------------
    # Classifications (slice 13)
    # ------------------------------------------------------------------

    def classification_for(self, file_id: int) -> ClassificationRow | None:
        """The stored judgement of one file, whatever bytes it was made from, with the owner's word."""
        row = self.conn.execute("SELECT * FROM classifications WHERE file_id = ?", (file_id,)).fetchone()
        return _classification_row(row) if row is not None else None

    def classification_rows(self) -> list[ClassificationRow]:
        """Every row, in `files.id` order, stale ones included (the pass compares the bytes itself)."""
        rows = self.conn.execute("SELECT * FROM classifications ORDER BY file_id").fetchall()
        return [_classification_row(row) for row in rows]

    def record_classifications(self, rows: Iterable[tuple]) -> None:
        """Write many judgements in one transaction: `(file_id, sha256, kind, confidence, evidence[, rules])` each.

        A row already present for the file is replaced in its judged
        fields only: the owner's kind and when it was set are kept, which
        is the owner-wins rule in one statement. `rules` is the
        `classify.rules_key` the judgement was made under (empty when not
        given).
        """
        stamp = _now()
        params = [
            (row[0], row[1], row[2], row[3], json.dumps(list(row[4]), sort_keys=True), stamp, row[5] if len(row) > 5 else "")
            for row in rows
        ]
        if not params:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO classifications (file_id, sha256, kind, confidence, evidence_json, judged_at, rules)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (file_id) DO UPDATE SET
                    sha256 = excluded.sha256,
                    kind = excluded.kind,
                    confidence = excluded.confidence,
                    evidence_json = excluded.evidence_json,
                    judged_at = excluded.judged_at,
                    rules = excluded.rules
                """,
                params,
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def set_owner_kind(self, file_id: int, kind: str | None) -> ClassificationRow:
        """Record the owner's kind for one file (None clears it), in one transaction.

        A file the pass has not judged yet gets a row whose judged fields
        say `unknown` with no evidence and no bytes (`sha256` empty, so no
        pass takes it for a judgement of the current bytes), so the owner's
        word shows at once; the next pass fills the judgement in beside it
        and leaves the owner's word alone.
        """
        stamp = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                INSERT INTO classifications (file_id, sha256, kind, confidence, evidence_json, judged_at, owner_kind, owner_set_at)
                VALUES (?, '', 'unknown', 'low', '[]', ?, ?, ?)
                ON CONFLICT (file_id) DO UPDATE SET
                    owner_kind = excluded.owner_kind,
                    owner_set_at = excluded.owner_set_at
                """,
                (file_id, stamp, kind, stamp if kind is not None else None),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        row = self.classification_for(file_id)
        assert row is not None
        return row

    def kind_counts(self) -> dict[str, int]:
        """How many files show each kind, every source: the owner's word, else the judgement of the current bytes."""
        rows = self.conn.execute(
            """
            SELECT COALESCE(c.owner_kind, CASE WHEN c.sha256 = files.sha256 THEN c.kind END) AS shown, COUNT(*)
            FROM files
            JOIN classifications AS c ON c.file_id = files.id
            GROUP BY 1
            """
        ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows if row[0] is not None}

    def drop_stale_classifications(self) -> int:
        """Delete rows of files the catalog no longer has. Returns how many."""
        cursor = self.conn.execute(
            "DELETE FROM classifications WHERE file_id NOT IN (SELECT id FROM files)"
        )
        return int(cursor.rowcount or 0)

    # ------------------------------------------------------------------
    # iCloud hashes for coverage (slice 24)
    # ------------------------------------------------------------------
    def record_icloud_hash(
        self,
        *,
        account: str,
        asset_id: str,
        role: str,
        sha256: str,
        byte_size: int,
        version: str | None,
        run_id: int | None,
    ) -> None:
        """Keep the SHA-256 of one iCloud original (or video half) made for matching.

        `version` is the content version of the bytes hashed. Replaces an
        earlier row for the same asset and role: the asset is hashed again
        only because the inventory says it changed.
        """
        if role not in ("original", "complement"):
            raise ValueError(f"icloud hash role {role!r} is not original or complement")
        self.conn.execute(
            """
            INSERT INTO icloud_hashes (
                account, asset_id, role, sha256, byte_size, version, hashed_at, run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (account, asset_id, role) DO UPDATE SET
                sha256 = excluded.sha256, byte_size = excluded.byte_size,
                version = excluded.version,
                hashed_at = excluded.hashed_at, run_id = excluded.run_id
            """,
            (account, asset_id, role, sha256, byte_size, version, _now(), run_id),
        )

    def icloud_hashes_for(self, account: str) -> list[IcloudHashRow]:
        """Every kept hash for one account, by asset id then role. For tests and tooling."""
        rows = self.conn.execute(
            "SELECT * FROM icloud_hashes WHERE account = ? ORDER BY asset_id, role", (account,)
        ).fetchall()
        return [
            IcloudHashRow(
                account=row["account"],
                asset_id=row["asset_id"],
                role=row["role"],
                sha256=row["sha256"],
                byte_size=int(row["byte_size"]),
                version=row["version"],
                hashed_at=row["hashed_at"],
                run_id=row["run_id"],
            )
            for row in rows
        ]

    def icloud_known(self, account: str) -> Callable[[str, str, str | None], bool]:
        """Whether the bytes of one asset's role are already known here: `(asset_id, role, version) -> bool`.

        The one rule the coverage work list and the walk share, read from the
        catalog once. The version is the one iCloud shows now for that role
        (`AssetObservation.content_version`: the still's for `original`, the
        video half's for `complement`). A recorded copy (a download made it)
        or a kept hash is current only while the version it was made under
        equals that one. A size never stands in for Apple's checksum; a
        record with no checksum is identified by its size and dates together,
        and one with nothing to identify it by proves nothing, so its bytes
        are fetched and hashed again.
        """
        recorded: dict[tuple[str, str], set[str]] = {}
        for row in self.conn.execute(
            "SELECT asset_id, role, version FROM files WHERE account = ? AND version IS NOT NULL",
            (account,),
        ):
            recorded.setdefault((row["asset_id"], row["role"]), set()).add(row["version"])
        for row in self.conn.execute(
            "SELECT asset_id, role, version FROM icloud_hashes "
            "WHERE account = ? AND version IS NOT NULL",
            (account,),
        ):
            recorded.setdefault((row["asset_id"], row["role"]), set()).add(row["version"])

        def known(asset_id: str, role: str, version: str | None) -> bool:
            return version is not None and version in recorded.get((asset_id, role), ())

        return known

    def hash_outstanding(self, account: str) -> list[tuple[str, bool, bool, bool]]:
        """The assets of one account whose bytes are not yet known here: the coverage work list.

        `(asset_id, need_original, need_complement, complement_unknown)` for
        every asset the inventory shows and no complete walk has since lost.
        Bytes are known by `icloud_known`: a recorded copy or a kept hash,
        either only while its version is the inventory's current one.
        A video half is wanted only when the walk said the asset has one; `complement_unknown` is the asset no walk has
        described since v20, which only a walk can settle.
        """
        known_bytes = self.icloud_known(account)
        out: list[tuple[str, bool, bool, bool]] = []
        for inv in self.conn.execute(
            "SELECT asset_id, original_version, complement_version, has_complement FROM icloud_inventory "
            "WHERE account = ? AND gone_at IS NULL ORDER BY asset_id",
            (account,),
        ):
            asset = inv["asset_id"]
            need_original = not known_bytes(asset, "original", inv["original_version"])
            unknown = inv["has_complement"] is None
            need_complement = bool(inv["has_complement"]) and not known_bytes(
                asset, "complement", inv["complement_version"]
            )
            if need_original or need_complement or unknown:
                out.append((asset, need_original, need_complement, unknown))
        return out

    def icloud_present_hashes(self, account: str, sha256: str | None = None) -> set[str]:
        """The bytes iCloud account holds now, as far as this catalog can tell: SHA-256 of each.

        From the account's recorded copies and kept hashes whose version is
        the one the inventory shows now for that role (see
        `icloud_known`), for assets the inventory still shows (`gone_at`
        empty). A copy of an asset a complete walk has since lost is not
        here: see `icloud_gone_hashes`. `sha256` narrows the answer to that one hash.
        """
        shas: set[str] = set()
        only = "" if sha256 is None else " AND t.sha256 = ?"
        params = (account,) if sha256 is None else (account, sha256)
        for table in ("files", "icloud_hashes"):
            for row in self.conn.execute(
                f"""
                SELECT t.sha256 FROM {table} AS t JOIN icloud_inventory AS inv
                  ON inv.account = t.account AND inv.asset_id = t.asset_id
                WHERE t.account = ? AND inv.gone_at IS NULL
                  AND t.version = CASE t.role
                    WHEN 'complement' THEN inv.complement_version ELSE inv.original_version END{only}
                """,
                params,
            ):
                shas.add(row[0])
        return shas

    def icloud_gone_hashes(self, account: str, sha256: str | None = None) -> set[str]:
        """The bytes of assets this account held and a complete walk no longer shows.

        `sha256` narrows the answer to that one hash.
        """
        shas: set[str] = set()
        params = (account,) if sha256 is None else (account, sha256)
        for row in self.conn.execute(
            f"""
            SELECT files.sha256 FROM files JOIN icloud_inventory AS inv
              ON inv.account = files.account AND inv.asset_id = files.asset_id
            WHERE files.account = ? AND inv.gone_at IS NOT NULL{"" if sha256 is None else " AND files.sha256 = ?"}
            """,
            params,
        ):
            shas.add(row[0])
        for row in self.conn.execute(
            f"""
            SELECT h.sha256 FROM icloud_hashes AS h JOIN icloud_inventory AS inv
              ON inv.account = h.account AND inv.asset_id = h.asset_id
            WHERE h.account = ? AND inv.gone_at IS NOT NULL{"" if sha256 is None else " AND h.sha256 = ?"}
            """,
            params,
        ):
            shas.add(row[0])
        return shas

    def last_complete_walk(self, account: str) -> RunRecord | None:
        """The newest finished run of this account whose walk ran to its natural end, or None.

        A download or coverage run records `walk_complete` in its counts: the
        enumeration covered the whole library and the inventory was written.
        A `--limit` run is still a complete walk (it only held back
        downloads); a run that never got a session or stopped part way is not.
        """
        rows = self.conn.execute(
            "SELECT * FROM runs WHERE account = ? AND kind IN (?, ?) AND finished_at IS NOT NULL "
            "ORDER BY id DESC",
            (account, RUN_KIND_DOWNLOAD, RUN_KIND_COVERAGE),
        ).fetchall()
        for row in rows:
            record = _run_record(row)
            if record.counts.get("walk_complete") is True:
                return record
        return None

    def last_account_run(self, account: str) -> RunRecord | None:
        """The newest finished download or coverage run of this account, whatever its outcome."""
        row = self.conn.execute(
            "SELECT * FROM runs WHERE account = ? AND kind IN (?, ?) AND finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (account, RUN_KIND_DOWNLOAD, RUN_KIND_COVERAGE),
        ).fetchone()
        return _run_record(row) if row else None

    def inventory_entry(self, account: str, asset_id: str) -> InventoryRow | None:
        """What the last walk recorded for one asset, or None if never seen.

        For a local source (slice 6) the asset is a file the local walk saw,
        and the entry carries the file's own name (the newest path the walk
        showed it at) with no Apple fields: `dates` and `place` read the
        original filename from here for both kinds of source and never a
        date, because a local file has no asset date but its own metadata.
        """
        row = self.conn.execute(
            "SELECT * FROM icloud_inventory WHERE account = ? AND asset_id = ?",
            (account, asset_id),
        ).fetchone()
        if row is None:
            local = self.conn.execute(
                "SELECT * FROM local_inventory WHERE source = ? AND asset_id = ? "
                "ORDER BY (gone_at IS NULL) DESC, last_seen_run DESC, relative_path LIMIT 1",
                (account, asset_id),
            ).fetchone()
            if local is None:
                return None
            return InventoryRow(
                asset_id=local["asset_id"],
                apple_checksum=None,
                byte_size=local["byte_size"],
                filename=local["relative_path"].rpartition("/")[2],
                item_type=None,
                asset_date=None,
                added_date=None,
            )
        return InventoryRow(
            asset_id=row["asset_id"],
            apple_checksum=row["apple_checksum"],
            byte_size=row["byte_size"],
            filename=row["filename"],
            item_type=row["item_type"],
            asset_date=row["asset_date"],
            added_date=row["added_date"],
            has_complement=None if row["has_complement"] is None else bool(row["has_complement"]),
            original_version=row["original_version"],
            complement_version=row["complement_version"],
        )

    # ------------------------------------------------------------------
    # Local sources and duplicate marks (slice 6)
    # ------------------------------------------------------------------

    def observe_local(self, run_id: int, source: str, rows: Iterable[LocalEntry]) -> None:
        """Upsert what one local walk saw, in one transaction.

        The same shape as `observe_inventory`: a new path gets both run
        ids, a known path keeps `first_seen_run`, takes the walk's current
        reading (including a new `asset_id` when the bytes changed), moves
        `last_seen_run` forward and loses any `gone_at`. A batch from an
        older run never moves a row backwards.
        """
        params = [
            (
                source,
                row.relative_path,
                row.asset_id,
                row.byte_size,
                row.mtime,
                run_id,
                run_id,
            )
            for row in rows
        ]
        if not params:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                """
                INSERT INTO local_inventory (
                    source, relative_path, asset_id, byte_size, mtime,
                    first_seen_run, last_seen_run
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (source, relative_path) DO UPDATE SET
                    asset_id = excluded.asset_id,
                    byte_size = excluded.byte_size,
                    mtime = excluded.mtime,
                    last_seen_run = excluded.last_seen_run,
                    gone_at = NULL
                WHERE excluded.last_seen_run >= local_inventory.last_seen_run
                """,
                params,
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def mark_local_gone(self, run_id: int, source: str) -> int:
        """Mark every path a complete local walk did not show. Returns how many.

        Same precondition as `mark_gone`: only a walk that covered the whole
        folder may call this. A path only an earlier run saw is marked;
        the asset's `files` row and its staged copy are untouched, because
        a file leaving the source folder is not a reason to lose the copy.
        """
        cursor = self.conn.execute(
            "UPDATE local_inventory SET gone_at = ? "
            "WHERE source = ? AND last_seen_run < ? AND gone_at IS NULL",
            (_now(), source, run_id),
        )
        return int(cursor.rowcount)

    def local_inventory_for(self, source: str) -> list[LocalEntry]:
        """Every path row for one local source, by relative path. For tests and tooling."""
        rows = self.conn.execute(
            "SELECT * FROM local_inventory WHERE source = ? ORDER BY relative_path", (source,)
        ).fetchall()
        return [_local_entry(row) for row in rows]

    def local_paths_for_asset(self, source: str, asset_id: str) -> list[LocalEntry]:
        """Every path one local asset has been seen at, present first, newest first."""
        rows = self.conn.execute(
            "SELECT * FROM local_inventory WHERE source = ? AND asset_id = ? "
            "ORDER BY (gone_at IS NULL) DESC, last_seen_run DESC, relative_path",
            (source, asset_id),
        ).fetchall()
        return [_local_entry(row) for row in rows]

    def local_only(self, source: str, icloud_accounts: Sequence[str]) -> list[CopyRecord]:
        """Every file of one local source whose bytes no iCloud account's row holds.

        The owner's "local but not in iCloud" report (spec section 8: present
        locally but not verified in any account). Exact bytes only: a
        re-encoded export of an iCloud photo is a different file to this
        query and is listed. Oldest first.
        """
        if not icloud_accounts:
            return self.copies_for_account(source)
        marks = ", ".join("?" for _ in icloud_accounts)
        rows = self.conn.execute(
            f"""
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE files.account = ?
              AND NOT EXISTS (
                SELECT 1 FROM files AS other
                WHERE other.sha256 = files.sha256 AND other.account IN ({marks})
              )
            ORDER BY files.id
            """,
            (source, *icloud_accounts),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def local_totals(self, source: str, icloud_accounts: Sequence[str]) -> LocalTotals:
        """Status counts for one local source."""
        seen = self.conn.execute(
            "SELECT COUNT(*) FROM local_inventory WHERE source = ? AND gone_at IS NULL", (source,)
        ).fetchone()[0]
        assets = self.conn.execute(
            "SELECT COUNT(DISTINCT asset_id) FROM local_inventory WHERE source = ? AND gone_at IS NULL",
            (source,),
        ).fetchone()[0]
        staged = self.conn.execute(
            """
            SELECT COUNT(DISTINCT inv.asset_id) FROM local_inventory AS inv
            WHERE inv.source = ? AND inv.gone_at IS NULL
              AND EXISTS (
                SELECT 1 FROM files WHERE files.account = inv.source AND files.asset_id = inv.asset_id
              )
            """,
            (source,),
        ).fetchone()[0]
        gone = self.conn.execute(
            "SELECT COUNT(*) FROM local_inventory WHERE source = ? AND gone_at IS NOT NULL", (source,)
        ).fetchone()[0]
        shared = self.conn.execute(
            """
            SELECT COUNT(*) FROM files
            WHERE files.account = ?
              AND EXISTS (
                SELECT 1 FROM files AS other
                WHERE other.sha256 = files.sha256 AND other.account != files.account
              )
            """,
            (source,),
        ).fetchone()[0]
        return LocalTotals(
            seen=int(seen),
            assets=int(assets),
            staged=int(staged),
            gone=int(gone),
            local_only=len(self.local_only(source, icloud_accounts)),
            shared=int(shared),
        )

    # ------------------------------------------------------------------
    # The library scan (schema v25)
    # ------------------------------------------------------------------

    def library_removed_ids(self) -> set[int]:
        """Every `files.id` the library scan found deleted from the folder by hand."""
        return {int(row[0]) for row in self.conn.execute("SELECT file_id FROM library_removed")}

    def library_files(self, prefix: str) -> list[LibraryFile]:
        """Every recorded file whose path starts with `prefix` (the library folder and a slash), by row id.

        The scan's one read of what the catalog thinks the folder holds:
        each row with whether it is placed, whether the placement is the
        scan's own adoption, and whether its removal is already recorded.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size,
                   EXISTS (
                     SELECT 1 FROM placements AS p
                     WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                       AND p.reason <> ?
                   ) AS placed,
                   EXISTS (
                     SELECT 1 FROM placements AS p
                     WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                       AND p.reason = ?
                   ) AS adopted,
                   EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id) AS removed
            FROM files
            WHERE substr(files.dest_path, 1, ?) = ?
            ORDER BY files.id
            """,
            (
                PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE,
                PLACEMENT_DONE, PLACEMENT_REASON_ADOPTED,
                len(prefix), prefix,
            ),
        ).fetchall()
        return [
            LibraryFile(
                copy=_copy_record(row),
                placed=bool(row["placed"]),
                adopted=bool(row["adopted"]),
                removed=bool(row["removed"]),
            )
            for row in rows
        ]

    def adopted_library_files(self, prefix: str) -> list[CopyRecord]:
        """Every file under `prefix` whose finished placement at its current path is an adoption and that was not deleted, by row id.

        The hand-placed files: the ones the wrong-folder rule judges.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE substr(files.dest_path, 1, ?) = ?
              AND EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                  AND p.reason = ?
              )
              AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            ORDER BY files.id
            """,
            (len(prefix), prefix, PLACEMENT_DONE, PLACEMENT_REASON_ADOPTED),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def placed_copies(self) -> list[CopyRecord]:
        """Every file in the library by a finished move, of every source, in row order.

        Not the set-aside copies and not the files the owner deleted by hand
        (`library_removed`). What `photoflow.videos` and `photoflow.remove`
        choose from.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE EXISTS (
              SELECT 1 FROM placements AS p
              WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path AND p.reason <> ?
            )
            AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            ORDER BY files.id
            """,
            (PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def is_adopted(self, copy: CopyRecord) -> bool:
        """Whether the file sits where the library scan found it (or the owner moved it) and PhotoFlow never filed it."""
        if copy.id is None:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM placements WHERE file_id = ? AND state = ? AND dest_path = ? AND reason = ? LIMIT 1",
            (copy.id, PLACEMENT_DONE, copy.path, PLACEMENT_REASON_ADOPTED),
        ).fetchone()
        return row is not None

    def open_placement_paths(self) -> set[str]:
        """Every path a move that is not finished names, for any account: the library scan never reads these."""
        marks = ", ".join("?" for _ in PLACEMENT_OPEN_STATES)
        rows = self.conn.execute(
            f"SELECT source_path, dest_path FROM placements WHERE state IN ({marks})",
            PLACEMENT_OPEN_STATES,
        ).fetchall()
        return {str(path) for row in rows for path in (row[0], row[1])}

    def adopt_library_file(self, *, sha256: str, path: str, byte_size: int) -> int | None:
        """Record a photo found in the library folder, where it sits (schema v25). Returns the new `files.id`.

        One transaction writes the `files` row (source `LIBRARY_SOURCE`,
        asset id the sha256, role original) and a finished placement at the
        same path with reason `adopted`, so the file counts as in the
        library and `place` never tries to move it. None when another row
        already owns the path, which makes a second sweep (or a racing one)
        add nothing. Identical bytes at two paths are two rows, as
        duplicates always have been.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.conn.execute("SELECT 1 FROM files WHERE dest_path = ?", (path,)).fetchone():
                self.conn.execute("COMMIT")
                return None
            now = _now()
            cursor = self.conn.execute(
                "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size, recorded_at, version) "
                "VALUES (?, ?, ?, 'original', ?, ?, ?, NULL)",
                (sha256, LIBRARY_SOURCE, sha256, path, byte_size, now),
            )
            file_id = int(cursor.lastrowid)
            self._insert_adopted_placement(file_id, sha256, path, chosen="", now=now)
            self.conn.execute("COMMIT")
            return file_id
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _insert_adopted_placement(self, file_id: int, sha256: str, path: str, *, chosen: str, now: str) -> None:
        self.conn.execute(
            "INSERT INTO placements (file_id, sha256, source_path, dest_path, state, reason, chosen, "
            "started_at, finished_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
            (file_id, sha256, path, path, PLACEMENT_DONE, PLACEMENT_REASON_ADOPTED, chosen, now, now),
        )

    def adopt_library_move(self, file_id: int, path: str) -> None:
        """A file the owner moved or renamed inside the folder: the same row, its new path (schema v25).

        The row keeps its id, so its date, thumbnail, faces and the rest
        follow it. A finished adopted placement at the new path keeps it
        counted as in the library (the old placement named the old path),
        carrying the date the old one was filed under. Any recorded
        deletion is cleared: the photo is back. `CatalogConflict` when
        another row owns the path.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT sha256 FROM files WHERE id = ?", (file_id,)).fetchone()
            if row is None:
                self.conn.execute("COMMIT")
                return
            now = _now()
            try:
                self.conn.execute(
                    "UPDATE files SET dest_path = ?, recorded_at = ? WHERE id = ?", (path, now, file_id)
                )
            except sqlite3.IntegrityError as exc:
                raise CatalogConflict(f"another recorded file already owns {path}") from exc
            prior = self.conn.execute(
                "SELECT chosen FROM placements WHERE file_id = ? AND state = ? AND chosen <> '' "
                "ORDER BY id DESC LIMIT 1",
                (file_id, PLACEMENT_DONE),
            ).fetchone()
            self._insert_adopted_placement(
                file_id, str(row["sha256"]), path, chosen=str(prior[0]) if prior else "", now=now
            )
            self.conn.execute("DELETE FROM library_removed WHERE file_id = ?", (file_id,))
            self.conn.execute("UPDATE perceptual_hashes SET pending = 1 WHERE file_id = ?", (file_id,))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def replace_library_bytes(self, file_id: int, *, sha256: str, byte_size: int, run_id: int | None) -> str | None:
        """A file the owner edited in place: the row takes the new bytes and remembers the old ones (schema v25).

        The row's path stays (`dest_path` is unique and the file did not
        move). The bytes it held go to `superseded_hashes` with their source
        asset, which `has_hash` and the downloader consult, so the original
        is not fetched again as new. `version` (what iCloud held when these
        bytes were downloaded) no longer describes the file and is cleared;
        derived data keyed by the old bytes goes stale and the passes redo
        it by their normal rules. Returns the old sha256, or None when the
        row is gone or already holds these bytes.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT sha256, account, asset_id, dest_path FROM files WHERE id = ?", (file_id,)
            ).fetchone()
            if row is None or row["sha256"] == sha256:
                self.conn.execute("COMMIT")
                return None
            now = _now()
            self.conn.execute(
                "INSERT OR IGNORE INTO superseded_hashes "
                "(sha256, account, asset_id, file_id, path, superseded_at, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row["sha256"], row["account"], row["asset_id"], file_id, row["dest_path"], now, run_id),
            )
            self.conn.execute(
                "UPDATE files SET sha256 = ?, byte_size = ?, recorded_at = ?, version = NULL WHERE id = ?",
                (sha256, byte_size, now, file_id),
            )
            self.conn.execute("DELETE FROM library_removed WHERE file_id = ?", (file_id,))
            self.conn.execute("UPDATE perceptual_hashes SET pending = 1 WHERE file_id = ?", (file_id,))
            self.conn.execute("COMMIT")
            return str(row["sha256"])
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def mark_library_removed(self, rows: Iterable[tuple[int, str]], run_id: int | None) -> int:
        """Remember files a complete walk found deleted from the folder by hand. Returns how many were new.

        The `files` rows stay, so every hash stays remembered and the
        downloader never brings the photos back; the rows leave the grid and
        the counts. Nothing on disk is touched.
        """
        params = [(int(file_id), sha256, _now(), run_id) for file_id, sha256 in rows]
        if not params:
            return 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            before = self.conn.total_changes
            self.conn.executemany(
                "INSERT OR IGNORE INTO library_removed (file_id, sha256, removed_at, run_id) VALUES (?, ?, ?, ?)",
                params,
            )
            added = self.conn.total_changes - before
            self.conn.executemany(
                "DELETE FROM library_mismatches WHERE file_id = ?", [(p[0],) for p in params]
            )
            self.conn.execute("COMMIT")
            return added
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def clear_library_removed(self, file_id: int) -> bool:
        """The deleted file is back at its recorded path with its recorded bytes: it returns to Photos."""
        cursor = self.conn.execute("DELETE FROM library_removed WHERE file_id = ?", (file_id,))
        return cursor.rowcount > 0

    def settle_adopted_dates(self) -> int:
        """Copy each adopted file's current date decision onto its adopted placement. Returns rows changed.

        An adopted file is journalled before `dates` has read it, so its
        placement starts with no date. Once decided, the date the file is
        counted under in the library (`library_dates`) is the decision's,
        and an edit that changes the decision changes it again. Idempotent.
        """
        cursor = self.conn.execute(
            """
            UPDATE placements SET chosen = (
                SELECT d.chosen FROM dates AS d JOIN files AS f ON f.id = d.file_id
                WHERE d.file_id = placements.file_id AND d.sha256 = f.sha256
                  AND d.chosen IS NOT NULL AND f.dest_path = placements.dest_path
            )
            WHERE reason = ? AND state = ?
              AND EXISTS (
                SELECT 1 FROM dates AS d JOIN files AS f ON f.id = d.file_id
                WHERE d.file_id = placements.file_id AND d.sha256 = f.sha256
                  AND d.chosen IS NOT NULL AND f.dest_path = placements.dest_path
                  AND d.chosen <> placements.chosen
              )
            """,
            (PLACEMENT_REASON_ADOPTED, PLACEMENT_DONE),
        )
        return int(cursor.rowcount)

    def library_mismatches(self) -> list[LibraryMismatch]:
        """Every file recorded as sitting in a folder that clearly does not match it, by row id."""
        rows = self.conn.execute("SELECT * FROM library_mismatches ORDER BY file_id").fetchall()
        return [
            LibraryMismatch(
                file_id=int(row["file_id"]),
                sha256=str(row["sha256"]),
                path=str(row["path"]),
                folder_year=str(row["folder_year"]),
                folder_month=str(row["folder_month"]),
                decided_year=str(row["decided_year"]),
                decided_month=str(row["decided_month"]),
                chosen=str(row["chosen"]),
                noted_at=str(row["noted_at"]),
                run_id=int(row["run_id"]) if row["run_id"] is not None else None,
                left_at=str(row["left_at"]) if row["left_at"] is not None else None,
            )
            for row in rows
        ]

    def set_mismatch_left(self, file_ids: Iterable[int], left: bool) -> int:
        """Record the owner's "Leave here" (or take it back with `left=False`). Returns rows changed.

        Permanent for that photo as it is now: a move or a new date replaces
        the row (`sync_library_mismatches`) and it is judged again.
        """
        stamp = _now() if left else None
        ids = [(stamp, int(i)) for i in file_ids]
        if not ids:
            return 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            before = self.conn.total_changes
            self.conn.executemany("UPDATE library_mismatches SET left_at = ? WHERE file_id = ?", ids)
            changed = self.conn.total_changes - before
            self.conn.execute("COMMIT")
            return changed
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def sync_library_mismatches(self, found: Iterable[LibraryMismatch], run_id: int | None) -> tuple[int, int]:
        """Make the recorded mismatches exactly `found`. Returns `(newly noted, cleared)`.

        A file already noted for the same bytes, path and folder and decided
        month keeps its row (its `noted_at` and any "Leave here"), so a second
        sweep over an unchanged folder changes nothing. A file that no longer
        mismatches (moved, edited, dated again) is cleared, and one that
        changes is judged afresh: its old "Leave here" does not carry over.
        """
        wanted = {row.file_id: row for row in found}
        existing = {row.file_id: row for row in self.library_mismatches()}
        added = 0
        cleared = 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for file_id in existing:
                if file_id not in wanted:
                    self.conn.execute("DELETE FROM library_mismatches WHERE file_id = ?", (file_id,))
                    cleared += 1
            for file_id, row in wanted.items():
                old = existing.get(file_id)
                same = old is not None and (
                    old.sha256, old.path, old.folder_year, old.folder_month, old.decided_year, old.decided_month
                ) == (
                    row.sha256, row.path, row.folder_year, row.folder_month, row.decided_year, row.decided_month
                )
                if same:
                    continue
                self.conn.execute(
                    "INSERT OR REPLACE INTO library_mismatches "
                    "(file_id, sha256, path, folder_year, folder_month, decided_year, decided_month, "
                    "chosen, noted_at, run_id, left_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        file_id, row.sha256, row.path, row.folder_year, row.folder_month,
                        row.decided_year, row.decided_month, row.chosen, _now(), run_id,
                    ),
                )
                if old is None:
                    added += 1
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return added, cleared

    def library_copy_of(self, sha256: str, *, exclude_file_id: int | None = None) -> CopyRecord | None:
        """The oldest row with these bytes whose file sits in the library, or None.

        "In the library" is a finished placement at the row's current path.
        The catalog's word only: `library_copies_of` gives every such row
        for a caller that also checks the disk.
        """
        copies = self.library_copies_of(sha256, exclude_file_id=exclude_file_id)
        return copies[0] if copies else None

    def library_copies_of(self, sha256: str, *, exclude_file_id: int | None = None) -> list[CopyRecord]:
        """Every row with these bytes whose file sits in the library by the journal, oldest first.

        A finished placement at the row's current path is the catalog's
        claim; whether the file is still there, with these bytes, is the
        caller's to check.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE files.sha256 = ?
              AND EXISTS (
                SELECT 1 FROM placements AS p
                WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                  AND p.reason <> ?
              )
            ORDER BY files.id
            """,
            (sha256, PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE),
        ).fetchall()
        return [
            _copy_record(row)
            for row in rows
            if exclude_file_id is None or int(row["id"]) != exclude_file_id
        ]

    def mark_duplicate(self, file_id: int, *, sha256: str, duplicate_of: int, library_path: str) -> None:
        """Record that the library holds this file's bytes through another row's copy."""
        self.conn.execute(
            """
            INSERT INTO duplicates (file_id, sha256, duplicate_of, library_path, marked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (file_id) DO UPDATE SET
                sha256 = excluded.sha256,
                duplicate_of = excluded.duplicate_of,
                library_path = excluded.library_path,
                marked_at = excluded.marked_at
            """,
            (file_id, sha256, duplicate_of, library_path, _now()),
        )

    def duplicate_mark(self, file_id: int) -> DuplicateRow | None:
        """The duplicate mark for one file, whatever bytes it was made from."""
        row = self.conn.execute("SELECT * FROM duplicates WHERE file_id = ?", (file_id,)).fetchone()
        return _duplicate_row(row) if row else None

    def duplicate_marks(self, account: str) -> list[tuple[CopyRecord, DuplicateRow]]:
        """Every file of one account kept out of the library by a mark made from its current bytes.

        Row order. These are the files `unplaced_files` leaves out; `place`
        reconsiders them each run, because the mark names a library copy
        that may since have gone missing or changed.
        """
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM duplicates AS d JOIN files ON files.id = d.file_id
            WHERE files.account = ? AND d.sha256 = files.sha256
            ORDER BY files.id
            """,
            (account,),
        ).fetchall()
        out: list[tuple[CopyRecord, DuplicateRow]] = []
        for row in rows:
            mark = self.duplicate_mark(int(row["id"]))
            if mark is not None:
                out.append((_copy_record(row), mark))
        return out

    def clear_duplicate(self, file_id: int) -> None:
        """Drop one file's duplicate mark, so `place` judges it afresh.

        Done when the library copy the mark named is no longer there with
        the file's bytes. The file's own row and staged copy are untouched.
        """
        self.conn.execute("DELETE FROM duplicates WHERE file_id = ?", (file_id,))

    def current_duplicate_for(self, copy: CopyRecord) -> DuplicateRow | None:
        """The duplicate mark for one file if it was made from the file's current bytes."""
        if copy.id is None:
            return None
        mark = self.duplicate_mark(copy.id)
        if mark is None or mark.sha256 != copy.sha256:
            return None
        return mark

    # ------------------------------------------------------------------
    # Consolidations (slice 15)
    # ------------------------------------------------------------------

    def record_consolidation(
        self,
        *,
        group_kind: str,
        group_key: str,
        keeper_file_id: int,
        who: str,
        via: str,
        evidence_json: str,
        members: Sequence[tuple[int, str, str, str]],
    ) -> int:
        """Record the owner's decision and the copies it covers, in one transaction, before any move.

        `members` are `(file_id, sha256, library_path, set_aside_path)` per
        copy to move. Returns the consolidation id. Nothing on disk changes.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            stamp = _now()
            cursor = self.conn.execute(
                "INSERT INTO consolidations (group_kind, group_key, keeper_file_id, who, via, evidence_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (group_kind, group_key, keeper_file_id, who, via, evidence_json, stamp),
            )
            consolidation_id = int(cursor.lastrowid)
            self.conn.executemany(
                "INSERT INTO consolidation_members (consolidation_id, file_id, sha256, library_path, set_aside_path, state) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (consolidation_id, file_id, sha256, library_path, set_aside_path, CONSOLIDATION_SET_ASIDE)
                    for file_id, sha256, library_path, set_aside_path in members
                ],
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return consolidation_id

    def consolidation(self, consolidation_id: int) -> ConsolidationRow | None:
        row = self.conn.execute("SELECT * FROM consolidations WHERE id = ?", (consolidation_id,)).fetchone()
        return self._consolidation_with_members(row) if row else None

    def consolidations(self, *, active_only: bool = False) -> list[ConsolidationRow]:
        """Every consolidation, oldest first; `active_only` leaves out the undone ones."""
        sql = "SELECT * FROM consolidations"
        if active_only:
            sql += " WHERE undone_at IS NULL"
        rows = self.conn.execute(sql + " ORDER BY id").fetchall()
        return [self._consolidation_with_members(row) for row in rows]

    def active_consolidation_for_group(self, group_kind: str, group_key: str) -> ConsolidationRow | None:
        """The consolidation of this group the owner has not undone, newest, or None."""
        row = self.conn.execute(
            "SELECT * FROM consolidations WHERE group_kind = ? AND group_key = ? AND undone_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (group_kind, group_key),
        ).fetchone()
        return self._consolidation_with_members(row) if row else None

    def consolidation_for_file(self, file_id: int) -> ConsolidationRow | None:
        """The active consolidation this file is the keeper of or a member of, newest, or None."""
        row = self.conn.execute(
            """
            SELECT c.* FROM consolidations AS c
            WHERE c.undone_at IS NULL AND (
              c.keeper_file_id = ?
              OR EXISTS (SELECT 1 FROM consolidation_members AS m WHERE m.consolidation_id = c.id AND m.file_id = ?)
            )
            ORDER BY c.id DESC LIMIT 1
            """,
            (file_id, file_id),
        ).fetchone()
        return self._consolidation_with_members(row) if row else None

    def set_consolidation_member_state(self, member_id: int, state: str, *, note: str | None = None) -> None:
        """Advance one member row: `set_aside` once moved, `restored` once back, `gone` when the copy was not there."""
        if state not in (CONSOLIDATION_SET_ASIDE, CONSOLIDATION_RESTORED, CONSOLIDATION_GONE):
            raise ValueError(f"consolidation member state {state!r} is not one the catalog knows")
        stamp = _now()
        column = "restored_at" if state == CONSOLIDATION_RESTORED else "moved_at"
        if note is None:
            self.conn.execute(
                f"UPDATE consolidation_members SET state = ?, {column} = ? WHERE id = ?", (state, stamp, member_id)
            )
        else:
            self.conn.execute(
                f"UPDATE consolidation_members SET state = ?, {column} = ?, note = ? WHERE id = ?",
                (state, stamp, note, member_id),
            )

    def finish_consolidation(self, consolidation_id: int, *, note: str = "") -> None:
        """Mark a consolidation undone. The row stays; the chain of decisions is never lost."""
        self.conn.execute(
            "UPDATE consolidations SET undone_at = ?, note = ? WHERE id = ?", (_now(), note, consolidation_id)
        )

    def note_consolidation(self, consolidation_id: int, note: str) -> None:
        """Write what an undo could not do onto the row, so the inspector shows it."""
        self.conn.execute("UPDATE consolidations SET note = ? WHERE id = ?", (note, consolidation_id))

    def set_aside_totals(self, account: str | None = None) -> SetAsideTotals:
        """Files in the set-aside folder by the journal, for one account or every source, with their bytes."""
        where = "WHERE files.account = ? AND" if account is not None else "WHERE"
        params: tuple[object, ...] = (account, PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE) if account is not None else (
            PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE
        )
        row = self.conn.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(COALESCE(files.byte_size, 0)), 0) FROM files
            {where} EXISTS (
              SELECT 1 FROM placements AS p
              WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path AND p.reason = ?
            )
            AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            """,
            params,
        ).fetchone()
        return SetAsideTotals(files=int(row[0] or 0), bytes=int(row[1] or 0))

    def hashes_with_prefix(self, prefix: str) -> list[str]:
        """Every distinct sha256 the catalog holds that starts with `prefix` (slice 15, the group id form)."""
        rows = self.conn.execute(
            "SELECT DISTINCT sha256 FROM files WHERE sha256 LIKE ? ORDER BY sha256", (prefix.lower() + "%",)
        ).fetchall()
        return [str(row[0]) for row in rows]

    def set_aside_copies(self) -> list[CopyRecord]:
        """Every file sitting in the set-aside folder by the journal, in row order."""
        rows = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM files
            WHERE EXISTS (
              SELECT 1 FROM placements AS p
              WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path AND p.reason = ?
            )
            AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            ORDER BY files.id
            """,
            (PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE),
        ).fetchall()
        return [_copy_record(row) for row in rows]

    # ------------------------------------------------------------------
    # Removals (schema v28)
    # ------------------------------------------------------------------

    def record_removal(self, *, label: str, who: str, via: str, members: Sequence[tuple[int, str, str, str]]) -> int:
        """Record the owner's decision to remove some files, in one transaction, before any move.

        `members` are `(file_id, sha256, library_path, removed_path)` per
        file. Returns the removal id. Nothing on disk changes.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.conn.execute(
                "INSERT INTO removals (label, who, via, created_at) VALUES (?, ?, ?, ?)", (label, who, via, _now())
            )
            removal_id = int(cursor.lastrowid)
            self.conn.executemany(
                "INSERT INTO removal_members (removal_id, file_id, sha256, library_path, removed_path, state) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (removal_id, file_id, sha256, library_path, removed_path, REMOVAL_REMOVED)
                    for file_id, sha256, library_path, removed_path in members
                ],
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return removal_id

    def _removal_with_members(self, row: sqlite3.Row) -> RemovalRow:
        members = self.conn.execute(
            "SELECT * FROM removal_members WHERE removal_id = ? ORDER BY id", (int(row["id"]),)
        ).fetchall()
        return RemovalRow(
            id=int(row["id"]),
            label=str(row["label"] or ""),
            who=str(row["who"]),
            via=str(row["via"] or ""),
            created_at=str(row["created_at"]),
            note=str(row["note"] or ""),
            members=tuple(_removal_member(member) for member in members),
        )

    def owner_removal(self, removal_id: int) -> RemovalRow | None:
        row = self.conn.execute("SELECT * FROM removals WHERE id = ?", (removal_id,)).fetchone()
        return self._removal_with_members(row) if row else None

    def owner_removals(self, *, active_only: bool = False) -> list[RemovalRow]:
        """Every removal, oldest first; `active_only` keeps the ones with a file still in the Removed folder."""
        rows = self.conn.execute("SELECT * FROM removals ORDER BY id").fetchall()
        out = [self._removal_with_members(row) for row in rows]
        return [row for row in out if row.active] if active_only else out

    def removal_member_for_file(self, file_id: int) -> RemovalMemberRow | None:
        """The member row under which a file sits in the Removed folder now, if a removal put it there."""
        row = self.conn.execute(
            "SELECT * FROM removal_members WHERE file_id = ? AND state = ? ORDER BY id DESC LIMIT 1",
            (file_id, REMOVAL_REMOVED),
        ).fetchone()
        return _removal_member(row) if row else None

    def owner_removed_copy_of(self, sha256: str, *, exclude_file_id: int | None = None) -> CopyRecord | None:
        """A row with these bytes that the owner removed and has not put back, or None.

        Removed means in the Removed folder, deleted for good from there, or
        emptied out of it by hand. The placement pass asks this before it
        files a second copy of the same bytes from another source: the
        owner took this picture out, and another copy of it does not bring
        it back (steering spec 4.4).
        """
        row = self.conn.execute(
            """
            SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                   files.sha256, files.byte_size
            FROM removal_members AS rm JOIN files ON files.id = rm.file_id AND files.sha256 = rm.sha256
            WHERE rm.sha256 = ? AND rm.state IN (?, ?, ?) AND files.id <> ?
            ORDER BY rm.id LIMIT 1
            """,
            (sha256, REMOVAL_REMOVED, REMOVAL_DELETED, REMOVAL_GONE, exclude_file_id if exclude_file_id is not None else -1),
        ).fetchone()
        if row is None:
            # The extra copy of a look-alike group, deleted for good (or
            # emptied out of Removed by hand): the owner chose another
            # version to keep, and that choice outlives the file. Bytes the
            # kept copy also holds are not counted, so losing the keeper
            # still lets another source bring the picture back.
            row = self.conn.execute(
                """
                SELECT files.id, files.account, files.asset_id, files.role, files.dest_path,
                       files.sha256, files.byte_size
                FROM consolidation_members AS m
                JOIN consolidations AS c ON c.id = m.consolidation_id AND c.undone_at IS NULL
                JOIN files ON files.id = m.file_id AND files.sha256 = m.sha256
                WHERE m.sha256 = ? AND m.state = ? AND files.id <> ?
                  AND m.sha256 <> COALESCE((SELECT k.sha256 FROM files AS k WHERE k.id = c.keeper_file_id), '')
                ORDER BY m.id LIMIT 1
                """,
                (sha256, CONSOLIDATION_GONE, exclude_file_id if exclude_file_id is not None else -1),
            ).fetchone()
        return _copy_record(row) if row else None

    def consolidation_member_for_file(self, file_id: int) -> ConsolidationMemberRow | None:
        """The member row under which a file sits set aside by a consolidation still in effect, if any."""
        row = self.conn.execute(
            """
            SELECT m.* FROM consolidation_members AS m JOIN consolidations AS c ON c.id = m.consolidation_id
            WHERE m.file_id = ? AND m.state = ? AND c.undone_at IS NULL ORDER BY m.id DESC LIMIT 1
            """,
            (file_id, CONSOLIDATION_SET_ASIDE),
        ).fetchone()
        return _consolidation_member(row) if row else None

    def set_removal_member_state(self, member_id: int, state: str, *, note: str | None = None) -> None:
        """Advance one member row: `removed` once moved, `restored` once back, `gone` or `deleted` when the copy is no more."""
        if state not in REMOVAL_STATES:
            raise ValueError(f"removal member state {state!r} is not one the catalog knows")
        column = {REMOVAL_RESTORED: "restored_at", REMOVAL_DELETED: "deleted_at"}.get(state, "moved_at")
        if note is None:
            self.conn.execute(
                f"UPDATE removal_members SET state = ?, {column} = ? WHERE id = ?", (state, _now(), member_id)
            )
        else:
            self.conn.execute(
                f"UPDATE removal_members SET state = ?, {column} = ?, note = ? WHERE id = ?",
                (state, _now(), note, member_id),
            )

    def note_removal(self, removal_id: int, note: str) -> None:
        self.conn.execute("UPDATE removals SET note = ? WHERE id = ?", (note, removal_id))

    def mark_deleted_for_good(self, file_id: int, sha256: str) -> None:
        """Remember that the owner deleted this removed file for good.

        The `files` row stays, so the hash stays remembered and no source
        brings the photo back; the row leaves every list and count, the
        way a file deleted from the folder by hand does (`library_removed`).
        """
        self.conn.execute(
            "INSERT OR IGNORE INTO library_removed (file_id, sha256, removed_at, run_id) VALUES (?, ?, ?, NULL)",
            (file_id, sha256, _now()),
        )

    # ------------------------------------------------------------------
    # Duplicate groups the owner dismissed (schema v28)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Folder layout and file name changes (schema v29)
    # ------------------------------------------------------------------

    def start_layout_change(
        self, *, folder_layout: str, name_format: str, prev_folder_layout: str, prev_name_format: str
    ) -> int:
        """Record that the owner applied a layout, closing any change still open as replaced. Returns the row id."""
        now = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "UPDATE layout_changes SET finished_at = ?, note = 'replaced before it finished' WHERE finished_at IS NULL",
                (now,),
            )
            cursor = self.conn.execute(
                "INSERT INTO layout_changes (folder_layout, name_format, prev_folder_layout, prev_name_format, started_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (folder_layout, name_format, prev_folder_layout, prev_name_format, now),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(cursor.lastrowid)

    def open_layout_change(self) -> LayoutChangeRow | None:
        """The reorganize still owed: the newest change that has not finished, or None."""
        row = self.conn.execute(
            "SELECT * FROM layout_changes WHERE finished_at IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return _layout_change(row) if row else None

    def add_layout_moves(self, change_id: int, moved: int) -> None:
        self.conn.execute("UPDATE layout_changes SET moved = moved + ? WHERE id = ?", (int(moved), change_id))

    def finish_layout_change(self, change_id: int) -> None:
        self.conn.execute(
            "UPDATE layout_changes SET finished_at = ? WHERE id = ? AND finished_at IS NULL", (_now(), change_id)
        )

    def layout_changes(self, limit: int = 20) -> list[LayoutChangeRow]:
        """The newest changes first."""
        rows = self.conn.execute("SELECT * FROM layout_changes ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [_layout_change(row) for row in rows]

    def note_found_videos(self, file_ids: Iterable[int]) -> None:
        """Remember that the scan moved these videos out of the photos folder, for Home to mention once."""
        now = _now()
        self.conn.executemany(
            "INSERT OR REPLACE INTO video_notices (file_id, noticed_at, acknowledged_at) VALUES (?, ?, NULL)",
            [(int(file_id), now) for file_id in file_ids],
        )

    def found_video_ids(self) -> list[int]:
        """The videos the scan moved that the owner has not been told about yet, oldest first."""
        rows = self.conn.execute(
            "SELECT file_id FROM video_notices WHERE acknowledged_at IS NULL ORDER BY noticed_at, file_id"
        ).fetchall()
        return [int(row[0]) for row in rows]

    def acknowledge_found_videos(self, file_ids: Iterable[int] | None = None) -> int:
        """The owner has seen the notice (all of it, or for these files). Returns how many rows changed."""
        now = _now()
        if file_ids is None:
            cursor = self.conn.execute(
                "UPDATE video_notices SET acknowledged_at = ? WHERE acknowledged_at IS NULL", (now,)
            )
            return int(cursor.rowcount)
        changed = 0
        for file_id in file_ids:
            cursor = self.conn.execute(
                "UPDATE video_notices SET acknowledged_at = ? WHERE file_id = ? AND acknowledged_at IS NULL",
                (now, int(file_id)),
            )
            changed += int(cursor.rowcount)
        return changed

    def dismiss_duplicate_group(self, *, signature: str, group_kind: str, how: str, members: Sequence[str], who: str) -> None:
        """Remember that the owner does not want this group offered again. `how` is `not_same` or `keep_all`."""
        self.conn.execute(
            "INSERT OR REPLACE INTO duplicate_dismissals (signature, group_kind, how, members_json, who, decided_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (signature, group_kind, how, json.dumps(list(members)), who, _now()),
        )

    def undismiss_duplicate_group(self, signature: str) -> bool:
        before = self.conn.total_changes
        self.conn.execute("DELETE FROM duplicate_dismissals WHERE signature = ?", (signature,))
        return self.conn.total_changes > before

    def dismissed_duplicate_groups(self) -> dict[str, str]:
        """`signature -> how` for every group the owner dismissed."""
        rows = self.conn.execute("SELECT signature, how FROM duplicate_dismissals").fetchall()
        return {str(row[0]): str(row[1]) for row in rows}

    def _consolidation_with_members(self, row: sqlite3.Row) -> ConsolidationRow:
        members = self.conn.execute(
            "SELECT * FROM consolidation_members WHERE consolidation_id = ? ORDER BY id", (int(row["id"]),)
        ).fetchall()
        try:
            evidence = json.loads(row["evidence_json"] or "[]")
        except ValueError:
            evidence = []
        return ConsolidationRow(
            id=int(row["id"]),
            group_kind=str(row["group_kind"]),
            group_key=str(row["group_key"]),
            keeper_file_id=int(row["keeper_file_id"]),
            who=str(row["who"]),
            via=str(row["via"] or ""),
            created_at=str(row["created_at"]),
            undone_at=row["undone_at"],
            note=str(row["note"] or ""),
            evidence=tuple(item for item in evidence if isinstance(item, dict)) if isinstance(evidence, list) else (),
            members=tuple(
                ConsolidationMemberRow(
                    id=int(m["id"]),
                    consolidation_id=int(m["consolidation_id"]),
                    file_id=int(m["file_id"]),
                    sha256=str(m["sha256"]),
                    library_path=str(m["library_path"]),
                    set_aside_path=str(m["set_aside_path"]),
                    state=str(m["state"]),
                    moved_at=m["moved_at"],
                    restored_at=m["restored_at"],
                    note=str(m["note"] or ""),
                )
                for m in members
            ),
        )

    # ------------------------------------------------------------------
    # Albums (slice 16)
    # ------------------------------------------------------------------

    def album(self, album_id: int) -> AlbumRow | None:
        """One album by id, with its member count; None when there is none."""
        row = self.conn.execute(
            "SELECT a.*, (SELECT COUNT(*) FROM album_members AS m WHERE m.album_id = a.id) AS n "
            "FROM albums AS a WHERE a.id = ?",
            (album_id,),
        ).fetchone()
        return _album_row(row, int(row["n"])) if row is not None else None

    def album_by_name(self, name: str, kind: str | None = None) -> AlbumRow | None:
        """The album with this exact name: of `kind`, or the owner's before a book year's when `kind` is None."""
        if kind is not None:
            row = self.conn.execute(
                "SELECT a.*, (SELECT COUNT(*) FROM album_members AS m WHERE m.album_id = a.id) AS n "
                "FROM albums AS a WHERE a.name = ? AND a.kind = ?",
                (name, kind),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT a.*, (SELECT COUNT(*) FROM album_members AS m WHERE m.album_id = a.id) AS n "
                "FROM albums AS a WHERE a.name = ? ORDER BY (a.kind <> ?), a.id LIMIT 1",
                (name, ALBUM_KIND_USER),
            ).fetchone()
        return _album_row(row, int(row["n"])) if row is not None else None

    def albums(self, kind: str | None = None) -> list[AlbumRow]:
        """Every album with its count: book years first, then the owner's, then the events (slice 20), each by name."""
        where = "WHERE a.kind = ?" if kind is not None else ""
        params: tuple[object, ...] = (kind, ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_EVENT) if kind is not None else (ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_EVENT)
        rows = self.conn.execute(
            "SELECT a.*, (SELECT COUNT(*) FROM album_members AS m WHERE m.album_id = a.id) AS n "
            f"FROM albums AS a {where} ORDER BY (a.kind <> ?), (a.kind = ?), a.name, a.id",
            params,
        ).fetchall()
        return [_album_row(row, int(row["n"])) for row in rows]

    def create_album(self, name: str, kind: str, *, note: str = "") -> AlbumRow:
        """Insert one album. A second of the same kind and name is a `CatalogConflict`."""
        if kind not in ALBUM_KINDS:
            raise ValueError(f"{kind!r} is not an album kind; use one of {', '.join(ALBUM_KINDS)}")
        try:
            cursor = self.conn.execute(
                "INSERT INTO albums (name, kind, created_at, note) VALUES (?, ?, ?, ?)",
                (name, kind, _now(), note),
            )
        except sqlite3.IntegrityError as exc:
            raise CatalogConflict(f"an album of kind {kind} named {name!r} already exists") from exc
        row = self.album(int(cursor.lastrowid))
        assert row is not None
        return row

    def rename_album(self, album_id: int, name: str) -> AlbumRow | None:
        """Give one album a new name; None when there is no such album, `CatalogConflict` when the name is taken."""
        try:
            self.conn.execute("UPDATE albums SET name = ? WHERE id = ?", (name, album_id))
        except sqlite3.IntegrityError as exc:
            raise CatalogConflict(f"an album named {name!r} already exists") from exc
        return self.album(album_id)

    def set_album_note(self, album_id: int, note: str) -> AlbumRow | None:
        """Replace one album's note (a book year's span after the boundary moved); None when there is no such album."""
        self.conn.execute("UPDATE albums SET note = ? WHERE id = ?", (note, album_id))
        return self.album(album_id)

    def delete_album(self, album_id: int) -> int:
        """Delete one album and its member rows, in one transaction; the files themselves are not named here.

        Returns how many member rows went with it.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            members = self.conn.execute("DELETE FROM album_members WHERE album_id = ?", (album_id,)).rowcount
            self.conn.execute("DELETE FROM albums WHERE id = ?", (album_id,))
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(members or 0)

    def add_album_member(self, album_id: int, file_id: int) -> bool:
        """Put one file in one album. False when it already was (nothing written)."""
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO album_members (album_id, file_id, added_at) VALUES (?, ?, ?)",
            (album_id, file_id, _now()),
        )
        return bool(cursor.rowcount)

    def remove_album_member(self, album_id: int, file_id: int) -> bool:
        """Take one file out of one album. False when it was not in it."""
        cursor = self.conn.execute(
            "DELETE FROM album_members WHERE album_id = ? AND file_id = ?", (album_id, file_id)
        )
        return bool(cursor.rowcount)

    def album_member_ids(self, album_id: int) -> list[int]:
        """The `files.id` of every member, in id order."""
        rows = self.conn.execute(
            "SELECT file_id FROM album_members WHERE album_id = ? ORDER BY file_id", (album_id,)
        ).fetchall()
        return [int(row[0]) for row in rows]

    def in_album(self, album_id: int, file_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM album_members WHERE album_id = ? AND file_id = ?", (album_id, file_id)
        ).fetchone()
        return row is not None

    def albums_of_file(self, file_id: int) -> list[AlbumRow]:
        """Every album one file is in: book years first, then the owner's, each by name."""
        rows = self.conn.execute(
            "SELECT a.*, (SELECT COUNT(*) FROM album_members AS m WHERE m.album_id = a.id) AS n "
            "FROM albums AS a JOIN album_members AS am ON am.album_id = a.id "
            "WHERE am.file_id = ? ORDER BY (a.kind <> ?), (a.kind = ?), a.name, a.id",
            (file_id, ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_EVENT),
        ).fetchall()
        return [_album_row(row, int(row["n"])) for row in rows]

    # ------------------------------------------------------------------
    # AI provider profiles, validations and authorizations (slice 17)
    # ------------------------------------------------------------------

    def ai_connections(self) -> list[tuple[int, str, list[tuple[int, str, dict[str, str]]]]]:
        """Connections and their existing profile IDs, aliases and capability evidence."""
        connections = []
        for connection in self.conn.execute("SELECT id, name FROM ai_connections ORDER BY id"):
            rows = self.conn.execute(
                "SELECT m.profile_id, m.short_name, m.capability_origins FROM ai_connection_models m "
                "JOIN ai_profiles p ON p.id = m.profile_id WHERE m.connection_id = ? ORDER BY p.id",
                (connection["id"],),
            ).fetchall()
            models = [(row["profile_id"], row["short_name"], json.loads(row["capability_origins"])) for row in rows]
            if models:
                connections.append((connection["id"], connection["name"], models))
        return connections

    def add_ai_connection(self, name: str) -> int:
        cursor = self.conn.execute("INSERT INTO ai_connections (name) VALUES (?)", (name,))
        return int(cursor.lastrowid)

    def add_ai_connection_model(
        self, connection_id: int, profile_id: int, short_name: str, origins: Mapping[str, str]
    ) -> None:
        self.conn.execute(
            "INSERT INTO ai_connection_models (connection_id, profile_id, short_name, capability_origins) VALUES (?, ?, ?, ?)",
            (connection_id, profile_id, short_name, json.dumps(dict(origins))),
        )

    def ai_preferences(self) -> dict[str, str]:
        return {row["task"]: row["profile_name"] for row in self.conn.execute("SELECT task, profile_name FROM ai_preferences")}

    def set_ai_preference(self, task: str, profile_name: str) -> None:
        self.conn.execute(
            "INSERT INTO ai_preferences (task, profile_name) VALUES (?, ?) "
            "ON CONFLICT(task) DO UPDATE SET profile_name = excluded.profile_name", (task, profile_name),
        )

    def ai_enabled_override(self) -> bool | None:
        row = self.conn.execute("SELECT value FROM ai_settings WHERE key = 'enabled'").fetchone()
        return None if row is None else row[0] == "1"

    def set_ai_enabled(self, enabled: bool) -> None:
        self.conn.execute(
            "INSERT INTO ai_settings (key, value) VALUES ('enabled', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", ("1" if enabled else "0",),
        )

    def ensure_ai_connection_models(self, credentials) -> None:
        """Give every profile a connection; once, merge those sharing an address and key.

        `credentials` None means no store was consulted: profiles are assigned
        but never merged, and the one-time grouping stays pending.
        """
        if not self._ai_connection_models_pending(credentials):
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._ensure_ai_connection_models(credentials)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _ai_connection_models_pending(self, credentials) -> bool:
        unassigned = self.conn.execute(
            "SELECT 1 FROM ai_profiles WHERE id NOT IN (SELECT profile_id FROM ai_connection_models)"
        ).fetchone()
        if unassigned:
            return True
        if credentials is None:
            return False
        return self.conn.execute("SELECT 1 FROM ai_settings WHERE key = 'connections_migrated' AND value = '1'").fetchone() is None

    def _ensure_ai_connection_models(self, credentials) -> None:
        profiles = self.ai_profiles()
        assigned = {row[0] for row in self.conn.execute("SELECT profile_id FROM ai_connection_models")}
        for profile in profiles:
            if profile.id not in assigned:
                connection = self.add_ai_connection(profile.name)
                self.add_ai_connection_model(connection, profile.id, profile.name, {})
        if credentials is None or self.conn.execute("SELECT 1 FROM ai_settings WHERE key = 'connections_migrated' AND value = '1'").fetchone():
            return
        representatives = []
        complete = True
        for connection_id, _name, models in self.ai_connections():
            profile = self.ai_profile(models[0][0])
            if profile is None:
                continue
            try:
                secret = credentials.get(profile.name)
            except Exception:  # noqa: BLE001 - unavailable credentials must not cause an unsafe merge
                complete = False
                continue
            match = next((other_id for other_id, other, key in representatives
                          if (other.type, other.base_url, other.cloud_override) ==
                          (profile.type, profile.base_url, profile.cloud_override) and key == secret), None)
            if match is None:
                representatives.append((connection_id, profile, secret))
            else:
                self.conn.execute("UPDATE ai_connection_models SET connection_id = ? WHERE connection_id = ?", (match, connection_id))
                self.conn.execute("DELETE FROM ai_connections WHERE id = ?", (connection_id,))
        if complete:
            self.conn.execute("INSERT INTO ai_settings (key, value) VALUES ('connections_migrated', '1') "
                              "ON CONFLICT(key) DO UPDATE SET value = excluded.value")

    def ai_profiles(self) -> list[AiProfileRow]:
        """Every saved profile, in the order they were added."""
        rows = self.conn.execute("SELECT * FROM ai_profiles ORDER BY id").fetchall()
        return [_ai_profile_row(row) for row in rows]

    def ai_profile(self, profile_id: int) -> AiProfileRow | None:
        row = self.conn.execute("SELECT * FROM ai_profiles WHERE id = ?", (profile_id,)).fetchone()
        return _ai_profile_row(row) if row is not None else None

    def ai_profile_by_name(self, name: str) -> AiProfileRow | None:
        row = self.conn.execute("SELECT * FROM ai_profiles WHERE name = ?", (name,)).fetchone()
        return _ai_profile_row(row) if row is not None else None

    def add_ai_profile(
        self,
        *,
        name: str,
        type: str,
        model: str,
        base_url: str,
        capabilities: Sequence[str],
        cloud_override: bool = False,
    ) -> AiProfileRow:
        """Insert one profile. A second of the same name is a `CatalogConflict`. No key is taken here."""
        try:
            cursor = self.conn.execute(
                "INSERT INTO ai_profiles (name, type, model, base_url, capabilities_json, cloud_override, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, type, model, base_url, json.dumps(list(capabilities)), int(bool(cloud_override)), _now()),
            )
        except sqlite3.IntegrityError as exc:
            raise CatalogConflict(f"an AI profile named {name!r} already exists") from exc
        row = self.ai_profile(int(cursor.lastrowid))
        assert row is not None
        return row

    def remove_ai_profile(self, profile_id: int) -> bool:
        """Delete one profile, its validations and any saved route naming it, in one transaction; its authorizations stay as a record.

        False when there was no such profile. The authorization rows keep
        the profile id, so `photoflow ai authorizations` can still say what
        was once allowed; they can never pass the gate again because no
        profile carries that id.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "UPDATE ai_preferences SET profile_name = '' WHERE profile_name = (SELECT name FROM ai_profiles WHERE id = ?)",
                (profile_id,),
            )
            self.conn.execute("DELETE FROM ai_validations WHERE profile_id = ?", (profile_id,))
            self.conn.execute("DELETE FROM ai_connection_models WHERE profile_id = ?", (profile_id,))
            self.conn.execute("DELETE FROM ai_connections WHERE id NOT IN (SELECT connection_id FROM ai_connection_models)")
            self.conn.execute(
                "UPDATE ai_authorizations SET revoked_at = COALESCE(revoked_at, ?) WHERE profile_id = ?",
                (_now(), profile_id),
            )
            deleted = self.conn.execute("DELETE FROM ai_profiles WHERE id = ?", (profile_id,)).rowcount
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return bool(deleted)

    def record_ai_validation(
        self,
        profile_id: int,
        *,
        ok: bool,
        provider_type: str,
        model: str,
        version: str,
        capabilities: Mapping[str, str],
        message: str,
    ) -> AiValidationRow:
        cursor = self.conn.execute(
            "INSERT INTO ai_validations (profile_id, checked_at, ok, provider_type, model, version, capabilities_json, message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (profile_id, _now(), int(bool(ok)), provider_type, model, version, json.dumps(dict(capabilities)), message),
        )
        row = self.conn.execute("SELECT * FROM ai_validations WHERE id = ?", (int(cursor.lastrowid),)).fetchone()
        return _ai_validation_row(row)

    def last_ai_validation(self, profile_id: int) -> AiValidationRow | None:
        row = self.conn.execute(
            "SELECT * FROM ai_validations WHERE profile_id = ? ORDER BY id DESC LIMIT 1", (profile_id,)
        ).fetchone()
        return _ai_validation_row(row) if row is not None else None

    def grant_ai_authorization(self, profile_id: int, payload_kind: str, *, wording: str, via: str) -> AiAuthorizationRow:
        """Record the owner's word. An active row for the same pair is returned unchanged rather than doubled."""
        if payload_kind not in AI_PAYLOAD_KINDS:
            raise ValueError(f"{payload_kind!r} is not a payload kind; use one of {', '.join(AI_PAYLOAD_KINDS)}")
        existing = self.active_ai_authorization(profile_id, payload_kind)
        if existing is not None:
            return existing
        cursor = self.conn.execute(
            "INSERT INTO ai_authorizations (profile_id, payload_kind, wording, granted_at, via) VALUES (?, ?, ?, ?, ?)",
            (profile_id, payload_kind, wording, _now(), via),
        )
        row = self.conn.execute("SELECT * FROM ai_authorizations WHERE id = ?", (int(cursor.lastrowid),)).fetchone()
        return _ai_authorization_row(row)

    def revoke_ai_authorization(self, profile_id: int, payload_kind: str) -> int:
        """Mark every active authorization for the pair revoked now. Returns how many; the rows stay."""
        cursor = self.conn.execute(
            "UPDATE ai_authorizations SET revoked_at = ? WHERE profile_id = ? AND payload_kind = ? AND revoked_at IS NULL",
            (_now(), profile_id, payload_kind),
        )
        return int(cursor.rowcount or 0)

    def active_ai_authorization(self, profile_id: int, payload_kind: str) -> AiAuthorizationRow | None:
        row = self.conn.execute(
            "SELECT * FROM ai_authorizations WHERE profile_id = ? AND payload_kind = ? AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (profile_id, payload_kind),
        ).fetchone()
        return _ai_authorization_row(row) if row is not None else None

    def ai_authorizations(self, profile_id: int | None = None, *, active_only: bool = False) -> list[AiAuthorizationRow]:
        """Every authorization ever recorded (or one profile's), newest last; `active_only` drops the revoked."""
        clauses: list[str] = []
        params: list[object] = []
        if profile_id is not None:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        if active_only:
            clauses.append("revoked_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(f"SELECT * FROM ai_authorizations {where} ORDER BY id", params).fetchall()
        return [_ai_authorization_row(row) for row in rows]

    # ------------------------------------------------------------------
    # Faces, people and the owner's approval (slice 18)
    # ------------------------------------------------------------------

    def face_scans(self) -> dict[int, FaceScanRow]:
        """Every scan row, keyed by `files.id`."""
        rows = self.conn.execute("SELECT * FROM face_scans").fetchall()
        return {int(row["file_id"]): _face_scan_row(row) for row in rows}

    def face_scan(self, file_id: int) -> FaceScanRow | None:
        row = self.conn.execute("SELECT * FROM face_scans WHERE file_id = ?", (file_id,)).fetchone()
        return _face_scan_row(row) if row is not None else None

    def record_file_faces(
        self,
        file_id: int,
        *,
        sha256: str,
        provider: str,
        model: str,
        version: str,
        faces: Sequence[NewFace],
        carry: Mapping[int, int] = {},
    ) -> list[FaceRow]:
        """One file's scan result, in one transaction: insert the faces found, carry the owner's work over, drop the old faces.

        `carry` maps an old face id of this file to the index in `faces` of
        the new face that is the same face (matched by its box); that new
        face takes the old one's person link, link state and rejection, so
        a refresh under a new model keeps what the owner approved. Every
        other old face of the file is deleted with its link. The scan row
        is written last. Returns the new rows in `faces` order.
        """
        stamp = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            old_ids = [int(r[0]) for r in self.conn.execute("SELECT id FROM faces WHERE file_id = ? ORDER BY id", (file_id,))]
            new_ids: list[int] = []
            for face in faces:
                cursor = self.conn.execute(
                    "INSERT INTO faces (file_id, sha256, provider, model, version, box_json, landmarks_json, score, embedding, "
                    "crop_key, description, described_by, detected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        file_id, sha256, provider, model, version, json.dumps(list(face.box)),
                        json.dumps([list(p) for p in face.landmarks]), float(face.score), face.embedding,
                        face.crop_key, face.description, face.described_by, stamp,
                    ),
                )
                new_ids.append(int(cursor.lastrowid))
            for old_id, index in carry.items():
                if old_id not in old_ids or not 0 <= index < len(new_ids):
                    continue
                new_id = new_ids[index]
                self.conn.execute(
                    "UPDATE faces SET rejected_at = (SELECT rejected_at FROM faces WHERE id = ?), "
                    "dismissal_id = (SELECT dismissal_id FROM faces WHERE id = ?) WHERE id = ?",
                    (old_id, old_id, new_id),
                )
                self.conn.execute(
                    "INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) SELECT ?, person_id, set_at FROM face_not_person WHERE face_id = ?",
                    (new_id, old_id),
                )
                self.conn.execute("UPDATE face_dismissals SET lead_id = ? WHERE lead_id = ?", (new_id, old_id))
                self.conn.execute("UPDATE people SET cover_face_id = ? WHERE cover_face_id = ?", (new_id, old_id))
                link = self.conn.execute("SELECT person_id, state, set_at FROM person_faces WHERE face_id = ?", (old_id,)).fetchone()
                if link is not None:
                    self.conn.execute(
                        "INSERT OR REPLACE INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, ?, ?)",
                        (new_id, int(link["person_id"]), str(link["state"]), str(link["set_at"])),
                    )
            if old_ids:
                marks = ",".join("?" * len(old_ids))
                self.conn.execute(f"DELETE FROM person_faces WHERE face_id IN ({marks})", old_ids)
                self.conn.execute(f"DELETE FROM face_not_person WHERE face_id IN ({marks})", old_ids)
                self.conn.execute(f"DELETE FROM faces WHERE id IN ({marks})", old_ids)
                self._close_faces(old_ids)
            if new_ids or old_ids:
                # The units and the questions were cut without these faces: they are worked out again.
                self.conn.execute("INSERT OR IGNORE INTO face_match_state (id, stale, edits) VALUES (1, 1, 0)")
                self.conn.execute("UPDATE face_match_state SET stale = 1, edits = edits + 1 WHERE id = 1")
            self.conn.execute(
                "INSERT INTO face_scans (file_id, sha256, provider, model, version, faces, scanned_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (file_id) DO UPDATE SET sha256 = excluded.sha256, provider = excluded.provider, "
                "model = excluded.model, version = excluded.version, faces = excluded.faces, scanned_at = excluded.scanned_at",
                (file_id, sha256, provider, model, version, len(faces), stamp),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return [row for row in (self.face(face_id) for face_id in new_ids) if row is not None]

    _FACE_SELECT = (
        "SELECT f.*, pf.person_id AS person_id, pf.state AS link_state, "
        "files.account AS account, files.dest_path AS path, files.sha256 AS file_sha256 "
        "FROM faces AS f LEFT JOIN person_faces AS pf ON pf.face_id = f.id "
        "LEFT JOIN files ON files.id = f.file_id "
    )

    def face(self, face_id: int) -> FaceRow | None:
        row = self.conn.execute(self._FACE_SELECT + "WHERE f.id = ?", (face_id,)).fetchone()
        return _face_row(row) if row is not None else None

    def faces_for_file(self, file_id: int) -> list[FaceRow]:
        """Every face found in one file, in detection order."""
        rows = self.conn.execute(self._FACE_SELECT + "WHERE f.file_id = ? ORDER BY f.id", (file_id,)).fetchall()
        return [_face_row(row) for row in rows]

    def faces(self, *, person_id: int | None = None, unsorted: bool = False) -> list[FaceRow]:
        """Every face, or one person's, or (`unsorted`) the faces in no person and not rejected; `faces.id` order."""
        if person_id is not None:
            where, params = "WHERE pf.person_id = ?", (person_id,)
        elif unsorted:
            where, params = "WHERE pf.person_id IS NULL AND f.rejected_at IS NULL", ()
        else:
            where, params = "", ()
        rows = self.conn.execute(self._FACE_SELECT + where + " ORDER BY f.id", params).fetchall()
        return [_face_row(row) for row in rows]

    def file_people(self) -> dict[int, tuple[tuple[int, str, str], ...]]:
        """`files.id` to `(person id, label, link state)` for every face linked to a person, for the Browser."""
        rows = self.conn.execute(
            "SELECT f.file_id, p.id, p.name, pf.state FROM faces AS f "
            "JOIN person_faces AS pf ON pf.face_id = f.id JOIN people AS p ON p.id = pf.person_id "
            "WHERE f.rejected_at IS NULL ORDER BY f.file_id, p.id, f.id"
        ).fetchall()
        out: dict[int, list[tuple[int, str, str]]] = {}
        for file_id, person_id, name, state in rows:
            label = name if name else f"Person {int(person_id)}"
            out.setdefault(int(file_id), []).append((int(person_id), str(label), str(state)))
        return {file_id: tuple(items) for file_id, items in out.items()}

    def people(self, state: str | None = None) -> list[PersonRow]:
        """Every person with its face counts, approved first then by id; `state` narrows."""
        where = "WHERE p.state = ?" if state is not None else ""
        params: tuple[object, ...] = (state,) if state is not None else ()
        rows = self.conn.execute(
            f"""
            SELECT p.*, COUNT(pf.face_id) AS n,
                   SUM(CASE WHEN pf.state = 'approved' THEN 1 ELSE 0 END) AS n_approved,
                   SUM(CASE WHEN pf.state = 'suggested' THEN 1 ELSE 0 END) AS n_suggested
            FROM people AS p LEFT JOIN person_faces AS pf ON pf.person_id = p.id
            {where}
            GROUP BY p.id
            ORDER BY CASE p.state WHEN 'approved' THEN 0 ELSE 1 END, p.name, p.id
            """,
            params,
        ).fetchall()
        return [_person_row(row) for row in rows]

    def person(self, person_id: int) -> PersonRow | None:
        row = self.conn.execute(
            """
            SELECT p.*, COUNT(pf.face_id) AS n,
                   SUM(CASE WHEN pf.state = 'approved' THEN 1 ELSE 0 END) AS n_approved,
                   SUM(CASE WHEN pf.state = 'suggested' THEN 1 ELSE 0 END) AS n_suggested
            FROM people AS p LEFT JOIN person_faces AS pf ON pf.person_id = p.id
            WHERE p.id = ? GROUP BY p.id
            """,
            (person_id,),
        ).fetchone()
        return _person_row(row) if row is not None else None

    def person_by_name(self, name: str) -> PersonRow | None:
        row = self.conn.execute("SELECT id FROM people WHERE name = ? ORDER BY id LIMIT 1", (name,)).fetchone()
        return self.person(int(row[0])) if row is not None else None

    def add_person(self, *, name: str | None = None, state: str = PERSON_SUGGESTED) -> PersonRow:
        stamp = _now()
        cursor = self.conn.execute(
            "INSERT INTO people (name, state, created_at, updated_at) VALUES (?, ?, ?, ?)", (name, state, stamp, stamp)
        )
        row = self.person(int(cursor.lastrowid))
        assert row is not None
        return row

    def drop_stale_faces(self) -> list[str]:
        """Delete faces and scans of files the catalog no longer has. Returns the crop keys that went with them."""
        keys = [str(r[0]) for r in self.conn.execute("SELECT crop_key FROM faces WHERE file_id NOT IN (SELECT id FROM files)")]
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "DELETE FROM person_faces WHERE face_id IN (SELECT id FROM faces WHERE file_id NOT IN (SELECT id FROM files))"
            )
            self.conn.execute("DELETE FROM face_not_person WHERE face_id IN (SELECT id FROM faces WHERE file_id NOT IN (SELECT id FROM files))")
            self.conn.execute("DELETE FROM faces WHERE file_id NOT IN (SELECT id FROM files)")
            self.conn.execute("DELETE FROM face_scans WHERE file_id NOT IN (SELECT id FROM files)")
            if keys:
                self._tidy_matches()
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return keys

    def people_counts(self) -> PeopleCounts:
        """The People card's numbers, from the four tables alone."""
        people = self.conn.execute("SELECT state, COUNT(*) FROM people GROUP BY state").fetchall()
        by_state = {str(r[0]): int(r[1]) for r in people}
        links = self.conn.execute(
            "SELECT pf.state, COUNT(*) FROM person_faces AS pf JOIN faces AS f ON f.id = pf.face_id GROUP BY pf.state"
        ).fetchall()
        by_link = {str(r[0]): int(r[1]) for r in links}
        total = int(self.conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0])
        rejected = int(self.conn.execute("SELECT COUNT(*) FROM faces WHERE rejected_at IS NOT NULL").fetchone()[0])
        unsorted = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM faces AS f LEFT JOIN person_faces AS pf ON pf.face_id = f.id "
                "WHERE pf.face_id IS NULL AND f.rejected_at IS NULL"
            ).fetchone()[0]
        )
        scanned = int(self.conn.execute("SELECT COUNT(*) FROM face_scans").fetchone()[0])
        return PeopleCounts(
            suggested_people=by_state.get(PERSON_SUGGESTED, 0),
            approved_people=by_state.get(PERSON_APPROVED, 0),
            faces=total,
            approved_faces=by_link.get(FACE_LINK_APPROVED, 0),
            suggested_faces=by_link.get(FACE_LINK_SUGGESTED, 0),
            unsorted_faces=unsorted,
            rejected_faces=rejected,
            scanned_files=scanned,
        )

    # ------------------------------------------------------------------
    # People, faces first (v26, the documented contract
    # ------------------------------------------------------------------
    #
    # The truth is three things the owner said: which faces are a named
    # person's (`person_faces`), which faces are dismissed (`faces.dismissal_id`)
    # and which faces are not a given person (`face_not_person`). Everything
    # else here (`face_twins`, `face_leads`) is worked out from the faces and
    # can be thrown away and worked out again: a face that is in no person
    # and not dismissed sits in exactly one unit, under the face it is a
    # near twin of (its lead), and a lead may carry the named person it
    # looks a bit like. Every change the owner makes is one transaction and
    # leaves one row in `people_undo` saying how to put it back.

    def face_match_state(self) -> FaceMatchState:
        row = self.conn.execute("SELECT stale, edits, matched_at, faces FROM face_match_state WHERE id = 1").fetchone()
        if row is None:
            return FaceMatchState(stale=True, edits=0, matched_at=None, faces=0)
        return FaceMatchState(stale=bool(row["stale"]), edits=int(row["edits"]), matched_at=row["matched_at"], faces=int(row["faces"]))

    def mark_faces_stale(self) -> None:
        """Say the units and the questions need working out again (a face was found, or the owner took something back)."""
        self.conn.execute("INSERT OR IGNORE INTO face_match_state (id, stale, edits) VALUES (1, 1, 0)")
        self.conn.execute("UPDATE face_match_state SET stale = 1 WHERE id = 1 AND stale = 0")

    def _note_people_edit(self, *, stale: bool) -> None:
        """Inside a transaction: the owner changed something, so a matching worked out before this must not be taken as current."""
        self.conn.execute("INSERT OR IGNORE INTO face_match_state (id, stale, edits) VALUES (1, 1, 0)")
        self.conn.execute("UPDATE face_match_state SET edits = edits + 1, stale = MAX(stale, ?) WHERE id = 1", (1 if stale else 0,))

    def _ids_where(self, sql: str, ids: Sequence[int], before: Sequence[object] = (), after: Sequence[object] = ()) -> list[sqlite3.Row]:
        """Run `sql` (with one `{marks}`) over `ids` a few hundred at a time and return every row."""
        rows: list[sqlite3.Row] = []
        for start in range(0, len(ids), _ID_CHUNK):
            chunk = [int(value) for value in ids[start : start + _ID_CHUNK]]
            rows.extend(self.conn.execute(sql.format(marks=",".join("?" * len(chunk))), (*before, *chunk, *after)).fetchall())
        return rows

    def _run_where(self, sql: str, ids: Sequence[int], before: Sequence[object] = (), after: Sequence[object] = ()) -> int:
        changed = 0
        for start in range(0, len(ids), _ID_CHUNK):
            chunk = [int(value) for value in ids[start : start + _ID_CHUNK]]
            changed += int(self.conn.execute(sql.format(marks=",".join("?" * len(chunk))), (*before, *chunk, *after)).rowcount or 0)
        return changed

    # -- what the matching reads and writes --------------------------------

    def unnamed_face_embeddings(self) -> list[tuple[int, bytes]]:
        """`(face id, embedding)` for every face in no person and not dismissed, in id order: what the units are cut from."""
        rows = self.conn.execute(
            "SELECT f.id, f.embedding FROM faces AS f LEFT JOIN person_faces AS pf ON pf.face_id = f.id "
            "WHERE pf.face_id IS NULL AND f.rejected_at IS NULL ORDER BY f.id"
        ).fetchall()
        return [(int(row[0]), bytes(row[1])) for row in rows]

    def confirmed_face_embeddings(self) -> list[tuple[int, int, bytes]]:
        """`(face id, person id, embedding)` for every face the owner put with a named person."""
        rows = self.conn.execute(
            "SELECT f.id, pf.person_id, f.embedding FROM person_faces AS pf JOIN faces AS f ON f.id = pf.face_id "
            "JOIN people AS p ON p.id = pf.person_id WHERE pf.state = ? ORDER BY f.id",
            (FACE_LINK_APPROVED,),
        ).fetchall()
        return [(int(row[0]), int(row[1]), bytes(row[2])) for row in rows]

    def lead_embeddings(self) -> list[tuple[int, int | None, float | None, bytes]]:
        """`(lead face id, the person it is asked about, how far, embedding)` for every unit's lead."""
        rows = self.conn.execute(
            "SELECT l.face_id, l.person_id, l.person_distance, f.embedding FROM face_leads AS l JOIN faces AS f ON f.id = l.face_id ORDER BY l.face_id"
        ).fetchall()
        return [
            (int(row[0]), int(row[1]) if row[1] is not None else None, float(row[2]) if row[2] is not None else None, bytes(row[3]))
            for row in rows
        ]

    def embeddings_of(self, face_ids: Sequence[int]) -> list[tuple[int, bytes]]:
        rows = self._ids_where("SELECT id, embedding FROM faces WHERE id IN ({marks})", list(face_ids))
        return [(int(row[0]), bytes(row[1])) for row in rows]

    def not_person_pairs(self) -> set[tuple[int, int]]:
        """Every `(face id, person id)` the owner answered No to."""
        return {(int(row[0]), int(row[1])) for row in self.conn.execute("SELECT face_id, person_id FROM face_not_person")}

    def leads_not_person(self, person_id: int) -> set[int]:
        """The lead of every unit that holds a face the owner said is not this person."""
        rows = self.conn.execute(
            "SELECT DISTINCT t.lead_id FROM face_twins AS t JOIN face_not_person AS n ON n.face_id = t.face_id WHERE n.person_id = ?", (int(person_id),)
        )
        return {int(row[0]) for row in rows}

    def replace_face_matches(
        self,
        twins: Iterable[tuple[int, int, float]],
        leads: Iterable[tuple[int, int, int | None, float | None, int | None]],
        *,
        edits_seen: int,
    ) -> bool:
        """Write a whole new matching in one transaction. True when nothing the owner did overtook it.

        `twins` is `(face id, lead face id, distance to the lead)` for
        every unnamed face, `leads` `(lead face id, faces in its unit,
        the named person it looks a bit like or None, how far, its place
        in the order of offer)`. The
        matching was worked out from a reading taken a while ago, so what
        the owner changed meanwhile is applied on top before the commit
        (`_tidy_matches`): a face named or dismissed since is not put back
        in a unit, and a No given since is not asked again. When the owner
        did change something (`edits_seen` is behind), the result is kept
        and the matching stays marked stale, so it is worked out once more.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM face_twins")
            self.conn.execute("DELETE FROM face_leads")
            self.conn.executemany(
                "INSERT OR REPLACE INTO face_twins (face_id, lead_id, distance) VALUES (?, ?, ?)",
                [(int(a), int(b), float(c)) for a, b, c in twins],
            )
            self.conn.executemany(
                "INSERT OR REPLACE INTO face_leads (face_id, faces, person_id, person_distance, offer_rank) VALUES (?, ?, ?, ?, ?)",
                [(int(a), int(b), c, d, e) for a, b, c, d, e in leads],
            )
            self._tidy_matches()
            self.conn.execute("INSERT OR IGNORE INTO face_match_state (id, stale, edits) VALUES (1, 1, 0)")
            edits = int(self.conn.execute("SELECT edits FROM face_match_state WHERE id = 1").fetchone()[0])
            fresh = edits == int(edits_seen)
            self.conn.execute(
                "UPDATE face_match_state SET stale = ?, matched_at = ?, faces = (SELECT COUNT(*) FROM face_twins) WHERE id = 1",
                (0 if fresh else 1, _now()),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return fresh

    def set_lead_candidates(self, rows: Iterable[tuple[int, int, float]]) -> int:
        """`(lead face id, person id, distance)`: these units now look a bit like that person. One transaction."""
        params = [(int(person_id), float(distance), int(face_id)) for face_id, person_id, distance in rows]
        if not params:
            return 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany("UPDATE face_leads SET person_id = ?, person_distance = ? WHERE face_id = ?", params)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return len(params)

    def _tidy_matches(self) -> None:
        """Inside a transaction: make the units and the questions agree with what the owner has said. The whole tables."""
        c = self.conn
        c.execute("DELETE FROM face_twins WHERE face_id IN (SELECT face_id FROM person_faces)")
        c.execute("DELETE FROM face_twins WHERE face_id IN (SELECT id FROM faces WHERE dismissal_id IS NOT NULL)")
        c.execute("DELETE FROM face_twins WHERE NOT EXISTS (SELECT 1 FROM faces WHERE faces.id = face_twins.face_id AND faces.rejected_at IS NULL)")
        # A unit whose lead has gone: what is left of it stands alone until the next matching.
        c.execute("UPDATE face_twins SET lead_id = face_id, distance = 0 WHERE lead_id NOT IN (SELECT face_id FROM face_twins)")
        c.execute("DELETE FROM face_leads WHERE face_id NOT IN (SELECT lead_id FROM face_twins)")
        c.execute("INSERT OR IGNORE INTO face_leads (face_id, faces) SELECT DISTINCT lead_id, 0 FROM face_twins")
        c.execute("UPDATE face_leads SET faces = (SELECT COUNT(*) FROM face_twins WHERE face_twins.lead_id = face_leads.face_id)")
        c.execute(
            "UPDATE face_leads SET person_id = NULL, person_distance = NULL WHERE person_id IS NOT NULL AND ("
            "person_id NOT IN (SELECT id FROM people) OR EXISTS ("
            "SELECT 1 FROM face_twins AS t JOIN face_not_person AS n ON n.face_id = t.face_id "
            "WHERE t.lead_id = face_leads.face_id AND n.person_id = face_leads.person_id))"
        )

    def tidy_face_matches(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._tidy_matches()
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def _close_faces(self, face_ids: Sequence[int]) -> None:
        """Inside a transaction: these faces are no longer unnamed (named, or dismissed). Take them out of their units."""
        ids = [int(value) for value in face_ids]
        if not ids:
            return
        gone = set(ids)
        leads = {int(row[0]) for row in self._ids_where("SELECT DISTINCT lead_id FROM face_twins WHERE face_id IN ({marks})", ids)}
        self._run_where("DELETE FROM face_twins WHERE face_id IN ({marks})", ids)
        for lead in sorted(leads):
            if lead in gone:
                # The lead went and some of its unit stayed: each one left stands alone until the next matching.
                left = [int(row[0]) for row in self.conn.execute("SELECT face_id FROM face_twins WHERE lead_id = ?", (lead,))]
                self.conn.execute("UPDATE face_twins SET lead_id = face_id, distance = 0 WHERE lead_id = ?", (lead,))
                self.conn.execute("DELETE FROM face_leads WHERE face_id = ?", (lead,))
                self.conn.executemany("INSERT OR REPLACE INTO face_leads (face_id, faces) VALUES (?, 1)", [(face_id,) for face_id in left])
            else:
                count = int(self.conn.execute("SELECT COUNT(*) FROM face_twins WHERE lead_id = ?", (lead,)).fetchone()[0])
                if count:
                    self.conn.execute("UPDATE face_leads SET faces = ? WHERE face_id = ?", (count, lead))
                else:
                    self.conn.execute("DELETE FROM face_leads WHERE face_id = ?", (lead,))

    def _open_faces(self, face_ids: Sequence[int], *, lead_id: int | None = None) -> None:
        """Inside a transaction: these faces are unnamed again. One unit under `lead_id` when it is among them, else each alone."""
        ids = [int(value) for value in face_ids]
        if not ids:
            return
        if lead_id is not None and int(lead_id) in ids:
            lead = int(lead_id)
            self.conn.executemany("INSERT OR REPLACE INTO face_twins (face_id, lead_id, distance) VALUES (?, ?, 0)", [(face_id, lead) for face_id in ids])
            self.conn.execute("INSERT OR REPLACE INTO face_leads (face_id, faces) VALUES (?, ?)", (lead, len(ids)))
            return
        self.conn.executemany("INSERT OR REPLACE INTO face_twins (face_id, lead_id, distance) VALUES (?, ?, 0)", [(face_id, face_id) for face_id in ids])
        self.conn.executemany("INSERT OR REPLACE INTO face_leads (face_id, faces) VALUES (?, 1)", [(face_id,) for face_id in ids])

    # -- what a change remembers, so it can be put back ---------------------

    def _face_states(self, face_ids: Sequence[int]) -> list[list[object]]:
        rows = self._ids_where(
            "SELECT f.id, pf.person_id, pf.state, pf.set_at, f.rejected_at, f.dismissal_id "
            "FROM faces AS f LEFT JOIN person_faces AS pf ON pf.face_id = f.id WHERE f.id IN ({marks})",
            list(face_ids),
        )
        return [[int(r[0]), r[1], r[2], r[3], r[4], r[5]] for r in rows]

    def _match_rows(self, face_ids: Sequence[int]) -> tuple[list[list[object]], list[list[object]]]:
        twins = [
            [int(r[0]), int(r[1]), float(r[2])]
            for r in self._ids_where("SELECT face_id, lead_id, distance FROM face_twins WHERE face_id IN ({marks})", list(face_ids))
        ]
        lead_ids = sorted({int(row[1]) for row in twins})
        leads = [
            [int(r[0]), int(r[1]), r[2], r[3], r[4]]
            for r in self._ids_where("SELECT face_id, faces, person_id, person_distance, offer_rank FROM face_leads WHERE face_id IN ({marks})", lead_ids)
        ]
        return twins, leads

    def _save_undo(self, action: str, summary: str, faces: int, detail: Mapping[str, object]) -> int:
        self.conn.execute("DELETE FROM people_undo")
        cursor = self.conn.execute(
            "INSERT INTO people_undo (action, summary, faces, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (action, summary, int(faces), json.dumps(detail, separators=(",", ":")), _now()),
        )
        return int(cursor.lastrowid)

    def last_people_change(self) -> PeopleUndoRow | None:
        """The one change that can still be undone, or None."""
        row = self.conn.execute("SELECT id, action, summary, faces, created_at FROM people_undo ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return PeopleUndoRow(id=int(row["id"]), action=str(row["action"]), summary=str(row["summary"]), faces=int(row["faces"]), created_at=str(row["created_at"]))

    def forget_people_undo(self) -> None:
        self.conn.execute("DELETE FROM people_undo")

    def _unnamed_among(self, face_ids: Sequence[int]) -> list[int]:
        rows = self._ids_where(
            "SELECT f.id FROM faces AS f LEFT JOIN person_faces AS pf ON pf.face_id = f.id "
            "WHERE f.id IN ({marks}) AND pf.face_id IS NULL AND f.rejected_at IS NULL",
            list(dict.fromkeys(int(value) for value in face_ids)),
        )
        return sorted(int(row[0]) for row in rows)

    # -- the owner's changes: one transaction each --------------------------

    def confirm_faces(
        self,
        face_ids: Sequence[int],
        *,
        name: str | None = None,
        person_id: int | None = None,
        exclude_ids: Sequence[int] = (),
        action: str = "name",
        limit: int | None = None,
    ) -> FacesChange:
        """Put unnamed faces with a named person: `person_id`, or the person called `name` (made when there is none).

        Only faces that are in no person and not dismissed are taken, so
        the number changed is never more than the number asked for; and
        with `limit` the whole change is refused (nothing written) when it
        would touch more faces than that. `exclude_ids` are faces the owner
        said are not this person while naming: they stay unnamed and are
        never asked about this person. Returns what changed, with no
        faces when there was nothing to do.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            excluded = set(int(value) for value in exclude_ids)
            ids = [face_id for face_id in self._unnamed_among(face_ids) if face_id not in excluded]
            if limit is not None and len(ids) > int(limit):
                raise PeopleConflict(f"{len(ids)} faces would be named, more than the {int(limit)} shown")
            person: sqlite3.Row | None = None
            if person_id is not None:
                person = self.conn.execute("SELECT id, name FROM people WHERE id = ?", (int(person_id),)).fetchone()
                if person is None:
                    raise PeopleConflict(f"no person {person_id}")
            elif name:
                person = self.conn.execute("SELECT id, name FROM people WHERE name = ? ORDER BY id LIMIT 1", (name,)).fetchone()
            if not ids:
                self.conn.execute("ROLLBACK")
                return FacesChange(action=action, person_id=int(person["id"]) if person is not None else None, person_name=str(person["name"]) if person is not None else name)
            stamp = _now()
            created = False
            if person is None:
                if not name:
                    raise PeopleConflict("a name or a person is needed")
                cursor = self.conn.execute(
                    "INSERT INTO people (name, state, created_at, updated_at, cover_face_id) VALUES (?, ?, ?, ?, ?)",
                    (name, PERSON_APPROVED, stamp, stamp, int(face_ids[0]) if int(face_ids[0]) in ids else ids[0]),
                )
                target, target_name, created = int(cursor.lastrowid), name, True
            else:
                target, target_name = int(person["id"]), str(person["name"])
            still_open = self._unnamed_among(sorted(excluded))
            touched = ids + still_open
            twins, leads = self._match_rows(touched)
            detail: dict[str, object] = {"faces": self._face_states(ids), "twins": twins, "leads": leads}
            if created:
                detail["people_created"] = [target]
            self.conn.executemany(
                "INSERT OR REPLACE INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, ?, ?)",
                [(face_id, target, FACE_LINK_APPROVED, stamp) for face_id in ids],
            )
            lifted = [
                [int(r[0]), int(r[1]), str(r[2])]
                for r in self._ids_where("SELECT face_id, person_id, set_at FROM face_not_person WHERE person_id = ? AND face_id IN ({marks})", ids, before=(target,))
            ]
            if lifted:
                detail["not_removed"] = lifted
                self._run_where("DELETE FROM face_not_person WHERE person_id = ? AND face_id IN ({marks})", ids, before=(target,))
            added: list[list[int]] = []
            for face_id in still_open:
                cursor = self.conn.execute("INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) VALUES (?, ?, ?)", (face_id, target, stamp))
                if cursor.rowcount:
                    added.append([face_id, target])
            if added:
                detail["not_added"] = added
            self._close_faces(ids)
            if still_open:
                self.conn.execute(
                    "UPDATE face_leads SET person_id = NULL, person_distance = NULL WHERE person_id = ? AND face_id IN "
                    "(SELECT lead_id FROM face_twins WHERE face_id IN (SELECT face_id FROM face_not_person WHERE person_id = ?))",
                    (target, target),
                )
            self.conn.execute("UPDATE people SET updated_at = ? WHERE id = ?", (stamp, target))
            self._note_people_edit(stale=False)
            summary = f"Named {len(ids)} face{'s' if len(ids) != 1 else ''} {target_name}." if created else f"Added {len(ids)} face{'s' if len(ids) != 1 else ''} to {target_name}."
            undo_id = self._save_undo(action, summary, len(ids), detail)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action=action, faces=len(ids), face_ids=tuple(ids), person_id=target, person_name=target_name, created=created, summary=summary, undo_id=undo_id)

    def deny_faces(self, face_ids: Sequence[int], person_id: int, *, limit: int | None = None) -> FacesChange:
        """The owner's No: these unnamed faces are not this person. They stay unnamed and are not asked about that person again."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            person = self.conn.execute("SELECT id, name FROM people WHERE id = ?", (int(person_id),)).fetchone()
            if person is None:
                raise PeopleConflict(f"no person {person_id}")
            ids = self._unnamed_among(face_ids)
            if limit is not None and len(ids) > int(limit):
                raise PeopleConflict(f"{len(ids)} faces would be answered, more than the {int(limit)} shown")
            if not ids:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="no", person_id=int(person["id"]), person_name=str(person["name"]))
            stamp = _now()
            twins, leads = self._match_rows(ids)
            added: list[list[int]] = []
            for face_id in ids:
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) VALUES (?, ?, ?)", (face_id, int(person_id), stamp)
                )
                if cursor.rowcount:
                    added.append([face_id, int(person_id)])
            lead_ids = sorted({int(row[1]) for row in twins})
            self._run_where(
                "UPDATE face_leads SET person_id = NULL, person_distance = NULL WHERE person_id = ? AND face_id IN ({marks})", lead_ids, before=(int(person_id),)
            )
            self._note_people_edit(stale=True)
            summary = f"{len(ids)} face{'s are' if len(ids) != 1 else ' is'} not {person['name']}."
            undo_id = self._save_undo("no", summary, len(ids), {"not_added": added, "leads": leads})
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="no", faces=len(ids), face_ids=tuple(ids), person_id=int(person["id"]), person_name=str(person["name"]), summary=summary, undo_id=undo_id)

    def take_face_out(self, face_id: int) -> FacesChange:
        """One face the owner put with a person is not that person after all: it is unnamed again and never asked about them."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT pf.person_id, p.name FROM person_faces AS pf JOIN people AS p ON p.id = pf.person_id WHERE pf.face_id = ?", (int(face_id),)
            ).fetchone()
            if row is None:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="take-out")
            person_id, name = int(row[0]), str(row[1])
            stamp = _now()
            detail: dict[str, object] = {"faces": self._face_states([int(face_id)])}
            self.conn.execute("DELETE FROM person_faces WHERE face_id = ?", (int(face_id),))
            cursor = self.conn.execute("INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) VALUES (?, ?, ?)", (int(face_id), person_id, stamp))
            if cursor.rowcount:
                detail["not_added"] = [[int(face_id), person_id]]
            self.conn.execute("UPDATE people SET cover_face_id = NULL, updated_at = ? WHERE id = ? AND cover_face_id = ?", (stamp, person_id, int(face_id)))
            self._open_faces([int(face_id)])
            self._note_people_edit(stale=True)
            summary = f"1 face is not {name}."
            undo_id = self._save_undo("take-out", summary, 1, detail)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="take-out", faces=1, face_ids=(int(face_id),), person_id=person_id, person_name=name, summary=summary, undo_id=undo_id)

    def dismiss_faces(self, face_ids: Sequence[int], *, lead_id: int | None = None, limit: int | None = None) -> FacesChange:
        """Not someone to keep track of: these unnamed faces are hidden together. Nothing is deleted."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            ids = self._unnamed_among(face_ids)
            if limit is not None and len(ids) > int(limit):
                raise PeopleConflict(f"{len(ids)} faces would be dismissed, more than the {int(limit)} shown")
            if not ids:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="dismiss")
            stamp = _now()
            twins, leads = self._match_rows(ids)
            detail: dict[str, object] = {"faces": self._face_states(ids), "twins": twins, "leads": leads}
            lead = int(lead_id) if lead_id is not None and int(lead_id) in ids else ids[0]
            cursor = self.conn.execute("INSERT INTO face_dismissals (lead_id, faces, dismissed_at) VALUES (?, ?, ?)", (lead, len(ids), stamp))
            dismissal = int(cursor.lastrowid)
            detail["dismissals_created"] = [dismissal]
            self._run_where("UPDATE faces SET rejected_at = ?, dismissal_id = ? WHERE id IN ({marks})", ids, before=(stamp, dismissal))
            self._close_faces(ids)
            self._note_people_edit(stale=False)
            summary = f"Dismissed {len(ids)} face{'s' if len(ids) != 1 else ''}."
            undo_id = self._save_undo("dismiss", summary, len(ids), detail)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="dismiss", faces=len(ids), face_ids=tuple(ids), summary=summary, undo_id=undo_id, dismissal_id=dismissal)

    def restore_dismissal(self, dismissal_id: int) -> FacesChange:
        """Bring back: the faces dismissed together are unnamed again, as the unit they were."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT id, lead_id, faces, dismissed_at FROM face_dismissals WHERE id = ?", (int(dismissal_id),)).fetchone()
            if row is None:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="bring-back")
            ids = [int(r[0]) for r in self.conn.execute("SELECT id FROM faces WHERE dismissal_id = ? ORDER BY id", (int(dismissal_id),))]
            detail: dict[str, object] = {
                "faces": self._face_states(ids),
                "dismissals_deleted": [[int(row["id"]), int(row["lead_id"]), int(row["faces"]), str(row["dismissed_at"])]],
            }
            self.conn.execute("UPDATE faces SET rejected_at = NULL, dismissal_id = NULL WHERE dismissal_id = ?", (int(dismissal_id),))
            self.conn.execute("DELETE FROM face_dismissals WHERE id = ?", (int(dismissal_id),))
            self._open_faces(ids, lead_id=int(row["lead_id"]))
            self._note_people_edit(stale=True)
            summary = f"Brought back {len(ids)} face{'s' if len(ids) != 1 else ''}."
            undo_id = self._save_undo("bring-back", summary, len(ids), detail)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="bring-back", faces=len(ids), face_ids=tuple(ids), summary=summary, undo_id=undo_id)

    def rename_person(self, person_id: int, name: str) -> FacesChange:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT id, name FROM people WHERE id = ?", (int(person_id),)).fetchone()
            if row is None:
                raise PeopleConflict(f"no person {person_id}")
            taken = self.conn.execute("SELECT id FROM people WHERE name = ? AND id <> ?", (name, int(person_id))).fetchone()
            if taken is not None:
                raise PeopleConflict(f"{name!r} is already someone you named")
            before = row["name"]
            self.conn.execute("UPDATE people SET name = ?, state = ?, updated_at = ? WHERE id = ?", (name, PERSON_APPROVED, _now(), int(person_id)))
            self._note_people_edit(stale=False)
            summary = f"Renamed {before} to {name}."
            undo_id = self._save_undo("rename", summary, 0, {"people_renamed": [[int(person_id), before]]})
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="rename", person_id=int(person_id), person_name=name, summary=summary, undo_id=undo_id)

    def unname_person(self, person_id: int, *, limit: int | None = None) -> FacesChange:
        """Remove the name: the person goes and every face of theirs is unnamed again. Nothing is deleted."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT id, name, state, created_at, updated_at, cover_face_id FROM people WHERE id = ?", (int(person_id),)).fetchone()
            if row is None:
                raise PeopleConflict(f"no person {person_id}")
            ids = [int(r[0]) for r in self.conn.execute("SELECT face_id FROM person_faces WHERE person_id = ? ORDER BY face_id", (int(person_id),))]
            if limit is not None and len(ids) > int(limit):
                raise PeopleConflict(f"{len(ids)} faces would lose the name, more than the {int(limit)} shown")
            nots = [[int(r[0]), int(r[1]), str(r[2])] for r in self.conn.execute("SELECT face_id, person_id, set_at FROM face_not_person WHERE person_id = ?", (int(person_id),))]
            detail: dict[str, object] = {
                "faces": self._face_states(ids),
                "people_deleted": [[int(row["id"]), row["name"], str(row["state"]), str(row["created_at"]), str(row["updated_at"]), row["cover_face_id"]]],
                "not_removed": nots,
            }
            self.conn.execute("DELETE FROM person_faces WHERE person_id = ?", (int(person_id),))
            self.conn.execute("DELETE FROM face_not_person WHERE person_id = ?", (int(person_id),))
            self.conn.execute("DELETE FROM people WHERE id = ?", (int(person_id),))
            self.conn.execute("UPDATE face_leads SET person_id = NULL, person_distance = NULL WHERE person_id = ?", (int(person_id),))
            self._open_faces(ids)
            self._note_people_edit(stale=True)
            summary = f"Removed the name {row['name']} from {len(ids)} face{'s' if len(ids) != 1 else ''}."
            undo_id = self._save_undo("unname", summary, len(ids), detail)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="unname", faces=len(ids), face_ids=tuple(ids), person_id=int(person_id), person_name=str(row["name"]), summary=summary, undo_id=undo_id)

    def remove_face_data(self, person_id: int | None, *, erase_after: str, limit: int | None = None) -> FacesChange:
        """Set face data aside for good unless it is brought back: one person's, or (None) everything.

        The faces leave `faces` for `removed_faces` and the rows around
        them (the person, the links, the Nos, the dismissals) are kept in
        the removal's own record, so nothing else in PhotoFlow sees them
        any more: not People, not Photos, not the search. The crops stay
        on disk until the removal is erased (`erase_removal`), on or after
        `erase_after`. With `limit` the whole removal is refused when it
        would take more faces than that.
        """
        columns = _FACE_COLUMNS
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            stamp = _now()
            if person_id is None:
                scope, name = REMOVAL_ALL, None
                ids = [int(r[0]) for r in self.conn.execute("SELECT id FROM faces ORDER BY id")]
                people = self.conn.execute("SELECT id, name, state, created_at, updated_at, cover_face_id FROM people ORDER BY id").fetchall()
                links = self.conn.execute("SELECT face_id, person_id, state, set_at FROM person_faces ORDER BY face_id").fetchall()
                nots = self.conn.execute("SELECT face_id, person_id, set_at FROM face_not_person").fetchall()
                dismissals = self.conn.execute("SELECT id, lead_id, faces, dismissed_at FROM face_dismissals ORDER BY id").fetchall()
            else:
                row = self.conn.execute("SELECT id, name FROM people WHERE id = ?", (int(person_id),)).fetchone()
                if row is None:
                    raise PeopleConflict(f"no person {person_id}")
                scope, name = REMOVAL_PERSON, row["name"]
                ids = [int(r[0]) for r in self.conn.execute("SELECT face_id FROM person_faces WHERE person_id = ? ORDER BY face_id", (int(person_id),))]
                people = self.conn.execute("SELECT id, name, state, created_at, updated_at, cover_face_id FROM people WHERE id = ?", (int(person_id),)).fetchall()
                links = self.conn.execute("SELECT face_id, person_id, state, set_at FROM person_faces WHERE person_id = ? ORDER BY face_id", (int(person_id),)).fetchall()
                nots = list(self.conn.execute("SELECT face_id, person_id, set_at FROM face_not_person WHERE person_id = ?", (int(person_id),)).fetchall())
                seen = {(int(r[0]), int(r[1])) for r in nots}
                for r in self._ids_where("SELECT face_id, person_id, set_at FROM face_not_person WHERE face_id IN ({marks})", ids):
                    if (int(r[0]), int(r[1])) not in seen:
                        nots.append(r)
                dismissals = []
            if limit is not None and len(ids) > int(limit):
                raise PeopleConflict(f"{len(ids)} faces would be removed, more than the {int(limit)} shown")
            if person_id is None:
                photos = int(self.conn.execute("SELECT COUNT(DISTINCT file_id) FROM faces").fetchone()[0])
            else:
                photos = int(
                    self.conn.execute(
                        "SELECT COUNT(DISTINCT f.file_id) FROM person_faces AS pf JOIN faces AS f ON f.id = pf.face_id WHERE pf.person_id = ?", (int(person_id),)
                    ).fetchone()[0]
                )
            detail = {
                "people": [[int(r[0]), r[1], str(r[2]), str(r[3]), str(r[4]), r[5]] for r in people],
                "links": [[int(r[0]), int(r[1]), str(r[2]), str(r[3])] for r in links],
                "nots": [[int(r[0]), int(r[1]), str(r[2])] for r in nots],
                "dismissals": [[int(r[0]), int(r[1]), int(r[2]), str(r[3])] for r in dismissals],
            }
            cursor = self.conn.execute(
                "INSERT INTO face_removals (scope, name, faces, photos, removed_at, erase_after, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope, name, len(ids), photos, stamp, erase_after, json.dumps(detail, separators=(",", ":"))),
            )
            removal = int(cursor.lastrowid)
            if person_id is None:
                self.conn.execute(f"INSERT INTO removed_faces (removal_id, {columns}) SELECT ?, {columns} FROM faces", (removal,))
                for table in ("faces", "person_faces", "people", "face_not_person", "face_dismissals", "face_twins", "face_leads"):
                    self.conn.execute(f"DELETE FROM {table}")
            else:
                self._run_where(f"INSERT INTO removed_faces (removal_id, {columns}) SELECT ?, {columns} FROM faces WHERE id IN ({{marks}})", ids, before=(removal,))
                self._run_where("DELETE FROM faces WHERE id IN ({marks})", ids)
                self._run_where("DELETE FROM face_not_person WHERE face_id IN ({marks})", ids)
                self.conn.execute("DELETE FROM person_faces WHERE person_id = ?", (int(person_id),))
                self.conn.execute("DELETE FROM face_not_person WHERE person_id = ?", (int(person_id),))
                self.conn.execute("DELETE FROM people WHERE id = ?", (int(person_id),))
                self.conn.execute("UPDATE face_leads SET person_id = NULL, person_distance = NULL WHERE person_id = ?", (int(person_id),))
            self._note_people_edit(stale=False)
            summary = f"Removed face data for {len(ids)} face{'s' if len(ids) != 1 else ''}."
            undo_id = self._save_undo("remove", summary, len(ids), {"removal": removal})
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(
            action="remove", faces=len(ids), face_ids=tuple(ids), person_id=int(person_id) if person_id is not None else None,
            person_name=name, summary=summary, undo_id=undo_id, removal_id=removal, photos=photos,
        )

    def _restore_removal(self, removal_id: int) -> tuple[int, str | None] | None:
        """Inside a transaction: put a removal's faces and their rows back. `(faces restored, the name)` or None when there is no such removal."""
        columns = _FACE_COLUMNS
        row = self.conn.execute("SELECT id, scope, name, detail_json FROM face_removals WHERE id = ?", (int(removal_id),)).fetchone()
        if row is None:
            return None
        detail = _json_or(row["detail_json"], {})
        # A face found again since (the same file looked at again) keeps the crop file under the same
        # key: the one found again stays, and the removed copy of it is not put back beside it.
        before = int(self.conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0])
        self.conn.execute(
            f"INSERT OR IGNORE INTO faces ({columns}) SELECT {columns} FROM removed_faces WHERE removal_id = ? "
            "AND (crop_key = '' OR crop_key NOT IN (SELECT crop_key FROM faces))",
            (int(removal_id),),
        )
        restored = int(self.conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0]) - before
        back = [int(r[0]) for r in self.conn.execute("SELECT r.id FROM removed_faces AS r JOIN faces AS f ON f.id = r.id WHERE r.removal_id = ? ORDER BY r.id", (int(removal_id),))]
        here = set(back)
        person_map: dict[int, int] = {}
        for person_id, name, state, created_at, updated_at, cover in detail.get("people", []):
            same = self.conn.execute("SELECT id FROM people WHERE name = ? ORDER BY id LIMIT 1", (name,)).fetchone() if name else None
            if same is not None:
                person_map[int(person_id)] = int(same[0])
                continue
            self.conn.execute(
                "INSERT OR IGNORE INTO people (id, name, state, created_at, updated_at, cover_face_id) VALUES (?, ?, ?, ?, ?, ?)",
                (int(person_id), name, state, created_at, updated_at, cover),
            )
            person_map[int(person_id)] = int(person_id)
        self.conn.executemany(
            "INSERT OR IGNORE INTO face_dismissals (id, lead_id, faces, dismissed_at) VALUES (?, ?, ?, ?)",
            [(int(a), int(b), int(c), str(d)) for a, b, c, d in detail.get("dismissals", [])],
        )
        self.conn.executemany(
            "INSERT OR IGNORE INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, ?, ?)",
            [(int(f), person_map[int(p)], str(s), str(t)) for f, p, s, t in detail.get("links", []) if int(f) in here and int(p) in person_map],
        )
        self.conn.executemany(
            "INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM faces WHERE id = ?)",
            [(int(f), person_map.get(int(p), int(p)), str(t), int(f)) for f, p, t in detail.get("nots", [])],
        )
        # A dismissal whose row is not there (it was brought back and dismissed again meanwhile) must not hide a face for ever.
        self.conn.execute(
            "UPDATE faces SET rejected_at = NULL, dismissal_id = NULL WHERE dismissal_id IS NOT NULL AND dismissal_id NOT IN (SELECT id FROM face_dismissals)"
        )
        self.conn.execute("DELETE FROM removed_faces WHERE removal_id = ?", (int(removal_id),))
        self.conn.execute("DELETE FROM face_removals WHERE id = ?", (int(removal_id),))
        self._open_faces(self._unnamed_among(back))
        return restored, row["name"]

    def restore_removal(self, removal_id: int) -> FacesChange:
        """Bring removed face data back as it was. The change before it can no longer be undone."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            outcome = self._restore_removal(removal_id)
            if outcome is None:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="restore")
            faces, name = outcome
            self.conn.execute("DELETE FROM people_undo")
            self._note_people_edit(stale=True)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="restore", faces=faces, person_name=name, summary=f"Brought back face data for {faces} face{'s' if faces != 1 else ''}.")

    def removal(self, removal_id: int) -> FaceRemovalRow | None:
        row = self.conn.execute("SELECT id, scope, name, faces, photos, removed_at, erase_after FROM face_removals WHERE id = ?", (int(removal_id),)).fetchone()
        return _removal_row(row) if row is not None else None

    def removals(self) -> list[FaceRemovalRow]:
        """Every removal still waiting to be erased, newest first."""
        rows = self.conn.execute("SELECT id, scope, name, faces, photos, removed_at, erase_after FROM face_removals ORDER BY id DESC").fetchall()
        return [_removal_row(row) for row in rows]

    def removal_crop_keys(self, removal_id: int, limit: int | None = None, *, shared: bool = False) -> list[str]:
        """The crop files only this removal still names: what erasing it deletes from disk.

        A crop's name comes from the file and the face's place in it, so a
        face found again after a removal has the same crop, and removing
        it again makes two removals that name one file. A crop a face in
        use names, or another removal still waiting names, is not this
        removal's to delete: the last one erased takes it. `shared` gives
        every crop the removal names instead, for showing it.
        """
        sql = "SELECT crop_key FROM removed_faces WHERE removal_id = ? AND crop_key <> '' "
        values: tuple[int, ...] = (int(removal_id),)
        if not shared:
            sql += (
                "AND crop_key NOT IN (SELECT crop_key FROM faces) "
                "AND crop_key NOT IN (SELECT crop_key FROM removed_faces WHERE removal_id <> ?) "
            )
            values += (int(removal_id),)
        sql += "ORDER BY id"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return list(dict.fromkeys(str(r[0]) for r in self.conn.execute(sql, values)))

    def removal_face_count(self, removal_id: int) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM removed_faces WHERE removal_id = ?", (int(removal_id),)).fetchone()[0])

    def erase_removal(self, removal_id: int, *, limit: int | None = None) -> FacesChange:
        """Erase a removal for good: its faces, embeddings and rows. Call after its crop files are gone.

        Erasing "everything" also drops the scan rows made before the
        removal for files that have no face now, so the next face pass
        starts over on them, as forgetting every face always did.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT id, scope, name, removed_at FROM face_removals WHERE id = ?", (int(removal_id),)).fetchone()
            if row is None:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="erase")
            faces = int(self.conn.execute("SELECT COUNT(*) FROM removed_faces WHERE removal_id = ?", (int(removal_id),)).fetchone()[0])
            if limit is not None and faces > int(limit):
                raise PeopleConflict(f"{faces} faces would be erased, more than the {int(limit)} shown")
            self.conn.execute("DELETE FROM removed_faces WHERE removal_id = ?", (int(removal_id),))
            self.conn.execute("DELETE FROM face_removals WHERE id = ?", (int(removal_id),))
            if str(row["scope"]) == REMOVAL_ALL:
                self.conn.execute(
                    "DELETE FROM face_scans WHERE scanned_at <= ? AND file_id NOT IN (SELECT DISTINCT file_id FROM faces)", (str(row["removed_at"]),)
                )
            undo = self.conn.execute("SELECT id, detail_json FROM people_undo ORDER BY id DESC LIMIT 1").fetchone()
            if undo is not None and _json_or(undo["detail_json"], {}).get("removal") == int(removal_id):
                self.conn.execute("DELETE FROM people_undo")
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="erase", faces=faces, person_name=row["name"], summary=f"Erased face data for {faces} face{'s' if faces != 1 else ''}.", removal_id=int(removal_id))

    def undo_people_change(self, *, record_id: int | None = None, limit: int | None = None) -> FacesChange:
        """Put back the last change the owner made on the People page. No faces when there is nothing to undo.

        `record_id` is the change the page showed beside its Undo and
        `limit` the number it gave. When the last change is by now another
        one (something was changed elsewhere since the page was drawn), or
        covers more faces than that, the undo is refused whole: it never
        puts back a change the owner was not looking at.
        """
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute("SELECT id, action, summary, faces, detail_json FROM people_undo ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                self.conn.execute("ROLLBACK")
                return FacesChange(action="undo")
            if record_id is not None and int(row["id"]) != int(record_id):
                raise PeopleConflict("The people were changed again since this page was drawn, so that change can no longer be undone from here")
            if limit is not None and int(row["faces"]) > int(limit):
                raise PeopleConflict(f"{int(row['faces'])} faces would be put back, more than the {int(limit)} shown")
            detail = _json_or(row["detail_json"], {})
            undone = int(row["faces"])
            if "removal" in detail:
                outcome = self._restore_removal(int(detail["removal"]))
                undone = outcome[0] if outcome is not None else 0
            else:
                self._apply_undo(detail)
            self.conn.execute("DELETE FROM people_undo")
            self._tidy_matches()
            self._note_people_edit(stale=True)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return FacesChange(action="undo", faces=undone, summary=f"Undone: {row['summary']}", undone=str(row["action"]))

    def _apply_undo(self, detail: Mapping[str, object]) -> None:
        """Inside a transaction: the inverse of one recorded change. A face that no longer exists is skipped."""
        c = self.conn
        for person_id, name, state, created_at, updated_at, cover in detail.get("people_deleted", []):
            c.execute(
                "INSERT OR IGNORE INTO people (id, name, state, created_at, updated_at, cover_face_id) VALUES (?, ?, ?, ?, ?, ?)",
                (int(person_id), name, state, created_at, updated_at, cover),
            )
        for dismissal_id, lead_id, faces, dismissed_at in detail.get("dismissals_deleted", []):
            c.execute(
                "INSERT OR IGNORE INTO face_dismissals (id, lead_id, faces, dismissed_at) VALUES (?, ?, ?, ?)",
                (int(dismissal_id), int(lead_id), int(faces), dismissed_at),
            )
        states = list(detail.get("faces", []))
        present = {int(r[0]) for r in self._ids_where("SELECT id FROM faces WHERE id IN ({marks})", [int(s[0]) for s in states])}
        people = {int(r[0]) for r in c.execute("SELECT id FROM people")}
        reopened: list[int] = []
        for face_id, person_id, link_state, set_at, rejected_at, dismissal_id in states:
            if int(face_id) not in present:
                continue
            c.execute("DELETE FROM person_faces WHERE face_id = ?", (int(face_id),))
            if person_id is not None and int(person_id) in people:
                c.execute(
                    "INSERT OR REPLACE INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, ?, ?)",
                    (int(face_id), int(person_id), link_state or FACE_LINK_APPROVED, set_at or _now()),
                )
            c.execute("UPDATE faces SET rejected_at = ?, dismissal_id = ? WHERE id = ?", (rejected_at, dismissal_id, int(face_id)))
            if (person_id is None or int(person_id) not in people) and rejected_at is None:
                reopened.append(int(face_id))
        for face_id, person_id in detail.get("not_added", []):
            c.execute("DELETE FROM face_not_person WHERE face_id = ? AND person_id = ?", (int(face_id), int(person_id)))
        for face_id, person_id, set_at in detail.get("not_removed", []):
            if int(person_id) in people:
                c.execute("INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) VALUES (?, ?, ?)", (int(face_id), int(person_id), set_at))
        for dismissal_id in detail.get("dismissals_created", []):
            c.execute("DELETE FROM face_dismissals WHERE id = ?", (int(dismissal_id),))
        for person_id, name in detail.get("people_renamed", []):
            c.execute("UPDATE people SET name = ?, updated_at = ? WHERE id = ?", (name, _now(), int(person_id)))
        for person_id in detail.get("people_created", []):
            c.execute("DELETE FROM person_faces WHERE person_id = ?", (int(person_id),))
            c.execute("DELETE FROM face_not_person WHERE person_id = ?", (int(person_id),))
            c.execute("DELETE FROM people WHERE id = ?", (int(person_id),))
        self._open_faces(reopened)
        for face_id, lead_id, distance in detail.get("twins", []):
            c.execute("INSERT OR REPLACE INTO face_twins (face_id, lead_id, distance) VALUES (?, ?, ?)", (int(face_id), int(lead_id), float(distance)))
        for face_id, faces, person_id, person_distance, *rest in detail.get("leads", []):
            c.execute(
                "INSERT OR REPLACE INTO face_leads (face_id, faces, person_id, person_distance, offer_rank) VALUES (?, ?, ?, ?, ?)",
                (int(face_id), int(faces), person_id, person_distance, rest[0] if rest else None),
            )

    def merge_named_people(self, from_id: int, into_id: int) -> int:
        """Every face of one named person joins another and the first person goes. The last change can no longer be undone."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            stamp = _now()
            cursor = self.conn.execute("UPDATE person_faces SET person_id = ?, set_at = ? WHERE person_id = ?", (int(into_id), stamp, int(from_id)))
            self.conn.execute(
                "INSERT OR IGNORE INTO face_not_person (face_id, person_id, set_at) SELECT face_id, ?, set_at FROM face_not_person WHERE person_id = ?",
                (int(into_id), int(from_id)),
            )
            self.conn.execute("DELETE FROM face_not_person WHERE person_id = ?", (int(from_id),))
            # A face that is with the person now is no longer "not them", whatever was said while they were two.
            self.conn.execute(
                "DELETE FROM face_not_person WHERE person_id = ? AND face_id IN (SELECT face_id FROM person_faces WHERE person_id = ?)",
                (int(into_id), int(into_id)),
            )
            self.conn.execute("UPDATE face_leads SET person_id = ? WHERE person_id = ?", (int(into_id), int(from_id)))
            self.conn.execute("DELETE FROM people WHERE id = ?", (int(from_id),))
            self.conn.execute("UPDATE people SET updated_at = ? WHERE id = ?", (stamp, int(into_id)))
            self.conn.execute("DELETE FROM people_undo")
            self._note_people_edit(stale=True)
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        return int(cursor.rowcount or 0)

    # -- what the People page reads -----------------------------------------

    def people_totals(self) -> PeopleTotals:
        """The page's few numbers, each from an index: nothing here walks the faces themselves."""
        c = self.conn
        faces = int(c.execute("SELECT COUNT(*) FROM faces").fetchone()[0])
        named = int(c.execute("SELECT COUNT(*) FROM person_faces").fetchone()[0])
        dismissed = int(c.execute("SELECT COUNT(*) FROM faces WHERE dismissal_id IS NOT NULL").fetchone()[0])
        people = int(c.execute("SELECT COUNT(*) FROM people").fetchone()[0])
        units, open_faces = c.execute("SELECT COUNT(*), COALESCE(SUM(faces), 0) FROM face_leads").fetchone()
        scanned = int(c.execute("SELECT COUNT(*) FROM face_scans").fetchone()[0])
        removals = int(c.execute("SELECT COUNT(*) FROM face_removals").fetchone()[0])
        return PeopleTotals(
            faces=faces, named_faces=named, dismissed_faces=dismissed, people=people, units=int(units), open_faces=int(open_faces),
            scanned_files=scanned, removals=removals,
        )

    def named_people(self) -> list[NamedPersonRow]:
        """Every person the owner named, the one with the most faces first, with the face that stands for them."""
        rows = self.conn.execute(
            """
            SELECT p.id, p.name, COUNT(pf.face_id) AS n, p.cover_face_id,
                   (SELECT MIN(x.face_id) FROM person_faces AS x WHERE x.person_id = p.id) AS first_face
            FROM people AS p LEFT JOIN person_faces AS pf ON pf.person_id = p.id
            WHERE p.name IS NOT NULL AND p.name <> ''
            GROUP BY p.id ORDER BY n DESC, p.id
            """
        ).fetchall()
        out: list[NamedPersonRow] = []
        for row in rows:
            cover = None
            for candidate in (row["cover_face_id"], row["first_face"]):
                if candidate is None:
                    continue
                found = self.conn.execute(
                    "SELECT f.id, f.file_id, f.crop_key FROM faces AS f JOIN person_faces AS pf ON pf.face_id = f.id WHERE f.id = ? AND pf.person_id = ?",
                    (int(candidate), int(row["id"])),
                ).fetchone()
                if found is not None:
                    cover = FaceCardRow(face_id=int(found[0]), file_id=int(found[1]), crop_key=str(found[2]))
                    break
            out.append(NamedPersonRow(id=int(row["id"]), name=str(row["name"]), faces=int(row["n"] or 0), cover=cover))
        return out

    def _lead_rows(self, where: str, params: Sequence[object], order: str, limit: int, offset: int = 0) -> list[FaceLeadRow]:
        rows = self.conn.execute(
            f"SELECT l.face_id, l.faces, l.person_id, l.person_distance, f.file_id, f.crop_key FROM face_leads AS l "
            f"JOIN faces AS f ON f.id = l.face_id {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, int(limit), int(offset)),
        ).fetchall()
        return [
            FaceLeadRow(
                face_id=int(r[0]), faces=int(r[1]), person_id=int(r[2]) if r[2] is not None else None,
                person_distance=float(r[3]) if r[3] is not None else None, file_id=int(r[4]), crop_key=str(r[5]),
            )
            for r in rows
        ]

    def who_leads(self, limit: int, *, questions_out: bool, offset: int = 0) -> list[FaceLeadRow]:
        """The faces to offer under "Who is this?", in the order the matching set. With `questions_out`, without the ones being asked about.

        A unit made since the last matching has no place in that order
        yet. Faces the owner just brought back together come first, so
        they are there to be seen; a face standing alone (taken out of a
        person, or left when a name was removed) waits after the rest
        until the next matching places it.
        """
        where = "WHERE l.person_id IS NULL" if questions_out else ""
        order = (
            "CASE WHEN l.offer_rank IS NOT NULL THEN 1 WHEN l.faces > 1 THEN 0 ELSE 2 END, "
            "l.offer_rank, l.faces DESC, l.face_id"
        )
        return self._lead_rows(where, (), order, limit, offset)

    def who_totals(self, *, questions_out: bool) -> tuple[int, int]:
        """`(units, faces)` under "Who is this?"."""
        where = "WHERE person_id IS NULL" if questions_out else ""
        row = self.conn.execute(f"SELECT COUNT(*), COALESCE(SUM(faces), 0) FROM face_leads {where}").fetchone()
        return int(row[0]), int(row[1])

    def question_leads(self, limit: int, *, person_id: int | None = None, offset: int = 0) -> list[FaceLeadRow]:
        """The units being asked about, the biggest first and then the closest. One person's, or everyone's."""
        if person_id is not None:
            return self._lead_rows("WHERE l.person_id = ?", (int(person_id),), "l.faces DESC, l.person_distance, l.face_id", limit, offset)
        return self._lead_rows("WHERE l.person_id IS NOT NULL", (), "l.faces DESC, l.person_distance, l.face_id", limit, offset)

    def question_totals(self) -> dict[int, tuple[int, int]]:
        """Person id to `(units, faces)` waiting on a yes or a no."""
        rows = self.conn.execute("SELECT person_id, COUNT(*), COALESCE(SUM(faces), 0) FROM face_leads WHERE person_id IS NOT NULL GROUP BY person_id")
        return {int(r[0]): (int(r[1]), int(r[2])) for r in rows}

    def face_lead(self, face_id: int) -> FaceLeadRow | None:
        """The unit a face is in, by any face of it. None for a face that is named, dismissed or not matched yet."""
        row = self.conn.execute("SELECT lead_id FROM face_twins WHERE face_id = ?", (int(face_id),)).fetchone()
        if row is None:
            return None
        found = self._lead_rows("WHERE l.face_id = ?", (int(row[0]),), "l.face_id", 1)
        return found[0] if found else None

    def unit_faces(self, lead_id: int, *, limit: int | None = None, least_alike_first: bool = True) -> list[FaceCardRow]:
        """The faces of one unit. The lead is first; the rest least alike first (or most alike first)."""
        order = "(t.face_id <> t.lead_id), t.distance DESC, t.face_id" if least_alike_first else "(t.face_id <> t.lead_id), t.distance, t.face_id"
        sql = f"SELECT f.id, f.file_id, f.crop_key, t.distance FROM face_twins AS t JOIN faces AS f ON f.id = t.face_id WHERE t.lead_id = ? ORDER BY {order}"
        params: tuple[object, ...] = (int(lead_id),)
        if limit is not None:
            sql += " LIMIT ?"
            params = (int(lead_id), int(limit))
        return [FaceCardRow(face_id=int(r[0]), file_id=int(r[1]), crop_key=str(r[2]), distance=float(r[3])) for r in self.conn.execute(sql, params)]

    def unit_face_ids(self, lead_id: int) -> list[int]:
        return [int(r[0]) for r in self.conn.execute("SELECT face_id FROM face_twins WHERE lead_id = ? ORDER BY face_id", (int(lead_id),))]

    def dismissals(self) -> list[FaceDismissalRow]:
        """Every dismissal with the face that stands for it and how many faces it still holds, newest first."""
        rows = self.conn.execute(
            """
            SELECT d.id, d.lead_id, d.dismissed_at,
                   (SELECT COUNT(*) FROM faces AS f WHERE f.dismissal_id = d.id) AS n,
                   COALESCE((SELECT f.id FROM faces AS f WHERE f.id = d.lead_id AND f.dismissal_id = d.id),
                            (SELECT MIN(f.id) FROM faces AS f WHERE f.dismissal_id = d.id)) AS shown
            FROM face_dismissals AS d ORDER BY d.id DESC
            """
        ).fetchall()
        out: list[FaceDismissalRow] = []
        for row in rows:
            if not row["n"] or row["shown"] is None:
                continue
            face = self.conn.execute("SELECT id, file_id, crop_key FROM faces WHERE id = ?", (int(row["shown"]),)).fetchone()
            out.append(
                FaceDismissalRow(
                    id=int(row["id"]), faces=int(row["n"]), dismissed_at=str(row["dismissed_at"]),
                    face=FaceCardRow(face_id=int(face[0]), file_id=int(face[1]), crop_key=str(face[2])),
                )
            )
        return out

    def person_face_cards(self, person_id: int, *, limit: int, offset: int = 0) -> list[FaceCardRow]:
        rows = self.conn.execute(
            "SELECT f.id, f.file_id, f.crop_key FROM person_faces AS pf JOIN faces AS f ON f.id = pf.face_id "
            "WHERE pf.person_id = ? ORDER BY f.id DESC LIMIT ? OFFSET ?",
            (int(person_id), int(limit), int(offset)),
        ).fetchall()
        return [FaceCardRow(face_id=int(r[0]), file_id=int(r[1]), crop_key=str(r[2])) for r in rows]

    def person_photo_count(self, person_id: int) -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(DISTINCT f.file_id) FROM person_faces AS pf JOIN faces AS f ON f.id = pf.face_id WHERE pf.person_id = ?", (int(person_id),)
            ).fetchone()[0]
        )

    def person_photos(self, person_id: int, *, limit: int) -> list[PersonPhotoRow]:
        """The photos a named person is in, newest first by the date the Photos page shows, undated last."""
        rows = self.conn.execute(
            """
            SELECT files.id, files.sha256, files.dest_path,
                   COALESCE(d.chosen,
                     (SELECT p.chosen FROM placements AS p
                      WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                      ORDER BY p.id DESC LIMIT 1)) AS chosen
            FROM files LEFT JOIN dates AS d ON d.file_id = files.id AND d.sha256 = files.sha256
            WHERE files.id IN (SELECT DISTINCT f.file_id FROM person_faces AS pf JOIN faces AS f ON f.id = pf.face_id WHERE pf.person_id = ?)
              AND NOT EXISTS (SELECT 1 FROM library_removed AS lr WHERE lr.file_id = files.id)
            ORDER BY (chosen IS NULL), chosen DESC, files.id DESC LIMIT ?
            """,
            (PLACEMENT_DONE, int(person_id), int(limit)),
        ).fetchall()
        return [
            PersonPhotoRow(file_id=int(r[0]), sha256=str(r[1]), path=str(r[2] or ""), chosen=str(r[3]) if r[3] is not None else None)
            for r in rows
        ]

    def file_months(self, file_ids: Sequence[int]) -> dict[int, str]:
        """File id to the `YYYY-MM` of the date the Photos page shows for it. A file with no date is left out."""
        rows = self._ids_where(
            """
            SELECT files.id,
                   COALESCE(d.chosen,
                     (SELECT p.chosen FROM placements AS p
                      WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                      ORDER BY p.id DESC LIMIT 1)) AS chosen
            FROM files LEFT JOIN dates AS d ON d.file_id = files.id AND d.sha256 = files.sha256
            WHERE files.id IN ({marks})
            """,
            sorted(set(int(value) for value in file_ids)),
            before=(PLACEMENT_DONE,),
        )
        return {int(r[0]): str(r[1])[:7] for r in rows if r[1]}

    def book_year_dates(self) -> list[tuple[int, str | None]]:
        """`(files.id, chosen date or None)` for every recorded file, None for one no book year holds (slice 16).

        The owner's correction wins outright: a current decision with
        source `owner` is the date, whatever the journal says (a correction
        within one month moves nothing and writes no placement row, so the
        placement's date would be the one the owner overruled). Else the
        date the file sits under when it is in the library (the newest
        finished move to its path: the pass's answer or the owner's answer
        to a hold); else the owner's answer to a resolved hold waiting for
        `place`; else the current decision's. A file with no such date, a
        file held in Needs Review (an unresolved hold made from its
        current bytes, and not placed) and a file set aside by a
        consolidation are left out: none is in any book year until it has
        a date the owner would put a book under.
        """
        rows = self.conn.execute(
            """
            SELECT files.id,
                   (SELECT p.chosen FROM placements AS p
                    WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                      AND p.reason <> ?
                    ORDER BY p.id DESC LIMIT 1) AS placed_chosen,
                   nr.resolved_date AS answered,
                   d.chosen AS decided,
                   (d.source = ?) AS corrected,
                   (nr.file_id IS NOT NULL AND nr.resolved_date IS NULL) AS held,
                   EXISTS (
                     SELECT 1 FROM placements AS p
                     WHERE p.file_id = files.id AND p.state = ? AND p.dest_path = files.dest_path
                       AND p.reason = ?
                   ) AS set_aside
            FROM files
            LEFT JOIN dates AS d ON d.file_id = files.id AND d.sha256 = files.sha256
            LEFT JOIN needs_review AS nr ON nr.file_id = files.id AND nr.sha256 = files.sha256
            ORDER BY files.id
            """,
            (PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE, DATE_SOURCE_OWNER, PLACEMENT_DONE, PLACEMENT_REASON_SET_ASIDE),
        ).fetchall()
        out: list[tuple[int, str | None]] = []
        for row in rows:
            file_id = int(row["id"])
            placed_chosen = row["placed_chosen"]
            if bool(row["set_aside"]):
                out.append((file_id, None))
            elif bool(row["corrected"]) and row["decided"] is not None:
                out.append((file_id, str(row["decided"])))
            elif placed_chosen is not None:
                out.append((file_id, str(placed_chosen)))
            elif bool(row["held"]):
                out.append((file_id, None))
            else:
                chosen = row["answered"] if row["answered"] is not None else row["decided"]
                out.append((file_id, str(chosen) if chosen is not None else None))
        return out

    # -- the semantic index (slice 19) ---------------------------------------

    def ai_captions(self) -> dict[int, AiCaptionRow]:
        """Every caption row by file id, stale ones included (the pass tells them by hash)."""
        rows = self.conn.execute("SELECT * FROM ai_captions ORDER BY file_id").fetchall()
        return {int(row["file_id"]): _ai_caption_row(row) for row in rows}

    def ai_caption(self, file_id: int) -> AiCaptionRow | None:
        row = self.conn.execute("SELECT * FROM ai_captions WHERE file_id = ?", (file_id,)).fetchone()
        return _ai_caption_row(row) if row is not None else None

    def current_captions(self) -> dict[int, str]:
        """`files.id` to caption for every file whose caption was made from its current bytes: what the search reads."""
        rows = self.conn.execute(
            "SELECT c.file_id, c.caption FROM ai_captions AS c JOIN files ON files.id = c.file_id AND files.sha256 = c.sha256"
        ).fetchall()
        return {int(file_id): str(caption) for file_id, caption in rows}

    def record_ai_caption(
        self, file_id: int, *, sha256: str, caption: str, provider: str, provider_type: str, model: str, version: str, accepted: bool = False
    ) -> None:
        """Insert or replace one file's caption. `accepted` (slice 21) marks the owner's choice from a comparison."""
        self.conn.execute(
            "INSERT OR REPLACE INTO ai_captions (file_id, sha256, caption, provider, provider_type, model, version, created_at, accepted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (file_id, sha256, caption, provider, provider_type, model, version, _now(), 1 if accepted else 0),
        )

    def ai_embeddings(self) -> dict[int, AiEmbeddingRow]:
        """Every embedding row by file id, vectors included."""
        rows = self.conn.execute("SELECT * FROM ai_embeddings ORDER BY file_id").fetchall()
        return {int(row["file_id"]): _ai_embedding_row(row) for row in rows}

    def ai_embedding(self, file_id: int) -> AiEmbeddingRow | None:
        row = self.conn.execute("SELECT * FROM ai_embeddings WHERE file_id = ?", (file_id,)).fetchone()
        return _ai_embedding_row(row) if row is not None else None

    def current_embeddings(self, model: str | None = None) -> list[AiEmbeddingRow]:
        """The embedding rows made from each file's current bytes, by `model` when given: what the search ranks over."""
        where = "AND e.model = ?" if model is not None else ""
        params: tuple[object, ...] = (model,) if model is not None else ()
        rows = self.conn.execute(
            f"SELECT e.* FROM ai_embeddings AS e JOIN files ON files.id = e.file_id AND files.sha256 = e.sha256 {where} "
            "ORDER BY e.file_id",
            params,
        ).fetchall()
        return [_ai_embedding_row(row) for row in rows]

    def record_ai_embeddings(self, rows: Iterable[tuple[int, str, str, bytes, int, str, str, str, str]]) -> None:
        """Insert or replace embeddings in one transaction.

        Each row is `(file_id, sha256, text, vector, dims, provider,
        provider_type, model, version)`.
        """
        stamp = _now()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.executemany(
                "INSERT OR REPLACE INTO ai_embeddings (file_id, sha256, text, vector, dims, provider, provider_type, model, version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(*row, stamp) for row in rows],
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def forget_ai_index(self) -> tuple[int, int]:
        """Delete every caption and every embedding, in one transaction. `(captions, embeddings)` deleted."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            captions = self.conn.execute("DELETE FROM ai_captions").rowcount
            embeddings = self.conn.execute("DELETE FROM ai_embeddings").rowcount
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(captions or 0), int(embeddings or 0)

    def drop_stale_ai_index(self) -> tuple[int, int]:
        """Delete caption and embedding rows whose file is gone from `files`. `(captions, embeddings)` deleted."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            captions = self.conn.execute("DELETE FROM ai_captions WHERE file_id NOT IN (SELECT id FROM files)").rowcount
            embeddings = self.conn.execute("DELETE FROM ai_embeddings WHERE file_id NOT IN (SELECT id FROM files)").rowcount
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(captions or 0), int(embeddings or 0)

    def ai_index_counts(self) -> AiIndexCounts:
        """How many files have a current caption and a current embedding, and which profile and model made them."""
        files = int(self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        captioned = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM ai_captions AS c JOIN files ON files.id = c.file_id AND files.sha256 = c.sha256"
            ).fetchone()[0]
        )
        embedded = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM ai_embeddings AS e JOIN files ON files.id = e.file_id AND files.sha256 = e.sha256"
            ).fetchone()[0]
        )
        caption_models = tuple(
            (str(provider), str(model))
            for provider, model in self.conn.execute(
                "SELECT provider, model FROM ai_captions GROUP BY provider, model ORDER BY COUNT(*) DESC, provider, model"
            ).fetchall()
        )
        embedding_models = tuple(
            (str(provider), str(model))
            for provider, model in self.conn.execute(
                "SELECT provider, model FROM ai_embeddings GROUP BY provider, model ORDER BY COUNT(*) DESC, provider, model"
            ).fetchall()
        )
        return AiIndexCounts(files, captioned, embedded, caption_models, embedding_models)

    # -- suggestions and tags (slice 20) ---------------------------------------

    def ai_suggestions(
        self, *, kind: str | None = None, state: str | None = None, limit: int | None = None, before_id: int | None = None
    ) -> list[AiSuggestionRow]:
        """Every suggestion, by `kind` and `state` when given, newest first, members included.

        `limit` keeps the newest that many and `before_id` starts below
        that id, so a page can read one screenful and then the next
        (the ids only go down, so a row decided in between moves nothing).
        Only the rows returned have their members read.

        A limited read never sorts the table. With one of the two filters
        given it reads the newest `limit` of each state and kind it could
        be, each straight off the `(state, kind, id)` index, and keeps the
        newest `limit` of those; with both or neither the index or the
        table is already in id order.
        """
        if limit is None:
            clauses, params = _suggestion_filter(kind, state)
            if before_id is not None:
                clauses.append("id < ?")
                params.append(int(before_id))
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = self.conn.execute(f"SELECT * FROM ai_suggestions {where} ORDER BY id DESC", params).fetchall()
        else:
            limit = max(0, int(limit))
            below, below_params = ("AND id < ?", [int(before_id)]) if before_id is not None else ("", [])
            if kind is None and state is None:
                rows = self.conn.execute(
                    f"SELECT * FROM ai_suggestions WHERE 1 {below} ORDER BY id DESC LIMIT ?", [*below_params, limit]
                ).fetchall()
            else:
                rows = []
                for one_state in (state,) if state is not None else SUGGESTION_STATES:
                    for one_kind in (kind,) if kind is not None else SUGGESTION_KINDS:
                        rows.extend(
                            self.conn.execute(
                                f"SELECT * FROM ai_suggestions WHERE state = ? AND kind = ? {below} ORDER BY id DESC LIMIT ?",
                                [one_state, one_kind, *below_params, limit],
                            ).fetchall()
                        )
                rows.sort(key=lambda row: int(row["id"]), reverse=True)
                del rows[limit:]
        members = self._suggestion_members({int(row["id"]) for row in rows})
        return [_ai_suggestion_row(row, members.get(int(row["id"]), ())) for row in rows]

    def ai_suggestion_total(self, *, kind: str | None = None, state: str | None = None) -> int:
        """How many suggestions there are of `kind` and `state` (either may be None for every one). One count, no rows read."""
        clauses, params = _suggestion_filter(kind, state)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return int(self.conn.execute(f"SELECT COUNT(*) FROM ai_suggestions {where}", params).fetchone()[0])

    def ai_suggestion_refs(self, *, kind: str | None = None, state: str | None = None) -> list[tuple[int, str, bool]]:
        """`(id, kind, named)` of every suggestion of `kind` and `state`, in no order: ids only, for an answer over many.

        No evidence or members are read and nothing is sorted, so naming
        fifty thousand suggestions costs three small values each.
        """
        clauses, params = _suggestion_filter(kind, state)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(f"SELECT id, kind, text <> '' FROM ai_suggestions {where}", params).fetchall()
        return [(int(row[0]), str(row[1]), bool(row[2])) for row in rows]

    def ai_suggestion(self, suggestion_id: int) -> AiSuggestionRow | None:
        row = self.conn.execute("SELECT * FROM ai_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
        if row is None:
            return None
        return _ai_suggestion_row(row, self._suggestion_members({int(row["id"])}).get(int(row["id"]), ()))

    def ai_suggestion_by_key(self, key: str) -> AiSuggestionRow | None:
        row = self.conn.execute("SELECT * FROM ai_suggestions WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        return _ai_suggestion_row(row, self._suggestion_members({int(row["id"])}).get(int(row["id"]), ()))

    def _suggestion_members(self, ids: set[int]) -> dict[int, tuple[int, ...]]:
        if not ids:
            return {}
        out: dict[int, list[int]] = {}
        wanted = sorted(ids)
        # SQLite takes 999 parameters at least; the listing asks for many ids at once.
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            rows = self.conn.execute(
                f"SELECT suggestion_id, file_id FROM ai_suggestion_members WHERE suggestion_id IN ({', '.join('?' for _ in chunk)}) "
                "ORDER BY suggestion_id, file_id",
                chunk,
            ).fetchall()
            for suggestion_id, file_id in rows:
                out.setdefault(int(suggestion_id), []).append(int(file_id))
        return {k: tuple(v) for k, v in out.items()}

    def record_ai_suggestion(
        self,
        *,
        kind: str,
        key: str,
        text: str,
        file_id: int | None = None,
        members: Iterable[int] = (),
        confidence: float | None = None,
        provider: str = "",
        provider_type: str = "",
        model: str = "",
        version: str = "",
        evidence: Mapping[str, object] | None = None,
    ) -> AiSuggestionRow:
        """Insert a suggestion, or replace the text, provenance, evidence and members of the `suggested` row with this key.

        A row of this key the owner already accepted or declined is left
        exactly as it is and returned, so a decision is never overwritten.
        """
        if kind not in SUGGESTION_KINDS:
            raise ValueError(f"{kind!r} is not a suggestion kind; use one of {', '.join(SUGGESTION_KINDS)}")
        payload = json.dumps(dict(evidence or {}), sort_keys=True)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.conn.execute("SELECT id, state FROM ai_suggestions WHERE key = ?", (key,)).fetchone()
            if existing is not None and str(existing["state"]) != SUGGESTION_SUGGESTED:
                self.conn.execute("COMMIT")
                row = self.ai_suggestion(int(existing["id"]))
                assert row is not None
                return row
            if existing is None:
                cursor = self.conn.execute(
                    "INSERT INTO ai_suggestions (kind, key, file_id, text, confidence, provider, provider_type, model, version, "
                    "created_at, state, evidence_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (kind, key, file_id, text, confidence, provider, provider_type, model, version, _now(), SUGGESTION_SUGGESTED, payload),
                )
                suggestion_id = int(cursor.lastrowid)
            else:
                suggestion_id = int(existing["id"])
                self.conn.execute(
                    "UPDATE ai_suggestions SET kind = ?, file_id = ?, text = ?, confidence = ?, provider = ?, provider_type = ?, "
                    "model = ?, version = ?, created_at = ?, evidence_json = ? WHERE id = ?",
                    (kind, file_id, text, confidence, provider, provider_type, model, version, _now(), payload, suggestion_id),
                )
                self.conn.execute("DELETE FROM ai_suggestion_members WHERE suggestion_id = ?", (suggestion_id,))
            self.conn.executemany(
                "INSERT OR IGNORE INTO ai_suggestion_members (suggestion_id, file_id) VALUES (?, ?)",
                [(suggestion_id, int(member)) for member in members],
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        row = self.ai_suggestion(suggestion_id)
        assert row is not None
        return row

    def decide_ai_suggestion(self, suggestion_id: int, state: str, *, applied_album_id: int | None = None) -> AiSuggestionRow | None:
        """Record the owner's answer on one suggestion; None when there is no such row."""
        if state not in (SUGGESTION_ACCEPTED, SUGGESTION_DECLINED):
            raise ValueError(f"{state!r} is not a decision; use {SUGGESTION_ACCEPTED} or {SUGGESTION_DECLINED}")
        self.conn.execute(
            "UPDATE ai_suggestions SET state = ?, decided_at = ?, applied_album_id = COALESCE(?, applied_album_id) WHERE id = ?",
            (state, _now(), applied_album_id, suggestion_id),
        )
        return self.ai_suggestion(suggestion_id)

    def rename_ai_suggestion(self, suggestion_id: int, text: str) -> AiSuggestionRow | None:
        """The name the owner typed for an unnamed event candidate, kept with the row he accepted."""
        self.conn.execute("UPDATE ai_suggestions SET text = ? WHERE id = ?", (text, suggestion_id))
        return self.ai_suggestion(suggestion_id)

    def delete_ai_suggestions(self, states: Iterable[str], *, provider: str | None = None, model: str | None = None) -> int:
        """Delete the suggestions in these states (and their member rows), by provider and model when given. Returns how many.

        Accepted rows are never deleted here whatever `states` says: the
        record of what was applied, and the album it became, stays.
        """
        wanted = [state for state in states if state != SUGGESTION_ACCEPTED]
        if not wanted:
            return 0
        clauses = [f"state IN ({', '.join('?' for _ in wanted)})"]
        params: list[object] = list(wanted)
        if provider is not None:
            clauses.append("provider = ?")
            params.append(provider)
        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        where = " AND ".join(clauses)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                f"DELETE FROM ai_suggestion_members WHERE suggestion_id IN (SELECT id FROM ai_suggestions WHERE {where})", params
            )
            deleted = self.conn.execute(f"DELETE FROM ai_suggestions WHERE {where}", params).rowcount
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(deleted or 0)

    def delete_ai_suggestion(self, suggestion_id: int) -> bool:
        """Delete one open suggestion and its member rows (a candidate whose burst no longer exists). A decided row is kept."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "DELETE FROM ai_suggestion_members WHERE suggestion_id = ? AND suggestion_id IN "
                "(SELECT id FROM ai_suggestions WHERE id = ? AND state = ?)",
                (suggestion_id, suggestion_id, SUGGESTION_SUGGESTED),
            )
            deleted = self.conn.execute("DELETE FROM ai_suggestions WHERE id = ? AND state = ?", (suggestion_id, SUGGESTION_SUGGESTED)).rowcount
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return bool(deleted)

    def ai_suggestion_counts(self) -> AiSuggestionCounts:
        """The Suggestions card's numbers: open suggestions per kind, accepted per kind, declined, and who made the open ones."""
        counts: dict[tuple[str, str], int] = {}
        for state, kind, n in self.conn.execute("SELECT state, kind, COUNT(*) FROM ai_suggestions GROUP BY state, kind").fetchall():
            counts[(str(state), str(kind))] = int(n)
        models = tuple(
            (str(provider), str(model))
            for provider, model in self.conn.execute(
                "SELECT provider, model FROM ai_suggestions WHERE state = ? AND provider <> '' "
                "GROUP BY provider, model ORDER BY COUNT(*) DESC, provider, model",
                (SUGGESTION_SUGGESTED,),
            ).fetchall()
        )
        return AiSuggestionCounts(
            events=counts.get((SUGGESTION_SUGGESTED, SUGGESTION_KIND_EVENT), 0),
            tags=counts.get((SUGGESTION_SUGGESTED, SUGGESTION_KIND_TAG), 0),
            albums=counts.get((SUGGESTION_SUGGESTED, SUGGESTION_KIND_ALBUM), 0),
            accepted_events=counts.get((SUGGESTION_ACCEPTED, SUGGESTION_KIND_EVENT), 0),
            accepted_tags=counts.get((SUGGESTION_ACCEPTED, SUGGESTION_KIND_TAG), 0),
            accepted_albums=counts.get((SUGGESTION_ACCEPTED, SUGGESTION_KIND_ALBUM), 0),
            declined=sum(n for (state, _kind), n in counts.items() if state == SUGGESTION_DECLINED),
            models=models,
        )

    def add_tag(self, file_id: int, tag: str, *, suggestion_id: int | None = None) -> bool:
        """Put one tag on one file. False when it already carried it (nothing written)."""
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO tags (file_id, tag, created_at, suggestion_id) VALUES (?, ?, ?, ?)",
            (file_id, tag, _now(), suggestion_id),
        )
        return bool(cursor.rowcount)

    def apply_generated_tag(self, suggestion_id: int) -> bool:
        """Apply an open generated word and its decision in one transaction."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT file_id, text FROM ai_suggestions WHERE id = ? AND kind = 'tag' AND state = 'suggested'",
                (suggestion_id,),
            ).fetchone()
            if row is None or row["file_id"] is None or not row["text"]:
                self.conn.execute("COMMIT")
                return False
            self.add_tag(int(row["file_id"]), str(row["text"]), suggestion_id=suggestion_id)
            self.conn.execute(
                "UPDATE ai_suggestions SET state = 'accepted', decided_at = ? WHERE id = ?",
                (_now(), suggestion_id),
            )
            self.conn.execute("COMMIT")
            return True
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def remove_tag(self, file_id: int, tag: str) -> bool:
        cursor = self.conn.execute("DELETE FROM tags WHERE file_id = ? AND tag = ?", (file_id, tag))
        return bool(cursor.rowcount)

    def tags_of_file(self, file_id: int) -> tuple[str, ...]:
        rows = self.conn.execute("SELECT tag FROM tags WHERE file_id = ? ORDER BY tag", (file_id,)).fetchall()
        return tuple(str(row[0]) for row in rows)

    def file_tags(self) -> dict[int, tuple[str, ...]]:
        """`files.id` to its tags, for the search and the index."""
        out: dict[int, list[str]] = {}
        for file_id, tag in self.conn.execute("SELECT file_id, tag FROM tags ORDER BY file_id, tag").fetchall():
            out.setdefault(int(file_id), []).append(str(tag))
        return {file_id: tuple(tags) for file_id, tags in out.items()}

    def tag_counts(self) -> list[tuple[str, int]]:
        """Every tag with how many files carry it, most used first: the Browser's tag filter choices."""
        rows = self.conn.execute("SELECT tag, COUNT(*) AS n FROM tags GROUP BY tag ORDER BY n DESC, tag").fetchall()
        return [(str(row["tag"]), int(row["n"])) for row in rows]

    # -- people names, when the people tables exist (slice 18, read by slice 19) --

    # -- the model comparisons (slice 21) -----------------------------------

    def start_comparison(self, *, task: str, settings: Mapping[str, object], profiles: Sequence[str], targets: Sequence[int]) -> ComparisonRow:
        """Open one comparison run row; the results are recorded against its id as they come."""
        cursor = self.conn.execute(
            "INSERT INTO comparisons (task, settings_json, profiles_json, targets_json, created_at, status) VALUES (?, ?, ?, ?, ?, ?)",
            (
                task, json.dumps(dict(settings), sort_keys=True), json.dumps([str(p) for p in profiles]),
                json.dumps([int(t) for t in targets]), _now(), "running",
            ),
        )
        row = self.comparison(int(cursor.lastrowid))
        assert row is not None
        return row

    def finish_comparison(self, run_id: int, *, status: str) -> ComparisonRow | None:
        self.conn.execute("UPDATE comparisons SET finished_at = ?, status = ? WHERE id = ?", (_now(), status, run_id))
        return self.comparison(run_id)

    def comparison(self, run_id: int) -> ComparisonRow | None:
        row = self.conn.execute("SELECT * FROM comparisons WHERE id = ?", (run_id,)).fetchone()
        return _comparison_row(row) if row is not None else None

    def comparisons(self, *, limit: int | None = None) -> list[ComparisonRow]:
        """Every comparison run, newest first."""
        sql = "SELECT * FROM comparisons ORDER BY id DESC"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return [_comparison_row(row) for row in self.conn.execute(sql).fetchall()]

    def latest_comparison(self) -> ComparisonRow | None:
        rows = self.comparisons(limit=1)
        return rows[0] if rows else None

    def record_comparison_result(
        self,
        run_id: int,
        *,
        profile: str,
        provider_type: str,
        model: str,
        version: str,
        locality: str,
        target_kind: str,
        target_id: int,
        prompt: str,
        output: str,
        ms: int,
        usage: Mapping[str, object] | None,
        confidence: Mapping[str, object] | None,
        outcome: str,
        error: str = "",
    ) -> ComparisonResultRow:
        """Insert one cell. `usage` and `confidence` are stored as JSON exactly as given, or null."""
        if target_kind not in COMPARISON_TARGET_KINDS:
            raise ValueError(f"{target_kind!r} is not a comparison target kind; use one of {', '.join(COMPARISON_TARGET_KINDS)}")
        if outcome not in RESULT_OUTCOMES:
            raise ValueError(f"{outcome!r} is not a result outcome; use one of {', '.join(RESULT_OUTCOMES)}")
        cursor = self.conn.execute(
            "INSERT INTO comparison_results (run_id, profile, provider_type, model, version, locality, target_kind, target_id, prompt, "
            "output, ms, usage_json, confidence_json, outcome, error, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, profile, provider_type, model, version, locality, target_kind, int(target_id), prompt, output, int(ms),
                json.dumps(dict(usage), sort_keys=True) if usage is not None else None,
                json.dumps(dict(confidence), sort_keys=True) if confidence is not None else None,
                outcome, error, SUGGESTION_SUGGESTED,
            ),
        )
        row = self.comparison_result(int(cursor.lastrowid))
        assert row is not None
        return row

    def comparison_result(self, result_id: int) -> ComparisonResultRow | None:
        row = self.conn.execute("SELECT * FROM comparison_results WHERE id = ?", (result_id,)).fetchone()
        return _comparison_result_row(row) if row is not None else None

    def comparison_results(self, run_id: int) -> list[ComparisonResultRow]:
        """Every cell of one run, in target order then insertion order."""
        rows = self.conn.execute(
            "SELECT * FROM comparison_results WHERE run_id = ? ORDER BY target_kind, target_id, id", (run_id,)
        ).fetchall()
        return [_comparison_result_row(row) for row in rows]

    def decide_comparison_result(self, result_id: int, state: str) -> ComparisonResultRow | None:
        """Record the owner's answer on one cell; None when there is no such row."""
        if state not in (SUGGESTION_ACCEPTED, SUGGESTION_DECLINED):
            raise ValueError(f"{state!r} is not a decision; use {SUGGESTION_ACCEPTED} or {SUGGESTION_DECLINED}")
        self.conn.execute("UPDATE comparison_results SET state = ?, decided_at = ? WHERE id = ?", (state, _now(), result_id))
        return self.comparison_result(result_id)

    def forget_comparisons(self) -> tuple[int, int]:
        """Delete every comparison run and every result, in one transaction. `(runs, results)` deleted."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            results = self.conn.execute("DELETE FROM comparison_results").rowcount
            runs = self.conn.execute("DELETE FROM comparisons").rowcount
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return int(runs or 0), int(results or 0)

    def comparison_counts(self) -> tuple[int, int]:
        """`(runs, results)` the catalog holds."""
        runs = self.conn.execute("SELECT COUNT(*) FROM comparisons").fetchone()[0]
        results = self.conn.execute("SELECT COUNT(*) FROM comparison_results").fetchone()[0]
        return int(runs or 0), int(results or 0)

    # -- the Shutterfly export (slice 22) -------------------------------------

    def export_excluded_ids(self) -> set[int]:
        """Every file the owner marked to leave out of exports."""
        return {int(row[0]) for row in self.conn.execute("SELECT file_id FROM export_exclusions")}

    def set_export_excluded(self, file_id: int, excluded: bool) -> bool:
        """Mark or clear one file's export exclusion. True when the flag changed."""
        if excluded:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO export_exclusions (file_id, marked_at) VALUES (?, ?)", (file_id, _now())
            )
        else:
            cursor = self.conn.execute("DELETE FROM export_exclusions WHERE file_id = ?", (file_id,))
        return cursor.rowcount > 0

    def start_export(self, *, selection: Mapping[str, object], options: Mapping[str, object], root: str) -> int:
        cursor = self.conn.execute(
            "INSERT INTO exports (selection_json, options_json, root, started_at) VALUES (?, ?, ?, ?)",
            (json.dumps(dict(selection), sort_keys=True), json.dumps(dict(options), sort_keys=True), root, _now()),
        )
        return int(cursor.lastrowid)

    def finish_export(self, export_id: int, *, outcome: str, counts: Mapping[str, object]) -> None:
        self.conn.execute(
            "UPDATE exports SET finished_at = ?, outcome = ?, counts_json = ? WHERE id = ?",
            (_now(), outcome, json.dumps(dict(counts), sort_keys=True), export_id),
        )

    def export(self, export_id: int) -> "ExportRow | None":
        row = self.conn.execute("SELECT * FROM exports WHERE id = ?", (export_id,)).fetchone()
        return _export_row(row) if row is not None else None

    def exports(self) -> list["ExportRow"]:
        """The generation history, newest first."""
        return [_export_row(row) for row in self.conn.execute("SELECT * FROM exports ORDER BY id DESC")]

    def record_export_file(self, row: "ExportFileRow") -> None:
        self.conn.execute(
            """
            INSERT INTO export_files (export_id, file_id, source_path, source_sha256, dest_path, dest_sha256,
                                      conversion, capture_date, came_from, outcome, written_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row.export_id, row.file_id, row.source_path, row.source_sha256, row.dest_path, row.dest_sha256,
                row.conversion, row.capture_date, row.came_from, row.outcome, row.written_at or _now(),
            ),
        )

    def export_files(self, export_id: int) -> list["ExportFileRow"]:
        rows = self.conn.execute("SELECT * FROM export_files WHERE export_id = ? ORDER BY id", (export_id,))
        return [_export_file_row(row) for row in rows]

    def exported_sources(self, dest_path: str) -> set[str]:
        """The source hashes any generation wrote to this destination path, compared without case (Windows)."""
        rows = self.conn.execute(
            "SELECT DISTINCT source_sha256 FROM export_files WHERE dest_path = ? COLLATE NOCASE", (dest_path,)
        )
        return {str(row[0]) for row in rows}

    def exported_under(self, folder_prefix: str) -> list[tuple[str, str]]:
        """`(dest_path, dest_sha256)` of every file any generation wrote under one folder (a path ending in `/`)."""
        rows = self.conn.execute(
            "SELECT DISTINCT dest_path, dest_sha256 FROM export_files WHERE substr(dest_path, 1, ?) = ? COLLATE NOCASE",
            (len(folder_prefix), folder_prefix),
        )
        return [(str(row[0]), str(row[1])) for row in rows]

    def exported_hashes(self, dest_path: str, source_sha256: str) -> set[str]:
        """The destination hashes any generation recorded for these bytes at this path.

        How a rerun knows a converted file already at its destination is
        one PhotoFlow wrote from the same source, so it can be skipped.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT dest_sha256 FROM export_files WHERE dest_path = ? AND source_sha256 = ?",
            (dest_path, source_sha256),
        )
        return {str(row[0]) for row in rows}

    def has_people_tables(self) -> bool:
        """Whether the face slice's tables are in this catalog. The search reads people only when they are."""
        return {"people", "faces", "person_faces"} <= self._tables()

    def approved_people_names(self) -> list[str]:
        """Every approved person's name, once each, for the search's parser. Empty without the people tables."""
        if not self.has_people_tables():
            return []
        rows = self.conn.execute(
            "SELECT DISTINCT name FROM people WHERE state = 'approved' AND name IS NOT NULL AND name <> '' ORDER BY name"
        ).fetchall()
        return [str(row[0]) for row in rows]

    def file_people_names(self) -> dict[int, tuple[str, ...]]:
        """`files.id` to the approved names of the approved people in it. Empty without the people tables."""
        if not self.has_people_tables():
            return {}
        rows = self.conn.execute(
            "SELECT DISTINCT f.file_id, p.name FROM faces AS f "
            "JOIN person_faces AS pf ON pf.face_id = f.id JOIN people AS p ON p.id = pf.person_id "
            "WHERE f.rejected_at IS NULL AND pf.state = 'approved' AND p.state = 'approved' "
            "AND p.name IS NOT NULL AND p.name <> '' ORDER BY f.file_id, p.name"
        ).fetchall()
        out: dict[int, list[str]] = {}
        for file_id, name in rows:
            out.setdefault(int(file_id), []).append(str(name))
        return {file_id: tuple(names) for file_id, names in out.items()}

    # ------------------------------------------------------------------
    # What the background preparation still has to do the documented contract
    # ------------------------------------------------------------------

    #: Per pass, the join that finds a file's settled row and how many
    #: parameters it takes. A file with no such row for its current bytes is
    #: pending for that pass; nothing else is recorded about "pending".
    _PENDING_JOINS = {
        "classify": (
            "LEFT JOIN classifications AS done ON done.file_id = files.id AND done.sha256 = files.sha256 AND done.rules = ?",
            1,
        ),
        "variants": ("LEFT JOIN perceptual_hashes AS done ON done.file_id = files.id AND done.sha256 = files.sha256", 0),
        "faces": (
            "LEFT JOIN face_scans AS done ON done.file_id = files.id AND done.sha256 = files.sha256 "
            "AND done.provider = ? AND done.model = ? AND done.version = ?",
            3,
        ),
    }

    @staticmethod
    def _source_filter(accounts: Sequence[str], skip_suffixes: Sequence[str] = ()) -> tuple[str, list[object]]:
        """`WHERE` text for "a file of one of these sources whose name does not end in one of these suffixes"."""
        names = list(accounts)
        text = f"files.account IN ({', '.join('?' for _ in names)})" if names else "0"
        params: list[object] = list(names)
        for suffix in sorted(skip_suffixes):
            # LIKE folds ASCII case, which is how `media_kind` reads a suffix.
            text += " AND files.dest_path NOT LIKE ? ESCAPE '\\'"
            params.append("%" + suffix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
        return text, params

    def file_count(self, accounts: Sequence[str], *, skip_suffixes: Sequence[str] = ()) -> int:
        """How many recorded files these sources have."""
        where, params = self._source_filter(accounts, skip_suffixes)
        return int(self.conn.execute(f"SELECT COUNT(*) FROM files WHERE {where}", params).fetchone()[0])

    def copies_page(self, accounts: Sequence[str], *, before_id: int | None, limit: int) -> list[CopyRecord]:
        """At most `limit` recorded files of these sources with an id below `before_id`, newest first.

        A keyset page: the caller passes the last id it got to read the
        next one, so a walk of the whole catalog never holds more than a
        page of rows.
        """
        where, params = self._source_filter(accounts)
        rows = self.conn.execute(
            "SELECT id, account, asset_id, role, dest_path, sha256, byte_size FROM files "
            f"WHERE {where} AND (? IS NULL OR files.id < ?) ORDER BY files.id DESC LIMIT ?",
            [*params, before_id, before_id, max(0, int(limit))],
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def pending_count(
        self, pass_name: str, accounts: Sequence[str], params: Sequence[object] = (), *, skip_suffixes: Sequence[str] = ()
    ) -> int:
        """How many files of these sources have no settled row of `pass_name` for their current bytes."""
        join, wanted = self._PENDING_JOINS[pass_name]
        if len(params) != wanted:
            raise ValueError(f"{pass_name} takes {wanted} parameter(s), not {len(params)}")
        where, where_params = self._source_filter(accounts, skip_suffixes)
        row = self.conn.execute(
            f"SELECT COUNT(*) FROM files {join} WHERE done.file_id IS NULL AND {where}", [*params, *where_params]
        ).fetchone()
        return int(row[0])

    def pending_page(
        self,
        pass_name: str,
        accounts: Sequence[str],
        params: Sequence[object] = (),
        *,
        before_id: int | None,
        limit: int,
        skip_suffixes: Sequence[str] = (),
    ) -> list[CopyRecord]:
        """The next page of `pending_count`'s files, newest first below `before_id`."""
        join, wanted = self._PENDING_JOINS[pass_name]
        if len(params) != wanted:
            raise ValueError(f"{pass_name} takes {wanted} parameter(s), not {len(params)}")
        where, where_params = self._source_filter(accounts, skip_suffixes)
        rows = self.conn.execute(
            "SELECT files.id, files.account, files.asset_id, files.role, files.dest_path, files.sha256, files.byte_size "
            f"FROM files {join} WHERE done.file_id IS NULL AND {where} AND (? IS NULL OR files.id < ?) "
            "ORDER BY files.id DESC LIMIT ?",
            [*params, *where_params, before_id, before_id, max(0, int(limit))],
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def verify_due_count(self, accounts: Sequence[str], *, checked_before: str) -> int:
        """How many files of these sources were never checked, or last checked before `checked_before`."""
        where, params = self._source_filter(accounts)
        row = self.conn.execute(
            "SELECT COUNT(*) FROM files LEFT JOIN verify_results AS vr ON vr.file_id = files.id "
            f"WHERE {where} AND (vr.file_id IS NULL OR vr.checked_at < ?)",
            [*params, checked_before],
        ).fetchone()
        return int(row[0])

    def verify_due_page(self, accounts: Sequence[str], *, checked_before: str, limit: int) -> list[CopyRecord]:
        """The files `verify_due_count` counts, the never checked first, then the longest unchecked."""
        where, params = self._source_filter(accounts)
        rows = self.conn.execute(
            "SELECT files.id, files.account, files.asset_id, files.role, files.dest_path, files.sha256, files.byte_size "
            "FROM files LEFT JOIN verify_results AS vr ON vr.file_id = files.id "
            f"WHERE {where} AND (vr.file_id IS NULL OR vr.checked_at < ?) "
            "ORDER BY (vr.checked_at IS NOT NULL), vr.checked_at, files.id LIMIT ?",
            [*params, checked_before, max(0, int(limit))],
        ).fetchall()
        return [_copy_record(row) for row in rows]

    def verify_findings_by(self, run_account: str) -> dict[str, dict[str, int]]:
        """Per source, how many files the runs filed under `run_account` last found missing or modified.

        The background check (a few files at a time, run rows under the
        preparation's own account) writes `verify_results` like the full
        check does. This counts what it has found since, by the file's own
        source, so Home can say so; a full check of a source replaces those
        rows with its own and the count returns to nothing.
        """
        rows = self.conn.execute(
            "SELECT files.account, vr.class, COUNT(*) FROM verify_results AS vr "
            "JOIN files ON files.id = vr.file_id AND files.sha256 = vr.sha256 "
            "JOIN runs ON runs.id = vr.run_id "
            "WHERE runs.account = ? AND vr.class IN ('missing', 'modified') GROUP BY files.account, vr.class",
            (run_account,),
        ).fetchall()
        found: dict[str, dict[str, int]] = {}
        for account, verify_class, count in rows:
            found.setdefault(str(account), {})[str(verify_class)] = int(count)
        return found

    def close_abandoned_runs(self, account: str, kinds: Iterable[str]) -> int:
        """Close runs of these kinds under `account` that never reached their end. Returns how many.

        A window that was force closed leaves its background passes' rows
        open. The next start closes them `incomplete` with the same
        `interrupted` marker the interrupt path writes, so they read as cut
        short and never as still running.
        """
        names = sorted(set(kinds))
        if not names:
            return 0
        cursor = self.conn.execute(
            f"UPDATE runs SET finished_at = ?, status = ?, counts_json = ? WHERE account = ? AND finished_at IS NULL "
            f"AND kind IN ({', '.join('?' for _ in names)})",
            [_now(), RUN_INCOMPLETE, json.dumps({"interrupted": True}), account, *names],
        )
        return int(cursor.rowcount or 0)

    def close(self) -> None:
        if self.read_only:
            # Nothing to tidy: gathering statistics is a write, and this connection makes none.
            self.conn.close()
            return
        try:
            self.conn.execute(f"PRAGMA busy_timeout={_STATISTICS_TIMEOUT_MS}")
            self.conn.execute("PRAGMA analysis_limit=1000")
            self.conn.execute("PRAGMA optimize")
        except sqlite3.Error:
            pass
        self.conn.close()

    def __enter__(self) -> "Catalog":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def _browser_albums(packed: object) -> tuple[tuple[int, str], ...]:
    """The `albums` column of `browser_rows` (slice 16): `id<RS>name` pairs joined by `<US>`, into `(id, name)` tuples."""
    if not packed:
        return ()
    out: list[tuple[int, str]] = []
    for part in str(packed).split(chr(31)):
        album_id, sep, name = part.partition(chr(30))
        if sep:
            out.append((int(album_id), name))
    return tuple(out)


def _suggestion_filter(kind: str | None, state: str | None) -> tuple[list[str], list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if state is not None:
        clauses.append("state = ?")
        params.append(state)
    return clauses, params


def _ai_suggestion_row(row: sqlite3.Row, members: tuple[int, ...]) -> AiSuggestionRow:
    try:
        evidence = json.loads(row["evidence_json"] or "{}")
    except ValueError:
        evidence = {}
    return AiSuggestionRow(
        id=int(row["id"]),
        kind=str(row["kind"]),
        key=str(row["key"]),
        file_id=int(row["file_id"]) if row["file_id"] is not None else None,
        text=str(row["text"] or ""),
        confidence=float(row["confidence"]) if row["confidence"] is not None else None,
        provider=str(row["provider"] or ""),
        provider_type=str(row["provider_type"] or ""),
        model=str(row["model"] or ""),
        version=str(row["version"] or ""),
        created_at=str(row["created_at"]),
        state=str(row["state"]),
        decided_at=str(row["decided_at"]) if row["decided_at"] is not None else None,
        evidence=evidence if isinstance(evidence, dict) else {},
        applied_album_id=int(row["applied_album_id"]) if row["applied_album_id"] is not None else None,
        members=members,
    )


def _browser_tags(packed: object) -> tuple[str, ...]:
    """The `tags` column of `browser_rows` (slice 20): tag names joined by `<US>`."""
    if not packed:
        return ()
    return tuple(part for part in str(packed).split(chr(31)) if part)


def _album_row(row: sqlite3.Row, count: int = 0) -> AlbumRow:
    return AlbumRow(
        id=int(row["id"]),
        name=str(row["name"]),
        kind=str(row["kind"]),
        created_at=str(row["created_at"]),
        note=str(row["note"] or ""),
        count=count,
    )



def _face_scan_row(row) -> FaceScanRow:
    return FaceScanRow(
        file_id=int(row["file_id"]), sha256=str(row["sha256"]), provider=str(row["provider"]), model=str(row["model"]),
        version=str(row["version"]), faces=int(row["faces"]), scanned_at=str(row["scanned_at"]),
    )


def _face_row(row) -> FaceRow:
    box = tuple(float(v) for v in json.loads(row["box_json"]))
    landmarks = tuple(tuple(float(v) for v in point) for point in json.loads(row["landmarks_json"] or "[]"))
    keys = row.keys()
    return FaceRow(
        id=int(row["id"]), file_id=int(row["file_id"]), sha256=str(row["sha256"]), provider=str(row["provider"]),
        model=str(row["model"]), version=str(row["version"]),
        box=(box[0], box[1], box[2], box[3]) if len(box) == 4 else (0.0, 0.0, 0.0, 0.0),
        landmarks=landmarks, score=float(row["score"]), crop_key=str(row["crop_key"]),
        description=str(row["description"] or ""), described_by=str(row["described_by"] or ""),
        detected_at=str(row["detected_at"]), rejected_at=row["rejected_at"],
        person_id=int(row["person_id"]) if "person_id" in keys and row["person_id"] is not None else None,
        link_state=str(row["link_state"]) if "link_state" in keys and row["link_state"] is not None else None,
        account=str(row["account"]) if "account" in keys and row["account"] is not None else "",
        path=str(row["path"]) if "path" in keys and row["path"] is not None else "",
        file_sha256=str(row["file_sha256"]) if "file_sha256" in keys and row["file_sha256"] is not None else "",
    )


def _removal_row(row) -> FaceRemovalRow:
    return FaceRemovalRow(
        id=int(row["id"]), scope=str(row["scope"]), name=row["name"], faces=int(row["faces"]), photos=int(row["photos"]),
        removed_at=str(row["removed_at"]), erase_after=str(row["erase_after"]),
    )


def _person_row(row) -> PersonRow:
    return PersonRow(
        id=int(row["id"]), name=row["name"], state=str(row["state"]), created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]), faces=int(row["n"] or 0), approved_faces=int(row["n_approved"] or 0),
        suggested_faces=int(row["n_suggested"] or 0),
    )

def _json_or(raw: object, default):
    try:
        parsed = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return default
    return parsed if parsed is not None else default


def _comparison_row(row: sqlite3.Row) -> ComparisonRow:
    settings = _json_or(row["settings_json"], {})
    profiles = _json_or(row["profiles_json"], [])
    targets = _json_or(row["targets_json"], [])
    return ComparisonRow(
        id=int(row["id"]),
        task=str(row["task"]),
        settings=settings if isinstance(settings, dict) else {},
        profiles=tuple(str(p) for p in profiles) if isinstance(profiles, list) else (),
        targets=tuple(int(t) for t in targets) if isinstance(targets, list) else (),
        created_at=str(row["created_at"]),
        finished_at=row["finished_at"],
        status=str(row["status"]),
    )


def _comparison_result_row(row: sqlite3.Row) -> ComparisonResultRow:
    usage = _json_or(row["usage_json"], None)
    confidence = _json_or(row["confidence_json"], None)
    return ComparisonResultRow(
        id=int(row["id"]),
        run_id=int(row["run_id"]),
        profile=str(row["profile"]),
        provider_type=str(row["provider_type"] or ""),
        model=str(row["model"] or ""),
        version=str(row["version"] or ""),
        locality=str(row["locality"] or ""),
        target_kind=str(row["target_kind"]),
        target_id=int(row["target_id"]),
        prompt=str(row["prompt"] or ""),
        output=str(row["output"] or ""),
        ms=int(row["ms"] or 0),
        usage=usage if isinstance(usage, dict) else None,
        confidence=confidence if isinstance(confidence, dict) else None,
        outcome=str(row["outcome"]),
        error=str(row["error"] or ""),
        state=str(row["state"]),
        decided_at=row["decided_at"],
    )


def _ai_caption_row(row: sqlite3.Row) -> AiCaptionRow:
    return AiCaptionRow(
        file_id=int(row["file_id"]),
        sha256=str(row["sha256"]),
        caption=str(row["caption"]),
        provider=str(row["provider"]),
        provider_type=str(row["provider_type"]),
        model=str(row["model"]),
        version=str(row["version"] or ""),
        created_at=str(row["created_at"]),
        accepted=bool(row["accepted"]) if "accepted" in row.keys() else False,
    )


def _ai_embedding_row(row: sqlite3.Row) -> AiEmbeddingRow:
    return AiEmbeddingRow(
        file_id=int(row["file_id"]),
        sha256=str(row["sha256"]),
        text=str(row["text"]),
        vector=bytes(row["vector"]),
        dims=int(row["dims"]),
        provider=str(row["provider"]),
        provider_type=str(row["provider_type"]),
        model=str(row["model"]),
        version=str(row["version"] or ""),
        created_at=str(row["created_at"]),
    )


def _ai_profile_row(row: sqlite3.Row) -> AiProfileRow:
    try:
        capabilities = tuple(str(c) for c in json.loads(row["capabilities_json"] or "[]"))
    except (TypeError, ValueError):
        capabilities = ()
    return AiProfileRow(
        id=int(row["id"]),
        name=str(row["name"]),
        type=str(row["type"]),
        model=str(row["model"]),
        base_url=str(row["base_url"]),
        capabilities=capabilities,
        cloud_override=bool(row["cloud_override"]),
        created_at=str(row["created_at"]),
    )


def _ai_validation_row(row: sqlite3.Row) -> AiValidationRow:
    try:
        capabilities = {str(k): str(v) for k, v in json.loads(row["capabilities_json"] or "{}").items()}
    except (TypeError, ValueError, AttributeError):
        capabilities = {}
    return AiValidationRow(
        id=int(row["id"]),
        profile_id=int(row["profile_id"]),
        checked_at=str(row["checked_at"]),
        ok=bool(row["ok"]),
        provider_type=str(row["provider_type"]),
        model=str(row["model"]),
        version=str(row["version"] or ""),
        capabilities=capabilities,
        message=str(row["message"] or ""),
    )


def _ai_authorization_row(row: sqlite3.Row) -> AiAuthorizationRow:
    return AiAuthorizationRow(
        id=int(row["id"]),
        profile_id=int(row["profile_id"]),
        payload_kind=str(row["payload_kind"]),
        wording=str(row["wording"]),
        granted_at=str(row["granted_at"]),
        via=str(row["via"] or ""),
        revoked_at=str(row["revoked_at"]) if row["revoked_at"] is not None else None,
    )


def _export_row(row: sqlite3.Row) -> "ExportRow":
    return ExportRow(
        id=int(row["id"]),
        selection=_json_or(row["selection_json"], {}),
        options=_json_or(row["options_json"], {}),
        root=str(row["root"]),
        started_at=str(row["started_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        counts=_json_or(row["counts_json"], {}),
        outcome=str(row["outcome"]),
    )


def _export_file_row(row: sqlite3.Row) -> "ExportFileRow":
    return ExportFileRow(
        export_id=int(row["export_id"]),
        file_id=int(row["file_id"]),
        source_path=str(row["source_path"]),
        source_sha256=str(row["source_sha256"]),
        dest_path=str(row["dest_path"]),
        dest_sha256=str(row["dest_sha256"]),
        conversion=str(row["conversion"]),
        capture_date=str(row["capture_date"]) if row["capture_date"] is not None else None,
        came_from=str(row["came_from"]),
        outcome=str(row["outcome"]),
        written_at=str(row["written_at"]),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def run_was_interrupted(counts: Mapping[str, object]) -> bool:
    """Whether a finished run was closed by the interrupt path rather than its own end.

    Every pass that catches Ctrl-C, shutdown or a crash finishes its run row
    with `interrupted` or `crashed` set true and nothing else, so the row
    carries no result (`verify.run_verify`, `sync`). Readers that want a
    run's outcome treat such a row like one that never finished.
    """
    return counts.get("interrupted") is True or counts.get("crashed") is True


def _run_record(row: sqlite3.Row) -> RunRecord:
    raw = row["counts_json"]
    counts = json.loads(raw) if raw else {}
    return RunRecord(
        id=int(row["id"]),
        account=row["account"],
        period=row["period"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        status=row["status"],
        counts=counts if isinstance(counts, dict) else {},
        kind=row["kind"] if "kind" in row.keys() else RUN_KIND_DOWNLOAD,
        trigger=row["trigger"] if "trigger" in row.keys() else None,
    )


def _date_row(row: sqlite3.Row) -> DateRow:
    return DateRow(
        file_id=int(row["file_id"]),
        sha256=row["sha256"],
        confidence=row["confidence"],
        chosen=row["chosen"],
        source=row["source"],
        candidates_json=row["candidates_json"],
        content_identifier=row["content_identifier"],
        paired_with=int(row["paired_with"]) if row["paired_with"] is not None else None,
        note=row["note"] or "",
        decided_at=row["decided_at"],
    )


def _placement_row(row: sqlite3.Row) -> PlacementRow:
    return PlacementRow(
        id=int(row["id"]),
        file_id=int(row["file_id"]),
        sha256=row["sha256"],
        source_path=row["source_path"],
        dest_path=row["dest_path"],
        state=row["state"],
        reason=row["reason"],
        chosen=row["chosen"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        note=row["note"] or "",
    )


def _local_entry(row: sqlite3.Row) -> LocalEntry:
    return LocalEntry(
        source=row["source"],
        relative_path=row["relative_path"],
        asset_id=row["asset_id"],
        byte_size=row["byte_size"],
        mtime=row["mtime"],
        first_seen_run=int(row["first_seen_run"]),
        last_seen_run=int(row["last_seen_run"]),
        gone_at=row["gone_at"],
    )


def _duplicate_row(row: sqlite3.Row) -> DuplicateRow:
    return DuplicateRow(
        file_id=int(row["file_id"]),
        sha256=row["sha256"],
        duplicate_of=int(row["duplicate_of"]),
        library_path=row["library_path"],
        marked_at=row["marked_at"],
    )


def _browser_candidates(row) -> str | None:
    """The candidate JSON a batch `accept` reads for one Browser row (slice 14).

    A held file's candidates are its hold's; a placed or undecided file's
    are its current decision's. The owner's correction keeps the reader's
    candidates on its row, so a corrected file still offers them.
    """
    held = bool(row["held"]) and not bool(row["placed"])
    if held and row["review_candidates"] is not None:
        return str(row["review_candidates"])
    if row["decision_candidates"] is not None:
        return str(row["decision_candidates"])
    return None


def _review_row(row: sqlite3.Row) -> ReviewRow:
    return ReviewRow(
        file_id=int(row["file_id"]),
        sha256=row["sha256"],
        reason=row["reason"],
        confidence=row["confidence"],
        candidates_json=row["candidates_json"],
        note=row["note"] or "",
        held_at=row["held_at"],
        resolved_date=row["resolved_date"],
        resolved_how=row["resolved_how"],
        resolved_at=row["resolved_at"],
    )


def _history_row(row: sqlite3.Row) -> DateHistoryRow:
    return DateHistoryRow(
        id=int(row["id"]),
        file_id=int(row["file_id"]),
        sha256=str(row["sha256"]),
        confidence=str(row["confidence"]),
        chosen=row["chosen"],
        source=row["source"],
        candidates_json=str(row["candidates_json"]),
        content_identifier=row["content_identifier"],
        paired_with=int(row["paired_with"]) if row["paired_with"] is not None else None,
        note=str(row["note"] or ""),
        decided_at=str(row["decided_at"]),
        superseded_at=str(row["superseded_at"]),
        superseded_by=str(row["superseded_by"]),
        correction_id=int(row["correction_id"]),
    )


def _correction_row(row: sqlite3.Row) -> CorrectionRow:
    try:
        members = tuple(int(item) for item in json.loads(row["member_ids_json"]))
    except (ValueError, TypeError):
        members = ()
    return CorrectionRow(
        id=int(row["id"]),
        file_id=int(row["file_id"]),
        chosen=str(row["chosen"]),
        how=str(row["how"]),
        member_ids=members,
        created_at=str(row["created_at"]),
        undone_at=row["undone_at"],
    )


def _signed64(value: int) -> int:
    """A 64-bit hash as the signed integer SQLite stores; `_unsigned64` reads it back."""
    value &= (1 << 64) - 1
    return value - (1 << 64) if value >= (1 << 63) else value


def _unsigned64(value: int) -> int:
    return value & ((1 << 64) - 1)


def _hash_row(row: sqlite3.Row) -> PerceptualHashRow:
    keys = row.keys()
    return PerceptualHashRow(
        file_id=int(row["file_id"]),
        sha256=str(row["sha256"]),
        phash=_unsigned64(int(row["phash"])),
        width=int(row["width"]) if row["width"] is not None else None,
        height=int(row["height"]) if row["height"] is not None else None,
        pending=bool(row["pending"]),
        computed_at=row["computed_at"],
        account=str(row["account"]) if "account" in keys else "",
        path=str(row["dest_path"]) if "dest_path" in keys else "",
        byte_size=int(row["byte_size"]) if "byte_size" in keys and row["byte_size"] is not None else None,
        chosen=str(row["chosen"]) if "chosen" in keys and row["chosen"] is not None else None,
        confidence=str(row["confidence"]) if "confidence" in keys and row["confidence"] is not None else None,
    )


def _classification_row(row: sqlite3.Row) -> ClassificationRow:
    try:
        evidence = json.loads(row["evidence_json"] or "[]")
    except (TypeError, ValueError):
        evidence = []
    return ClassificationRow(
        file_id=int(row["file_id"]),
        sha256=str(row["sha256"]),
        kind=str(row["kind"]),
        confidence=str(row["confidence"]),
        evidence=tuple(item for item in evidence if isinstance(item, dict)),
        judged_at=row["judged_at"],
        owner_kind=str(row["owner_kind"]) if row["owner_kind"] is not None else None,
        owner_set_at=row["owner_set_at"],
        rules=str(row["rules"]) if "rules" in row.keys() and row["rules"] is not None else "",
    )


def _member_row(row: sqlite3.Row, keeper_sha256: str) -> VariantMemberRow:
    return VariantMemberRow(
        sha256=str(row["sha256"]),
        group_id=int(row["group_id"]),
        file_id=int(row["file_id"]),
        distance=int(row["distance"]),
        width=int(row["width"]) if row["width"] is not None else None,
        height=int(row["height"]) if row["height"] is not None else None,
        format=str(row["format"]),
        byte_size=int(row["byte_size"]) if row["byte_size"] is not None else None,
        keeper=str(row["sha256"]) == keeper_sha256,
    )


def _keeper_first(members: list[VariantMemberRow]) -> list[VariantMemberRow]:
    return sorted(members, key=lambda m: (not m.keeper, m.distance, m.file_id))


def _group_row(row: sqlite3.Row, members: tuple[VariantMemberRow, ...]) -> VariantGroupRow:
    return VariantGroupRow(
        id=int(row["id"]),
        keeper_sha256=str(row["keeper_sha256"]),
        keeper_file_id=int(row["keeper_file_id"]),
        max_distance=int(row["max_distance"]),
        members=members,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _layout_change(row: sqlite3.Row) -> LayoutChangeRow:
    return LayoutChangeRow(
        id=int(row["id"]),
        folder_layout=str(row["folder_layout"]),
        name_format=str(row["name_format"]),
        prev_folder_layout=str(row["prev_folder_layout"]),
        prev_name_format=str(row["prev_name_format"]),
        started_at=str(row["started_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        moved=int(row["moved"]),
        note=str(row["note"]),
    )


def _consolidation_member(m: sqlite3.Row) -> ConsolidationMemberRow:
    return ConsolidationMemberRow(
        id=int(m["id"]),
        consolidation_id=int(m["consolidation_id"]),
        file_id=int(m["file_id"]),
        sha256=str(m["sha256"]),
        library_path=str(m["library_path"]),
        set_aside_path=str(m["set_aside_path"]),
        state=str(m["state"]),
        moved_at=m["moved_at"],
        restored_at=m["restored_at"],
        note=str(m["note"] or ""),
    )


def _removal_member(m: sqlite3.Row) -> RemovalMemberRow:
    return RemovalMemberRow(
        id=int(m["id"]),
        removal_id=int(m["removal_id"]),
        file_id=int(m["file_id"]),
        sha256=str(m["sha256"]),
        library_path=str(m["library_path"]),
        removed_path=str(m["removed_path"]),
        state=str(m["state"]),
        moved_at=m["moved_at"],
        restored_at=m["restored_at"],
        deleted_at=m["deleted_at"],
        note=str(m["note"] or ""),
    )


def _copy_record(row: sqlite3.Row) -> CopyRecord:
    return CopyRecord(
        account=row["account"],
        asset_id=row["asset_id"],
        role=row["role"],
        path=row["dest_path"],
        sha256=row["sha256"],
        byte_size=row["byte_size"],
        id=int(row["id"]) if "id" in row.keys() and row["id"] is not None else None,
    )


def calculate_hash(path: Path | str) -> str:
    """Calculate SHA256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def move_with_verify(src: Path | str, dest: Path | str) -> str:
    """
    Copy verify delete implementation.
    Copies src to dest, verifies hash matches, then deletes src.
    Returns the sha256 hash.
    """
    src_path = Path(src)
    dest_path = Path(dest)

    src_hash = calculate_hash(src_path)

    if dest_path.exists():
        if calculate_hash(dest_path) == src_hash:
            src_path.unlink()
            return src_hash
        raise ValueError(f"Destination exists with different hash: {dest_path}")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, dest_path)

    dest_hash = calculate_hash(dest_path)
    if src_hash != dest_hash:
        dest_path.unlink(missing_ok=True)
        raise ValueError(f"Hash mismatch during move: {src_path} -> {dest_path}")

    src_path.unlink()
    return dest_hash
