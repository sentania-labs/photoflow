'Photos in the wrong folder: the rule, the list, and the three things the owner can do.'

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from photoflow.catalog import (
    LIBRARY_SOURCE,
    Catalog,
    DateRow,
    LibraryMismatch,
)
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import AMBIGUOUS_ZONE_NOTE, CONFIDENCE_HIGH, CONFIDENCE_MEDIUM
from photoflow.naming import DEFAULT_FOLDER_LAYOUT, parse_folder, render_folder
from photoflow.place import (
    OUTCOME_PLACED,
    Eligible,
    PlaceReport,
    local_moment,
    move_placed,
    recover_open_moves,
)
from photoflow.stop import stop_requested

__all__ = [
    "BOUNDARY_DAYS",
    "PLACED_MISMATCH_MOVED",
    "MismatchGroup",
    "MismatchItem",
    "MismatchView",
    "MoveReport",
    "build_mismatch_view",
    "evaluate",
    "judge_mismatches",
    "leave_here",
    "left_count",
    "mention_again",
    "mismatch_for",
    "move_mismatched",
    "open_count",
]

#: How many days either side of a month a date may fall before the folder is called wrong.
BOUNDARY_DAYS = 2
#: The journal reason of a move the owner asked for from the wrong-folder screens.
PLACED_MISMATCH_MOVED = "mismatch_moved"

YearMonth = tuple[str, str]


def mismatch_for(
    relative: str, decision: DateRow | None, zone: ZoneInfo, folder_layout: str = DEFAULT_FOLDER_LAYOUT
) -> tuple[YearMonth, YearMonth] | None:
    """`((folder year, folder month), (decided year, decided month))` when a photo clearly sits in the wrong month folder, else None.

    See the module docstring for the rule. `relative` is the path under the
    library, POSIX-style. Anything the rule does not judge returns None.
    """
    parts = relative.split("/")
    if folder_layout != DEFAULT_FOLDER_LAYOUT:
        # A layout of the owner's own: the folder is judged only when it is
        # that layout's shape and names a year and a month.
        said = parse_folder(folder_layout, parts[:-1])
        if said is None or "year" not in said or "month" not in said:
            return None
        year, month = f"{said['year']:04d}", f"{said['month']:02d}"
    else:
        if len(parts) < 3:
            return None
        year, month = parts[0], parts[1]
        if not (len(year) == 4 and year.isdigit() and 1900 <= int(year) <= 2099):
            return None
        if not (len(month) == 2 and month.isdigit() and 1 <= int(month) <= 12):
            return None
    if decision is None or decision.chosen is None:
        return None
    if decision.confidence not in (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM):
        return None
    if AMBIGUOUS_ZONE_NOTE in (decision.note or ""):
        return None
    try:
        taken = local_moment(decision.chosen, zone).date()
    except ValueError:
        return None
    first = date(int(year), int(month), 1)
    last = (date(int(year) + (int(month) == 12), int(month) % 12 + 1, 1)) - timedelta(days=1)
    slack = timedelta(days=BOUNDARY_DAYS)
    if first - slack <= taken <= last + slack:
        return None
    return (year, month), (f"{taken.year:04d}", f"{taken.month:02d}")


def evaluate(config, catalog: Catalog) -> list[LibraryMismatch]:
    """Every photo sitting in the wrong month folder right now, from the catalog alone. Writes nothing.

    Judged from each hand-placed file's current path and current date
    decision, so a moved or re-dated photo is judged again simply by being
    read again. `left_at` carries the owner's "Leave here" when it was made
    for exactly this folder and month.
    """
    zone = ZoneInfo(config.period.timezone)
    prefix = config.library_root.as_posix().rstrip("/") + "/"
    stored = {row.file_id: row for row in catalog.library_mismatches()}
    found: list[LibraryMismatch] = []
    for row in catalog.adopted_library_files(prefix):
        decision = catalog.current_date_for(row)
        years = mismatch_for(
            row.path[len(prefix):], decision, zone, getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT)
        )
        if years is None or decision is None or decision.chosen is None or row.id is None:
            continue
        (folder_year, folder_month), (decided_year, decided_month) = years
        old = stored.get(row.id)
        same = old is not None and (
            old.sha256, old.path, old.folder_year, old.folder_month, old.decided_year, old.decided_month
        ) == (row.sha256, row.path, folder_year, folder_month, decided_year, decided_month)
        found.append(
            LibraryMismatch(
                file_id=row.id,
                sha256=row.sha256,
                path=row.path,
                folder_year=folder_year,
                folder_month=folder_month,
                decided_year=decided_year,
                decided_month=decided_month,
                chosen=decision.chosen,
                noted_at=old.noted_at if same and old is not None else "",
                run_id=old.run_id if same and old is not None else None,
                left_at=old.left_at if same and old is not None else None,
            )
        )
    return found


def judge_mismatches(config, catalog: Catalog, run_id: int | None = None) -> tuple[list[LibraryMismatch], int, int]:
    """Make the stored mismatches match `evaluate`. Returns `(found, newly noted, cleared)`."""
    found = evaluate(config, catalog)
    added, cleared = catalog.sync_library_mismatches(found, run_id)
    return found, added, cleared


def open_count(config, catalog: Catalog) -> int:
    """How many photos are in the wrong folder and have not been left there: the Home row and the Photos badge."""
    return sum(1 for row in evaluate(config, catalog) if row.left_at is None)


def left_count(config, catalog: Catalog) -> int:
    """How many photos the owner chose to leave where they are: what "See them" lists."""
    return sum(1 for row in evaluate(config, catalog) if row.left_at is not None)


@dataclass(frozen=True)
class MismatchItem:
    """One photo in the wrong folder, as the screens show it. No path: folders read as year and month."""

    file_id: int
    sha256: str
    #: The file's own name, for the caption.
    name: str
    folder: YearMonth
    dated: YearMonth
    #: The date the photo says it was taken, ISO.
    chosen: str
    #: The day PhotoFlow noticed it, ISO (empty if not yet recorded).
    noticed: str
    left: bool


@dataclass(frozen=True)
class MismatchGroup:
    """Photos that sit in one folder and point at one other: a row of the many-photos screen."""

    folder: YearMonth
    dated: YearMonth
    items: tuple[MismatchItem, ...]


@dataclass(frozen=True)
class MismatchView:
    """What both screens and the "See them" list read."""

    #: Not left here, grouped by where they sit and where their date points, biggest group first.
    groups: tuple[MismatchGroup, ...]
    #: The ones the owner chose to leave where they are.
    left: tuple[MismatchItem, ...]

    @property
    def open(self) -> int:
        return sum(len(group.items) for group in self.groups)

    def items(self) -> tuple[MismatchItem, ...]:
        return tuple(item for group in self.groups for item in group.items)


def build_mismatch_view(config, catalog: Catalog) -> MismatchView:
    """The read behind the screens: the catalog alone, nothing written, nothing on disk touched."""
    items: list[MismatchItem] = []
    for row in evaluate(config, catalog):
        items.append(
            MismatchItem(
                file_id=row.file_id,
                sha256=row.sha256,
                name=Path(row.path).name,
                folder=(row.folder_year, row.folder_month),
                dated=(row.decided_year, row.decided_month),
                chosen=row.chosen,
                noticed=row.noted_at[:10],
                left=row.left_at is not None,
            )
        )
    grouped: dict[tuple[YearMonth, YearMonth], list[MismatchItem]] = {}
    for item in items:
        if not item.left:
            grouped.setdefault((item.folder, item.dated), []).append(item)
    groups = tuple(
        MismatchGroup(folder=key[0], dated=key[1], items=tuple(members))
        for key, members in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    )
    return MismatchView(groups=groups, left=tuple(item for item in items if item.left))


def leave_here(config, catalog: Catalog, file_ids: Iterable[int]) -> int:
    """"Leave here": these photos stay where they are and are not mentioned again. Returns how many."""
    judge_mismatches(config, catalog)
    return catalog.set_mismatch_left(file_ids, True)


def mention_again(config, catalog: Catalog, file_ids: Iterable[int]) -> int:
    """Take "Leave here" back for these photos. Returns how many."""
    judge_mismatches(config, catalog)
    return catalog.set_mismatch_left(file_ids, False)


@dataclass
class MoveReport:
    """What a Move did: how many photos were filed where their date says, and how many were not."""

    moved: int = 0
    #: Photos that were no longer in the wrong folder (moved, dated again, or gone) when the click landed.
    skipped: int = 0
    #: Photos whose move failed and was rolled back, the old copy intact.
    failed: int = 0
    stopped: bool = False


def move_mismatched(
    config, catalog: Catalog, sink: AuditSink, file_ids: Sequence[int]
) -> MoveReport:
    """Move each named photo to the month folder its date says, by the journalled copy-verify-delete path.

    Only photos still in the wrong folder by `evaluate` are moved (a click on
    a stale screen cannot move one that was fixed meanwhile). The target is
    `<library>/<YYYY>/<MM>/` of its date decision in the configured zone; the
    photo keeps its name, with `-2`, `-3` added if that name is taken there.
    Stop is honoured between photos. A move that fails is rolled back by the
    journal with the old copy intact and counted `failed`.
    """
    zone = ZoneInfo(config.period.timezone)
    root: Path = config.library_root
    report = MoveReport()
    place_report = PlaceReport(status=RunStatus.OK)
    recover_open_moves(LIBRARY_SOURCE, catalog=catalog, sink=sink, report=place_report)
    wrong = {row.file_id: row for row in evaluate(config, catalog)}
    taken: set[str] = set()
    for file_id in file_ids:
        if stop_requested():
            report.stopped = True
            break
        row = wrong.get(file_id)
        copy = catalog.copy_by_id(file_id) if row is not None else None
        decision = catalog.current_date_for(copy) if copy is not None else None
        if row is None or copy is None or decision is None or decision.chosen is None:
            report.skipped += 1
            continue
        layout = getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT)
        folder = root.joinpath(*render_folder(layout, local_moment(decision.chosen, zone)))
        dest = _free_name(folder, Path(copy.path).name, catalog, taken)
        taken.add(dest.as_posix())
        outcome = move_placed(
            copy, dest, Eligible(reason=PLACED_MISMATCH_MOVED, chosen=decision.chosen, decision=decision),
            account=copy.account, catalog=catalog, sink=sink, report=place_report,
        )
        if outcome is OUTCOME_PLACED:
            report.moved += 1
        else:
            report.failed += 1
    judge_mismatches(config, catalog)
    return report


def _free_name(folder: Path, name: str, catalog: Catalog, taken: set[str]) -> Path:
    """`folder/name`, or `name-2`, `name-3`... when the path is on disk, in the catalog or already claimed."""
    candidate = folder / name
    stem, suffix = candidate.stem, candidate.suffix
    counter = 1
    while (
        candidate.exists()
        or candidate.is_symlink()
        or catalog.copy_for_path(candidate.as_posix()) is not None
        or candidate.as_posix() in taken
    ):
        counter += 1
        candidate = folder / f"{stem}-{counter}{suffix}"
    return candidate
