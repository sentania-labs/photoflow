"""The duplicates workspace: every group of copies and look-alikes, what removing the extras frees, and "leave these alone". No Qt.

Two kinds of group, both already found by earlier passes:

* **Exact copies**: files holding the same bytes (the same hash). Nothing
  distinguishes them but where they came from, so all of them can be
  approved at once: the suggested copy stays, the others go to Removed.
* **Look-alikes**: a variant group, the same picture saved twice (a
  resized or re-saved copy, an edit, a burst frame the pass judged the
  same). These are decided one group at a time, because they can differ in
  ways the owner cares about.

`build_duplicates` reads the Browser's items and returns both lists with,
per group, the copy PhotoFlow suggests keeping, the plain reason the group
exists, the facts on which the members differ, and the bytes removing the
others frees. It changes nothing.

Removing the extras is `photoflow.consolidate`: journaled moves into the
Removed folder, undoable. `dismiss` is the other answer, "these are not
the same photo" or "keep them all": it records the group's signature
(`duplicate_dismissals`) and the group is not offered again. The signature
names the exact members, so a group that later gains a member is a new
group and is offered once more. Nothing moves on a dismissal.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from photoflow.catalog import Catalog
from photoflow.icloud.ports import AuditSink

__all__ = [
    "HOW_KEEP_ALL",
    "HOW_NOT_SAME",
    "KIND_EXACT",
    "KIND_LOOKALIKE",
    "DuplicateGroup",
    "DuplicatesView",
    "apply_dismissals",
    "build_duplicates",
    "dismiss",
    "exact_signature",
    "lookalike_signature",
]

KIND_EXACT = "exact"
KIND_LOOKALIKE = "lookalike"

#: The owner's two ways to say "leave this group alone".
HOW_NOT_SAME = "not_same"
HOW_KEEP_ALL = "keep_all"


def exact_signature(sha256: str, file_ids: Iterable[int]) -> str:
    """The name of one set of exact copies: the bytes and exactly which files hold them."""
    return f"exact:{sha256}:{','.join(str(i) for i in sorted(set(file_ids)))}"


def lookalike_signature(hashes: Iterable[str]) -> str:
    """The name of one look-alike group: exactly which pictures (by their bytes) are in it."""
    joined = "\n".join(sorted(set(hashes)))
    return "lookalike:" + hashlib.sha256(joined.encode("ascii", "replace")).hexdigest()


@dataclass(frozen=True)
class DuplicateGroup:
    """One group to decide. `members` are Browser items, the suggested keeper first."""

    kind: str
    #: `d<sha256>` or `v<group id>`: what `photoflow.consolidate` calls the group.
    ref: str
    signature: str
    members: tuple
    #: The file PhotoFlow suggests keeping; None when no member is in the owner's folders yet.
    keeper_id: int | None
    #: Bytes freed by removing every member but the keeper.
    reclaim_bytes: int
    #: One plain sentence on why these are a group.
    reason: str
    #: `(fact, one value per member in order)` for each fact the members differ on.
    differences: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: A member is still waiting to be put in folders, so the group cannot be decided yet.
    blocked: bool = False

    @property
    def extra(self) -> int:
        return len(self.members) - 1

    @property
    def lead_id(self) -> int:
        return self.members[0].file_id


@dataclass(frozen=True)
class DuplicatesView:
    exact: tuple[DuplicateGroup, ...] = ()
    lookalike: tuple[DuplicateGroup, ...] = ()

    @property
    def groups(self) -> int:
        return len(self.exact) + len(self.lookalike)

    @property
    def ready_exact(self) -> tuple[DuplicateGroup, ...]:
        """The exact groups one approval can act on: every member in the owner's folders."""
        return tuple(group for group in self.exact if not group.blocked and group.keeper_id is not None)

    @property
    def exact_extra(self) -> int:
        return sum(group.extra for group in self.ready_exact)

    @property
    def exact_bytes(self) -> int:
        return sum(group.reclaim_bytes for group in self.ready_exact)

    @property
    def reclaim_bytes(self) -> int:
        return sum(group.reclaim_bytes for group in (*self.exact, *self.lookalike))


def apply_dismissals(items: Sequence, dismissed: Mapping[str, str]) -> list:
    """The items with every dismissed group taken out of the duplicate marks. Order kept; nothing else changes.

    A dismissed set of exact copies has `kept_apart` set on each file; a
    dismissed look-alike group loses its `variant_group`, so its pictures
    are plain cells again.
    """
    if not dismissed:
        return list(items)
    by_hash: dict[str, list] = {}
    by_variant: dict[int, list] = {}
    for item in items:
        if item.set_aside or item.waiting_copy:
            # The same files `build_duplicates` makes a group of, so the
            # signature a dismissal was recorded under is the one looked up.
            continue
        by_hash.setdefault(item.sha256, []).append(item)
        if item.variant_group is not None:
            by_variant.setdefault(item.variant_group, []).append(item)
    apart = {
        sha256
        for sha256, group in by_hash.items()
        if len(group) > 1 and exact_signature(sha256, (member.file_id for member in group)) in dismissed
    }
    plain = {
        group_id
        for group_id, group in by_variant.items()
        if lookalike_signature(member.sha256 for member in group) in dismissed
    }
    if not apart and not plain:
        return list(items)
    out = []
    for item in items:
        if not item.set_aside and item.sha256 in apart:
            item = replace(item, kept_apart=True)
        if not item.set_aside and item.variant_group in plain:
            item = replace(item, variant_group=None, variant_keeper=False)
        out.append(item)
    return out


def _flat(items: Iterable) -> list:
    out: list = []
    seen: set[int] = set()

    def walk(item) -> None:
        if item.file_id in seen:
            return
        seen.add(item.file_id)
        out.append(replace(item, members=(), variants=(), pair=None) if (item.members or item.variants or item.pair) else item)
        for inner in (*item.members, *item.variants):
            walk(inner)

    for item in items:
        walk(item)
    return out


def _keeper_first(members: list, keeper_id: int | None) -> tuple:
    return tuple(sorted(members, key=lambda member: (member.file_id != keeper_id, member.file_id)))


def _suggest_exact(members: list) -> int | None:
    """The oldest copy in the owner's folders, the same rule `photoflow.consolidate` suggests by."""
    placed = [member for member in members if member.placed]
    return min(placed, key=lambda member: member.file_id).file_id if placed else None


def _suggest_lookalike(members: list) -> int | None:
    placed = [member for member in members if member.placed]
    if not placed:
        return None
    keepers = [member for member in placed if member.variant_keeper]
    if keepers:
        return min(keepers, key=lambda member: member.file_id).file_id
    best = max(placed, key=lambda member: ((member.width or 0) * (member.height or 0), member.byte_size or 0, -member.file_id))
    return best.file_id


def _size_words(size: int | None) -> str:
    if size is None:
        return "unknown"
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def _facts(member) -> dict[str, str]:
    path = PurePosixPath(member.path)
    return {
        "Size": f"{member.width} x {member.height}" if member.width and member.height else "unknown",
        "File size": _size_words(member.byte_size),
        "Type": path.suffix.lstrip(".").upper() or "unknown",
        "Date": (member.chosen or "no date")[:16].replace("T", " "),
        "Folder": path.parent.name and f"{path.parent.parent.name}/{path.parent.name}" or "",
        "From": member.account,
        "Albums": ", ".join(name for _id, name in member.albums) or "none",
        "People": ", ".join(label for _id, label in member.approved_people) or "none",
    }


def _differences(members: Sequence, facts: Sequence[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    rows = [_facts(member) for member in members]
    out = []
    for fact in facts:
        values = tuple(row[fact] for row in rows)
        if len(set(values)) > 1:
            out.append((fact, values))
    return tuple(out)


def _lookalike_reason(members: Sequence) -> str:
    sizes = {(member.width, member.height) for member in members if member.width and member.height}
    types = {PurePosixPath(member.path).suffix.lower() for member in members}
    if len(sizes) > 1:
        return "The same picture at different sizes"
    if len(types) > 1:
        return "The same picture saved as different file types"
    return "The same picture saved more than once, with small differences"


def build_duplicates(items: Iterable) -> DuplicatesView:
    """Every group of exact copies and every look-alike group among `items`, largest saving first.

    `items` are the Browser's items for the whole collection (grouped or
    not; folded members are read too). Files in Removed and groups the
    owner dismissed are not groups.
    """
    flat = [item for item in _flat(items) if not item.set_aside]
    by_hash: dict[str, list] = {}
    by_variant: dict[int, list] = {}
    for item in flat:
        if item.waiting_copy:
            # A copy another source still holds, kept out of the library on
            # purpose. It is not an extra copy in the folders and nothing
            # is decided about it.
            continue
        by_hash.setdefault(item.sha256, []).append(item)
        if item.variant_group is not None:
            by_variant.setdefault(item.variant_group, []).append(item)
    exact: list[DuplicateGroup] = []
    for sha256, group in by_hash.items():
        group = [member for member in group if not member.kept_apart]
        if len(group) < 2:
            continue
        keeper = _suggest_exact(group)
        members = _keeper_first(group, keeper)
        exact.append(
            DuplicateGroup(
                kind=KIND_EXACT,
                ref=f"d{sha256}",
                signature=exact_signature(sha256, (member.file_id for member in members)),
                members=members,
                keeper_id=keeper,
                reclaim_bytes=sum(int(member.byte_size or 0) for member in members[1:]),
                reason="Identical files: the same photo, byte for byte",
                differences=_differences(members, ("Folder", "From", "Albums", "People")),
                blocked=any(not member.placed for member in members),
            )
        )
    lookalike: list[DuplicateGroup] = []
    for group_id, group in by_variant.items():
        if len({member.sha256 for member in group}) < 2:
            continue
        keeper = _suggest_lookalike(group)
        members = _keeper_first(group, keeper)
        keeper_hash = members[0].sha256
        lookalike.append(
            DuplicateGroup(
                kind=KIND_LOOKALIKE,
                ref=f"v{group_id}",
                signature=lookalike_signature(member.sha256 for member in members),
                members=members,
                keeper_id=keeper,
                reclaim_bytes=sum(int(member.byte_size or 0) for member in members if member.sha256 != keeper_hash),
                reason=_lookalike_reason(members),
                differences=_differences(members, ("Size", "File size", "Type", "Date", "Folder", "Albums", "People")),
                blocked=any(not member.placed for member in members),
            )
        )
    exact.sort(key=lambda group: (-group.reclaim_bytes, group.lead_id))
    lookalike.sort(key=lambda group: (-group.reclaim_bytes, group.lead_id))
    return DuplicatesView(exact=tuple(exact), lookalike=tuple(lookalike))


def dismiss(
    catalog: Catalog,
    sink: AuditSink,
    *,
    kind: str,
    file_ids: Sequence[int],
    how: str,
    who: str,
) -> str:
    """Record that the owner wants the group made of exactly these files left alone. Returns its signature.

    `file_ids` are every member of the group as the owner saw it. Nothing
    moves. Raises `ValueError` for a group that is not one (a single file,
    files of different bytes called exact copies, a file not in the catalog).
    """
    if kind not in (KIND_EXACT, KIND_LOOKALIKE) or how not in (HOW_NOT_SAME, HOW_KEEP_ALL):
        raise ValueError("not a duplicate decision")
    copies = [catalog.copy_by_id(int(file_id)) for file_id in dict.fromkeys(file_ids)]
    if len(copies) < 2 or any(copy is None for copy in copies):
        raise ValueError("a group needs at least two files that are in the catalog")
    hashes = {copy.sha256 for copy in copies}
    if kind == KIND_EXACT:
        if len(hashes) != 1:
            raise ValueError("these files are not exact copies of each other")
        signature = exact_signature(next(iter(hashes)), (copy.id for copy in copies))
    else:
        if len(hashes) < 2:
            raise ValueError("these files are exact copies, not look-alikes")
        signature = lookalike_signature(hashes)
    catalog.dismiss_duplicate_group(signature=signature, group_kind=kind, how=how, members=sorted(hashes), who=who)
    sink.emit(
        "duplicates.dismissed",
        {"signature": signature, "group_kind": kind, "how": how, "file_ids": [copy.id for copy in copies], "who": who},
    )
    return signature
