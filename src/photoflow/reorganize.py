"""The library following its folder layout and file name format. No Qt.

`[library] folder_layout` and `[library] name_format` say where a file is
filed and what it is called. `photoflow place` applies them to a new file;
this module applies them to the files already in the photos folder and the
videos folder, whenever the owner changes either one.

* **The plan** (`plan_moves`). Every placed photo and video whose path is
  not the one the layout and the name format give it, with the path it
  would take. Nothing moves to make a plan, and a plan can be made for a
  layout the config does not hold yet, so the owner sees the count and a
  few of his own files before he decides.
* **The move** (`reorganize`). Each planned file goes to its new path
  through the placement journal (`photoflow.place.move_placed`, reason
  `reorganized`). Both paths are in one tree, so the move is a rename where
  the drive allows it: no second copy, and a synced folder sees a move. A
  crash at any step is recovered by whichever command runs next; a file is
  always at one path or the other. Stop is honoured between files, and a
  rerun plans only what is still out of place.
* **The record** (`apply_change`, the `layout_changes` table). Each change
  the owner applies is one row: what it changed from and to, and whether
  its reorganize has finished. The open row is a reorganize still owed,
  which `photoflow place` finishes before it files anything new, so the
  library is not left in two layouts. The rows are also the earlier
  layouts (`earlier_layouts`); going back is applying one of them.

What moves, and what does not:

* A file PhotoFlow filed takes the folder of the date it is filed under
  and the name the format gives it. A Live Photo's video half follows its
  still.
* A file the owner copied in by hand keeps its name and the month he
  filed it under, written the new layout's way. One in a folder of his own
  making (not a layout's shape) stays put.
* A file stays in its own tree: photos under the photos folder, videos
  under the videos folder (`photoflow.videos` moves between them).
* Removed is not reorganized. Files that are not photos or videos are not
  PhotoFlow's and are never touched; a folder left empty is removed, and
  one still holding such files stays.
"""

from __future__ import annotations

import contextlib
import io
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.catalog import PLACEMENT_REASON_ADOPTED, Catalog, CopyRecord, LayoutChangeRow
from photoflow.consolidate import set_aside_root, whoami
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import CONFIDENCE_HIGH, CONFIDENCE_MEDIUM
from photoflow.naming import (
    DEFAULT_FOLDER_LAYOUT,
    DEFAULT_NAME_FORMAT,
    FolderLayoutError,
    layout_parts,
    parse_folder,
    render_folder,
    validate_folder_layout,
)
from photoflow.place import (
    DeleteFailed,
    OUTCOME_PLACED,
    PLACED_REORGANIZED,
    Eligible,
    PlaceReport,
    _stills_first,
    is_video,
    library_destination,
    local_moment,
    move_placed,
    placed_under,
    recover_open_moves,
    root_available,
    wanted_date,
)
from photoflow.stop import stop_requested

__all__ = [
    "EarlierLayout",
    "LayoutPlan",
    "PlannedMove",
    "ReorganizeReport",
    "apply_change",
    "earlier_layouts",
    "last_applied",
    "note_config",
    "plan_moves",
    "reorganize",
    "settle_files",
]

#: How many earlier layout and name pairs the owner can go back to.
EARLIER_KEPT = 3
#: A progress record is written every this many files, for the window to show how far it is.
PROGRESS_EVERY = 50
#: How many of the owner's own files a plan carries as before-and-after examples.
SAMPLES = 3


@dataclass(frozen=True)
class PlannedMove:
    copy: CopyRecord
    dest: Path
    chosen: str
    #: The owner filed it by hand (the folder scan adopted it): it stays so after the move.
    hand: bool = False


@dataclass
class LayoutPlan:
    """What applying a layout and a name format would move. Nothing has moved."""

    folder_layout: str
    name_format: str
    moves: list[PlannedMove] = field(default_factory=list)
    in_place: int = 0
    #: Hand-placed files without a trusted date: they stay where the owner put them.
    left: int = 0
    photos: int = 0
    videos: int = 0
    #: False when a tree a move would land in cannot be reached.
    available: bool = True

    def samples(self) -> list[tuple[str, str]]:
        """A few `(path now, path after)` pairs, from different folders where there are some."""
        picked: list[tuple[str, str]] = []
        seen: set[str] = set()
        for move in self.moves:
            folder = move.dest.parent.as_posix()
            if folder in seen:
                continue
            seen.add(folder)
            picked.append((move.copy.path, move.dest.as_posix()))
            if len(picked) == SAMPLES:
                return picked
        for move in self.moves:
            pair = (move.copy.path, move.dest.as_posix())
            if pair not in picked:
                picked.append(pair)
            if len(picked) == SAMPLES:
                break
        return picked

    def counts(self) -> dict[str, object]:
        return {
            "planned": len(self.moves), "photos": self.photos, "videos": self.videos,
            "in_place": self.in_place, "left": self.left,
        }


@dataclass
class ReorganizeReport:
    status: RunStatus = RunStatus.OK
    planned: int = 0
    moved: int = 0
    failed: int = 0
    skipped: int = 0
    stopped: bool = False
    #: Old folders that still hold files PhotoFlow does not track, so they were left in place.
    folders_left: list[str] = field(default_factory=list)
    message: str = ""

    def counts(self) -> dict[str, object]:
        return {
            "planned": self.planned, "moved": self.moved, "failed": self.failed,
            "skipped": self.skipped, "stopped": self.stopped, "folders_left": len(self.folders_left),
        }


@dataclass(frozen=True)
class EarlierLayout:
    folder_layout: str
    name_format: str
    #: When the owner moved on from it (ISO, UTC).
    until: str


def _really_under(path: Path, root: Path) -> bool:
    """Whether `path`, with every link and junction on the way followed, is still inside `root`."""
    try:
        return path.resolve() != root.resolve() and path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _stays_inside(dest: Path, roots: list[Path]) -> bool:
    """Whether a file at `dest` (there now, or about to be written) is really inside its root: no link or junction on the way leads out."""
    root = next((r for r in roots if _under(dest, r)), None)
    if root is None:
        return False
    folder = dest.parent
    while folder != root and not folder.exists():
        folder = folder.parent
    try:
        return folder.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _under(path: Path, root: Path) -> bool:
    return path.as_posix().startswith(root.as_posix().rstrip("/") + "/")


def plan_moves(
    config, catalog: Catalog, *, folder_layout: str | None = None, name_format: str | None = None,
    only: Iterable[int] | None = None,
) -> LayoutPlan:
    """Every placed file not at the path the layout and name format give it. Reads the catalog only.

    `config` is `photoflow.cli.Config`, typed loosely. `folder_layout` and
    `name_format` stand in for the config's own when given: a plan for a
    change that is not saved yet.
    """
    layout = folder_layout if folder_layout is not None else getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT)
    names = name_format if name_format is not None else getattr(config, "name_format", DEFAULT_NAME_FORMAT)
    zone = ZoneInfo(config.period.timezone)
    library_root = Path(config.library_root)
    videos_root = getattr(config, "videos_root", None)
    videos_root = Path(videos_root) if videos_root is not None else None
    aside = set_aside_root(library_root)
    plan = LayoutPlan(folder_layout=layout, name_format=names)
    taken: set[str] = set()
    stills: dict[int, str] = {}
    planned: dict[int, Path] = {}
    roots: set[Path] = set()
    known = _known_layouts(layout, config, catalog)
    wanted_ids = frozenset(only) if only is not None else None
    candidates = catalog.placed_copies()
    if wanted_ids is not None:
        candidates = [copy for copy in candidates if copy.id in wanted_ids]
    for copy in _stills_first(candidates, catalog):
        path = Path(copy.path)
        if _under(path, aside):
            continue
        if videos_root is not None and _under(path, videos_root):
            root = videos_root
        elif _under(path, library_root):
            root = library_root
        else:
            continue
        decision = catalog.current_date_for(copy)
        dest: Path | None = None
        chosen: str | None = None
        hand = catalog.is_adopted(copy)
        if hand:
            chosen, folder = _hand_placed(copy, decision, path, root, layout, known, zone, catalog)
            if folder is not None:
                dest = path if folder == path.parent else _free(folder, path.name, copy, catalog, taken)
        else:
            chosen = wanted_date(copy, decision, catalog) if decision is not None else None
            if chosen is None:
                chosen = placed_under(copy, catalog)
            if chosen is not None:
                try:
                    dest = library_destination(
                        copy, chosen, decision, library_root=root, zone=zone, catalog=catalog,
                        taken=taken, stills=stills, name_format=names, folder_layout=layout, planned=planned,
                    )
                except ValueError:
                    dest = None
        if dest is None or chosen is None:
            plan.left += 1
            continue
        taken.add(dest.as_posix())
        if copy.id is not None:
            planned[copy.id] = dest
        if dest == path:
            plan.in_place += 1
            continue
        plan.moves.append(PlannedMove(copy=copy, dest=dest, chosen=chosen, hand=hand))
        roots.add(root)
        if is_video(copy):
            plan.videos += 1
        else:
            plan.photos += 1
    plan.available = all(root_available(root) for root in roots)
    return plan


def _known_layouts(layout: str, config, catalog: Catalog) -> list[str]:
    """The layouts a hand-filed photo's folder may be written in: the target, the config's, every earlier one, the default."""
    known = [layout, getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT)]
    for row in catalog.layout_changes(limit=50):
        known.extend((row.folder_layout, row.prev_folder_layout))
    known.append(DEFAULT_FOLDER_LAYOUT)
    usable = []
    for candidate in dict.fromkeys(known):
        # The catalog's rows are read back, not trusted: one that is not a layout is passed over.
        with contextlib.suppress(FolderLayoutError):
            usable.append(validate_folder_layout(candidate))
    return list(dict.fromkeys(usable))


def _hand_placed(
    copy: CopyRecord, decision, path: Path, root: Path, layout: str, known: list[str], zone, catalog: Catalog
) -> tuple[str | None, Path | None]:
    """`(date, folder)` for a file the owner copied in by hand, or `(None, None)` when it stays put.

    The owner chose its folder, so the folder is what is carried over: a
    photo he filed under July 2025 goes to the new layout's July 2025,
    whatever its own date says (the wrong-folder screens are where that is
    questioned). A folder that is not a layout's shape at all (`Vacation`)
    is his own and is left alone.
    """
    try:
        parts = path.parent.relative_to(root).parts
    except ValueError:
        return None, None
    wanted = layout_parts(layout)
    moment = None
    if decision is not None and decision.chosen and decision.confidence in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM):
        try:
            moment = local_moment(decision.chosen, zone)
        except ValueError:
            moment = None
    # The date he filed it under, kept by an earlier reorganize: it fills in what a
    # less detailed folder no longer says (the month, under a year-only layout).
    filed = None
    with contextlib.suppress(ValueError, TypeError):
        kept = placed_under(copy, catalog)
        filed = local_moment(kept, zone) if kept else None
    for shape in known:
        said = parse_folder(shape, parts)
        if said is None:
            continue
        if filed is not None and all(getattr(filed, key) == value for key, value in said.items()):
            stamp = filed
        elif wanted <= set(said):
            try:
                stamp = datetime(said.get("year", 2000), said.get("month", 1), said.get("day", 1))
            except ValueError:
                return None, None
        elif moment is not None and all(getattr(moment, key) == value for key, value in said.items()):
            # The new layout needs more than the folder says (a day, say):
            # the photo's own date fills it in when it agrees with the folder.
            stamp = moment
        else:
            return None, None
        # The move is recorded under the date he filed it by, not the photo's own.
        return stamp.strftime("%Y-%m-%dT%H:%M:%S"), root.joinpath(*render_folder(layout, stamp))
    return None, None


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
        try:
            there = candidate.exists() or candidate.is_symlink() or Path(key + ".partial").exists()
        except OSError:
            there = True
        if owner is None and key not in taken and not there:
            return candidate
        counter += 1
        candidate = folder / f"{stem}-{counter}{suffix}"


def apply_change(
    catalog: Catalog, sink: AuditSink, *, folder_layout: str, name_format: str,
    prev_folder_layout: str, prev_name_format: str, via: str = "cli",
) -> int | None:
    """Record that the owner applied a layout and name format. Returns the change's id, or None when nothing changed.

    The caller saves the config; this is the catalog's side of it. A
    change still open is closed as replaced: its files are simply planned
    again under the new one.
    """
    if (folder_layout, name_format) == (prev_folder_layout, prev_name_format):
        return None
    change_id = catalog.start_layout_change(
        folder_layout=folder_layout, name_format=name_format,
        prev_folder_layout=prev_folder_layout, prev_name_format=prev_name_format,
    )
    sink.emit(
        "reorganize.applied",
        {
            "change_id": change_id, "folder_layout": folder_layout, "name_format": name_format,
            "prev_folder_layout": prev_folder_layout, "prev_name_format": prev_name_format,
            "who": whoami(), "via": via,
        },
    )
    return change_id


def last_applied(config, catalog: Catalog) -> tuple[str, str]:
    """The `(folder layout, name format)` the library was last told to follow.

    The newest change's, or, for a library that has never had one, the
    layout PhotoFlow always used and the name format the config holds (a
    name format set before this existed only ever applied to new files).
    """
    rows = catalog.layout_changes(limit=1)
    if rows:
        return rows[0].folder_layout, rows[0].name_format
    return DEFAULT_FOLDER_LAYOUT, getattr(config, "name_format", DEFAULT_NAME_FORMAT)


def note_config(config, catalog: Catalog, sink: AuditSink, *, via: str) -> int | None:
    """Record a change when the config's layout or name format is not the one last applied. Returns its id, or None.

    How a change made anywhere (the Settings sheet, or the config file
    edited by hand) becomes a reorganize that is owed.
    """
    prev_layout, prev_names = last_applied(config, catalog)
    current = (
        getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
        getattr(config, "name_format", DEFAULT_NAME_FORMAT),
    )
    if current == (prev_layout, prev_names) and not catalog.layout_changes(limit=1):
        # The first look at this library: write down what it follows today,
        # so a later change made by hand knows what it changed from.
        baseline = catalog.start_layout_change(
            folder_layout=prev_layout, name_format=prev_names,
            prev_folder_layout=prev_layout, prev_name_format=prev_names,
        )
        catalog.finish_layout_change(baseline)
        return None
    return apply_change(
        catalog, sink,
        folder_layout=getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
        name_format=getattr(config, "name_format", DEFAULT_NAME_FORMAT),
        prev_folder_layout=prev_layout, prev_name_format=prev_names, via=via,
    )


def earlier_layouts(config, catalog: Catalog) -> list[EarlierLayout]:
    """The last few layout and name pairs the owner used before the current one, newest first."""
    current = (
        getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
        getattr(config, "name_format", DEFAULT_NAME_FORMAT),
    )
    seen = {current}
    earlier: list[EarlierLayout] = []
    for row in catalog.layout_changes():
        pair = (row.prev_folder_layout, row.prev_name_format)
        if pair in seen:
            continue
        seen.add(pair)
        earlier.append(EarlierLayout(folder_layout=pair[0], name_format=pair[1], until=row.started_at))
        if len(earlier) == EARLIER_KEPT:
            break
    return earlier


def reorganize(
    config,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    via: str = "cli",
    progress: Callable[[int, int, str], None] | None = None,
) -> ReorganizeReport:
    """Move every placed file to the path the config's layout and name format give it.

    A plan whose tree cannot be reached is refused whole and nothing
    moves. A move that fails leaves the file where it was, counted
    `failed`, and the run is `INCOMPLETE`. The open `layout_changes` row is
    closed only by a run that neither failed nor was stopped.
    """
    stream = stream if stream is not None else io.StringIO()
    report = ReorganizeReport()
    place_report = PlaceReport(status=RunStatus.OK)
    for account in sorted({copy.account for copy in catalog.placed_copies()}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=place_report)
    plan = plan_moves(config, catalog)
    change = catalog.open_layout_change()
    report.planned = len(plan.moves)
    sink.emit(
        "reorganize.started",
        {
            "folder_layout": plan.folder_layout, "name_format": plan.name_format,
            "change_id": change.id if change is not None else None, "via": via, **plan.counts(),
        },
    )
    if plan.moves and not plan.available:
        report.status = RunStatus.INCOMPLETE
        report.skipped = len(plan.moves)
        report.message = "the photos or videos folder cannot be reached; nothing was moved"
        return _finish(report, change, catalog, sink, stream)
    library_root = Path(config.library_root)
    videos_root = getattr(config, "videos_root", None)
    roots = [library_root] + ([Path(videos_root)] if videos_root is not None else [])
    emptied: set[Path] = set()
    for index, move in enumerate(plan.moves):
        if stop_requested():
            report.stopped = True
            break
        copy = catalog.copy_by_id(move.copy.id or 0)
        if copy is None or copy.path != move.copy.path or not catalog.is_placed(copy):
            # Recovery or another command moved it since the plan was made.
            report.skipped += 1
            continue
        if progress is not None:
            progress(index, len(plan.moves), move.dest.parent.as_posix())
        if index % PROGRESS_EVERY == 0:
            sink.emit(
                "reorganize.progress",
                {"done": index, "planned": len(plan.moves), "folder": move.dest.parent.as_posix()},
            )
        if not _stays_inside(move.dest, roots) or not _stays_inside(Path(move.copy.path), roots):
            report.failed += 1
            continue
        outcome = move_one(copy, move, catalog=catalog, sink=sink, report=place_report)
        if outcome is OUTCOME_PLACED or isinstance(outcome, DeleteFailed):
            report.moved += 1
            emptied.add(Path(move.copy.path).parent)
        else:
            report.failed += 1
    if progress is not None:
        progress(report.moved + report.failed + report.skipped, len(plan.moves), "")
    report.folders_left = _prune(emptied, roots, catalog)
    if report.failed:
        report.status = RunStatus.INCOMPLETE
        report.message = f"{report.failed} file(s) did not move and are where they were; run it again to retry"
    elif report.stopped:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current file. Run it again to carry on, or go back to the earlier layout."
    return _finish(report, change, catalog, sink, stream)


def settle_files(config, file_ids: Iterable[int], *, catalog: Catalog, sink: AuditSink) -> int:
    """Move the named placed files to the path the current layout gives them. Returns how many moved.

    For files that have just come back into the library at a path from an
    earlier layout (Put back). A move that fails leaves the file where it
    is, in the library; the next reorganize takes it along.
    """
    plan = plan_moves(config, catalog, only=file_ids)
    if not plan.moves or not plan.available:
        return 0
    place_report = PlaceReport(status=RunStatus.OK)
    moved = 0
    emptied: set[Path] = set()
    library_root = Path(config.library_root)
    videos_root = getattr(config, "videos_root", None)
    roots = [library_root] + ([Path(videos_root)] if videos_root is not None else [])
    for move in plan.moves:
        if stop_requested():
            break
        if not _stays_inside(move.dest, roots) or not _stays_inside(Path(move.copy.path), roots):
            continue
        outcome = move_one(move.copy, move, catalog=catalog, sink=sink, report=place_report)
        if outcome is OUTCOME_PLACED or isinstance(outcome, DeleteFailed):
            moved += 1
            emptied.add(Path(move.copy.path).parent)
    _prune(emptied, roots, catalog)
    return moved


def move_one(copy: CopyRecord, move: PlannedMove, *, catalog: Catalog, sink: AuditSink, report: PlaceReport) -> object:
    """One planned file to its new path, by the journal, as a rename where the drive allows."""
    return move_placed(
        copy, move.dest,
        # A hand-filed file stays hand-filed: its row keeps that reason, so the next change still leaves its name and month alone.
        Eligible(
            reason=PLACEMENT_REASON_ADOPTED if move.hand else PLACED_REORGANIZED,
            chosen=move.chosen, decision=catalog.current_date_for(copy),
        ),
        account=copy.account, catalog=catalog, sink=sink, report=report, rename=True,
    )


def _prune(folders: set[Path], roots: list[Path], catalog: Catalog) -> list[str]:
    """Remove the folders the moves emptied, up to but never including a root. Returns the ones left because they still hold something."""
    left: list[str] = []
    done: set[Path] = set()
    # Deepest first, so a parent is tried after its children.
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        current = folder
        while current not in done:
            root = next((r for r in roots if _under(current, r)), None)
            if root is None:
                break
            done.add(current)
            try:
                if current.is_symlink() or current.is_junction() or not _really_under(current, root):
                    break  # a link or junction is the owner's, and so is whatever it leads to
                current.rmdir()
            except OSError:
                try:
                    holds = current.is_dir() and any(current.iterdir())
                except OSError:
                    holds = False
                if holds and not _holds_tracked(current, catalog):
                    left.append(current.as_posix())
                break
            current = current.parent
    return sorted(left)


def _holds_tracked(folder: Path, catalog: Catalog) -> bool:
    """Whether anything directly in `folder` is a file the catalog names, or a folder (which is judged on its own)."""
    try:
        for entry in folder.iterdir():
            if entry.is_dir() or catalog.copy_for_path(entry.as_posix()) is not None:
                return True
    except OSError:
        return True
    return False


def _finish(
    report: ReorganizeReport, change: LayoutChangeRow | None, catalog: Catalog, sink: AuditSink, stream: TextIO
) -> ReorganizeReport:
    if change is not None:
        if report.moved:
            catalog.add_layout_moves(change.id, report.moved)
        if report.status is RunStatus.OK:
            catalog.finish_layout_change(change.id)
    sink.emit("reorganize.finished", {"status": str(report.status), **report.counts()})
    print(
        f"reorganize: {report.status} (planned {report.planned}, moved {report.moved}, "
        f"failed {report.failed}, skipped {report.skipped})",
        file=stream,
    )
    if report.message:
        print(report.message, file=stream)
    for folder in report.folders_left[:20]:
        print(f"  left in place, it still holds other files: {folder}", file=stream)
    return report
