"""Removing photos from the library, putting them back, and deleting them for good. No Qt.

The owner filters the Browser down to what he no longer wants (every
screenshot from one year), selects, and removes:

    photoflow remove --ids ID... | --filter KEY=VALUE,...
    photoflow removed                      what sits in Removed, by removal
    photoflow removed restore --ids ID... | --removal N | --all
    photoflow removed delete --ids ID... | --removal N | --all

Two steps, and only the second destroys anything.

* **Remove is a move, and it is undoable.** Every removed file goes from its
  library path to `<library>/set-aside/<YYYY-MM-DD>/<its path under the
  library>` through the placement journal (`photoflow.place.move_placed`:
  intent, copy to a partial, verify, rename, record, delete the source,
  done), with the journal reason `set_aside`. That is the reason a
  consolidation's copies carry, on purpose: every pass that already leaves
  a set-aside copy alone leaves a removed file alone. The Browser does not
  show it, an export does not take it, `verify` counts it apart, and the
  downloader never fetches it again, because the `files` row and its hash
  stay. The decision is recorded first (`removals`, `removal_members`: what,
  who, when, from where, under the owner's own words for it), then the
  moves happen; a crash at any step is finished or rolled back by
  `place.recover_open_moves`, and `reconcile` brings the rows into line.
* **A Live Photo goes whole.** Its video half is removed with its still.
* **Only a file in the library can be removed.** One still waiting for a
  date in staging is refused with that reason; nothing in staging is ever
  moved by this module.
* **Put back restores the path.** `restore` moves a removed file back to
  the library path it left (the next free `-n` name when something sits
  there now), by the same journal, reason `set_aside_restored`. The albums,
  people and words the file carried were never taken off it, so they are
  simply visible again. A copy a duplicate consolidation set aside is put
  back by undoing that consolidation, whole.
* **Delete for good is separate and explicit.** `delete_forever` acts only
  on files sitting in Removed. Each is checked first: it must be inside the
  Removed folder, a plain file, and still the bytes the catalog recorded; a
  file that is anything else is left alone and reported. Then it goes to the
  Windows Recycle Bin where the drive has one (`photoflow.trash`), and the
  catalog remembers the deletion (`library_removed`), so the row leaves
  every list and the photo never comes back from a source. Nothing here
  touches iCloud or a source folder; those stay independent of the library.
* **The owner is told what is irreplaceable.** `coverage_of` sorts the
  files into the ones iCloud still holds, the ones another copy in the
  library or a source folder stands for, and the ones PhotoFlow knows of
  nowhere else, before he confirms.

One `remove.recorded` audit record carries the removal, its label and every
file; each move is a `place.item`; `remove.restored` and `remove.deleted`
carry the reversal and the deletion, file by file. A refusal changes
nothing.
"""

from __future__ import annotations

import io
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, TextIO
from zoneinfo import ZoneInfo

from photoflow.catalog import (
    CONSOLIDATION_GONE,
    LIBRARY_SOURCE,
    REMOVAL_DELETED,
    REMOVAL_GONE,
    REMOVAL_REMOVED,
    REMOVAL_RESTORED,
    Catalog,
    CopyRecord,
    RemovalRow,
    calculate_hash,
)
from photoflow.consolidate import (
    ConsolidateError,
    _chosen_of,
    _free,
    _halves_of,
    set_aside_root,
    undo_consolidation,
    whoami,
)
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.place import (
    OUTCOME_PLACED,
    DeleteFailed,
    PLACED_RESTORED,
    PLACED_SET_ASIDE,
    Eligible,
    PlaceReport,
    move_placed,
    recover_open_moves,
    tree_root_of,
)
from photoflow.stop import stop_requested
from photoflow.trash import send_to_trash

__all__ = [
    "VIA_BATCH",
    "VIA_BROWSER",
    "VIA_CLI",
    "Coverage",
    "DeleteReport",
    "RemoveReport",
    "RemovedGroup",
    "RemovedView",
    "RestoreReport",
    "coverage_of",
    "delete_forever",
    "reconcile",
    "remove_files",
    "removed_destination",
    "removed_view",
    "restore_files",
]

VIA_BROWSER = "browser"
VIA_BATCH = "batch"
VIA_CLI = "cli"

#: The folder inside the Removed folder a removed video from the videos tree keeps its path under.
VIDEOS_DIR = "videos"


@dataclass
class RemoveReport:
    """What one removal did, file by file."""

    status: RunStatus = RunStatus.OK
    removal_id: int | None = None
    removed: list[int] = field(default_factory=list)
    #: Already in Removed when asked.
    already: list[int] = field(default_factory=list)
    #: `(file_id, reason)`: not removed, and why.
    refused: list[tuple[int, str]] = field(default_factory=list)
    #: The move did not finish; the file is where it was.
    failed: list[int] = field(default_factory=list)
    bytes: int = 0
    stopped: bool = False


@dataclass
class RestoreReport:
    status: RunStatus = RunStatus.OK
    restored: list[int] = field(default_factory=list)
    #: The removed copy was no longer on disk.
    gone: list[int] = field(default_factory=list)
    refused: list[tuple[int, str]] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    stopped: bool = False


@dataclass
class DeleteReport:
    status: RunStatus = RunStatus.OK
    deleted: list[int] = field(default_factory=list)
    #: Of `deleted`, the ones that went through the Recycle Bin.
    recycled: int = 0
    #: Already missing from the Removed folder; recorded as deleted.
    gone: list[int] = field(default_factory=list)
    refused: list[tuple[int, str]] = field(default_factory=list)
    failed: list[tuple[int, str]] = field(default_factory=list)
    bytes: int = 0
    stopped: bool = False


@dataclass(frozen=True)
class RemovedGroup:
    """One removal, or one duplicate consolidation, with the files of it still in Removed."""

    #: `removal` or `consolidation`.
    kind: str
    id: int
    label: str
    when: str
    who: str
    file_ids: tuple[int, ...]
    bytes: int

    @property
    def ref(self) -> str:
        """`r<n>` for a removal, `c<n>` for a consolidation: what the console and the window name it by."""
        return f"{'r' if self.kind == 'removal' else 'c'}{self.id}"


@dataclass(frozen=True)
class RemovedView:
    """Everything in Removed, newest group first, with the totals."""

    groups: tuple[RemovedGroup, ...]
    files: int
    bytes: int
    folder: str


@dataclass(frozen=True)
class Coverage:
    """Where else the bytes of some removed files exist, as far as PhotoFlow knows."""

    #: iCloud was checked recently and holds these.
    in_icloud: tuple[int, ...] = ()
    #: Another copy in the library, the kept copy of a duplicate group, or a source folder holds these.
    elsewhere: tuple[int, ...] = ()
    #: PhotoFlow knows of no other copy: deleting these deletes the only one.
    only_copy: tuple[int, ...] = ()


# ----------------------------------------------------------------------
# Remove
# ----------------------------------------------------------------------


def removed_destination(config, copy: CopyRecord, day: str, catalog: Catalog, taken: set[str]) -> Path:
    """`<library>/set-aside/<day>/<the file's path under its tree>`, stepping to `-2`, `-3` if that is taken.

    A video from the videos folder keeps its path under `videos/`, so the
    two trees never collide inside the Removed folder.
    """
    library_root = Path(config.library_root)
    videos_root = getattr(config, "videos_root", None)
    path = Path(copy.path)
    tree = tree_root_of(path, library_root=library_root, videos_root=Path(videos_root) if videos_root is not None else None)
    try:
        relative = path.relative_to(tree)
    except ValueError:
        relative = Path(path.name)
    if tree != library_root:
        relative = Path(VIDEOS_DIR) / relative
    folder = set_aside_root(library_root) / day / relative.parent
    return _free(folder, relative.name, copy, catalog, taken)


def _plan(catalog: Catalog, file_ids: Iterable[int], report: RemoveReport) -> list[CopyRecord]:
    """The files a removal of `file_ids` moves, in the order asked.

    A picture is removed whole: the Live Photo half goes with its still,
    and so does every other library copy of the same bytes (the grid shows
    exact copies as one picture, and removing it must not leave the other
    copy standing in its place). A copy of those bytes still waiting
    outside the library is not moved; the placement pass leaves it there
    (`Catalog.owner_removed_copy_of`).
    """
    out: list[CopyRecord] = []
    seen: set[int] = set()
    asked = list(dict.fromkeys(int(i) for i in file_ids))
    queue = list(asked)
    queued = set(asked)
    # A copy the owner deleted from the folder by hand is not there to move.
    by_hand = catalog.library_removed_ids()
    position = 0
    while position < len(queue):
        file_id = queue[position]
        position += 1
        if file_id in seen:
            continue
        copy = catalog.copy_by_id(file_id)
        if copy is None:
            report.refused.append((file_id, f"no file with id {file_id} in the catalog"))
            continue
        if catalog.is_set_aside(copy):
            report.already.append(file_id)
            seen.add(file_id)
            continue
        if not catalog.is_placed(copy):
            if catalog.library_copies_of(copy.sha256, exclude_file_id=copy.id) or catalog.owner_removed_copy_of(
                copy.sha256, exclude_file_id=copy.id
            ):
                # A second copy of a picture that is in the library (or was
                # removed from it), still waiting outside. The library copy
                # is what leaves; this one is not filed afterwards.
                seen.add(file_id)
                for twin in catalog.library_copies_of(copy.sha256, exclude_file_id=copy.id):
                    if twin.id is not None and twin.id not in queued and twin.id not in by_hand:
                        queued.add(twin.id)
                        queue.append(twin.id)
                continue
            report.refused.append((file_id, "not in your folders yet; a photo still waiting for a date cannot be removed"))
            continue
        halves = [half for half in _halves_of(catalog, copy) if half.id is not None and half.id not in seen]
        blocked = next((half for half in halves if not catalog.is_placed(half) and not catalog.is_set_aside(half)), None)
        if blocked is not None:
            report.refused.append((file_id, f"its Live Photo half (file {blocked.id}) is not in your folders yet"))
            continue
        for member in (copy, *halves):
            assert member.id is not None
            if member.id in seen or catalog.is_set_aside(member):
                continue
            seen.add(member.id)
            out.append(member)
            for twin in catalog.library_copies_of(member.sha256, exclude_file_id=member.id):
                if twin.id is not None and twin.id not in queued and twin.id not in by_hand:
                    queued.add(twin.id)
                    queue.append(twin.id)
    return out


def remove_files(
    config,
    file_ids: Iterable[int],
    *,
    label: str = "",
    via: str = VIA_CLI,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
) -> RemoveReport:
    """Move the named library files into Removed, as one recorded removal. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely; `library_root`,
    `videos_root` and `period.timezone` are read. Returns the report; the
    status is `INCOMPLETE` when a move did not finish (that file is where it
    was and is named in `failed`).
    """
    stream = stream if stream is not None else io.StringIO()
    report = RemoveReport()
    ids = list(file_ids)
    place_report = PlaceReport(status=RunStatus.OK)
    accounts = sorted({copy.account for copy in (catalog.copy_by_id(int(i)) for i in dict.fromkeys(ids)) if copy is not None})
    for account in accounts:
        recover_open_moves(account, catalog=catalog, sink=sink, report=place_report)
    reconcile(catalog)
    moving = _plan(catalog, ids, report)
    if not moving:
        _say_removed(report, stream)
        return report

    zone = ZoneInfo(config.period.timezone)
    day = datetime.now(zone).date().isoformat()
    taken: set[str] = set()
    planned: list[tuple[CopyRecord, Path]] = []
    for copy in moving:
        dest = removed_destination(config, copy, day, catalog, taken)
        taken.add(dest.as_posix())
        planned.append((copy, dest))
    who = whoami()
    removal_id = catalog.record_removal(
        label=label, who=who, via=via,
        members=[(copy.id or 0, copy.sha256, copy.path, dest.as_posix()) for copy, dest in planned],
    )
    report.removal_id = removal_id
    sink.emit(
        "remove.recorded",
        {
            "removal_id": removal_id,
            "label": label,
            "file_ids": [copy.id for copy, _dest in planned],
            "library_paths": [copy.path for copy, _dest in planned],
            "removed_paths": [dest.as_posix() for _copy, dest in planned],
            "who": who,
            "via": via,
        },
    )
    row = catalog.owner_removal(removal_id)
    assert row is not None
    by_file = {member.file_id: member for member in row.members}
    for copy, dest in planned:
        member = by_file[copy.id or 0]
        if stop_requested():
            report.stopped = True
            catalog.set_removal_member_state(member.id, REMOVAL_RESTORED, note="stopped before this file was moved")
            continue
        outcome = move_placed(
            copy, dest,
            Eligible(reason=PLACED_SET_ASIDE, chosen=_chosen_of(catalog, copy), decision=catalog.current_date_for(copy)),
            account=copy.account, catalog=catalog, sink=sink, report=place_report,
        )
        if outcome is OUTCOME_PLACED or isinstance(outcome, DeleteFailed):
            # A copy that is verified and recorded in Removed but whose
            # original could not be deleted yet (open in another program)
            # is removed: the journal finishes the delete on the next run.
            catalog.set_removal_member_state(
                member.id, REMOVAL_REMOVED,
                note="the original could not be deleted yet; the next run finishes it" if outcome is not OUTCOME_PLACED else None,
            )
            report.removed.append(copy.id or 0)
            report.bytes += int(copy.byte_size or 0)
        else:
            # Rolled back by the journal: the file is where it was, so the
            # row must not claim it is in Removed.
            catalog.set_removal_member_state(member.id, REMOVAL_RESTORED, note="the move did not finish; the file is where it was")
            report.failed.append(copy.id or 0)
    if report.failed:
        report.status = RunStatus.INCOMPLETE
    elif report.stopped:
        report.status = RunStatus.STOPPED
    _say_removed(report, stream)
    return report


def _say_removed(report: RemoveReport, stream: TextIO) -> None:
    head = f"removed {len(report.removed)} file(s)"
    if report.removal_id is not None:
        head += f" (removal r{report.removal_id})"
    print(head, file=stream)
    if report.already:
        print(f"  {len(report.already)} already in Removed", file=stream)
    for file_id, reason in report.refused:
        print(f"  file {file_id} refused: {reason}", file=stream)
    for file_id in report.failed:
        print(f"  file {file_id}: the move did not finish; it is where it was", file=stream)


def reconcile(catalog: Catalog) -> int:
    """Bring the removal rows into line with the journal. Returns how many rows changed.

    A member row says `removed` from the moment the decision is recorded.
    A process that died before or during the move leaves the file in the
    library (the journal rolled the move back, or it never began); such a
    row is marked restored with the reason, so a removal never claims a
    file that is still in the owner's folders.
    """
    changed = 0
    for row in catalog.owner_removals(active_only=True):
        for member in row.removed_members:
            copy = catalog.copy_by_id(member.file_id)
            if copy is not None and catalog.is_placed(copy):
                catalog.set_removal_member_state(
                    member.id, REMOVAL_RESTORED, note="found in the library: the move out did not happen or was undone"
                )
                changed += 1
    return changed


# ----------------------------------------------------------------------
# What is in Removed
# ----------------------------------------------------------------------


def removed_view(config, catalog: Catalog) -> RemovedView:
    """Every file in Removed by the journal, grouped by the removal or consolidation that put it there, newest first."""
    in_removed = {copy.id: copy for copy in catalog.set_aside_copies() if copy.id is not None}
    groups: list[RemovedGroup] = []
    claimed: set[int] = set()
    for row in catalog.owner_removals(active_only=True):
        ids = tuple(m.file_id for m in row.removed_members if m.file_id in in_removed and m.file_id not in claimed)
        if not ids:
            continue
        claimed.update(ids)
        groups.append(
            RemovedGroup(
                kind="removal", id=row.id, label=row.label or f"{len(ids)} file(s)", when=row.created_at, who=row.who,
                file_ids=ids, bytes=sum(int(in_removed[i].byte_size or 0) for i in ids),
            )
        )
    for row in catalog.consolidations(active_only=True):
        ids = tuple(m.file_id for m in row.set_aside_members if m.file_id in in_removed and m.file_id not in claimed)
        if not ids:
            continue
        claimed.update(ids)
        keeper = catalog.copy_by_id(row.keeper_file_id)
        name = Path(keeper.path).name if keeper is not None else f"file {row.keeper_file_id}"
        groups.append(
            RemovedGroup(
                kind="consolidation", id=row.id,
                label=f"{len(ids)} extra cop{'y' if len(ids) == 1 else 'ies'} of {name}", when=row.created_at, who=row.who,
                file_ids=ids, bytes=sum(int(in_removed[i].byte_size or 0) for i in ids),
            )
        )
    groups.sort(key=lambda group: (group.when, group.id), reverse=True)
    return RemovedView(
        groups=tuple(groups),
        files=len(in_removed),
        bytes=sum(int(copy.byte_size or 0) for copy in in_removed.values()),
        folder=set_aside_root(Path(config.library_root)).as_posix(),
    )


def _resolve(catalog: Catalog, *, file_ids: Iterable[int] | None, group: str | None, everything: bool) -> list[int]:
    """The files in Removed a command names: by id, by `r<n>` or `c<n>`, or all of them."""
    in_removed = [copy.id for copy in catalog.set_aside_copies() if copy.id is not None]
    if everything:
        return in_removed
    if group is not None:
        word = group.strip().lower()
        if len(word) > 1 and word[0] in "rc" and word[1:].isdigit():
            number = int(word[1:])
            if word[0] == "r":
                row = catalog.owner_removal(number)
                wanted = {m.file_id for m in row.removed_members} if row is not None else set()
            else:
                found = catalog.consolidation(number)
                wanted = {m.file_id for m in found.set_aside_members} if found is not None and found.active else set()
            return [file_id for file_id in in_removed if file_id in wanted]
        raise ValueError(f"{group!r} is not a removal: use r<n> for a removal or c<n> for a duplicate consolidation")
    return list(dict.fromkeys(int(i) for i in (file_ids or ())))


# ----------------------------------------------------------------------
# Put back
# ----------------------------------------------------------------------


def restore_files(
    config,
    *,
    file_ids: Iterable[int] | None = None,
    group: str | None = None,
    everything: bool = False,
    via: str = VIA_CLI,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
) -> RestoreReport:
    """Put removed files back at the library path they left. See the module docstring.

    A file a duplicate consolidation set aside comes back with the rest of
    its group (the consolidation is undone whole). A file whose removed copy
    is no longer on disk is `gone`: its row says so and nothing else changes.
    """
    stream = stream if stream is not None else io.StringIO()
    report = RestoreReport()
    ids = _resolve(catalog, file_ids=file_ids, group=group, everything=everything)
    place_report = PlaceReport(status=RunStatus.OK)
    for account in sorted({copy.account for copy in (catalog.copy_by_id(i) for i in ids) if copy is not None}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=place_report)
    reconcile(catalog)
    aside = set_aside_root(Path(config.library_root))
    videos_root = getattr(config, "videos_root", None)
    roots = [Path(config.library_root)] + ([Path(videos_root)] if videos_root is not None else [])
    taken: set[str] = set()
    consolidations: dict[int, list[int]] = {}
    done: set[int] = set()
    for file_id in ids:
        if stop_requested():
            report.stopped = True
            break
        if file_id in done:
            continue
        copy = catalog.copy_by_id(file_id)
        if copy is None:
            report.refused.append((file_id, f"no file with id {file_id} in the catalog"))
            continue
        if catalog.is_placed(copy):
            report.refused.append((file_id, "already in your folders"))
            continue
        if not catalog.is_set_aside(copy):
            report.refused.append((file_id, "not in Removed"))
            continue
        member = catalog.removal_member_for_file(file_id)
        if member is None:
            other = catalog.consolidation_member_for_file(file_id)
            if other is None:
                report.refused.append((file_id, "no removal names this file; nothing says where it came from"))
            else:
                consolidations.setdefault(other.consolidation_id, []).append(file_id)
            continue
        source = Path(copy.path)
        if not _inside(source, aside):
            report.refused.append((file_id, f"its path is not inside the Removed folder: {copy.path}"))
            continue
        if not _intact(source, copy.sha256):
            if _missing(source, Path(config.library_root)):
                catalog.set_removal_member_state(member.id, REMOVAL_GONE, note=f"nothing at {copy.path}")
                report.gone.append(file_id)
            else:
                # Unreachable, unreadable or not the bytes that were removed:
                # nothing is recorded, so it can be tried again.
                report.refused.append((file_id, f"the file at {copy.path} can't be read right now, or is not the one PhotoFlow removed; left alone"))
            continue
        wanted = Path(member.library_path)
        if not any(_under(wanted, root) for root in roots):
            report.refused.append((file_id, f"it came from {member.library_path}, which is not in your photos or videos folder now; left in Removed"))
            continue
        dest = _free(wanted.parent, wanted.name, copy, catalog, taken)
        taken.add(dest.as_posix())
        outcome = move_placed(
            copy, dest,
            Eligible(reason=PLACED_RESTORED, chosen=_chosen_of(catalog, copy), decision=catalog.current_date_for(copy)),
            account=copy.account, catalog=catalog, sink=sink, report=place_report,
        )
        done.add(file_id)
        if outcome is OUTCOME_PLACED or isinstance(outcome, DeleteFailed):
            catalog.set_removal_member_state(member.id, REMOVAL_RESTORED)
            report.restored.append(file_id)
        else:
            report.failed.append(file_id)
    for consolidation_id, members in consolidations.items():
        row = catalog.consolidation(consolidation_id)
        try:
            status = undo_consolidation(config, group=f"c{consolidation_id}", via=via, catalog=catalog, sink=sink, stream=stream)
        except ConsolidateError as exc:
            report.refused.extend((file_id, str(exc)) for file_id in members)
            continue
        was_aside = [m.file_id for m in (row.set_aside_members if row is not None else ())]
        back = [i for i in was_aside if _is_placed(catalog, i)]
        report.restored.extend(back)
        if status is not RunStatus.OK:
            report.failed.extend(i for i in was_aside if i not in back)
    if report.restored or report.gone or report.failed:
        sink.emit(
            "remove.restored",
            {"restored_file_ids": list(report.restored), "gone_file_ids": list(report.gone),
             "failed_file_ids": list(report.failed), "who": whoami(), "via": via},
        )
    if report.failed:
        report.status = RunStatus.INCOMPLETE
    elif report.stopped:
        report.status = RunStatus.STOPPED
    print(f"put back {len(report.restored)} file(s)", file=stream)
    for file_id in report.gone:
        print(f"  file {file_id}: its removed copy is gone and cannot be put back", file=stream)
    for file_id, reason in report.refused:
        print(f"  file {file_id} refused: {reason}", file=stream)
    for file_id in report.failed:
        print(f"  file {file_id}: the move back did not finish; run it again to retry", file=stream)
    return report


def _is_placed(catalog: Catalog, file_id: int) -> bool:
    copy = catalog.copy_by_id(file_id)
    return copy is not None and catalog.is_placed(copy)


def _intact(path: Path, sha256: str) -> bool:
    try:
        return path.is_file() and not path.is_symlink() and calculate_hash(path) == sha256
    except OSError:
        return False


def _missing(path: Path, library_root: Path) -> bool:
    """Whether the file is known to be gone: the library folder can be read and the name is not there.

    An unplugged drive, a share that is down or a file that cannot be read
    is not "gone". Saying so would strand a file that is still there, so
    anything short of a readable library without the name is False.
    """
    try:
        return library_root.is_dir() and not path.exists() and not path.is_symlink()
    except OSError:
        return False


# ----------------------------------------------------------------------
# Delete for good
# ----------------------------------------------------------------------


def _under(path: Path, folder: Path) -> bool:
    """Whether `path` is under `folder` as written, with `..` collapsed. For a destination that does not exist yet."""
    lexical = Path(os.path.normpath(path.as_posix())).as_posix()
    root = Path(os.path.normpath(folder.as_posix())).as_posix().rstrip("/") + "/"
    return lexical.startswith(root)


def _inside(path: Path, folder: Path) -> bool:
    """Whether `path` is under `folder`, as written and where it really is (no link leads out)."""
    try:
        lexical = Path(os.path.normpath(path.as_posix())).as_posix()
        root = Path(os.path.normpath(folder.as_posix())).as_posix().rstrip("/") + "/"
        if not lexical.startswith(root):
            return False
        real_root = folder.resolve().as_posix().rstrip("/") + "/"
        return path.resolve().as_posix().startswith(real_root)
    except (OSError, RuntimeError):
        return False


def delete_forever(
    config,
    *,
    file_ids: Iterable[int] | None = None,
    group: str | None = None,
    everything: bool = False,
    via: str = VIA_CLI,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    trash: Callable[[Path], str] = send_to_trash,
) -> DeleteReport:
    """Delete removed files for good. Only files sitting in Removed; each one checked before it goes.

    A file is deleted only when the journal says it is in Removed, its path
    is inside the Removed folder, it is a plain file, and it is still the
    bytes the catalog recorded. Anything else is refused with the reason and
    left exactly as it is. A file already missing is recorded as deleted.
    """
    stream = stream if stream is not None else io.StringIO()
    report = DeleteReport()
    ids = _resolve(catalog, file_ids=file_ids, group=group, everything=everything)
    place_report = PlaceReport(status=RunStatus.OK)
    for account in sorted({copy.account for copy in (catalog.copy_by_id(i) for i in ids) if copy is not None}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=place_report)
    reconcile(catalog)
    folder = set_aside_root(Path(config.library_root))
    for file_id in ids:
        if stop_requested():
            report.stopped = True
            break
        copy = catalog.copy_by_id(file_id)
        if copy is None:
            report.refused.append((file_id, f"no file with id {file_id} in the catalog"))
            continue
        if not catalog.is_set_aside(copy):
            report.refused.append((file_id, "not in Removed; only a removed file can be deleted for good"))
            continue
        path = Path(copy.path)
        if not _inside(path, folder):
            report.refused.append((file_id, f"its path is not inside the Removed folder: {copy.path}"))
            continue
        how = "gone"
        try:
            present = path.exists() or path.is_symlink()
        except OSError as exc:
            report.failed.append((file_id, f"could not look at {copy.path}: {exc}"))
            continue
        if not present and not _missing(path, Path(config.library_root)):
            # The drive or the folder cannot be reached: that is not a
            # deleted file, and recording it as one would strand it.
            report.failed.append((file_id, f"the Removed folder can't be reached right now: {copy.path}"))
            continue
        if present:
            if path.is_symlink() or not path.is_file():
                report.refused.append((file_id, f"not a plain file: {copy.path}"))
                continue
            try:
                same = calculate_hash(path) == copy.sha256
            except OSError as exc:
                report.failed.append((file_id, f"could not read {copy.path}: {exc}"))
                continue
            if not same:
                report.refused.append((file_id, f"the file at {copy.path} is not the one PhotoFlow removed; left alone"))
                continue
            # Looked at again at the last moment: the hash above can take
            # seconds on a long video, and a folder swapped for a link in
            # that time must not turn this into a delete somewhere else.
            if not _inside(path, folder) or path.is_symlink():
                report.refused.append((file_id, f"its path no longer leads inside the Removed folder: {copy.path}"))
                continue
            try:
                how = trash(path)
            except OSError as exc:
                report.failed.append((file_id, f"could not delete {copy.path}: {exc}"))
                continue
        _record_deleted(catalog, copy, how)
        sink.emit(
            "remove.deleted",
            {"file_id": file_id, "account": copy.account, "path": copy.path, "sha256": copy.sha256,
             "byte_size": copy.byte_size, "how": how, "who": whoami(), "via": via},
        )
        if how == "gone":
            report.gone.append(file_id)
        else:
            report.deleted.append(file_id)
            report.bytes += int(copy.byte_size or 0)
            if how == "recycled":
                report.recycled += 1
            _prune_empty(path.parent, folder)
    if report.failed:
        report.status = RunStatus.INCOMPLETE
    elif report.stopped:
        report.status = RunStatus.STOPPED
    print(f"deleted {len(report.deleted)} file(s) for good" + (f", {len(report.gone)} were already gone" if report.gone else ""), file=stream)
    for file_id, reason in report.refused:
        print(f"  file {file_id} refused: {reason}", file=stream)
    for file_id, reason in report.failed:
        print(f"  file {file_id} failed: {reason}", file=stream)
    return report


def _record_deleted(catalog: Catalog, copy: CopyRecord, how: str) -> None:
    assert copy.id is not None
    member = catalog.removal_member_for_file(copy.id)
    if member is not None:
        catalog.set_removal_member_state(member.id, REMOVAL_DELETED, note=f"deleted for good ({how})")
    else:
        other = catalog.consolidation_member_for_file(copy.id)
        if other is not None:
            catalog.set_consolidation_member_state(other.id, CONSOLIDATION_GONE, note=f"deleted for good by the owner ({how})")
    catalog.mark_deleted_for_good(copy.id, copy.sha256)


def _prune_empty(folder: Path, stop_at: Path) -> None:
    """Remove the now-empty folders between a deleted file and the Removed folder. Never the Removed folder itself."""
    root = stop_at.as_posix().rstrip("/") + "/"
    current = folder
    for _ in range(16):
        if not current.as_posix().startswith(root):
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


# ----------------------------------------------------------------------
# What a deletion would cost
# ----------------------------------------------------------------------


def coverage_of(config, catalog: Catalog, file_ids: Iterable[int]) -> Coverage:
    """Sort removed files by where else their bytes exist. Reads the catalog only.

    `in_icloud`: a recent complete check of an account found these bytes
    there (`photoflow.cloud_coverage`). `elsewhere`: another file in the
    library holds the same bytes, the file is the extra copy of a duplicate
    group whose kept copy is still in the library, or it came from a source
    folder (which PhotoFlow never changes). `only_copy`: none of those.
    """
    from photoflow.cloud_coverage import DEFAULT_MAX_AGE_DAYS, PRESENT, build_cloud_coverage

    accounts = list(config.account_names()) if hasattr(config, "account_names") else []
    cloud = (
        build_cloud_coverage(catalog, accounts, max_age_days=getattr(config, "coverage_max_age_days", DEFAULT_MAX_AGE_DAYS))
        if accounts
        else None
    )
    local = set(config.local_source_names()) if hasattr(config, "local_source_names") else set()
    in_icloud: list[int] = []
    elsewhere: list[int] = []
    only: list[int] = []
    for file_id in dict.fromkeys(int(i) for i in file_ids):
        copy = catalog.copy_by_id(file_id)
        if copy is None:
            continue
        if cloud is not None and cloud.verdict(copy.sha256).status == PRESENT:
            in_icloud.append(file_id)
            continue
        twin = any(other.id != copy.id and catalog.is_placed(other) for other in catalog.copies_of(copy.sha256))
        kept = False
        member = catalog.consolidation_member_for_file(file_id)
        if member is not None:
            row = catalog.consolidation(member.consolidation_id)
            keeper = catalog.copy_by_id(row.keeper_file_id) if row is not None else None
            kept = keeper is not None and catalog.is_placed(keeper)
        if twin or kept or (copy.account in local and copy.account != LIBRARY_SOURCE):
            elsewhere.append(file_id)
        else:
            only.append(file_id)
    return Coverage(in_icloud=tuple(in_icloud), elsewhere=tuple(elsewhere), only_copy=tuple(only))
