"""`photoflow place`: move decided files from staging into the managed library.

Roadmap slice 5, Milestone 1. The catalog is trustworthy (slices 1 to 3)
and every staged file has a date decision with a confidence (slice 4). This
module moves the files the tool is sure enough about into the library laid
out by calendar year and month, holds the rest in staging for a person, and
never loses a file doing either.

The library path is `<library_root>/<YYYY>/<MM>/<name>`. Year and month
come from the chosen date read in `[period] timezone` (a date carrying an
offset is converted; a wall clock without one is taken as written). The
name is `<stem>-<h8>.<ext>`: the original filename's stem (iCloud's name
from the inventory, else the staged name), sanitised to `[0-9A-Za-z._-]`,
then the first eight hex digits of the file's sha256, then the staged
file's extension in lower case. The same bytes under the same original name always
get the same name, so a rerun computes the same path, and two different
files sharing a stem differ in `h8`. A Live Photo video half takes its
still's `h8` so the pair sorts together under one fragment. When the full
path is nevertheless owned by another catalog row or occupied by a file the
catalog does not know (identical bytes preserved from two sources, or a
stranger's file), the next free `<stem>-<h8>-2.<ext>`, `-3`, ... is used,
in catalog row order, so that too is deterministic. Nothing in the library
is ever overwritten.

`[library] name_format` (`photoflow.naming`) changes the name's shape; the
default, `{stem}-{id}`, is the rule above. A format without `{id}` keeps
`-<id>` as the tie-breaker for two different files that would share a name,
appended to the later one (ordered by hash, see `_in_name_order`), before the
`-2`, `-3` ordinals. A format applies to files placed from then on; files
already in the library keep their names, except that a date correction
renames a file in its folder when the format puts the date in the name.

Only `high` and `medium` decisions are placed, and a `medium` that is
medium only because some zone other than the configured one would
reconcile its sources (the ambiguous case, `metadata.is_ambiguous_zone`) is
not. `low`, `conflict`, ambiguous, `none` (no evidence at all) and a file
whose bytes cannot be read or are not the bytes the catalog recorded
(`unreadable`) are held: they stay in staging, get a `needs_review` row
with the reason and every candidate date, and `photoflow review` lists
them. A hold the owner has resolved (`review set` or `review accept`) is
placed on the next run under the date he gave, and the audit line says so.

Every move is journaled in `placements` and walks these steps, each
committed before the next begins:

1. `intent`: the journal row names the file, its bytes, where it is and
   where it is going. Nothing on disk yet.
2. copy: the bytes stream to `<dest>.partial`, hashed on the way; the
   partial is re-read and re-hashed; both must equal the catalog's sha256.
   The partial is then renamed to `dest` and the row becomes `copied`.
3. `recorded`: `files.dest_path` names the library copy, in the same
   transaction as the journal state.
4. the staging copy is deleted and the row becomes `done`.

A process that dies anywhere in that sequence leaves a journal row in an
open state, and the next run finishes or rolls back every open row before
placing anything new: a verified library copy means the move completes
(record, delete, done); an intact staging copy with no verified library
copy means the move is abandoned (`rolled_back`, with any partial or
unowned copy at `dest` removed, and `files.dest_path` restored if step 3
had run). At no point are there two copies the catalog cannot account
for, and the staging copy is never deleted before the library copy has
re-hashed to the catalog's value. A move whose copy fails for any other
reason is rolled back the same way and reported `place.item` with outcome
`failed`; the run is `incomplete`. A staging copy that will not delete after
step 3 (a Windows sharing violation, a permission) is not rolled back, since
the catalog already names a verified library copy, and not finished either:
the row stays `recorded`, the file is reported `failed` with reason
`delete_failed`, the run is `incomplete`, and the next run retries the
deletion before placing anything new. A file whose row is still open after
recovery is never placed again in the same run.

One `place.item` audit record per file visited carries the outcome
(`placed`, `held`, `pending`, `failed`, `duplicate`), the reason, the paths,
the chosen date and, for a held file, every candidate. `--dry-run` computes
and reports every outcome and writes nothing: no journal rows, no holds, no
run row, nothing on disk.

Cross-source duplicates (slice 6): when a file's bytes are already in the
library through another source's row, and either of the two is a local
folder source, the file is not moved. It stays in staging with its row
intact (every copy is preserved) and a `duplicates` row names the library
copy; the audit line says `duplicate` with reason `library_has_bytes`.
Identical bytes from two iCloud accounts are still two library files, as
slice 5 decided; only a local copy is folded onto the copy already there,
in either direction, so the library never holds a local export twice over.
The library copy is checked on disk (there, and hashing to the bytes)
before a mark is made, and every existing mark is checked again at the
start of each run: a mark whose library copy has gone missing or changed
is released (`place.duplicate_released`) and the staged copy is placed
like any other file, so a duplicate mark never hides the only good copy.
"""

from __future__ import annotations

from photoflow.stop import stop_requested
from photoflow.thumbnails import KIND_VIDEO, media_kind

import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.naming import (
    DEFAULT_FOLDER_LAYOUT,
    DEFAULT_NAME_FORMAT,
    has_id,
    ordinal_name,
    render_folder,
    render_name,
)
from photoflow.catalog import (
    DATE_SOURCE_OWNER,
    LIBRARY_SOURCE,
    PLACEMENT_COPIED,
    PLACEMENT_DONE,
    PLACEMENT_INTENT,
    PLACEMENT_REASON_RESTORED,
    PLACEMENT_REASON_SET_ASIDE,
    PLACEMENT_RECORDED,
    PLACEMENT_ROLLED_BACK,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_PLACE,
    Catalog,
    CatalogConflict,
    CopyRecord,
    DateRow,
    PlacementRow,
    ReviewRow,
    calculate_hash,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import (
    CONFIDENCE_CONFLICT,
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    CONFIDENCE_NONE,
    is_ambiguous_zone,
)

__all__ = [
    "HOLD_AMBIGUOUS",
    "HOLD_CONFLICT",
    "HOLD_LOW",
    "HOLD_NO_EVIDENCE",
    "HOLD_REASONS",
    "HOLD_UNREADABLE",
    "OUTCOME_DUPLICATE",
    "OUTCOME_FAILED",
    "OUTCOME_HELD",
    "OUTCOME_PENDING",
    "OUTCOME_PLACED",
    "PARTIAL_SUFFIX",
    "PLACE_SCOPE",
    "PLACED_HIGH",
    "PLACED_MEDIUM",
    "PLACED_REVIEW_ACCEPTED",
    "PLACED_REVIEW_SET",
    "PLACED_WITH_STILL",
    "PLACED_CORRECTED",
    "PLACED_REORGANIZED",
    "folder_tracks_date",
    "PLACED_UNDONE",
    "PLACED_SET_ASIDE",
    "PLACED_RESTORED",
    "PLACED_VIDEO_MOVED",
    "PENDING_VIDEOS_FOLDER",
    "VideoRouting",
    "destination_root",
    "is_live_clip",
    "is_video",
    "root_available",
    "tree_root_of",
    "CopyFailed",
    "DeleteFailed",
    "Eligible",
    "Hold",
    "SourceUnreadable",
    "PlaceReport",
    "library_destination",
    "library_name",
    "library_path",
    "move_placed",
    "placed_under",
    "recover_open_moves",
    "replace_corrected",
    "run_place",
    "wanted_date",
    "year_month",
]

#: The `runs.period` text for a place pass: its scope is every file of the
#: account not yet at its library path.
PLACE_SCOPE = "all unplaced files"

#: The temporary name a library copy is written under before it is renamed
#: into place. Only ever left behind by a crash, and removed by recovery.
PARTIAL_SUFFIX = ".partial"

#: Why a file was eligible to be placed (`placements.reason`, audit `reason`).
PLACED_HIGH = CONFIDENCE_HIGH
PLACED_MEDIUM = CONFIDENCE_MEDIUM
PLACED_REVIEW_SET = "review_set"
PLACED_REVIEW_ACCEPTED = "review_accepted"
#: A Live Photo video half whose still is already in the library: it goes
#: beside the still, under the still's placement date, whatever its own
#: decision says.
PLACED_WITH_STILL = "paired_still"
#: Slice 12: a file already in the library moved to follow the owner's
#: corrected date, and one moved back when the owner undid the correction.
PLACED_CORRECTED = "corrected"
PLACED_UNDONE = "correction_undone"
#: Slice 15: a library copy the owner's consolidation moved into the
#: set-aside folder, and one an undo moved back. The catalog reads the
#: first to tell a set-aside file from a placed one.
PLACED_SET_ASIDE = PLACEMENT_REASON_SET_ASIDE
PLACED_RESTORED = PLACEMENT_REASON_RESTORED
#: A placed video moved between the photos tree and the videos tree because
#: `[paths] videos_root` (or the Live Photo clip setting) changed, or because
#: the folder scan found it copied into the photos folder (`photoflow.videos`).
PLACED_VIDEO_MOVED = "video_moved"
#: The folder layout or the file name format changed and the file followed it (`photoflow.reorganize`).
PLACED_REORGANIZED = "reorganized"
#: Why a video with a decision stayed in staging: the videos folder could not
#: be reached (a drive not plugged in). `place.item` outcome `pending`.
PENDING_VIDEOS_FOLDER = "videos_folder_unavailable"

#: Why a file was held (`needs_review.reason`, audit `reason`). The closed set.
HOLD_LOW = CONFIDENCE_LOW
HOLD_CONFLICT = CONFIDENCE_CONFLICT
HOLD_AMBIGUOUS = "ambiguous"
HOLD_UNREADABLE = "unreadable"
HOLD_NO_EVIDENCE = "no_evidence"
HOLD_REASONS = (HOLD_LOW, HOLD_CONFLICT, HOLD_AMBIGUOUS, HOLD_UNREADABLE, HOLD_NO_EVIDENCE)

#: The outcomes a `place.item` record can carry.
OUTCOME_PLACED = "placed"
OUTCOME_HELD = "held"
OUTCOME_PENDING = "pending"
OUTCOME_FAILED = "failed"
OUTCOME_DUPLICATE = "duplicate"
#: The reason on a `duplicate` outcome whose bytes the owner removed
#: (`photoflow.remove`): the copy stays where it is and is not filed.
DUPLICATE_OF_REMOVED = "owner_removed_these_bytes"
#: The reason on a `duplicate` outcome.
DUPLICATE_IN_LIBRARY = "library_has_bytes"

_UNSAFE = re.compile(r"[^0-9A-Za-z._-]")
_CHUNK = 1024 * 1024

#: The one-line explanation written beside each hold reason, for the audit
#: line and the review listing.
_HOLD_MESSAGES = {
    HOLD_LOW: "only a filename or modification time dates this file; a person decides",
    HOLD_CONFLICT: "trustworthy date sources disagree; a person decides which is right",
    HOLD_AMBIGUOUS: (
        "the date sources agree only if the camera clock was in a timezone other than "
        "the configured one; a person confirms the date"
    ),
    HOLD_UNREADABLE: (
        "the file could not be read, or its bytes are not the bytes the catalog "
        "recorded; run photoflow verify"
    ),
    HOLD_NO_EVIDENCE: "no date evidence at all; a person supplies the date",
}


class SourceUnreadable(Exception):
    """The staging copy could not be read, or is not the bytes the catalog recorded."""


class CopyFailed(Exception):
    """The library copy could not be written, verified or installed."""


class DeleteFailed(Exception):
    """The staging copy could not be deleted after the library copy was verified and recorded.

    The move is not rolled back (the catalog names a verified library copy)
    and not finished (the staging copy is still there): the journal row stays
    `recorded` and the next run retries the deletion. Until it succeeds the
    file is reported `failed` with reason `delete_failed` and the run is
    `incomplete`.
    """


@dataclass
class PlaceReport:
    """The numeric outcome of one place pass, as `place.finished` and the run row carry it."""

    status: RunStatus
    dry_run: bool = False
    #: Files the catalog listed as not at a library path when the pass started.
    candidates: int = 0
    placed: int = 0
    held: int = 0
    #: Held, by reason.
    held_by_reason: dict[str, int] = field(default_factory=dict)
    #: Files with no current date decision: `photoflow dates` has not reached them.
    pending: int = 0
    #: Interrupted moves from an earlier run that this run completed.
    recovered: int = 0
    #: Interrupted or failing moves this run abandoned with the staging copy intact.
    rolled_back: int = 0
    #: Moves that could not be completed for a reason other than the source.
    failed: int = 0
    #: Files left in staging because the library already holds their bytes
    #: through another source's copy (slice 6).
    duplicates: int = 0
    #: Duplicate marks released this run because the library copy they named
    #: was missing or changed; the files were then judged afresh.
    released: int = 0
    #: Library files moved to the folder of their corrected (or restored)
    #: date (slice 12): a correction whose move an earlier process did not
    #: begin or finish, completed by this run.
    corrected: int = 0
    #: Videos with a decision left in staging because the videos folder
    #: could not be reached. Counted in `pending` too.
    videos_waiting: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            **({"videos_waiting": self.videos_waiting} if self.videos_waiting else {}),
            "candidates": self.candidates,
            "placed": self.placed,
            "held": self.held,
            **{f"held_{reason}": self.held_by_reason.get(reason, 0) for reason in HOLD_REASONS},
            "pending": self.pending,
            "recovered": self.recovered,
            "rolled_back": self.rolled_back,
            "failed": self.failed,
            "duplicates": self.duplicates,
            "released": self.released,
            "corrected": self.corrected,
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class VideoRouting:
    """Where videos are filed: `[paths] videos_root` and `[library] live_clips_with_photo`.

    `root` None is the default: one tree, every file under `library_root`.
    """

    root: Path | None = None
    clips_with_photo: bool = True

    @classmethod
    def of(cls, config) -> "VideoRouting":
        """The routing a config asks for. Typed loosely, like every `config` here."""
        root = getattr(config, "videos_root", None)
        return cls(root=Path(root) if root is not None else None, clips_with_photo=bool(getattr(config, "live_clips_with_photo", True)))


def is_video(copy: CopyRecord) -> bool:
    """Whether the file is a video by its extension (`thumbnails.VIDEO_SUFFIXES`), the rule every pass uses."""
    return media_kind(copy.path) == KIND_VIDEO


def is_live_clip(copy: CopyRecord, decision: DateRow | None) -> bool:
    """Whether a video is a Live Photo's video half: iCloud's complement, or one a date decision paired with a still."""
    if not is_video(copy):
        return False
    if copy.role == "complement":
        return True
    return decision is not None and decision.paired_with is not None and decision.paired_with != copy.id


def destination_root(copy: CopyRecord, decision: DateRow | None, *, library_root: Path, videos: VideoRouting) -> Path:
    """The tree one file is filed under: the videos folder for a video when one is set, else the library.

    A Live Photo's video half follows `clips_with_photo`: beside its still
    in the library (the default), or with the other videos.
    """
    if videos.root is None or not is_video(copy):
        return library_root
    if videos.clips_with_photo and is_live_clip(copy, decision):
        return library_root
    return videos.root


def tree_root_of(path: str | Path, *, library_root: Path, videos_root: Path | None) -> Path:
    """The tree a placed file sits in now: the videos folder when its path is under it, else the library."""
    if videos_root is not None:
        prefix = videos_root.as_posix().rstrip("/") + "/"
        if Path(path).as_posix().startswith(prefix):
            return videos_root
    return library_root


def root_available(root: Path) -> bool:
    """Whether a tree can be written to: the folder is there, or the drive or share it names is.

    A videos folder on a drive that is not plugged in has no anchor to
    create it under; nothing is created to find out.
    """
    try:
        if root.is_dir():
            return True
        anchor = Path(root.anchor) if root.anchor else Path(".")
        return anchor.is_dir()
    except OSError:
        return False


@dataclass(frozen=True)
class Eligible:
    """A file the pass may move, with the date and the reason it may."""

    reason: str
    chosen: str
    decision: DateRow | None


@dataclass(frozen=True)
class Hold:
    """A file the pass keeps in staging, with the reason a person needs to see."""

    reason: str
    decision: DateRow | None

    @property
    def message(self) -> str:
        return _HOLD_MESSAGES[self.reason]


def run_place(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
    dry_run: bool = False,
) -> PlaceReport:
    """Place every eligible file of one account. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI it is called from; `account`, `library_root` and
    `period.timezone` are read. The run row is opened before the walk and
    closed from the actual outcome, or as interrupted or failed if the
    process escapes, the contract the other passes keep. A dry run opens
    no run row and writes nothing.
    """
    account = config.source(account_name)
    zone = ZoneInfo(config.period.timezone)
    library_root: Path = config.library_root
    # The library source (`photoflow.library_scan`) is a local source for the
    # duplicate rule: a download of bytes the owner copied into the library
    # by hand is folded onto his copy, not filed a second time.
    local_sources = frozenset(config.local_source_names()) | {LIBRARY_SOURCE}
    name_format = getattr(config, "name_format", DEFAULT_NAME_FORMAT)
    folder_layout = getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT)
    videos = VideoRouting.of(config)
    if not dry_run:
        from photoflow.reorganize import note_config, reorganize

        # A layout or name format changed in the config file by hand is a
        # change like any other: recorded, then applied below.
        note_config(config, catalog, sink, via="place")
    if not dry_run and catalog.open_layout_change() is not None:
        # A change of the folder layout or the file names is still being
        # applied (it was just made, it was stopped, or the PC restarted).
        # It is finished first, so new files never land in a library that
        # is in two layouts.
        owed = reorganize(config, catalog=catalog, sink=sink, stream=stream, via="place")
        if owed.stopped:
            print(
                f"{account.name}: placing waits until the library has finished reorganizing; "
                "run photoflow layout apply, or go back to the earlier layout",
                file=stream,
            )
            return PlaceReport(status=RunStatus.INCOMPLETE)
    run_id = (
        None
        if dry_run
        else catalog.start_run(account=account.name, period=PLACE_SCOPE, kind=RUN_KIND_PLACE)
    )
    sink.emit(
        "place.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "library_root": library_root.as_posix(),
            **({"videos_root": videos.root.as_posix()} if videos.root is not None else {}),
            "timezone": config.period.timezone,
            "dry_run": dry_run,
            "run_row": run_id,
        },
    )
    try:
        return _run_place(
            account=account.name,
            library_root=library_root,
            zone=zone,
            name_format=name_format,
            folder_layout=folder_layout,
            sink=sink,
            catalog=catalog,
            run_id=run_id,
            stream=stream,
            dry_run=dry_run,
            local_sources=local_sources,
            videos=videos,
        )
    except BaseException as exc:
        if run_id is not None:
            closed = catalog.run(run_id)
            if closed is not None and not closed.finished:
                interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
                catalog.finish_run(
                    run_id,
                    status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                    counts={"interrupted": True} if interrupted else {"crashed": True},
                )
        raise


def _run_place(
    *,
    account: str,
    library_root: Path,
    zone: tzinfo,
    sink: AuditSink,
    catalog: Catalog,
    run_id: int | None,
    stream: TextIO,
    dry_run: bool,
    local_sources: frozenset[str] = frozenset(),
    name_format: str = DEFAULT_NAME_FORMAT,
    folder_layout: str = DEFAULT_FOLDER_LAYOUT,
    videos: VideoRouting = VideoRouting(),
) -> PlaceReport:
    report = PlaceReport(status=RunStatus.OK, dry_run=dry_run)
    # Looked at once per run: a drive plugged in halfway is next run's news.
    videos_ready = videos.root is None or root_available(videos.root)

    # Interrupted moves first. A file whose move completes here is no longer
    # unplaced; one whose move is rolled back is placed afresh below.
    recover_open_moves(account, catalog=catalog, sink=sink, report=report, dry_run=dry_run)

    # A row recovery could not close (its staging copy would not delete)
    # names a file whose catalog path is already the library copy. It is not
    # placed again: a second move from the library path onto itself would
    # end by deleting the only verified copy. Recovery reported it. A dry
    # run recovers nothing, so it judges every file as the real run would
    # after recovery.
    still_open = set() if dry_run else {row.file_id for row in catalog.open_placements(account)}

    # A library file whose folder no longer matches its decision because the
    # owner corrected (or restored) the date and the move did not happen
    # (slice 12): moved now, by the same journal. Only files the owner has
    # touched are candidates; a `dates` pass never moves a placed file.
    replace_corrected(
        account, library_root=library_root, zone=zone, catalog=catalog, sink=sink,
        report=report, still_open=still_open, dry_run=dry_run, name_format=name_format,
        videos_root=videos.root, folder_layout=folder_layout,
    )

    # Duplicate marks are reconsidered every run. A mark says the library
    # holds this file's bytes through another row; when that copy is gone
    # or changed, the mark is released and the file is placed below. A dry
    # run releases nothing and judges the file as the real run would.
    released = _release_stale_marks(account, catalog=catalog, sink=sink, report=report, dry_run=dry_run)

    unplaced = [copy for copy in catalog.unplaced_files(account) if copy.id not in still_open]
    if dry_run and released:
        unplaced = sorted(unplaced + released, key=lambda copy: copy.id or 0)
    if not has_id(name_format):
        unplaced = _in_name_order(unplaced, catalog)
    report.candidates = len(unplaced)
    this_run = frozenset(copy.id for copy in unplaced if copy.id is not None)
    taken: set[str] = set()
    stills: dict[int, str] = {}

    for copy in unplaced:
        if stop_requested():
            report.status = RunStatus.STOPPED
            break
        assert copy.id is not None
        holder = _library_holder(copy, catalog, local_sources)
        if holder is not None:
            report.duplicates += 1
            if not dry_run:
                catalog.mark_duplicate(
                    copy.id, sha256=copy.sha256, duplicate_of=holder.id or 0, library_path=holder.path
                )
            _emit_item(
                sink, account, copy, OUTCOME_DUPLICATE, reason=DUPLICATE_IN_LIBRARY,
                dest=Path(holder.path), dry_run=dry_run,
                message=(
                    f"the library already holds these bytes as {holder.account}/{holder.asset_id[:8]} "
                    f"(file {holder.id}); the staged copy is kept and not placed"
                ),
            )
            continue
        taken_out = catalog.owner_removed_copy_of(copy.sha256, exclude_file_id=copy.id)
        if taken_out is not None:
            # The owner removed this picture. Another copy of the same bytes,
            # from any source, does not bring it back: it is kept where it
            # is, marked, and filed only if the owner puts the picture back
            # and the usual duplicate rule then lets it.
            report.duplicates += 1
            if not dry_run:
                catalog.mark_duplicate(
                    copy.id, sha256=copy.sha256, duplicate_of=taken_out.id or 0, library_path=taken_out.path
                )
            _emit_item(
                sink, account, copy, OUTCOME_DUPLICATE, reason=DUPLICATE_OF_REMOVED,
                dest=Path(taken_out.path), dry_run=dry_run,
                message=(
                    f"you removed this picture (file {taken_out.id}); this copy is kept where it is and not placed. "
                    "Put back, in Removed, returns it"
                ),
            )
            continue
        verdict = _judge(copy, catalog, this_run=this_run)
        if verdict is None:
            report.pending += 1
            _emit_item(
                sink, account, copy, OUTCOME_PENDING, reason="undecided",
                message="no date decision yet; run photoflow dates", dry_run=dry_run,
            )
            continue
        if isinstance(verdict, Hold):
            _hold(copy, verdict, account=account, catalog=catalog, sink=sink, report=report, dry_run=dry_run)
            continue

        year, month = year_month(verdict.chosen, zone)
        root = destination_root(copy, verdict.decision, library_root=library_root, videos=videos)
        if root != library_root and not videos_ready:
            # Decided and ready to file, but its tree is not there. It waits
            # in staging, untouched, and the photos carry on.
            report.pending += 1
            report.videos_waiting += 1
            _emit_item(
                sink, account, copy, OUTCOME_PENDING, reason=PENDING_VIDEOS_FOLDER, chosen=verdict.chosen,
                message=f"the videos folder cannot be reached: {root.as_posix()}; the video waits in staging",
                dry_run=dry_run,
            )
            continue
        dest = library_destination(
            copy, verdict.chosen, verdict.decision, library_root=root, zone=zone,
            catalog=catalog, taken=taken, stills=stills, name_format=name_format,
            folder_layout=folder_layout,
        )
        if dry_run:
            taken.add(dest.as_posix())
            report.placed += 1
            _emit_item(
                sink, account, copy, OUTCOME_PLACED, reason=verdict.reason, chosen=verdict.chosen,
                dest=dest, year=year, month=month, dry_run=True,
            )
            continue
        outcome = _move(copy, dest, verdict, account=account, catalog=catalog, sink=sink)
        if outcome is OUTCOME_PLACED:
            report.placed += 1
            _emit_item(
                sink, account, copy, OUTCOME_PLACED, reason=verdict.reason, chosen=verdict.chosen,
                dest=dest, year=year, month=month,
            )
        elif isinstance(outcome, Hold):
            report.rolled_back += 1
            _hold(copy, outcome, account=account, catalog=catalog, sink=sink, report=report, dry_run=False)
        elif isinstance(outcome, DeleteFailed):
            report.failed += 1
            _emit_item(
                sink, account, copy, OUTCOME_FAILED, reason="delete_failed", chosen=verdict.chosen,
                dest=dest, year=year, month=month, message=str(outcome),
            )
        else:
            report.rolled_back += 1
            report.failed += 1
            _emit_item(
                sink, account, copy, OUTCOME_FAILED, reason="copy_failed", chosen=verdict.chosen,
                dest=dest, year=year, month=month, message=str(outcome),
            )

    if report.failed:
        report.status = RunStatus.INCOMPLETE
        report.message = (
            f"{report.failed} file(s) did not finish moving; see place.item and "
            f"place.recovered records with outcome failed in the audit log, then rerun"
        )
    if stop_requested() and not report.failed:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current photo. Sync again to continue."
    return _finish(sink, account, report, stream, catalog, run_id)


# ----------------------------------------------------------------------
# Recovery and corrected files (shared with `photoflow.correct`, slice 12)
# ----------------------------------------------------------------------


def recover_open_moves(
    account: str, *, catalog: Catalog, sink: AuditSink, report: PlaceReport, dry_run: bool = False
) -> None:
    """Finish or roll back every move of this account an earlier process left open.

    The first thing a place run does, and the first thing a correction does
    (`photoflow.correct`), so a crash anywhere in a journaled move is
    recovered by whichever runs next. A dry run reports each open row and
    touches nothing.
    """
    for open_row in catalog.open_placements(account):
        if stop_requested():
            report.status = RunStatus.STOPPED
            break
        if dry_run:
            sink.emit(
                "place.recovery_pending",
                {
                    "account": account,
                    "placement_id": open_row.id,
                    "file_id": open_row.file_id,
                    "state": open_row.state,
                    "source_path": open_row.source_path,
                    "dest_path": open_row.dest_path,
                    "dry_run": True,
                },
            )
            continue
        _recover(open_row, account=account, catalog=catalog, sink=sink, report=report)


def replace_corrected(
    account: str,
    *,
    library_root: Path,
    zone: tzinfo,
    catalog: Catalog,
    sink: AuditSink,
    report: PlaceReport,
    still_open: set[int] = frozenset(),
    dry_run: bool = False,
    only: frozenset[int] | None = None,
    name_format: str = DEFAULT_NAME_FORMAT,
    videos_root: Path | None = None,
    folder_layout: str = DEFAULT_FOLDER_LAYOUT,
) -> list[tuple[CopyRecord, object]]:
    """Move every placed file the owner has corrected whose folder disagrees with its decision.

    The candidates are the account's placed files with a decision history
    (`Catalog.files_with_date_history`): a correction or an undo changed
    their decision, and the library folder is to follow it. The folder a
    file belongs under is `wanted_date`'s: the owner's date for a
    corrected file, the date its original placement used for a restored
    one (a reader's decision may have no date at all, as for a file placed
    by a review answer), and its still's for a Live Photo video half. One
    whose newest finished placement already sits under that year and
    month is left alone unless the name format puts the date in the name and
    the correction changed it (then the file is renamed in its folder); one
    whose folder disagrees is moved by the journal, with reason `corrected`
    when the current decision is the owner's and
    `correction_undone` when it is the restored one. `only` narrows the
    walk to some file ids (the correction's own members). Returns
    `(copy, outcome)` per file moved or attempted.
    """
    moved: list[tuple[CopyRecord, object]] = []
    taken: set[str] = set()
    stills: dict[int, str] = {}
    for copy in _stills_first(catalog.files_with_date_history(account), catalog):
        if stop_requested():
            report.status = RunStatus.STOPPED
            break
        assert copy.id is not None
        if copy.id in still_open or (only is not None and copy.id not in only):
            continue
        if catalog.is_adopted(copy):
            # The owner put this file here himself (`photoflow.library_scan`).
            # A new date does not move it; the wrong-folder screens offer
            # the move, and nothing moves until he clicks.
            continue
        decision = catalog.current_date_for(copy)
        if decision is None:
            continue
        chosen = wanted_date(copy, decision, catalog)
        if chosen is None:
            continue
        try:
            local_moment(chosen, zone)
        except ValueError:
            continue
        current = placed_under(copy, catalog)
        try:
            same_folder = current is not None and not folder_tracks_date(folder_layout, current, chosen, zone)
        except ValueError:
            same_folder = False
        if same_folder and not (
            current is not None and name_tracks_date(name_format, current, chosen, zone)
        ):
            continue
        reason = PLACED_CORRECTED if decision.source == DATE_SOURCE_OWNER else PLACED_UNDONE
        # A new date moves a file to another month, never to the other tree:
        # a video in the videos folder stays there, one still filed with
        # the photos stays with them (`photoflow.videos` moves between trees).
        dest = library_destination(
            copy, chosen, decision,
            library_root=tree_root_of(copy.path, library_root=library_root, videos_root=videos_root), zone=zone,
            catalog=catalog, taken=taken, stills=stills, name_format=name_format,
            folder_layout=folder_layout,
        )
        taken.add(dest.as_posix())
        if dest == Path(copy.path):
            continue
        outcome = move_placed(
            copy, dest, Eligible(reason=reason, chosen=chosen, decision=decision),
            account=account, catalog=catalog, sink=sink, report=report, dry_run=dry_run,
        )
        moved.append((copy, outcome))
    return moved


def _stills_first(copies: list[CopyRecord], catalog: Catalog) -> list[CopyRecord]:
    """The files with every Live Photo video half after the files it follows, so a half takes its still's new name."""

    def is_half(copy: CopyRecord) -> bool:
        decision = catalog.current_date_for(copy)
        return decision is not None and decision.paired_with not in (None, copy.id)

    return sorted(copies, key=is_half)


def name_tracks_date(name_format: str, placed: str, wanted: str, zone: tzinfo) -> bool:
    """True when `name_format` renders a different name for the date a file was placed under than for its wanted date."""
    probe = dict(stem="x", source="x", fingerprint="0" * 8)
    return render_name(name_format, moment=local_moment(placed, zone), **probe) != render_name(
        name_format, moment=local_moment(wanted, zone), **probe
    )


def folder_tracks_date(folder_layout: str, placed: str, wanted: str, zone: tzinfo) -> bool:
    """True when `folder_layout` files the date a file was placed under in another folder than its wanted date."""
    return render_folder(folder_layout, local_moment(placed, zone)) != render_folder(
        folder_layout, local_moment(wanted, zone)
    )


def wanted_date(copy: CopyRecord, decision: DateRow, catalog: Catalog, *, _depth: int = 0) -> str | None:
    """The date whose year and month folder a placed file with a decision history belongs under.

    A Live Photo video half belongs beside its still, whatever its own
    decision says (the slice 5 `paired_still` rule), so it takes the
    still's answer. Otherwise an owner's decision is the date itself. A
    restored reader's decision may carry no date (a `conflict` placed under
    a review answer, or under its still), so the file goes back where its
    last placement that was not a correction put it: that row's `chosen`.
    None when nothing says where the file belongs; such a file stays put.
    """
    if decision.paired_with is not None and decision.paired_with != copy.id and _depth == 0:
        still = catalog.copy_by_id(decision.paired_with)
        still_decision = catalog.current_date_for(still) if still is not None else None
        if still is not None and still_decision is not None and catalog.is_placed(still):
            answer = wanted_date(still, still_decision, catalog, _depth=1)
            if answer is not None:
                return answer
    if decision.source == DATE_SOURCE_OWNER and decision.chosen:
        return decision.chosen
    for row in reversed(catalog.placements_for_file(copy.id or 0)):
        if row.state == PLACEMENT_DONE and row.reason not in (PLACED_CORRECTED, PLACED_UNDONE, PLACED_REORGANIZED):
            return row.chosen
    return decision.chosen


def move_placed(
    copy: CopyRecord,
    dest: Path,
    verdict: Eligible,
    *,
    account: str,
    catalog: Catalog,
    sink: AuditSink,
    report: PlaceReport,
    dry_run: bool = False,
    rename: bool = False,
) -> object:
    """Move one library file to another library folder by the journal, and report it.

    `rename` asks for the move to be a rename when both paths are on one
    drive (`photoflow.reorganize`): the same journal row, no second copy,
    and a synced folder sees a move instead of a delete and an upload. It
    falls back to the copy when the rename cannot be done.

    The same `_move` a placement uses (journal, copy to a partial, verify,
    rename, record, delete, done), so an interruption anywhere is
    recovered by `recover_open_moves`. A library copy that cannot be read
    is reported `failed` with reason `unreadable` and the move rolled back;
    it is never held for review, since it is already placed. Returns
    `OUTCOME_PLACED`, or the `Hold`, `DeleteFailed` or exception `_move`
    returned.
    """
    assert copy.id is not None
    # The folder the destination names: what the audit line reports.
    year, month = dest.parent.parent.name, dest.parent.name
    if dry_run:
        report.corrected += 1
        _emit_item(
            sink, account, copy, OUTCOME_PLACED, reason=verdict.reason, chosen=verdict.chosen,
            dest=dest, year=year, month=month, dry_run=True,
        )
        return OUTCOME_PLACED
    outcome = _move(copy, dest, verdict, account=account, catalog=catalog, sink=sink, rename=rename)
    if outcome is OUTCOME_PLACED:
        report.corrected += 1
        _emit_item(
            sink, account, copy, OUTCOME_PLACED, reason=verdict.reason, chosen=verdict.chosen,
            dest=dest, year=year, month=month,
        )
    elif isinstance(outcome, Hold):
        report.rolled_back += 1
        report.failed += 1
        _emit_item(
            sink, account, copy, OUTCOME_FAILED, reason=HOLD_UNREADABLE, chosen=verdict.chosen,
            dest=dest, year=year, month=month,
            message="the library copy could not be read, or is not the catalog's bytes; run photoflow verify",
        )
    elif isinstance(outcome, DeleteFailed):
        report.failed += 1
        _emit_item(
            sink, account, copy, OUTCOME_FAILED, reason="delete_failed", chosen=verdict.chosen,
            dest=dest, year=year, month=month, message=str(outcome),
        )
    else:
        report.rolled_back += 1
        report.failed += 1
        _emit_item(
            sink, account, copy, OUTCOME_FAILED, reason="copy_failed", chosen=verdict.chosen,
            dest=dest, year=year, month=month, message=str(outcome),
        )
    return outcome


def library_destination(
    copy: CopyRecord,
    chosen: str,
    decision: DateRow | None,
    *,
    library_root: Path,
    zone: tzinfo,
    catalog: Catalog,
    taken: set[str],
    stills: dict[int, str] | None = None,
    name_format: str = DEFAULT_NAME_FORMAT,
    folder_layout: str = DEFAULT_FOLDER_LAYOUT,
    planned: dict[int, Path] | None = None,
) -> Path:
    """The library path for one file under one chosen date: `<library_root>/<layout folders>/<name>.<ext>`.

    `planned` is where files earlier in the same plan are going (a
    reorganize): a Live Photo's video half takes its still's new name from
    it, not the name the still has on disk now.

    `folder_layout` is `[library] folder_layout`; the default is `<YYYY>/<MM>`.

    The naming rule in the module docstring, shared by the placement walk
    and the correction's moves. `taken` is the set of paths earlier files of
    the same run claimed; `stills` caches Live Photo stills' fragments.
    `name_format` is `[library] name_format`; the default is the slice 5
    `<stem>-<h8>[-n]` name.
    """
    folder = library_root.joinpath(*render_folder(folder_layout, local_moment(chosen, zone)))
    fragment = _fragment(copy, decision, catalog, stills if stills is not None else {})
    stem, suffix = _stem_and_suffix(copy, catalog)
    base = _base_name(
        name_format, copy, decision, catalog, folder=folder, stem=stem, fragment=fragment,
        moment=local_moment(chosen, zone), zone=zone, planned=planned,
    )
    return _free_destination(
        folder, base, fragment, suffix, copy, catalog, taken, with_id=has_id(name_format)
    )


def _in_name_order(unplaced: list[CopyRecord], catalog: Catalog) -> list[CopyRecord]:
    """The files ordered by their own bytes, not by when each was downloaded.

    A format without `{id}` gives the plain name to the first of several
    different files that would share it. Catalog row order follows download
    completion, so it would make that choice vary between runs; ordering by
    hash (a Live Photo's video half by its still's hash, after the still)
    makes it a function of the files. Ties fall back to row order.
    """

    def key(copy: CopyRecord) -> tuple[str, int, int]:
        decision = catalog.current_date_for(copy)
        paired = decision is not None and decision.paired_with is not None
        still = catalog.copy_by_id(decision.paired_with) if paired and decision is not None else None
        group = still.sha256 if still is not None else copy.sha256
        return (group, 1 if still is not None and still.id != copy.id else 0, copy.id or 0)

    return sorted(unplaced, key=key)


def _base_name(
    name_format: str,
    copy: CopyRecord,
    decision: DateRow | None,
    catalog: Catalog,
    *,
    folder: Path,
    stem: str,
    fragment: str,
    moment: datetime,
    zone: tzinfo,
    planned: dict[int, Path] | None = None,
) -> str:
    """The name before its ordinal and extension.

    A Live Photo video half under a custom format takes its still's name
    when the still sits in this folder under the same date, so the pair keeps
    one name whatever tie-breaker the still needed. The default format
    already pairs by the shared fragment and is left exactly as it was.
    """
    if name_format == DEFAULT_NAME_FORMAT:
        return f"{stem}-{fragment}"
    if decision is not None and decision.paired_with is not None and decision.paired_with != copy.id:
        going = (planned or {}).get(decision.paired_with)
        if going is not None:
            if going.parent == folder:
                return going.stem
            return render_name(name_format, stem=stem, source=copy.account, fingerprint=fragment, moment=moment)
        still = catalog.copy_by_id(decision.paired_with)
        if still is not None and catalog.is_placed(still) and Path(still.path).parent == folder:
            placed = placed_under(still, catalog)
            if placed is not None and local_moment(placed, zone) == moment:
                return Path(still.path).stem
    return render_name(name_format, stem=stem, source=copy.account, fingerprint=fragment, moment=moment)


# ----------------------------------------------------------------------
# Eligibility
# ----------------------------------------------------------------------


def _library_holder(copy: CopyRecord, catalog: Catalog, local_sources: frozenset[str]) -> CopyRecord | None:
    """The row already holding this file's bytes in the library, when the pair involves a local source.

    None when no other row's copy of these bytes is in the library, or when
    both rows are iCloud accounts (two library files, slice 5).
    """
    if not local_sources:
        return None
    for holder in catalog.library_copies_of(copy.sha256, exclude_file_id=copy.id):
        if copy.account not in local_sources and holder.account not in local_sources:
            continue
        if _holder_intact(holder, copy.sha256) is None:
            return holder
    return None


def _holder_intact(holder: CopyRecord, sha256: str) -> str | None:
    """None when the holder's library file is there and hashes to `sha256`, else why not."""
    path = Path(holder.path)
    try:
        if not path.is_file():
            return "holder_missing"
        actual = calculate_hash(path)
    except OSError as exc:
        return f"holder_unreadable: {exc}"
    if actual != sha256:
        return "holder_changed"
    return None


def _release_stale_marks(
    account: str, *, catalog: Catalog, sink: AuditSink, report: PlaceReport, dry_run: bool
) -> list[CopyRecord]:
    """Drop every duplicate mark of this account whose library copy no longer holds the bytes.

    A mark is kept while the row it names still has a finished placement at
    its current path and that file is on disk with the marked bytes. Returns
    the files whose marks were released (or would be, on a dry run).
    """
    released: list[CopyRecord] = []
    for copy, mark in catalog.duplicate_marks(account):
        if stop_requested():
            report.status = RunStatus.STOPPED
            break
        assert copy.id is not None
        holder = catalog.copy_by_id(mark.duplicate_of)
        if holder is None or holder.sha256 != copy.sha256 or not catalog.is_placed(holder):
            why = "holder_not_in_library"
        else:
            why = _holder_intact(holder, copy.sha256)
        if why is None:
            continue
        if catalog.owner_removed_copy_of(copy.sha256, exclude_file_id=copy.id) is not None:
            # The copy the mark named left because the owner removed the
            # picture, not because it was lost: the mark stands.
            continue
        if catalog.consolidation_member_for_file(mark.duplicate_of) is not None:
            # The copy the mark named was set aside by the owner choosing
            # another copy of the picture to keep. Filing this one would
            # bring back what that decision took out; the mark stands until
            # the consolidation is undone.
            continue
        report.released += 1
        released.append(copy)
        if not dry_run:
            catalog.clear_duplicate(copy.id)
        sink.emit(
            "place.duplicate_released",
            {
                "account": account,
                "asset_id": copy.asset_id,
                "file_id": copy.id,
                "path": copy.path,
                "duplicate_of": mark.duplicate_of,
                "library_path": mark.library_path,
                "reason": why,
                "message": "the library copy this mark named no longer holds these bytes; "
                "the staged copy is judged afresh",
                "dry_run": dry_run,
            },
        )
    return released


def _judge(
    copy: CopyRecord,
    catalog: Catalog,
    *,
    follow_pair: bool = True,
    this_run: frozenset[int] = frozenset(),
) -> Eligible | Hold | None:
    """What to do with one unplaced file: move it, hold it, or wait for `dates`.

    A Live Photo video half goes where its still goes. A still that was
    already in the library when this run started (not one of `this_run`, the
    files the run is walking) decides it outright: the video is eligible
    under the still's placement date (`paired_still`), whatever its own
    decision or answer says, and whatever a later `dates` pass made of the
    placed still. Otherwise the still's verdict wins whenever the still is held or
    placed under the owner's answer, so the pair is never split between
    staging and the library, whichever half the owner answered for.
    Otherwise a resolution the owner recorded
    for the file's current bytes wins over the decision. Without one, the
    decision's confidence decides, with the ambiguous-zone `medium` held
    like a conflict. A file with no current decision is held `unreadable`
    when its staging copy is missing or not the catalog's bytes (which is
    why `photoflow dates` could not decide it); when the copy is intact,
    None: `dates` has not reached it yet.
    """
    decision = catalog.current_date_for(copy)
    review = catalog.current_review_for(copy)
    if follow_pair and decision is not None and decision.paired_with is not None:
        still = catalog.copy_by_id(decision.paired_with)
        if still is not None and still.id != copy.id and still.id not in this_run:
            placed = placed_under(still, catalog)
            if placed is not None:
                return Eligible(reason=PLACED_WITH_STILL, chosen=placed, decision=decision)
        still_verdict = (
            _judge(still, catalog, follow_pair=False)
            if still is not None and still.id != copy.id
            else None
        )
        if isinstance(still_verdict, Hold):
            return Hold(still_verdict.reason, decision)
        if isinstance(still_verdict, Eligible) and still_verdict.reason in (
            PLACED_REVIEW_SET,
            PLACED_REVIEW_ACCEPTED,
        ):
            return Eligible(reason=still_verdict.reason, chosen=still_verdict.chosen, decision=decision)
    if review is not None and review.resolved:
        reason = (
            PLACED_REVIEW_ACCEPTED
            if (review.resolved_how or "").startswith("accepted")
            else PLACED_REVIEW_SET
        )
        assert review.resolved_date is not None
        return Eligible(reason=reason, chosen=review.resolved_date, decision=decision)
    if decision is None:
        if not _intact(Path(copy.path), copy.sha256):
            return Hold(HOLD_UNREADABLE, None)
        return None
    confidence = decision.confidence
    if confidence == CONFIDENCE_HIGH and decision.chosen:
        return Eligible(reason=PLACED_HIGH, chosen=decision.chosen, decision=decision)
    if confidence == CONFIDENCE_MEDIUM and decision.chosen:
        if is_ambiguous_zone(confidence, decision.note):
            return Hold(HOLD_AMBIGUOUS, decision)
        return Eligible(reason=PLACED_MEDIUM, chosen=decision.chosen, decision=decision)
    if confidence == CONFIDENCE_LOW:
        return Hold(HOLD_LOW, decision)
    if confidence == CONFIDENCE_CONFLICT:
        return Hold(HOLD_CONFLICT, decision)
    if confidence == CONFIDENCE_NONE:
        return Hold(HOLD_NO_EVIDENCE, decision)
    # A confidence this version does not know, or a chosen value missing
    # where one was expected: not placed on a guess.
    return Hold(HOLD_CONFLICT, decision)


def placed_under(still: CopyRecord, catalog: Catalog) -> str | None:
    """The date a file in the library was placed under, or None if it is not placed."""
    if still.id is None or not catalog.is_placed(still):
        return None
    for row in reversed(catalog.placements_for_file(still.id)):
        if row.state == PLACEMENT_DONE and row.dest_path == still.path:
            return row.chosen
    return None


def _hold(
    copy: CopyRecord,
    hold: Hold,
    *,
    account: str,
    catalog: Catalog,
    sink: AuditSink,
    report: PlaceReport,
    dry_run: bool,
) -> None:
    assert copy.id is not None
    decision = hold.decision
    candidates_json = decision.candidates_json if decision is not None else "[]"
    note = decision.note if decision is not None else ""
    if not dry_run:
        catalog.hold_for_review(
            ReviewRow(
                file_id=copy.id,
                sha256=copy.sha256,
                reason=hold.reason,
                confidence=decision.confidence if decision is not None else None,
                candidates_json=candidates_json,
                note=note,
            )
        )
    report.held += 1
    report.held_by_reason[hold.reason] = report.held_by_reason.get(hold.reason, 0) + 1
    _emit_item(
        sink, account, copy, OUTCOME_HELD, reason=hold.reason, message=hold.message,
        confidence=decision.confidence if decision is not None else None,
        candidates=_candidates(candidates_json), note=note, dry_run=dry_run,
    )


# ----------------------------------------------------------------------
# Naming
# ----------------------------------------------------------------------


def year_month(chosen: str, zone: tzinfo) -> tuple[str, str]:
    """`(YYYY, MM)` for one chosen date, read in the configured zone.

    A value with an offset is an instant and is converted; a wall clock
    without one is taken as written, which is what the owner's camera
    showed. A date-only value is a day in the zone.
    """
    moment = local_moment(chosen, zone)
    return f"{moment.year:04d}", f"{moment.month:02d}"


def local_moment(chosen: str, zone: tzinfo) -> datetime:
    """One chosen date as a wall clock in `zone` (see `year_month`); a date-only value is midnight."""
    moment = datetime.fromisoformat(chosen)
    if moment.tzinfo is not None:
        moment = moment.astimezone(zone)
    return moment


def library_name(stem: str, fragment: str, suffix: str, ordinal: int = 1) -> str:
    """`<stem>-<h8>.<ext>`, or `<stem>-<h8>-<n>.<ext>` for the n-th holder of that name."""
    tail = f"-{ordinal}" if ordinal > 1 else ""
    return f"{stem}-{fragment}{tail}{suffix}"


def library_path(library_root: Path, chosen: str, zone: tzinfo, name: str) -> Path:
    """The library path for one name under one chosen date. Pure, for tests and tooling."""
    year, month = year_month(chosen, zone)
    return library_root / year / month / name


def _stem_and_suffix(copy: CopyRecord, catalog: Catalog) -> tuple[str, str]:
    """The human-readable part of the name and its extension.

    The stem is iCloud's original filename from the inventory when there is
    one, else the staged filename's (a local-folder source, or a row
    migrated from v1; for a file already in the library, the name its first
    journal row says it was staged under). The extension is the staged file's own, lower-cased:
    a Live Photo's video half shares its asset's inventory filename
    (`IMG_0001.HEIC`) but was staged as `.MOV`, and lower-casing keeps a
    `.HEIC` and a `.heic` of one photo from becoming two names.
    """
    inventory = catalog.inventory_entry(copy.account, copy.asset_id)
    original = inventory.filename if inventory is not None and inventory.filename else None
    staged = Path(copy.path)
    if copy.id is not None and catalog.is_placed(copy):
        # A library copy being moved again (slice 12): its name comes from
        # where it was staged, not from the library name already carrying
        # the fragment, so a correction never yields `<stem>-<h8>-<h8>`.
        journal = catalog.placements_for_file(copy.id)
        if journal:
            staged = Path(journal[0].source_path)
    suffix = staged.suffix.lower()
    source_name = original or staged.name
    cleaned = _UNSAFE.sub("_", source_name).strip("._")
    if not cleaned:
        cleaned = _UNSAFE.sub("_", staged.name).strip("._") or "file"
    stem, dot, _ext = cleaned.rpartition(".")
    if not dot or not stem:
        stem = cleaned
    if not suffix and dot and _ext:
        suffix = f".{_ext.lower()}"
    return stem, suffix


def _fragment(
    copy: CopyRecord, decision: DateRow | None, catalog: Catalog, stills: dict[int, str]
) -> str:
    """The eight-hex-digit fragment: the file's own hash, or its Live Photo still's."""
    if decision is not None and decision.paired_with is not None:
        still_id = decision.paired_with
        if still_id not in stills:
            still = catalog.copy_by_id(still_id)
            stills[still_id] = (still.sha256 if still is not None else copy.sha256)[:8]
        return stills[still_id]
    return copy.sha256[:8]


def _free_destination(
    folder: Path,
    stem: str,
    fragment: str,
    suffix: str,
    copy: CopyRecord,
    catalog: Catalog,
    taken: set[str],
    *,
    with_id: bool = True,
) -> Path:
    """The first `<base>[-n].<ext>` under `folder` that this file may have.

    `stem` is the name's base (`<stem>-<h8>` under the default format); a
    format without `{id}` steps `<base>`, `<base>-<h8>`, `<base>-<h8>-2`.

    A path is this file's when its own row already names it (a move being
    resumed) or when no row owns it, no file sits at it, and no earlier
    file of this run claimed it. Anything else steps to the next ordinal.
    """
    ordinal = 1
    while True:
        candidate = folder / ordinal_name(stem, fragment, suffix, ordinal, with_id=with_id)
        key = candidate.as_posix()
        owner = catalog.copy_for_path(key)
        if owner is not None and owner.id == copy.id:
            return candidate
        if owner is None and key not in taken and not _exists(candidate):
            return candidate
        ordinal += 1


def _exists(path: Path) -> bool:
    try:
        return path.exists() or Path(str(path) + PARTIAL_SUFFIX).exists()
    except OSError:
        return True


# ----------------------------------------------------------------------
# The journaled move
# ----------------------------------------------------------------------


def _move(
    copy: CopyRecord,
    dest: Path,
    verdict: Eligible,
    *,
    account: str,
    catalog: Catalog,
    sink: AuditSink,
    rename: bool = False,
) -> str | Hold | Exception:
    """Journal, copy, verify, record, delete. One file.

    With `rename`, the copy, verify and delete are one rename on the same
    drive: the journal row is written first all the same, and recovery
    reads the two paths exactly as it does for a copy (the file is at one
    of them, never at neither). A rename that cannot be done (another
    drive, a name in the way) falls back to the copy.

    Returns `OUTCOME_PLACED`, a `Hold` (the source could not be read, or is
    not the catalog's bytes: held `unreadable` with the move rolled back),
    a `DeleteFailed` (the library copy is verified and recorded but the
    staging copy would not go: the journal row stays `recorded` for the next
    run to retry), or the exception that stopped the copy (rolled back,
    reported failed).
    """
    assert copy.id is not None
    source = Path(copy.path)
    placement_id = _journal(catalog, copy, source, dest, verdict)
    if rename and not source.is_file():
        # Gone, or moved by another run since the plan was made. Whatever is at `dest` is not this move's to remove.
        catalog.set_placement_state(placement_id, PLACEMENT_ROLLED_BACK, note="the file is not where the catalog has it")
        return OSError(f"{source} is not there")
    if rename and _rename_into(source, dest):
        _mark_copied(catalog, placement_id)
        try:
            _record(catalog, placement_id, copy, dest)
        except CatalogConflict as exc:
            _rollback(catalog, placement_id, dest, copy.sha256, note=str(exc), source=source)
            return exc
        _mark_done(catalog, placement_id)
        return OUTCOME_PLACED
    try:
        _copy_to_partial(source, dest, copy.sha256)
        _install(dest, copy.sha256)
        _mark_copied(catalog, placement_id)
    except SourceUnreadable as exc:
        _rollback(catalog, placement_id, dest, copy.sha256, note=str(exc))
        return Hold(HOLD_UNREADABLE, catalog.current_date_for(copy))
    except (CopyFailed, OSError) as exc:
        _rollback(catalog, placement_id, dest, copy.sha256, note=str(exc))
        return exc
    try:
        _record(catalog, placement_id, copy, dest)
    except CatalogConflict as exc:
        _rollback(catalog, placement_id, dest, copy.sha256, note=str(exc))
        return exc
    try:
        _delete_source(source, copy.sha256, dest)
    except DeleteFailed as exc:
        catalog.set_placement_state(placement_id, PLACEMENT_RECORDED, note=str(exc))
        return exc
    _mark_done(catalog, placement_id)
    return OUTCOME_PLACED


def _rename_into(source: Path, dest: Path) -> bool:
    """Rename `source` to `dest` when nothing is at `dest`. False when it was not done; the source is then untouched."""
    try:
        if not source.is_file() or source.is_symlink() or dest.exists() or dest.is_symlink():
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.parent.resolve() != dest.parent.absolute():
            return False  # a link or junction on the way: the copy path decides, never a rename through it
        if os.name == "nt":
            os.rename(source, dest)  # refuses an existing name on Windows
        else:
            os.link(source, dest)  # refuses an existing name; a plain rename would replace it
            source.unlink()
        return True
    except OSError:
        return False


def _journal(catalog: Catalog, copy: CopyRecord, source: Path, dest: Path, verdict: Eligible) -> int:
    """Step 1: the intent row, committed before anything touches the disk."""
    assert copy.id is not None
    return catalog.start_placement(
        file_id=copy.id,
        sha256=copy.sha256,
        source_path=source.as_posix(),
        dest_path=dest.as_posix(),
        reason=verdict.reason,
        chosen=verdict.chosen,
    )


def _copy_to_partial(source: Path, dest: Path, sha256: str) -> None:
    """Step 2a: stream the bytes to `<dest>.partial`, hashing on the way, then re-hash the partial.

    `SourceUnreadable` when the source cannot be opened or read, or when the
    bytes read are not the catalog's; `CopyFailed` when the partial cannot
    be written or does not re-hash to the source. Neither leaves a partial
    behind: the caller's rollback removes it.
    """
    partial = _partial_for(dest)
    try:
        partial.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CopyFailed(f"could not create the library folder: {exc}") from exc
    try:
        if not source.is_file():
            raise SourceUnreadable("the staging copy is not there, or is not a regular file")
        handle = source.open("rb")
    except OSError as exc:
        raise SourceUnreadable(f"the staging copy could not be opened: {exc}") from exc
    digest = hashlib.sha256()
    try:
        with handle, partial.open("wb") as out:
            while True:
                try:
                    chunk = handle.read(_CHUNK)
                except OSError as exc:
                    raise SourceUnreadable(f"the staging copy could not be read: {exc}") from exc
                if not chunk:
                    break
                digest.update(chunk)
                try:
                    out.write(chunk)
                except OSError as exc:
                    raise CopyFailed(f"the library copy could not be written: {exc}") from exc
    except OSError as exc:
        raise CopyFailed(f"the library copy could not be written: {exc}") from exc
    if digest.hexdigest() != sha256:
        raise SourceUnreadable("the staging copy's bytes are not the bytes the catalog recorded")
    try:
        copied = calculate_hash(partial)
    except OSError as exc:
        raise CopyFailed(f"the library copy could not be re-read: {exc}") from exc
    if copied != sha256:
        raise CopyFailed("the library copy did not re-hash to the catalog's value")
    try:
        shutil.copystat(source, partial)
    except OSError:
        # Timestamps are a courtesy; the bytes are what is verified.
        pass


def _install(dest: Path, sha256: str) -> None:
    """Step 2b: rename the verified partial to its final name.

    A file already at `dest` with these exact bytes is a copy an earlier
    attempt installed before it could say so: it stands, and the partial is
    dropped. Any other file at `dest` is never overwritten.
    """
    partial = _partial_for(dest)
    if dest.exists():
        if dest.is_file() and calculate_hash(dest) == sha256:
            partial.unlink(missing_ok=True)
            return
        raise CopyFailed(f"a different file already sits at {dest.as_posix()}")
    os.replace(partial, dest)


def _mark_copied(catalog: Catalog, placement_id: int) -> None:
    """Step 2c: the journal says the library copy exists and is verified."""
    catalog.set_placement_state(placement_id, PLACEMENT_COPIED)


def _record(catalog: Catalog, placement_id: int, copy: CopyRecord, dest: Path) -> None:
    """Step 3: the catalog names the library copy, with the journal, in one transaction."""
    assert copy.id is not None
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest.as_posix())


def _delete_source(source: Path, sha256: str, dest: Path) -> None:
    """Step 4a: remove the staging copy, and only a staging copy that is these bytes.

    A file at the staging path that is not the catalog's bytes is somebody
    else's doing and is left exactly as found. A staging copy that cannot be
    read or will not go (a Windows sharing violation, a permission) is
    `DeleteFailed`: the library copy is verified and recorded, so nothing is
    rolled back, but the move is not finished either and the caller keeps
    the journal row open for the next run to retry. The source is never the
    library copy itself.
    """
    if os.path.abspath(source) == os.path.abspath(dest):
        raise DeleteFailed("the staging path names the library copy; nothing deleted")
    try:
        if source.is_file() and calculate_hash(source) == sha256:
            source.unlink()
    except OSError as exc:
        raise DeleteFailed(
            f"the library copy is verified and recorded but the staging copy could not be "
            f"deleted: {exc}; the next run retries"
        ) from exc


def _mark_done(catalog: Catalog, placement_id: int) -> None:
    """Step 4b: the move is complete."""
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)


def _rollback(
    catalog: Catalog, placement_id: int, dest: Path, sha256: str, *, note: str, source: Path | None = None
) -> None:
    """Abandon a move whose library copy is not yet recorded. The staging copy is untouched.

    Removes the partial, and a copy at `dest` only when it is these bytes
    and no catalog row owns it (so it can only be this move's own copy).
    `source` is the path the move started from: when it is given and the
    file is no longer there (the move was a rename), the copy at `dest` is
    the only one and is moved back, never deleted.
    """
    _partial_for(dest).unlink(missing_ok=True)
    try:
        if source is not None and not source.exists() and not source.is_symlink() and dest.is_file():
            # The move was a rename into a name nothing held, so the file at `dest` is this one and the only copy.
            source.parent.mkdir(parents=True, exist_ok=True)
            os.rename(dest, source)
        elif (
            dest.is_file()
            and catalog.copy_for_path(dest.as_posix()) is None
            and calculate_hash(dest) == sha256
        ):
            if source is not None and not _intact(source, sha256):
                if not source.exists() and not source.is_symlink():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(dest, source)
            else:
                dest.unlink()
    except OSError:
        pass
    catalog.set_placement_state(placement_id, PLACEMENT_ROLLED_BACK, note=note)


def _partial_for(dest: Path) -> Path:
    return dest.with_name(dest.name + PARTIAL_SUFFIX)


# ----------------------------------------------------------------------
# Recovery
# ----------------------------------------------------------------------


def _recover(
    row: PlacementRow, *, account: str, catalog: Catalog, sink: AuditSink, report: PlaceReport
) -> None:
    """Finish or roll back one move an earlier process left open.

    The library copy, when it exists and re-hashes to the catalog's value,
    decides it: the move completes from wherever it stopped. Otherwise the
    staging copy, when intact, is what the catalog goes on naming and the
    move is rolled back (the file is placed afresh this same run). Neither
    intact is reported and never papered over.
    """
    source = Path(row.source_path)
    dest = Path(row.dest_path)
    dest_ok = _intact(dest, row.sha256)
    source_ok = _intact(source, row.sha256)
    _partial_for(dest).unlink(missing_ok=True)
    fields: dict[str, object] = {
        "account": account,
        "placement_id": row.id,
        "file_id": row.file_id,
        "found_state": row.state,
        "source_path": row.source_path,
        "dest_path": row.dest_path,
        "reason": row.reason,
        "chosen": row.chosen,
    }
    if dest_ok:
        if row.state in (PLACEMENT_INTENT, PLACEMENT_COPIED):
            if row.state == PLACEMENT_INTENT:
                _mark_copied(catalog, row.id)
            try:
                catalog.record_placed(row.id, file_id=row.file_id, dest_path=row.dest_path)
            except CatalogConflict as exc:
                # The name was taken by another row while this move slept.
                # Our copy is removed and the file is placed afresh below.
                _rollback(catalog, row.id, dest, row.sha256, note=str(exc), source=source)
                report.rolled_back += 1
                sink.emit("place.recovered", {**fields, "outcome": "rolled_back", "message": str(exc)})
                return
        try:
            _delete_source(source, row.sha256, dest)
        except DeleteFailed as exc:
            # Verified and recorded, but the staging copy is still there.
            # The row stays `recorded` and is retried next run; the file is
            # not placed again this run.
            catalog.set_placement_state(row.id, PLACEMENT_RECORDED, note=str(exc))
            report.failed += 1
            sink.emit("place.recovered", {**fields, "outcome": "failed", "message": str(exc)})
            return
        _mark_done(catalog, row.id)
        report.recovered += 1
        sink.emit("place.recovered", {**fields, "outcome": "completed"})
        return
    if source_ok:
        if row.state == PLACEMENT_RECORDED:
            catalog.revert_placed(
                row.id, file_id=row.file_id, source_path=row.source_path,
                note="library copy missing or not the recorded bytes; staging copy kept",
            )
        else:
            _rollback(
                catalog, row.id, dest, row.sha256,
                note="library copy missing or not the recorded bytes; staging copy kept",
            )
        report.rolled_back += 1
        sink.emit("place.recovered", {**fields, "outcome": "rolled_back"})
        return
    # Neither copy is the recorded bytes. Nothing is deleted; the journal
    # row is closed so it is not retried forever, and the file is left to
    # `photoflow verify`, which reports it at whichever path the catalog
    # names and repairs it from the source when it can.
    catalog.set_placement_state(
        row.id, PLACEMENT_ROLLED_BACK,
        note="neither the staging copy nor the library copy is the recorded bytes",
    )
    report.failed += 1
    sink.emit(
        "place.recovered",
        {
            **fields,
            "outcome": "failed",
            "message": "neither copy is the recorded bytes; run photoflow verify",
        },
    )


def _intact(path: Path, sha256: str) -> bool:
    try:
        return path.is_file() and calculate_hash(path) == sha256
    except OSError:
        return False


# ----------------------------------------------------------------------
# Audit and summary
# ----------------------------------------------------------------------


def _candidates(candidates_json: str) -> list[object]:
    try:
        loaded = json.loads(candidates_json)
    except ValueError:
        return []
    return loaded if isinstance(loaded, list) else []


def _emit_item(
    sink: AuditSink,
    account: str,
    copy: CopyRecord,
    outcome: str,
    *,
    reason: str,
    chosen: str | None = None,
    dest: Path | None = None,
    year: str | None = None,
    month: str | None = None,
    message: str | None = None,
    confidence: str | None = None,
    candidates: list[object] | None = None,
    note: str | None = None,
    dry_run: bool = False,
) -> None:
    fields: dict[str, object] = {
        "account": account,
        "asset_id": copy.asset_id,
        "role": copy.role,
        "file_id": copy.id,
        "path": copy.path,
        "outcome": outcome,
        "reason": reason,
    }
    if chosen is not None:
        fields["chosen"] = chosen
    if dest is not None:
        fields["dest_path"] = dest.as_posix()
    if year is not None:
        fields["year"] = year
        fields["month"] = month
    if confidence is not None:
        fields["confidence"] = confidence
    if candidates is not None:
        fields["candidates"] = candidates
    if note:
        fields["note"] = note
    if message is not None:
        fields["message"] = message
    if dry_run:
        fields["dry_run"] = True
    sink.emit("place.item", fields)


def _finish(
    sink: AuditSink,
    account: str,
    report: PlaceReport,
    stream: TextIO,
    catalog: Catalog,
    run_id: int | None,
) -> PlaceReport:
    counts: Mapping[str, object] = report.counts()
    if run_id is not None:
        ledger_status = "stopped" if report.status is RunStatus.STOPPED else (RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE)
        catalog.finish_run(
            run_id, status=ledger_status, counts={**counts, "run_status": str(report.status)}
        )
    sink.emit(
        "place.finished",
        {"account": account, "status": str(report.status), "run_row": run_id, **counts},
    )
    print(summary_line(account, report), file=stream)
    if report.held:
        by_reason = ", ".join(
            f"{reason} {count}" for reason, count in sorted(report.held_by_reason.items())
        )
        print(
            f"{report.held} file(s) held for review ({by_reason}). "
            f"Run: photoflow review --account {account}",
            file=stream,
        )
    undecided = report.pending - report.videos_waiting
    if undecided > 0:
        print(
            f"{undecided} file(s) have no date decision yet. "
            f"Run: photoflow dates --account {account}",
            file=stream,
        )
    if report.videos_waiting:
        print(
            f"{report.videos_waiting} video(s) are waiting in staging: the videos folder cannot be reached. "
            "Nothing is lost; the next run files them once the folder is back.",
            file=stream,
        )
    if report.message:
        print(report.message, file=stream)
    return report


def summary_line(account: str, report: PlaceReport) -> str:
    mode = "place dry run" if report.dry_run else "place"
    duplicates = f", duplicates {report.duplicates}" if report.duplicates else ""
    released = f", released {report.released}" if report.released else ""
    return (
        f"{account}: {mode} {report.status} "
        f"(candidates {report.candidates}, placed {report.placed}, held {report.held}, "
        f"pending {report.pending}, recovered {report.recovered}, "
        f"rolled back {report.rolled_back}, failed {report.failed}{duplicates}{released})"
    )


#: Steps of the move, by name, for a test that interrupts the process at
#: each boundary by wrapping the step. Production code calls the functions
#: directly; the table documents the sequence.
STEPS: tuple[tuple[str, Callable[..., object]], ...] = (
    ("journal", _journal),
    ("copy", _copy_to_partial),
    ("install", _install),
    ("mark_copied", _mark_copied),
    ("record", _record),
    ("delete", _delete_source),
    ("mark_done", _mark_done),
)
