"""How iCloud's list positions and ids behave from one walk to the next (recording only).

A check walks a library from its start, page by page, and every record sits at
a position CloudKit calls `startRank` (a "slot"). Nobody has shown whether a
photo keeps its slot when photos are added or deleted, or whether an id keeps
naming the same original. Before any shortcut that starts reading part way
down the list is built on that, this records what actually happens.

Nothing here changes what a check lists, downloads or skips, or how it judges a
listing complete. Each walk is compared with the previous full read, using the position kept per asset in the catalog (`icloud_inventory`), as
the listing's own thread writes its inventory in batches. A full read, for this
record, is a walk that reached the end of the list and whose read plus
deliberately skipped photos equals iCloud's own total. It is not the listing's
own verdict (`complete`), which iCloud's readiness check can clear on a walk
that did read everything; both are written down side by side. No request goes to
iCloud for this. The result is one audit record per library per walk
(`enumeration.position_comparison`): counts, a few buckets, and a bounded
sample of ids. A sync token is reduced to the words "changed" or "unchanged"
and is never written down in any form the log or the help report shows.
Every failure in here is swallowed into a count: recording must never end a
listing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from photoflow.catalog import Catalog, InventoryRow, ListingState
from photoflow.icloud import listing_proof

__all__ = ["EVENT", "PositionRecorder", "report_lines"]

EVENT = "enumeration.position_comparison"

#: At most this many ids per kind go in the audit record.
SAMPLE_PER_KIND = 5

#: How far a photo moved, by how many places: (name, smallest, largest). Closed vocabulary.
BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("1", 1, 1),
    ("2_to_9", 2, 9),
    ("10_to_99", 10, 99),
    ("100_to_999", 100, 999),
    ("1000_or_more", 1000, None),
)

#: The only words a sync-token comparison can produce.
TOKEN_WORDS = ("first_walk", "unchanged", "changed", "unknown")
DURING_WORDS = ("unchanged", "changed", "unknown")


class _Sink(Protocol):
    def emit(self, event: str, fields: Mapping[str, object]) -> None: ...


def _bucket(distance: int) -> str:
    for name, low, high in BUCKETS:
        if distance >= low and (high is None or distance <= high):
            return name
    return BUCKETS[-1][0]


@dataclass
class _Stats:
    read: int = 0
    first_rank: int | None = None
    last_rank: int | None = None
    same_position: int = 0
    moved_earlier: dict[str, int] = field(default_factory=lambda: {name: 0 for name, _, _ in BUCKETS})
    moved_later: dict[str, int] = field(default_factory=lambda: {name: 0 for name, _, _ in BUCKETS})
    new_after_previous_end: int = 0
    new_among_older: int = 0
    known_not_in_previous: int = 0
    record_remapped: int = 0
    master_record_changed: int = 0
    compare_errors: int = 0


class PositionRecorder:
    """One walk's comparison with the previous full walk of the same library.

    `compare` is called with each batch of inventory rows just before the
    catalog overwrites their positions (the listing's own thread, the same
    short batches as the inventory). `finish` is called once, when the walk is
    over, and writes the audit record.
    """

    def __init__(self, catalog: Catalog, account: str, run_id: int, sink: _Sink) -> None:
        self._catalog = catalog
        self._account = account
        self._run_id = run_id
        self._sink = sink
        self._stats = _Stats()
        self._samples: list[dict[str, object]] = []
        self._sampled: dict[str, int] = {}
        self._finished = False
        try:
            self._previous: ListingState | None = catalog.listing_state(account)
        except Exception:  # noqa: BLE001 - recording must never end the listing
            self._previous = None
            self._stats.compare_errors += 1

    # ------------------------------------------------------------------

    def _note(self, kind: str, asset_id: str, rank: int | None, previous_rank: int | None) -> None:
        if self._sampled.get(kind, 0) >= SAMPLE_PER_KIND:
            return
        self._sampled[kind] = self._sampled.get(kind, 0) + 1
        self._samples.append({"kind": kind, "asset_id": asset_id, "rank": rank, "previous_rank": previous_rank})

    def compare(self, rows: Sequence[InventoryRow]) -> None:
        """Count how this batch sits against the previous full walk. Never raises."""
        try:
            self._compare(rows)
        except Exception:  # noqa: BLE001 - recording must never end the listing
            self._stats.compare_errors += 1

    def _compare(self, rows: Sequence[InventoryRow]) -> None:
        stats = self._stats
        ranked = [row for row in rows if row.walk_rank is not None]
        for row in ranked:
            rank = int(row.walk_rank)  # type: ignore[arg-type]
            stats.read += 1
            stats.first_rank = rank if stats.first_rank is None else min(stats.first_rank, rank)
            stats.last_rank = rank if stats.last_rank is None else max(stats.last_rank, rank)
        previous = self._previous
        if previous is None or not ranked:
            return
        before = self._catalog.positions_before(self._account, [row.asset_id for row in ranked])
        wanted = [row.walk_record_id for row in ranked if row.walk_record_id]
        named = self._catalog.masters_at_records(self._account, previous.full_run, wanted) if wanted else {}
        for row in ranked:
            rank = int(row.walk_rank)  # type: ignore[arg-type]
            prior = before.get(row.asset_id)
            if prior is None:
                if previous.last_rank is None or rank > previous.last_rank:
                    stats.new_after_previous_end += 1
                    self._note("new_after_previous_end", row.asset_id, rank, None)
                else:
                    stats.new_among_older += 1
                    self._note("new_among_older", row.asset_id, rank, None)
            elif prior.full_run != previous.full_run or prior.full_rank is None:
                stats.known_not_in_previous += 1
                self._note("known_not_in_previous", row.asset_id, rank, None)
            else:
                distance = rank - prior.full_rank
                if distance == 0:
                    stats.same_position += 1
                else:
                    (stats.moved_later if distance > 0 else stats.moved_earlier)[_bucket(abs(distance))] += 1
                    self._note("moved_later" if distance > 0 else "moved_earlier", row.asset_id, rank, prior.full_rank)
                if prior.full_record_id and row.walk_record_id and prior.full_record_id != row.walk_record_id:
                    stats.master_record_changed += 1
                    self._note("master_record_changed", row.asset_id, rank, prior.full_rank)
            other = named.get(row.walk_record_id) if row.walk_record_id else None
            if other is not None and other != row.asset_id:
                stats.record_remapped += 1
                self._note("record_remapped", row.asset_id, rank, None)

    # ------------------------------------------------------------------

    def finish(self, source: object, *, complete: bool, reached_end: bool = False) -> None:
        """Write the audit record, and when the walk was a full read make it the one the next walk is compared with. Never raises.

        `complete` is the listing's own verdict. `reached_end` is whether the
        walk itself ran to the end of the list. A walk is a full read when
        `complete` says so, or when it reached the end and its counts match
        iCloud's total (`listing_proof.proven_complete`, the same proof the
        listing's verdict uses).
        """
        if self._finished:
            return
        self._finished = True
        try:
            self._finish(source, complete=complete, reached_end=reached_end)
        except Exception:  # noqa: BLE001 - recording must never end the listing
            self._stats.compare_errors += 1
            try:
                self._sink.emit(EVENT, {"account": self._account, "recorded": False, "compare_errors": self._stats.compare_errors})
            except Exception:  # noqa: BLE001, S110 - same reason
                pass

    def _finish(self, source: object, *, complete: bool, reached_end: bool) -> None:
        stats, previous = self._stats, self._previous
        facts_of = getattr(source, "listing_facts", None)
        facts: dict[str, Any] = {}
        if callable(facts_of):
            try:
                facts = dict(facts_of())
            except Exception:  # noqa: BLE001
                facts = {}
        server_count = _n(facts.get("server_count"))
        # Read plus skipped on purpose is iCloud's total: nothing was left unread.
        counts_match = listing_proof.counts_match(facts, stats.read)
        # The same definition the listing's own verdict uses (`photoflow.icloud.listing_proof`),
        # so this record and that verdict cannot disagree.
        full_read = complete or listing_proof.proven_complete(facts, read=stats.read, reached_end=reached_end)
        first_token = last_token = None
        digests_of = getattr(source, "sync_token_digests", None)
        if callable(digests_of):
            try:
                first_token, last_token = digests_of()
            except Exception:  # noqa: BLE001
                first_token = last_token = None
        if previous is None:
            since = "first_walk"
        elif first_token is None or previous.token_last is None:
            since = "unknown"
        else:
            since = "unchanged" if first_token == previous.token_last else "changed"
        if first_token is None or last_token is None:
            during = "unknown"
        else:
            during = "unchanged" if first_token == last_token else "changed"

        absent: int | None = None
        if full_read and previous is not None:
            absent, gone = self._catalog.absent_from_walk(
                self._account, previous.full_run, self._run_id, sample=SAMPLE_PER_KIND
            )
            for asset_id, rank in gone:
                self._note("absent", asset_id, None, rank)
        held: int | None = None
        if full_read:
            held = self._catalog.promote_walk(
                self._run_id, self._account,
                first_rank=stats.first_rank, last_rank=stats.last_rank,
                server_count=server_count, token_last=last_token,
            )
        fields: dict[str, Any] = {
            "account": self._account,
            "recorded": True,
            "complete": complete,
            "reached_end": reached_end or complete,
            "counts_match": counts_match,
            "full_read": full_read,
            "readiness_failed": getattr(source, "listing_may_be_partial", False) is True,
            "compared_with": "none" if previous is None else "last_full_walk",
            "server_count": server_count,
            "read": stats.read,
            "first_rank": stats.first_rank,
            "last_rank": stats.last_rank,
            "previous_read": None if previous is None else previous.read,
            "previous_first_rank": None if previous is None else previous.first_rank,
            "previous_last_rank": None if previous is None else previous.last_rank,
            "previous_server_count": None if previous is None else previous.server_count,
            "same_position": stats.same_position,
            "moved_earlier": dict(stats.moved_earlier),
            "moved_later": dict(stats.moved_later),
            "new_after_previous_end": stats.new_after_previous_end,
            "new_among_older": stats.new_among_older,
            "known_not_in_previous": stats.known_not_in_previous,
            "absent": absent,
            "record_remapped": stats.record_remapped,
            "master_record_changed": stats.master_record_changed,
            "sync_token_since_previous": since,
            "sync_token_during_walk": during,
            "compare_errors": stats.compare_errors,
            "sample": list(self._samples),
        }
        if held is not None:
            fields["positions_kept"] = held
        self._sink.emit(EVENT, fields)


# ----------------------------------------------------------------------
# The help report's plain-numbers lines. Counts and closed words only: no id,
# no name, no token, no text that came from iCloud or from an exception.
# ----------------------------------------------------------------------

_SINCE_WORDS = {
    "first_walk": "there was no earlier full read to compare with",
    "unchanged": "unchanged since the last full read",
    "changed": "changed since the last full read",
    "unknown": "not known",
}
_DURING_WORDS = {"unchanged": "unchanged during this read", "changed": "changed during this read", "unknown": "not known during this read"}


def _n(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value: object) -> str:
    number = _n(value)
    return f"{number:,}" if number is not None else "unknown"


def _moved(table: object) -> str:
    if not isinstance(table, Mapping):
        return "unknown"
    total = sum(_n(table.get(name)) or 0 for name, _, _ in BUCKETS)
    if not total:
        return "0"
    parts = [f"{_num(table.get(name))} by {name.replace('_to_', '-').replace('_or_more', '+').replace('_', ' ')}" for name, _, _ in BUCKETS if _n(table.get(name))]
    return f"{total:,} ({', '.join(parts)})"


def _kept_lines(event: Mapping[str, object]) -> list[str]:
    """Whether this read is kept as the one the next is compared with, and why, in closed wording that never contradicts the lines above it."""
    kept, reached = event.get("full_read"), event.get("reached_end")
    if kept is True:
        if event.get("complete") is not False:
            return []
        why = (
            "iCloud's readiness check failed" if event.get("readiness_failed") is True
            else "The check was marked incomplete for another reason"
        )
        return [
            f"    {why}, but the list was read to its end and read plus skipped matches iCloud's total, so this read is kept as the one to compare the next with"
        ]
    if kept is False:
        if reached is False:
            return ["    This read did not reach the end, so it is not kept as the one to compare the next with"]
        if event.get("counts_match") is False:
            return ["    This read reached the end, but read plus skipped does not match iCloud's total, so it is not kept as the one to compare the next with"]
        return ["    This read reached the end, but iCloud's total was not known, so it is not kept as the one to compare the next with"]
    if event.get("complete") is False:  # written before the walk's own end was recorded
        return ["    This check was marked incomplete, so this read was not kept as the one to compare the next with"]
    return []


def report_lines(event: Mapping[str, object] | None) -> list[str]:
    """The position comparison for one library, as plain numbers. Empty when the log has none."""
    if not event:
        return []
    if event.get("recorded") is False:
        return ["    Places in iCloud's list compared with the last full read: could not be recorded"]
    lines = [
        f"    Places in iCloud's list: first {_num(event.get('first_rank'))}, last {_num(event.get('last_rank'))}"
        f" (iCloud's total {_num(event.get('server_count'))})"
    ]
    if event.get("compared_with") != "last_full_walk":
        lines.append("    Compared with the last full read: there was none to compare with, so this read is the start of the record")
    else:
        absent = event.get("absent")
        gone = "not known (this read was not kept as a full read)" if absent is None else _num(absent)
        lines.append(
            f"    Compared with the last full read ({_num(event.get('previous_read'))} photos, last place {_num(event.get('previous_last_rank'))}): "
            f"same place {_num(event.get('same_position'))}, moved earlier {_moved(event.get('moved_earlier'))}, "
            f"moved later {_moved(event.get('moved_later'))}, no longer listed {gone}"
        )
        lines.append(
            f"    New: {_num(event.get('new_after_previous_end'))} after the old last place, {_num(event.get('new_among_older'))} among older ones; "
            f"known before but not in that read {_num(event.get('known_not_in_previous'))}; "
            f"an id naming a different original {_num(event.get('record_remapped'))}; an original under a different id {_num(event.get('master_record_changed'))}"
        )
    since = _SINCE_WORDS.get(str(event.get("sync_token_since_previous")), _SINCE_WORDS["unknown"])
    during = _DURING_WORDS.get(str(event.get("sync_token_during_walk")), _DURING_WORDS["unknown"])
    lines.append(f"    iCloud's change marker: {since}; {during}")
    lines += _kept_lines(event)
    errors = _n(event.get("compare_errors"))
    if errors:
        lines.append(f"    {errors:,} batch(es) could not be compared")
    return lines
