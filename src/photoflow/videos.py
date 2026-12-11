"""A folder of their own for videos: which tree a video belongs in, and the moves between the two. No Qt.

`[paths] videos_root` gives videos a second library tree,
`<videos_root>/<YYYY>/<MM>/<name>`, beside the photos under
`library_root`. `photoflow place` files a new video there
(`photoflow.place.destination_root`); this module is everything else:

* **The plan** (`plan_moves`). Every video already in the library whose
  tree is not the one the config asks for, with the bytes it will take and
  the room there is. Nothing moves to make a plan; the Settings sheet and
  `photoflow videos` show it before the owner decides.
* **The move** (`move_videos`). Each planned video goes to the same year and
  month folder of the other tree, under the name it has, through the
  placement journal (`photoflow.place.move_placed`: intent, copy to a
  partial, verify, rename, record, delete the source, done), with reason
  `video_moved`. A crash at any step is recovered by whichever command runs
  next; a video is never in neither tree and never deleted before its copy
  has re-hashed to the catalog's value. Stop is honoured between videos.
* **Found later** (`move_found`). A video the owner copies into the photos
  folder is adopted where it sits by the folder scan, then moved to the
  videos tree by that same scan, and reported so the window can say so and
  offer to put it back.
* **Put back** (`put_back`). The named videos return to the path their last
  `video_moved` move took them from. A video put back is a placed file the
  scan already knows, so it is not moved a second time.

The rule for which tree is `destination_root`'s: a video goes to the videos
folder; a Live Photo's video half stays beside its still unless
`[library] live_clips_with_photo` is false. The same functions serve every
change of the two settings: a caller that is changing the folder, or
turning it off, names the folder the videos are in now (`previous_root`),
because once the config no longer names it the catalog cannot tell that
tree from any other folder. With it, turning the setting off plans the
moves back beside the photos, and a new folder plans the moves from the
old one.

Only video files are ever moved here, and only between the two trees. A
videos folder that cannot be reached plans nothing and moves nothing.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.catalog import PLACEMENT_DONE, Catalog, CopyRecord
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import CONFIDENCE_HIGH, CONFIDENCE_MEDIUM
from photoflow.naming import DEFAULT_FOLDER_LAYOUT, parse_folder, render_folder
from photoflow.place import (
    DeleteFailed,
    OUTCOME_PLACED,
    PLACED_VIDEO_MOVED,
    Eligible,
    PlaceReport,
    VideoRouting,
    destination_root,
    is_live_clip,
    is_video,
    move_placed,
    recover_open_moves,
    root_available,
    tree_root_of,
    local_moment,
)
from photoflow.stop import stop_requested

__all__ = [
    "PlannedMove",
    "VideoMoveReport",
    "VideoPlan",
    "free_bytes",
    "move_found",
    "move_videos",
    "plan_moves",
    "put_back",
]

_YEAR = re.compile(r"^\d{4}$")
_MONTH = re.compile(r"^\d{2}")


@dataclass(frozen=True)
class PlannedMove:
    """One video and the path it would move to."""

    copy: CopyRecord
    dest: Path
    #: The tree it is going to: the videos folder, or the library when it is going back.
    to_videos: bool


@dataclass
class VideoPlan:
    """What a move between the trees would do, before anything moves."""

    videos_root: Path | None
    moves: list[PlannedMove] = field(default_factory=list)
    #: The bytes the moves copy.
    bytes: int = 0
    #: Live Photo video halves that stay beside their stills.
    clips_staying: int = 0
    #: Videos already in the tree they belong in.
    in_place: int = 0
    #: Videos not in the library yet (held for a date, or not filed): `place` routes them when it files them.
    waiting: int = 0
    #: Whether every tree a move would write to can be reached.
    available: bool = True
    #: Free bytes where the moves would land, or None when that cannot be read.
    free: int | None = None

    @property
    def to_videos(self) -> int:
        return sum(1 for move in self.moves if move.to_videos)

    @property
    def to_photos(self) -> int:
        return len(self.moves) - self.to_videos

    @property
    def fits(self) -> bool:
        return self.free is None or self.bytes <= self.free


@dataclass
class VideoMoveReport:
    """The outcome of one move between the trees."""

    status: RunStatus = RunStatus.OK
    planned: int = 0
    moved: int = 0
    failed: int = 0
    skipped: int = 0
    stopped: bool = False
    moved_ids: list[int] = field(default_factory=list)
    message: str = ""

    def counts(self) -> dict[str, object]:
        return {
            "planned": self.planned, "moved": self.moved, "failed": self.failed,
            "skipped": self.skipped, "stopped": self.stopped,
        }


def _size(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def free_bytes(root: Path) -> int | None:
    """Free bytes on the drive a folder is (or would be) on, or None when nothing of its path exists."""
    probe = root
    for _ in range(64):
        try:
            if probe.exists():
                return int(shutil.disk_usage(probe).free)
        except OSError:
            return None
        if probe.parent == probe:
            break
        probe = probe.parent
    return None


def plan_moves(
    config, catalog: Catalog, *, only: Iterable[int] | None = None, previous_root: Path | None = None
) -> VideoPlan:
    """Every placed video whose tree is not the one the config asks for. Reads the catalog only.

    `config` is `photoflow.cli.Config`, typed loosely; `library_root`,
    `videos_root`, `live_clips_with_photo` and `period.timezone` are read.
    `only` narrows the plan to some file ids. `previous_root` is the videos
    folder the config named until now, when the caller is changing it.
    """
    routing = VideoRouting.of(config)
    library_root = Path(config.library_root)
    zone = ZoneInfo(config.period.timezone)
    plan = VideoPlan(videos_root=routing.root)
    wanted_ids = frozenset(only) if only is not None else None
    taken: set[str] = set()
    placed_ids: set[int] = set()
    for copy in catalog.placed_copies():
        if copy.id is None:
            continue
        placed_ids.add(copy.id)
        if not is_video(copy) or (wanted_ids is not None and copy.id not in wanted_ids):
            continue
        decision = catalog.current_date_for(copy)
        current = tree_root_of(copy.path, library_root=library_root, videos_root=routing.root)
        if current == library_root and previous_root is not None:
            current = tree_root_of(copy.path, library_root=library_root, videos_root=Path(previous_root))
        wanted = destination_root(copy, decision, library_root=library_root, videos=routing)
        clip = is_live_clip(copy, decision)
        if wanted == current:
            if clip and routing.root is not None and routing.clips_with_photo:
                plan.clips_staying += 1
            else:
                plan.in_place += 1
            continue
        dest = _destination(
            copy, decision, current=current, wanted=wanted, clip=clip, zone=zone, catalog=catalog, taken=taken,
            folder_layout=getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
        )
        if dest is None:
            plan.in_place += 1
            continue
        taken.add(dest.as_posix())
        plan.moves.append(PlannedMove(copy=copy, dest=dest, to_videos=routing.root is not None and wanted == routing.root))
        plan.bytes += int(copy.byte_size or 0)
    if wanted_ids is None:
        for account in _source_names(config):
            plan.waiting += sum(
                1 for copy in catalog.unplaced_files(account) if is_video(copy) and copy.id not in placed_ids
            )
    targets = {library_root if not move.to_videos else routing.root for move in plan.moves}
    plan.available = all(root is not None and root_available(root) for root in targets)
    if routing.root is not None and not plan.moves:
        plan.available = root_available(routing.root)
    # Room is counted where the larger share of the bytes lands: one drive in
    # the usual case (every move goes the same way).
    if plan.moves:
        landing = routing.root if plan.to_videos >= plan.to_photos and routing.root is not None else library_root
        plan.free = free_bytes(landing)
    elif routing.root is not None:
        plan.free = free_bytes(routing.root)
    return plan


def _source_names(config) -> list[str]:
    """Every source that can hold a staged file: the accounts and the local folders."""
    names = [account.name for account in getattr(config, "accounts", ())]
    names.extend(source.name for source in getattr(config, "local_sources", ()))
    return names


def _destination(
    copy: CopyRecord, decision, *, current: Path, wanted: Path, clip: bool, zone, catalog: Catalog, taken: set[str],
    folder_layout: str = DEFAULT_FOLDER_LAYOUT,
) -> Path | None:
    """The path in the other tree: the same year and month folder, the same name, the next free `-n` if taken.

    A Live Photo half going back to the library goes to its still's folder.
    A file not sitting in a year and month folder (one the owner copied in
    anywhere) takes the folder of its date when the date is trusted, and
    otherwise keeps the folders it sits in.
    """
    path = Path(copy.path)
    if clip and decision is not None and decision.paired_with is not None:
        still = catalog.copy_by_id(decision.paired_with)
        if still is not None and catalog.is_placed(still):
            still_path = Path(still.path)
            if still_path.as_posix().startswith(wanted.as_posix().rstrip("/") + "/"):
                return _free(still_path.parent, path.name, copy, catalog, taken)
    try:
        relative = path.relative_to(current)
    except ValueError:
        relative = Path(path.name)
    parts = relative.parent.parts
    if folder_layout == DEFAULT_FOLDER_LAYOUT:
        shaped = len(parts) == 2 and bool(_YEAR.match(parts[0])) and bool(_MONTH.match(parts[1]))
    else:
        shaped = parse_folder(folder_layout, parts) is not None
    if not shaped:
        if decision is not None and decision.chosen and decision.confidence in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM):
            try:
                folders = render_folder(folder_layout, local_moment(decision.chosen, zone))
            except ValueError:
                folders = ()
            if folders:
                return _free(wanted.joinpath(*folders), path.name, copy, catalog, taken)
    return _free(wanted / relative.parent, path.name, copy, catalog, taken)


def _free(folder: Path, name: str, copy: CopyRecord, catalog: Catalog, taken: set[str]) -> Path:
    """`folder/name`, or `name-2`, `name-3`... when the path is on disk, in the catalog or already claimed."""
    candidate = folder / name
    stem, suffix = candidate.stem, candidate.suffix
    counter = 1
    while True:
        key = candidate.as_posix()
        owner = catalog.copy_for_path(key)
        if owner is not None and owner.id == copy.id:
            return candidate
        if owner is None and key not in taken and not _exists(candidate):
            return candidate
        counter += 1
        candidate = folder / f"{stem}-{counter}{suffix}"


def _exists(path: Path) -> bool:
    try:
        return path.exists() or path.is_symlink() or Path(str(path) + ".partial").exists()
    except OSError:
        return True


def _chosen_of(catalog: Catalog, copy: CopyRecord) -> str:
    """The date the file's current folder was chosen under: the newest finished move to its path."""
    if copy.id is not None:
        for row in reversed(catalog.placements_for_file(copy.id)):
            if row.state == PLACEMENT_DONE and row.dest_path == copy.path and row.chosen:
                return row.chosen
    decision = catalog.current_date_for(copy)
    return decision.chosen if decision is not None and decision.chosen else ""


def move_videos(
    config,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
    only: Iterable[int] | None = None,
    previous_root: Path | None = None,
    via: str = "cli",
) -> VideoMoveReport:
    """Carry out the plan: every placed video not in its tree moves to it, one journaled move each.

    A plan whose target cannot be reached, or does not fit, is refused
    whole with the reason and nothing moves. A move that fails is rolled
    back by the journal with the video where it was, counted `failed`, and
    the run is `INCOMPLETE`; a rerun plans only what is still out of place.
    """
    report = VideoMoveReport()
    plan = plan_moves(config, catalog, only=only, previous_root=previous_root)
    report.planned = len(plan.moves)
    sink.emit(
        "videos.started",
        {
            "videos_root": plan.videos_root.as_posix() if plan.videos_root is not None else None,
            "planned": len(plan.moves), "bytes": plan.bytes, "via": via,
        },
    )
    if plan.moves and not plan.available:
        report.status = RunStatus.INCOMPLETE
        report.skipped = len(plan.moves)
        report.message = "the folder the videos would move to cannot be reached; nothing was moved"
    elif plan.moves and not plan.fits:
        report.status = RunStatus.INCOMPLETE
        report.skipped = len(plan.moves)
        report.message = (
            f"not enough room: the videos need {_size(plan.bytes)} and {_size(plan.free or 0)} is free; nothing was moved"
        )
    else:
        _carry_out(plan.moves, report, catalog=catalog, sink=sink)
    return _finish(report, sink, stream)


def _carry_out(moves: Sequence[PlannedMove], report: VideoMoveReport, *, catalog: Catalog, sink: AuditSink) -> None:
    place_report = PlaceReport(status=RunStatus.OK)
    for account in sorted({move.copy.account for move in moves}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=place_report)
    for move in moves:
        if stop_requested():
            report.stopped = True
            break
        copy = catalog.copy_by_id(move.copy.id or 0)
        if copy is None or copy.path != move.copy.path or not catalog.is_placed(copy):
            # Recovery or another command moved it since the plan was made.
            report.skipped += 1
            continue
        outcome = move_placed(
            copy, move.dest,
            Eligible(reason=PLACED_VIDEO_MOVED, chosen=_chosen_of(catalog, copy), decision=catalog.current_date_for(copy)),
            account=copy.account, catalog=catalog, sink=sink, report=place_report,
        )
        if outcome is OUTCOME_PLACED or isinstance(outcome, DeleteFailed):
            # Verified and recorded at the new place; an original that could
            # not be deleted yet is finished by the journal on the next run.
            report.moved += 1
            report.moved_ids.append(copy.id or 0)
        else:
            report.failed += 1
    if report.failed:
        report.status = RunStatus.INCOMPLETE
        report.message = f"{report.failed} video(s) did not finish moving and are where they were; run it again to retry"
    elif report.stopped:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current video. Run it again to carry on."


def _finish(report: VideoMoveReport, sink: AuditSink, stream: TextIO) -> VideoMoveReport:
    sink.emit("videos.finished", {"status": str(report.status), **report.counts(), "moved_file_ids": list(report.moved_ids)})
    print(
        f"videos: {report.status} (planned {report.planned}, moved {report.moved}, "
        f"failed {report.failed}, skipped {report.skipped})",
        file=stream,
    )
    if report.message:
        print(report.message, file=stream)
    return report


def move_found(
    config, file_ids: Sequence[int], *, catalog: Catalog, sink: AuditSink, stream: TextIO
) -> VideoMoveReport:
    """Move the videos the folder scan just adopted in the photos folder to the videos tree.

    Nothing happens with no videos folder set, or with one that cannot be
    reached or has no room (the videos stay where the owner put them, in the
    library, and `photoflow videos move` offers them later).
    """
    report = VideoMoveReport()
    if not file_ids or getattr(config, "videos_root", None) is None:
        return report
    plan = plan_moves(config, catalog, only=file_ids)
    moves = [move for move in plan.moves if move.to_videos]
    report.planned = len(moves)
    if not moves:
        return report
    if not plan.available or not plan.fits:
        report.skipped = len(moves)
        report.status = RunStatus.INCOMPLETE
        report.message = "videos found in the photos folder were left there: the videos folder cannot take them now"
        sink.emit("videos.found_left", {"file_ids": [move.copy.id for move in moves], "message": report.message})
        return report
    sink.emit("videos.started", {"videos_root": plan.videos_root.as_posix() if plan.videos_root else None, "planned": len(moves), "bytes": plan.bytes, "via": "scan"})
    _carry_out(moves, report, catalog=catalog, sink=sink)
    if report.moved_ids:
        catalog.note_found_videos(report.moved_ids)
    return _finish(report, sink, stream)


def _under_a_root(config, path: Path) -> bool:
    """Whether `path`, as written with `..` collapsed, is inside the photos folder or the videos folder."""
    import os

    lexical = Path(os.path.normpath(path.as_posix())).as_posix()
    roots = [Path(config.library_root)] + ([Path(config.videos_root)] if getattr(config, "videos_root", None) is not None else [])
    return any(lexical.startswith(Path(os.path.normpath(root.as_posix())).as_posix().rstrip("/") + "/") for root in roots)


def put_back(
    config, file_ids: Sequence[int], *, catalog: Catalog, sink: AuditSink, stream: TextIO
) -> VideoMoveReport:
    """Return each named video to the path its last move between the trees took it from."""
    report = VideoMoveReport()
    place_report = PlaceReport(status=RunStatus.OK)
    copies = [copy for copy in (catalog.copy_by_id(file_id) for file_id in dict.fromkeys(file_ids)) if copy is not None]
    report.planned = len(copies)
    for account in sorted({copy.account for copy in copies}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=place_report)
    taken: set[str] = set()
    for stale in copies:
        if stop_requested():
            report.stopped = True
            break
        copy = catalog.copy_by_id(stale.id or 0)
        origin = _moved_from(catalog, copy) if copy is not None else None
        if copy is None or origin is None or not catalog.is_placed(copy):
            report.skipped += 1
            continue
        if not _under_a_root(config, origin):
            # The journal names a place outside the folders the settings
            # name now (they were changed since): nothing is written there.
            report.skipped += 1
            continue
        if not root_available(origin.parent):
            report.failed += 1
            continue
        dest = _free(origin.parent, origin.name, copy, catalog, taken)
        taken.add(dest.as_posix())
        outcome = move_placed(
            copy, dest,
            Eligible(reason=PLACED_VIDEO_MOVED, chosen=_chosen_of(catalog, copy), decision=catalog.current_date_for(copy)),
            account=copy.account, catalog=catalog, sink=sink, report=place_report,
        )
        if outcome is OUTCOME_PLACED or isinstance(outcome, DeleteFailed):
            # Verified and recorded at the new place; an original that could
            # not be deleted yet is finished by the journal on the next run.
            report.moved += 1
            report.moved_ids.append(copy.id or 0)
        else:
            report.failed += 1
    # Put back or not, the owner has now dealt with the notice for these.
    catalog.acknowledge_found_videos(copy.id for copy in copies if copy.id is not None)
    if report.failed:
        report.status = RunStatus.INCOMPLETE
        report.message = f"{report.failed} video(s) could not be put back and are where they were"
    return _finish(report, sink, stream)


def _moved_from(catalog: Catalog, copy: CopyRecord) -> Path | None:
    """Where the video's last finished move between the trees took it from, if that is the move it sits under."""
    for row in reversed(catalog.placements_for_file(copy.id or 0)):
        if row.state == PLACEMENT_DONE and row.dest_path == copy.path:
            return Path(row.source_path) if row.reason == PLACED_VIDEO_MOVED else None
    return None
