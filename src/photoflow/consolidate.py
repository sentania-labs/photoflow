"""Explicit, recoverable consolidation of a duplicate or variant group. No Qt.

Roadmap slice 15, Milestone 3 (steering spec section 4.3, the consolidation
policy). The library may hold several copies of one picture: exact
duplicates (slice 6, the same bytes placed from two sources) and variants
(slice 11, the same picture at another size, quality or format). The owner,
and only the owner, decides to keep one and set the others aside:

    photoflow consolidate --group ID --keep FILE_ID
    photoflow consolidate --accept-suggested --ids ID... | --filter KEY=VALUE,...
    photoflow consolidate undo GROUP_ID

The inspector offers the same two actions on a file in a group
(`photoflow.gui.consolidation_model`), and the Browser's selection bar
offers the batch form (`photoflow.batch`, action `consolidate`). The
action never runs on its own: `photoflow sync` never calls it, no pass
ever does, and nothing here deletes a file. In the window the set-aside
folder is called Removed (`photoflow.remove`): the copies set aside here
are listed there beside the files the owner removed, and can be put back
or, by a separate explicit act, deleted for good (steering spec 4.4).

The owner's rules, and how each is kept:

* **Manual approval is mandatory.** Every consolidation starts from a
  command or a click naming the group and the keeper (or accepting the
  keeper the variant pass suggested, by that same click). The decision is
  recorded first (`Catalog.record_consolidation`: the group, the keeper,
  every copy to move, who, when, from where, and the evidence the owner
  was shown, as JSON), then the moves happen.
* **Nothing is deleted.** Every non-kept library copy moves to
  `<library>/set-aside/<YYYY-MM-DD>/<original relative path>` through the
  slice 5 journal (`photoflow.place.move_placed`: intent, copy to a
  partial, verify, rename, record, delete the source, done), with reason
  `set_aside`. The copy's row keeps its id; its path becomes the set-aside
  path; the thumbnail cache (keyed by `files.id` and the bytes) and the
  variant tables (keyed by the bytes) follow without being touched. A
  crash at any step is recovered by `place.recover_open_moves`, run by
  whichever command comes next; a crash between the decision and the
  journal leaves the decision recorded and the move not begun, and a
  rerun of the same command finishes it. The kept copy keeps its place,
  and is put in every album of the owner's (and every event) a copy
  leaving was in. Nothing in the set-aside folder expires; only the owner
  empties it, from Removed (`photoflow.remove.delete_forever`) or by hand.
* **Recoverable.** `undo_consolidation` moves every set-aside copy back to
  its library path through the same journal (reason `set_aside_restored`),
  marks the consolidation undone, and leaves the row so the chain of
  decisions is never lost. A set-aside copy that is no longer on disk
  cannot come back: its member row is marked `gone`, the consolidation
  row says so, and when nothing is left to restore the undo is refused
  with "set-aside copy gone". Repeated consolidate and undo never lose a
  file.
* **A copy still in staging is never touched.** A group with a member
  that is not in the library (held, pending, or set aside by another
  consolidation) is refused whole, with that reason. The one exception is
  a copy the placement pass marked a duplicate and kept out of the library
  because the library already holds its bytes: it is not one of the copies
  in the folders, so it is left where it is and the group goes ahead.
  Live Photo halves move with their still, and a half still in staging
  refuses the group the same way.

One `consolidate.recorded` audit record carries the group, the keeper,
every copy moved, who and the evidence; one `consolidate.undone` the
reversal, with the copies restored and the ones gone; each move is a
`place.item` with reason `set_aside` or `set_aside_restored`, so the
inspector's audit lines show the chain for every file. A refusal is a
`consolidate.refused` line and a `ConsolidateError`: nothing moved.
"""

from __future__ import annotations

import getpass
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.catalog import (
    CONSOLIDATION_GONE,
    CONSOLIDATION_RESTORED,
    CONSOLIDATION_SET_ASIDE,
    PLACEMENT_DONE,
    Catalog,
    ConsolidationMemberRow,
    ConsolidationRow,
    CopyRecord,
    calculate_hash,
)
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.place import (
    OUTCOME_PLACED,
    PLACED_RESTORED,
    PLACED_SET_ASIDE,
    Eligible,
    PlaceReport,
    move_placed,
    recover_open_moves,
)
from photoflow.thumbnails import KIND_VIDEO, media_kind

__all__ = [
    "GROUP_DUPLICATE",
    "GROUP_VARIANT",
    "SET_ASIDE_DIR",
    "VIA_BATCH",
    "VIA_CLI",
    "VIA_INSPECTOR",
    "ConsolidateError",
    "Group",
    "GroupRef",
    "consolidate_group",
    "consolidate_selection",
    "group_for_file",
    "group_label",
    "groups_of_file",
    "is_settled",
    "list_consolidations",
    "load_group",
    "members_to_move",
    "parse_group",
    "set_aside_destination",
    "set_aside_root",
    "suggested_keeper",
    "undo_consolidation",
    "whoami",
]

GROUP_DUPLICATE = "duplicate"
GROUP_VARIANT = "variant"
#: The folder under the library root the set-aside copies go to.
SET_ASIDE_DIR = "set-aside"
#: `consolidations.via`: where the owner's decision came from.
VIA_INSPECTOR = "inspector"
VIA_BATCH = "batch"
VIA_CLI = "cli"

#: How many hex digits of the bytes a duplicate group's id shows.
_DUPLICATE_ID_DIGITS = 12
_HEX = frozenset("0123456789abcdef")


class ConsolidateError(Exception):
    """A refusal: the group, the keeper or a member does not allow it. Nothing changed."""


@dataclass(frozen=True)
class GroupRef:
    """One group: `duplicate` keyed by the bytes, or `variant` keyed by the variant group's id."""

    kind: str
    key: str

    @property
    def id(self) -> str:
        """The owner's handle: `d<12 hex>` for a duplicate group, `v<n>` for a variant group."""
        if self.kind == GROUP_VARIANT:
            return f"v{self.key}"
        return f"d{self.key[:_DUPLICATE_ID_DIGITS]}"

    def __str__(self) -> str:
        return self.id


@dataclass(frozen=True)
class Group:
    """A group as the owner is shown it: every file holding its bytes, the suggestion, the evidence."""

    ref: GroupRef
    members: tuple[CopyRecord, ...]
    suggested_keeper: int | None
    evidence: tuple[dict[str, object], ...]
    #: The consolidation of this group the owner has not undone, if any.
    consolidation: ConsolidationRow | None = None

    @property
    def member_ids(self) -> tuple[int, ...]:
        return tuple(member.id for member in self.members if member.id is not None)


def group_label(ref: GroupRef) -> str:
    """`duplicate group d1a2b3c4d5e6` or `variant group v12`."""
    return f"{ref.kind} group {ref.id}"


# ----------------------------------------------------------------------
# Finding a group
# ----------------------------------------------------------------------


def parse_group(text: str, catalog: Catalog) -> GroupRef:
    """A group id as the owner types it into a `GroupRef`.

    `v12` or `variant:12` or a bare number is the variant group; `d<hex>`,
    `duplicate:<hex>` or a bare hex string of eight digits or more is the
    duplicate group whose bytes start so (the prefix must name one set of
    bytes). Anything else is a `ConsolidateError`.
    """
    word = text.strip().lower()
    if not word:
        raise ConsolidateError("a group id is needed: v<n> for a variant group, d<hex> for a duplicate group")
    kind: str | None = None
    rest = word
    for prefix, found in (("variant:", GROUP_VARIANT), ("duplicate:", GROUP_DUPLICATE), ("v", GROUP_VARIANT), ("d", GROUP_DUPLICATE)):
        if word.startswith(prefix) and len(word) > len(prefix):
            kind, rest = found, word[len(prefix):]
            break
    if kind is None:
        if rest.isdigit():
            kind = GROUP_VARIANT
        elif len(rest) >= 8 and set(rest) <= _HEX:
            kind = GROUP_DUPLICATE
        else:
            raise ConsolidateError(f"{text!r} is not a group id; use v<n> for a variant group or d<hex> for a duplicate group")
    if kind == GROUP_VARIANT:
        if not rest.isdigit():
            raise ConsolidateError(f"{text!r} is not a variant group id; the form is v<n>")
        return GroupRef(GROUP_VARIANT, str(int(rest)))
    if len(rest) < 8 or not set(rest) <= _HEX:
        raise ConsolidateError(f"{text!r} is not a duplicate group id; the form is d<at least eight hex digits of the bytes>")
    hashes = catalog.hashes_with_prefix(rest)
    if not hashes:
        raise ConsolidateError(f"no file in the catalog has bytes starting {rest}")
    if len(hashes) > 1:
        raise ConsolidateError(f"{rest} names {len(hashes)} different sets of bytes; give more digits")
    return GroupRef(GROUP_DUPLICATE, hashes[0])


def groups_of_file(catalog: Catalog, copy: CopyRecord) -> list[GroupRef]:
    """Every group this file belongs to: its variant group first, then its duplicate group (two or more copies)."""
    out: list[GroupRef] = []
    variant = catalog.variant_group_of(copy.sha256)
    if variant is not None:
        out.append(GroupRef(GROUP_VARIANT, str(variant.id)))
    if len(catalog.copies_of(copy.sha256)) > 1:
        out.append(GroupRef(GROUP_DUPLICATE, copy.sha256))
    return out


def group_for_file(catalog: Catalog, copy: CopyRecord) -> GroupRef | None:
    """The group a consolidation of this file acts on: the variant group when there is one (it holds every exact copy too)."""
    groups = groups_of_file(catalog, copy)
    return groups[0] if groups else None


def load_group(catalog: Catalog, ref: GroupRef) -> Group | None:
    """The group with every member, the suggested keeper and the evidence, or None when there is no such group."""
    members: list[CopyRecord] = []
    evidence: list[dict[str, object]] = []
    suggested: int | None = None
    if ref.kind == GROUP_VARIANT:
        try:
            group_id = int(ref.key)
        except ValueError:
            return None
        row = catalog.variant_group(group_id)
        if row is None:
            return None
        for member in row.members:
            copies = catalog.copies_of(member.sha256)
            members.extend(copies)
            for copy in copies:
                evidence.append(
                    {
                        **_copy_evidence(catalog, copy),
                        "distance": member.distance,
                        "width": member.width,
                        "height": member.height,
                        "format": member.format,
                        "suggested_bytes": member.keeper,
                    }
                )
        suggested = suggested_keeper(catalog, ref, members, keeper_sha256=row.keeper_sha256, keeper_file_id=row.keeper_file_id)
    else:
        members = catalog.copies_of(ref.key)
        if len(members) < 2:
            return None
        for copy in members:
            evidence.append(_copy_evidence(catalog, copy))
        suggested = suggested_keeper(catalog, ref, members)
    for item in evidence:
        item["suggested"] = item["file_id"] == suggested
    return Group(
        ref=ref,
        members=tuple(members),
        suggested_keeper=suggested,
        evidence=tuple(evidence),
        consolidation=catalog.active_consolidation_for_group(ref.kind, ref.key),
    )


def suggested_keeper(
    catalog: Catalog,
    ref: GroupRef,
    members: list[CopyRecord],
    *,
    keeper_sha256: str | None = None,
    keeper_file_id: int | None = None,
) -> int | None:
    """The copy to keep, as a suggestion: the variant pass's keeper when it is in the library, else the oldest library copy of its bytes, else the oldest library copy of all."""
    placed = [member for member in members if member.id is not None and catalog.is_placed(member)]
    if not placed:
        return None
    if ref.kind == GROUP_VARIANT:
        if keeper_file_id is not None and any(member.id == keeper_file_id for member in placed):
            return keeper_file_id
        same = [member for member in placed if member.sha256 == keeper_sha256]
        if same:
            return same[0].id
    return placed[0].id


def _copy_evidence(catalog: Catalog, copy: CopyRecord) -> dict[str, object]:
    return {
        "file_id": copy.id,
        "account": copy.account,
        "role": copy.role,
        "path": copy.path,
        "sha256": copy.sha256,
        "byte_size": copy.byte_size,
        "placed": catalog.is_placed(copy),
        "set_aside": catalog.is_set_aside(copy),
    }


# ----------------------------------------------------------------------
# What moves
# ----------------------------------------------------------------------


def members_to_move(catalog: Catalog, group: Group, keeper_id: int) -> list[CopyRecord]:
    """Every copy a consolidation keeping `keeper_id` moves aside, Live Photo halves included, in row order.

    The keeper must be in the group and in the library; every other member
    and every half must be in the library too, or the group is refused
    with the file named: a copy still in staging is never touched.
    """
    keeper = next((member for member in group.members if member.id == keeper_id), None)
    if keeper is None:
        raise ConsolidateError(f"file {keeper_id} is not in {group_label(group.ref)}; its members are {', '.join(str(i) for i in group.member_ids)}")
    if not catalog.is_placed(keeper):
        raise ConsolidateError(f"file {keeper_id} is not in the library; the keeper must be a placed copy")
    keeper_halves = _halves_of(catalog, keeper)
    for half in keeper_halves:
        if half.id is not None and not catalog.is_placed(half):
            raise ConsolidateError(
                f"{group_label(group.ref)} is refused: Live Photo half file {half.id} of keeper file {keeper_id} "
                f"is {_where(catalog, half)}, not in the library; a copy still in staging is never touched"
            )
    keep_ids = {keeper_id} | {half.id for half in keeper_halves}
    out: list[CopyRecord] = []
    seen: set[int] = set()
    for member in group.members:
        if member.id is None or member.id in keep_ids:
            continue
        for copy in (member, *_halves_of(catalog, member)):
            if copy.id is None or copy.id in seen or copy.id in keep_ids:
                continue
            seen.add(copy.id)
            if catalog.is_set_aside(copy):
                # Already out of the library: removed by the owner, set
                # aside by an earlier decision, or deleted for good from
                # Removed. There is nothing of it left to set aside.
                continue
            if not catalog.is_placed(copy) and catalog.current_duplicate_for(copy) is not None:
                # A copy another source still holds, marked and kept out of
                # the library by the placement pass. It was never in the
                # folders, so there is nothing of it to set aside; it stays
                # where it is, untouched, and does not hold the group up.
                continue
            if not catalog.is_placed(copy):
                where = _where(catalog, copy)
                what = "Live Photo half" if copy.id != member.id else "copy"
                raise ConsolidateError(
                    f"{group_label(group.ref)} is refused: {what} file {copy.id} is {where}, not in the library; "
                    "a copy still in staging is never touched"
                )
            out.append(copy)
    if not out:
        raise ConsolidateError(f"nothing to set aside: file {keeper_id} is the only library copy in {group_label(group.ref)}")
    return out


def _where(catalog: Catalog, copy: CopyRecord) -> str:
    if catalog.is_set_aside(copy):
        return "already set aside"
    if any(row.file_id == copy.id for row in catalog.open_placements(copy.account)):
        return "in the middle of a move"
    return "still in staging"


def _halves_of(catalog: Catalog, copy: CopyRecord) -> list[CopyRecord]:
    """The other halves of a Live Photo: by the decision's pairing, else by the shared source asset."""
    if copy.id is None:
        return []
    ids: list[int] = []
    decision = catalog.current_date_for(copy)
    if decision is not None and decision.paired_with is not None and decision.paired_with != copy.id:
        ids.append(decision.paired_with)
    ids.extend(video_id for video_id in catalog.paired_file_ids(copy.id) if video_id != copy.id)
    if not ids:
        video = media_kind(copy.path) == KIND_VIDEO
        for sibling in catalog.copies_for_source(copy.account, copy.asset_id):
            if sibling.id is None or sibling.id == copy.id:
                continue
            if (media_kind(sibling.path) == KIND_VIDEO) != video and (copy.role == "complement" or sibling.role == "complement"):
                ids.append(sibling.id)
    out: list[CopyRecord] = []
    for half_id in dict.fromkeys(ids):
        half = catalog.copy_by_id(half_id)
        if half is not None:
            out.append(half)
    return out


def set_aside_root(library_root: Path) -> Path:
    return library_root / SET_ASIDE_DIR


def set_aside_destination(library_root: Path, copy: CopyRecord, day: str, catalog: Catalog, taken: set[str]) -> Path:
    """`<library>/set-aside/<day>/<the copy's path relative to the library>`, stepping to `-2`, `-3` if that is taken."""
    path = Path(copy.path)
    try:
        relative = path.relative_to(library_root)
    except ValueError:
        relative = Path(path.name)
    folder = set_aside_root(library_root) / day / relative.parent
    return _free(folder, relative.name, copy, catalog, taken)


def _free(folder: Path, name: str, copy: CopyRecord, catalog: Catalog, taken: set[str]) -> Path:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    ordinal = 1
    while True:
        tail = f"-{ordinal}" if ordinal > 1 else ""
        candidate = folder / (f"{stem}{tail}.{ext}" if ext else f"{stem}{tail}")
        key = candidate.as_posix()
        owner = catalog.copy_for_path(key)
        if owner is not None and owner.id == copy.id:
            return candidate
        if owner is None and key not in taken and not _exists(candidate):
            return candidate
        ordinal += 1


def _exists(path: Path) -> bool:
    try:
        return path.exists() or Path(str(path) + ".partial").exists()
    except OSError:
        return True


def whoami() -> str:
    try:
        return getpass.getuser() or "owner"
    except Exception:  # noqa: BLE001 - no user name is not a reason to refuse the owner's decision
        return "owner"


# ----------------------------------------------------------------------
# Consolidate
# ----------------------------------------------------------------------


def consolidate_group(
    config,
    *,
    group: str | GroupRef,
    keep: int,
    via: str = VIA_CLI,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """Keep `keep` and move every other library copy of the group aside. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely; `library_root` and
    `period.timezone` are read. A group already consolidated with this
    keeper has its unfinished moves finished (the rerun after a crash) and
    is reported as it stands; with another keeper it is refused. Returns
    `INCOMPLETE` when a move did not finish (the decision stands; a rerun
    retries it).
    """
    ref = parse_group(group, catalog) if isinstance(group, str) else group
    loaded = load_group(catalog, ref)
    if loaded is None:
        raise _refused(sink, ref, f"there is no {group_label(ref)} in the catalog")
    active = loaded.consolidation
    if active is not None:
        if active.keeper_file_id != keep:
            raise _refused(
                sink, ref,
                f"{group_label(ref)} is already consolidated keeping file {active.keeper_file_id} "
                f"(consolidation {active.id}); undo it first",
            )
        if not is_settled(catalog, active) or not _more_to_move(catalog, loaded, keep):
            return _settle(config, active, ref, catalog=catalog, sink=sink, stream=stream)
        # Settled, and a copy has joined the group since (a new download, a
        # file copied in by hand): the same keeper, a further consolidation
        # of its own, undone on its own.
    try:
        members_to_move(catalog, loaded, keep)
    except ConsolidateError as exc:
        raise _refused(sink, ref, str(exc)) from exc

    zone = ZoneInfo(config.period.timezone)
    report = PlaceReport(status=RunStatus.OK)
    for account in sorted({member.account for member in loaded.members}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=report)
    loaded = load_group(catalog, ref)
    assert loaded is not None
    try:
        moving = members_to_move(catalog, loaded, keep)
    except ConsolidateError as exc:
        raise _refused(sink, ref, str(exc)) from exc

    day = datetime.now(zone).date().isoformat()
    taken: set[str] = set()
    planned: list[tuple[CopyRecord, Path]] = []
    for copy in moving:
        dest = set_aside_destination(config.library_root, copy, day, catalog, taken)
        taken.add(dest.as_posix())
        planned.append((copy, dest))
    who = whoami()
    consolidation_id = catalog.record_consolidation(
        group_kind=ref.kind,
        group_key=ref.key,
        keeper_file_id=keep,
        who=who,
        via=via,
        evidence_json=json.dumps(list(loaded.evidence), sort_keys=True),
        members=[(copy.id or 0, copy.sha256, copy.path, dest.as_posix()) for copy, dest in planned],
    )
    keeper = catalog.copy_by_id(keep)
    sink.emit(
        "consolidate.recorded",
        {
            "consolidation_id": consolidation_id,
            "group": ref.id,
            "group_kind": ref.kind,
            "file_id": keep,
            "account": keeper.account if keeper is not None else "",
            "path": keeper.path if keeper is not None else "",
            "keeper_file_id": keep,
            "suggested_keeper": loaded.suggested_keeper,
            "moved_file_ids": [copy.id for copy, _dest in planned],
            "set_aside_paths": [dest.as_posix() for _copy, dest in planned],
            "who": who,
            "via": via,
            "evidence": list(loaded.evidence),
        },
    )
    _carry_albums(catalog, sink, consolidation_id, keep, [copy for copy, _dest in planned])
    row = catalog.consolidation(consolidation_id)
    assert row is not None
    return _settle(config, row, ref, catalog=catalog, sink=sink, stream=stream, report=report, fresh=True)


def _more_to_move(catalog: Catalog, group: Group, keeper_id: int) -> bool:
    """Whether keeping `keeper_id` would still set a library copy of the group aside."""
    try:
        return bool(members_to_move(catalog, group, keeper_id))
    except ConsolidateError:
        return False


def _carry_albums(catalog: Catalog, sink: AuditSink, consolidation_id: int, keeper_id: int, moving: list[CopyRecord]) -> None:
    """Put the kept copy in every album of the owner's (and every event) a copy going to Removed is in.

    The owner put the picture in the album, not one particular file of it,
    so the picture stays in the album when that file leaves. Book years are
    left alone: their members follow the files' dates. The removed copies
    keep their own memberships, so putting one back changes nothing.
    """
    added: list[int] = []
    for copy in moving:
        if copy.id is None:
            continue
        for album in catalog.albums_of_file(copy.id):
            if album.book_year:
                continue
            if catalog.add_album_member(album.id, keeper_id):
                added.append(album.id)
    if added:
        sink.emit(
            "consolidate.albums_carried",
            {"consolidation_id": consolidation_id, "keeper_file_id": keeper_id, "album_ids": sorted(set(added))},
        )


def _settle(
    config,
    row: ConsolidationRow,
    ref: GroupRef,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
    report: PlaceReport | None = None,
    fresh: bool = False,
) -> RunStatus:
    """Move every set-aside member of a recorded consolidation that is not yet at its set-aside path."""
    report = report if report is not None else PlaceReport(status=RunStatus.OK)
    if not fresh:
        for account in sorted({m.account for m in map(catalog.copy_by_id, [x.file_id for x in row.members]) if m is not None}):
            recover_open_moves(account, catalog=catalog, sink=sink, report=report)
    moved: list[int] = []
    already: list[int] = []
    failed: list[int] = []
    for member in row.set_aside_members:
        copy = catalog.copy_by_id(member.file_id)
        if copy is None:
            failed.append(member.file_id)
            continue
        if copy.path == member.set_aside_path and catalog.is_set_aside(copy):
            already.append(member.file_id)
            continue
        if not catalog.is_placed(copy):
            # Neither at the set-aside path by a finished move nor in the
            # library: a move still open, or a path the owner changed.
            # Nothing is touched; the rerun looks again.
            failed.append(member.file_id)
            continue
        outcome = move_placed(
            copy, Path(member.set_aside_path),
            Eligible(reason=PLACED_SET_ASIDE, chosen=_chosen_of(catalog, copy), decision=catalog.current_date_for(copy)),
            account=copy.account, catalog=catalog, sink=sink, report=report,
        )
        if outcome is OUTCOME_PLACED:
            catalog.set_consolidation_member_state(member.id, CONSOLIDATION_SET_ASIDE)
            moved.append(member.file_id)
        else:
            failed.append(member.file_id)
    keeper = catalog.copy_by_id(row.keeper_file_id)
    head = f"{group_label(ref)}: kept file {row.keeper_file_id}" + (f" at {keeper.path}" if keeper is not None else "")
    if fresh:
        print(f"{head}; set aside {len(moved)} file(s) under {set_aside_root(config.library_root).as_posix()} (consolidation {row.id})", file=stream)
    elif moved:
        print(f"{head}; finished setting aside {len(moved)} file(s) (consolidation {row.id})", file=stream)
    else:
        print(f"{head}; already consolidated (consolidation {row.id}), nothing to do", file=stream)
    for file_id in moved:
        now = catalog.copy_by_id(file_id)
        print(f"  file {file_id} set aside at {now.path if now is not None else '?'}", file=stream)
    for file_id in failed:
        print(f"  file {file_id}: the move did not finish; rerun the same consolidate to retry", file=stream)
    return RunStatus.INCOMPLETE if failed else RunStatus.OK


def is_settled(catalog: Catalog, row: ConsolidationRow) -> bool:
    """Whether every copy the consolidation set aside sits at its set-aside path by a finished move."""
    for member in row.set_aside_members:
        copy = catalog.copy_by_id(member.file_id)
        if copy is None or copy.path != member.set_aside_path or not catalog.is_set_aside(copy):
            return False
    return True


def _chosen_of(catalog: Catalog, copy: CopyRecord) -> str:
    """The date the file's current folder was chosen under: the newest finished move to its path."""
    if copy.id is not None:
        for row in reversed(catalog.placements_for_file(copy.id)):
            if row.state == PLACEMENT_DONE and row.dest_path == copy.path and row.chosen:
                return row.chosen
    decision = catalog.current_date_for(copy)
    return decision.chosen if decision is not None and decision.chosen else ""


def _refused(sink: AuditSink, ref: GroupRef, reason: str) -> ConsolidateError:
    sink.emit("consolidate.refused", {"group": ref.id, "group_kind": ref.kind, "reason": reason})
    return ConsolidateError(reason)


# ----------------------------------------------------------------------
# Undo
# ----------------------------------------------------------------------


def undo_consolidation(
    config,
    *,
    group: str | GroupRef,
    via: str = VIA_CLI,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """Put every set-aside copy of the group's consolidation back to its library path, and mark the row undone.

    `group` may also be `c<n>`, a consolidation id. Every member is looked
    at before anything moves: a copy whose set-aside file is no longer on
    disk is marked `gone` and named on the row, and the undo is refused
    whole with "set-aside copy gone" (the row stays active, saying so).
    Returns `INCOMPLETE` when a move back did not finish (the row stays
    active; a rerun retries it, counting what the earlier run already put
    back, and marks the row undone once every copy is back).
    """
    row: ConsolidationRow | None
    if isinstance(group, str) and group.strip().lower().startswith("c") and group.strip()[1:].isdigit():
        row = catalog.consolidation(int(group.strip()[1:]))
        if row is None or not row.active:
            raise ConsolidateError(f"consolidation {group.strip()[1:]} does not exist or is already undone")
        ref = GroupRef(row.group_kind, row.group_key)
    else:
        ref = parse_group(group, catalog) if isinstance(group, str) else group
        row = catalog.active_consolidation_for_group(ref.kind, ref.key)
        if row is None:
            raise _refused(sink, ref, f"{group_label(ref)} is not consolidated; there is nothing to undo")

    report = PlaceReport(status=RunStatus.OK)
    for account in sorted({m.account for m in map(catalog.copy_by_id, [x.file_id for x in row.members]) if m is not None}):
        recover_open_moves(account, catalog=catalog, sink=sink, report=report)
    row = catalog.consolidation(row.id)
    assert row is not None

    # Look at every member before anything moves. A member an earlier,
    # interrupted undo already put back counts as restored; a copy whose
    # set-aside file is gone refuses the whole undo, so the owner never sees
    # "undone" on a group a copy of which could not come back.
    restored: list[int] = []
    gone: list[tuple[ConsolidationMemberRow, str]] = []
    to_restore: list[tuple[ConsolidationMemberRow, CopyRecord]] = []
    deleted_for_good = catalog.library_removed_ids()
    if not Path(config.library_root).is_dir():
        # An unplugged drive is not a lost copy: nothing is marked gone.
        raise _refused(sink, ref, f"your photos folder can't be reached right now; {group_label(ref)} was left as it is")
    for member in row.members:
        if member.state == CONSOLIDATION_RESTORED:
            restored.append(member.file_id)
            continue
        if member.file_id in deleted_for_good:
            # The owner deleted this copy for good from Removed. That was
            # his decision about one file; the others still come back.
            continue
        copy = catalog.copy_by_id(member.file_id)
        if copy is None:
            gone.append((member, "the catalog no longer has the file"))
        elif catalog.is_placed(copy):
            # Back in the library already: an interrupted undo the recovery
            # above completed, or the owner's own doing. Recorded as restored.
            catalog.set_consolidation_member_state(member.id, CONSOLIDATION_RESTORED)
            restored.append(member.file_id)
        elif not _intact(Path(copy.path), copy.sha256):
            gone.append((member, f"set-aside copy gone: nothing with its bytes at {copy.path}"))
        else:
            to_restore.append((member, copy))
    if gone:
        for member, why in gone:
            catalog.set_consolidation_member_state(member.id, CONSOLIDATION_GONE, note=why)
        note = "set-aside copy gone for file " + ", ".join(str(m.file_id) for m, _ in gone) + "; could not be put back"
        if restored:
            note += "; file " + ", ".join(str(i) for i in restored) + " already back in the library"
        catalog.note_consolidation(row.id, f"undo refused: {note}")
        raise _refused(sink, ref, f"set-aside copy gone: {group_label(ref)} cannot be undone; {note}")
    if not to_restore and not restored and any(member.file_id in deleted_for_good for member in row.members):
        catalog.finish_consolidation(row.id)
        print(f"{group_label(ref)}: every copy set aside was deleted for good; nothing to put back", file=stream)
        return RunStatus.OK
    if not to_restore and not restored:
        catalog.note_consolidation(row.id, "undo refused: nothing was set aside")
        raise _refused(sink, ref, f"set-aside copy gone: {group_label(ref)} cannot be undone; nothing to restore")

    failed: list[int] = []
    taken: set[str] = set()
    for member, copy in to_restore:
        dest = _restore_destination(member.library_path, copy, catalog, taken)
        taken.add(dest.as_posix())
        outcome = move_placed(
            copy, dest,
            Eligible(reason=PLACED_RESTORED, chosen=_chosen_of(catalog, copy), decision=catalog.current_date_for(copy)),
            account=copy.account, catalog=catalog, sink=sink, report=report,
        )
        if outcome is OUTCOME_PLACED:
            catalog.set_consolidation_member_state(member.id, CONSOLIDATION_RESTORED)
            restored.append(member.file_id)
        else:
            failed.append(member.file_id)
    if failed:
        catalog.note_consolidation(row.id, "undo did not finish for file " + ", ".join(str(i) for i in failed))
    else:
        catalog.finish_consolidation(row.id)
    keeper = catalog.copy_by_id(row.keeper_file_id)
    sink.emit(
        "consolidate.undone",
        {
            "consolidation_id": row.id,
            "group": ref.id,
            "group_kind": ref.kind,
            "file_id": row.keeper_file_id,
            "account": keeper.account if keeper is not None else "",
            "path": keeper.path if keeper is not None else "",
            "keeper_file_id": row.keeper_file_id,
            "restored_file_ids": restored,
            "failed_file_ids": failed,
            "finished": not failed,
            "who": whoami(),
            "via": via,
        },
    )
    print(
        f"{group_label(ref)}: undid consolidation {row.id}; put back {len(restored)} file(s)"
        + (f", {len(failed)} not finished" if failed else ""),
        file=stream,
    )
    for file_id in restored:
        now = catalog.copy_by_id(file_id)
        print(f"  file {file_id} back at {now.path if now is not None else '?'}", file=stream)
    for file_id in failed:
        print(f"  file {file_id}: the move back did not finish; rerun the undo to retry", file=stream)
    return RunStatus.INCOMPLETE if failed else RunStatus.OK


def _restore_destination(library_path: str, copy: CopyRecord, catalog: Catalog, taken: set[str]) -> Path:
    """The library path the copy left, or the next free `-n` name beside it when something sits there now."""
    wanted = Path(library_path)
    return _free(wanted.parent, wanted.name, copy, catalog, taken)


def _intact(path: Path, sha256: str) -> bool:
    try:
        return path.is_file() and calculate_hash(path) == sha256
    except OSError:
        return False


# ----------------------------------------------------------------------
# The batch form: accept the suggested keeper over a selection
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class SelectionOutcome:
    """What happened to one group a selection named: which selected files are in it, and the outcome."""

    ref: GroupRef
    file_ids: tuple[int, ...]
    #: `applied`, `already_applied`, `refused`, `failed`; the words `photoflow.batch` uses.
    outcome: str
    reason: str = ""


def consolidate_selection(
    config,
    file_ids: tuple[int, ...],
    *,
    via: str = VIA_BATCH,
    exact: bool = False,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> list[SelectionOutcome]:
    """Keep the suggested keeper of every group the selected files belong to, one consolidation per group.

    A selected file in no group is refused on its own; a group is acted on
    once however many of its files were selected. A group already
    consolidated with its suggested keeper, with every move finished, is
    `already_applied`; a refusal names the reason; an exception is
    `failed` with its words, and the next group is tried.

    With `exact`, each selected file names its set of exact copies (the
    same bytes) and nothing wider, and is itself the copy kept: the
    Duplicates view's one approval for every exact copy must never reach
    into a look-alike group, least of all one the owner said is not the
    same photo.
    """
    outcomes: list[SelectionOutcome] = []
    by_group: dict[GroupRef, list[int]] = {}
    for file_id in dict.fromkeys(file_ids):
        copy = catalog.copy_by_id(file_id)
        if copy is None:
            outcomes.append(SelectionOutcome(GroupRef(GROUP_DUPLICATE, ""), (file_id,), "refused", f"no file with id {file_id} in the catalog"))
            continue
        ref = GroupRef(GROUP_DUPLICATE, copy.sha256) if exact else group_for_file(catalog, copy)
        if ref is None:
            outcomes.append(SelectionOutcome(GroupRef(GROUP_DUPLICATE, ""), (file_id,), "refused", "not in a duplicate or variant group"))
            continue
        by_group.setdefault(ref, []).append(file_id)
    for ref, ids in by_group.items():
        group = load_group(catalog, ref)
        if group is None:
            outcomes.append(SelectionOutcome(ref, tuple(ids), "refused", f"there is no {group_label(ref)} in the catalog"))
            continue
        keeper = ids[0] if exact else group.suggested_keeper
        if keeper is None:
            outcomes.append(SelectionOutcome(ref, tuple(ids), "refused", f"{group_label(ref)} has no library copy to keep"))
            continue
        active = group.consolidation
        if (
            active is not None
            and active.keeper_file_id == keeper
            and is_settled(catalog, active)
            and not _more_to_move(catalog, group, keeper)
        ):
            outcomes.append(SelectionOutcome(ref, tuple(ids), "already_applied", f"already consolidated keeping file {active.keeper_file_id} (consolidation {active.id})"))
            continue
        try:
            status = consolidate_group(config, group=ref, keep=keeper, via=via, catalog=catalog, sink=sink, stream=stream)
        except ConsolidateError as exc:
            outcomes.append(SelectionOutcome(ref, tuple(ids), "refused", str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 - one group's failure never stops the selection
            outcomes.append(SelectionOutcome(ref, tuple(ids), "failed", f"{type(exc).__name__}: {exc}"))
            continue
        if status is RunStatus.INCOMPLETE:
            outcomes.append(SelectionOutcome(ref, tuple(ids), "failed", f"{group_label(ref)}: a move did not finish; rerun to retry"))
        else:
            outcomes.append(SelectionOutcome(ref, tuple(ids), "applied", f"{group_label(ref)}: kept file {keeper}"))
    return outcomes


# ----------------------------------------------------------------------
# Listing
# ----------------------------------------------------------------------


def list_consolidations(config, catalog: Catalog, stream: TextIO) -> None:
    """`photoflow consolidate` with no action: every consolidation still in effect, and the set-aside totals."""
    rows = catalog.consolidations(active_only=True)
    totals = catalog.set_aside_totals()
    if not rows:
        print("no consolidation in effect; nothing is set aside", file=stream)
    for row in rows:
        ref = GroupRef(row.group_kind, row.group_key)
        print(
            f"consolidation {row.id}: {group_label(ref)}, kept file {row.keeper_file_id}, "
            f"{len(row.set_aside_members)} set aside, by {row.who} ({row.via}) {row.created_at}"
            + (f"; {row.note}" if row.note else ""),
            file=stream,
        )
        for member in row.members:
            print(f"  file {member.file_id} {member.state}: {member.set_aside_path}", file=stream)
    print(
        f"set aside: {totals.files} file(s), {totals.bytes} bytes under {set_aside_root(config.library_root).as_posix()}; "
        "photoflow consolidate undo GROUP puts a group back, and the folder is yours to empty",
        file=stream,
    )
