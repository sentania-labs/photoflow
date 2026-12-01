"""`photoflow review`: the Needs Review section, and the owner's answers to it.

Roadmap slice 5. `photoflow place` holds in staging every file whose date
it is not sure enough of (`photoflow.place`: `low`, `conflict`, the
ambiguous-zone `medium`, no evidence, unreadable) and writes one
`needs_review` row per held file with the reason and every candidate date.
This module is the person's side of that:

    photoflow review [--account NAME]            list what is held, by account
    photoflow review set <id> <date>             this file was taken on <date>
    photoflow review accept <id> <source>        one of the listed candidates is right

`<id>` is the catalog file id the listing shows. `<date>` is ISO 8601
(`2025-04-12`, `2025-04-12T14:03`, `2025-04-12T14:03:22-05:00`); a value
without an offset is a wall clock in `[period] timezone`, which is how the
library folder is derived. `<source>` names a candidate by its source
(`exif`, `quicktime`, `icloud_asset_date`, `filename`, `filesystem`), or
by `source:key` when one source offered more than one date.

Neither command moves a file or touches its metadata. They record the
answer in the catalog (`needs_review.resolved_date`), emit one audit record
(`review.set`, `review.accepted`), and the next `photoflow place` run moves
the file under that date and says in its audit line that the date came from
the review. Answering for either half of a held Live Photo answers for the
whole pair (the still and every held video half paired with it), so the
pair stays together whichever listed id the owner names.
"""

from __future__ import annotations

from datetime import datetime
from typing import TextIO

from photoflow.catalog import Catalog, CopyRecord, ReviewRow
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import DateCandidate, DateDecision
from photoflow.place import HOLD_UNREADABLE, Hold

__all__ = [
    "ReviewError",
    "accept_candidate",
    "format_review",
    "list_review",
    "parse_review_date",
    "set_date",
]


class ReviewError(Exception):
    """An id, date or source the command cannot act on. Exit 1, nothing changed."""


def list_review(config, *, account_name: str | None, catalog: Catalog, stream: TextIO) -> int:
    """Print the Needs Review section for one account or every account. Returns the item count."""
    names = [account_name] if account_name is not None else config.source_names()
    total = 0
    for name in names:
        account = config.source(name)
        held = catalog.held_for_review(account.name)
        total += len(held)
        for line in format_review(account.name, held):
            print(line, file=stream)
    return total


def format_review(account: str, held: list[tuple[CopyRecord, ReviewRow]]) -> list[str]:
    """The listing, one clearly labelled section per account."""
    lines = [f"== Needs Review: {account} ({len(held)} item{'s' if len(held) != 1 else ''}) =="]
    if not held:
        lines.append("  nothing held for review")
        return lines
    for copy, review in held:
        lines.append(f"  id {copy.id}  {review.reason:<12} {copy.path}")
        lines.append(f"      why: {Hold(review.reason, None).message}")
        if review.note:
            lines.append(f"      note: {review.note}")
        candidates = DateDecision.candidates_from_json(review.candidates_json)
        if candidates:
            shown = "; ".join(f"{c.source}:{c.key} {c.value}" for c in candidates)
            lines.append(f"      candidates: {shown}")
        if review.reason == HOLD_UNREADABLE:
            lines.append(f"      fix: photoflow verify --account {account}")
        else:
            lines.append(
                f"      fix: photoflow review set {copy.id} <date>"
                + (f"  |  photoflow review accept {copy.id} <source>" if candidates else "")
            )
    return lines


def set_date(
    config,
    *,
    file_id: int,
    date_text: str,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """`review set <id> <date>`: the owner says when this file was taken."""
    copy, review = _held(catalog, file_id)
    value = parse_review_date(date_text)
    affected = _resolve(catalog, copy, review, value, how="set")
    sink.emit(
        "review.set",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "reason": review.reason,
            "date": value,
            "also_file_ids": [c.id for c in affected],
        },
    )
    _announce(copy, affected, value, stream)
    return RunStatus.OK


def accept_candidate(
    config,
    *,
    file_id: int,
    source: str,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """`review accept <id> <source>`: one of the candidates the reader saw is right."""
    copy, review = _held(catalog, file_id)
    candidates = DateDecision.candidates_from_json(review.candidates_json)
    chosen = _candidate(candidates, source)
    affected = _resolve(catalog, copy, review, chosen.value, how=f"accepted:{chosen.source}:{chosen.key}")
    sink.emit(
        "review.accepted",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "reason": review.reason,
            "source": chosen.source,
            "key": chosen.key,
            "date": chosen.value,
            "also_file_ids": [c.id for c in affected],
        },
    )
    _announce(copy, affected, chosen.value, stream)
    return RunStatus.OK


def parse_review_date(text: str) -> str:
    """ISO 8601 in, normalised ISO 8601 out. Anything else is a `ReviewError`."""
    raw = text.strip()
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ReviewError(
            f"could not read {text!r} as a date; use ISO 8601 such as 2025-04-12 or "
            f"2025-04-12T14:03:22-05:00"
        ) from exc
    if moment.year < 1800 or moment.year > 2200:
        raise ReviewError(f"{text!r} is not a plausible date for a photograph")
    return moment.isoformat()


def _held(catalog: Catalog, file_id: int) -> tuple[CopyRecord, ReviewRow]:
    copy = catalog.copy_by_id(file_id)
    if copy is None:
        raise ReviewError(f"no file with id {file_id} in the catalog")
    review = catalog.current_review_for(copy)
    if review is None:
        raise ReviewError(
            f"file {file_id} is not held for review; photoflow review lists what is"
        )
    if catalog.is_placed(copy):
        raise ReviewError(
            f"file {file_id} is already in the library at {copy.path}; nothing to review"
        )
    if review.resolved:
        raise ReviewError(
            f"file {file_id} already has a date set ({review.resolved_date}); "
            f"run photoflow place to move it"
        )
    decision = catalog.current_date_for(copy)
    if decision is not None and decision.paired_with is not None:
        still = catalog.copy_by_id(decision.paired_with)
        if still is not None and catalog.is_placed(still):
            raise ReviewError(
                f"file {file_id} is the video half of a Live Photo whose still is already in "
                f"the library at {still.path}; photoflow place moves it beside the still"
            )
    return copy, review


def _candidate(candidates: tuple[DateCandidate, ...], source: str) -> DateCandidate:
    wanted = source.strip()
    if not candidates:
        raise ReviewError("this file has no candidate dates to accept; use review set <id> <date>")
    for candidate in candidates:
        if wanted in (candidate.source, f"{candidate.source}:{candidate.key}"):
            return candidate
    offered = ", ".join(f"{c.source}:{c.key}" for c in candidates)
    raise ReviewError(f"no candidate {source!r}; the candidates are {offered}")


def _resolve(
    catalog: Catalog, copy: CopyRecord, review: ReviewRow, value: str, *, how: str
) -> list[CopyRecord]:
    """Record the answer for the file and for the rest of its Live Photo, whichever half was named.

    The answer is recorded against the pair's still (the half the video's
    decision is paired with, when that still is itself held and unanswered)
    and then against every held, unanswered video half paired with that
    still. Naming either half therefore answers for both, and `place` moves
    the pair together. Returns the other files the answer covered.
    """
    assert copy.id is not None
    root = copy
    decision = catalog.current_date_for(copy)
    if decision is not None and decision.paired_with is not None:
        still = catalog.copy_by_id(decision.paired_with)
        if still is not None and still.id != copy.id and not catalog.is_placed(still):
            still_review = catalog.current_review_for(still)
            if still_review is not None and not still_review.resolved:
                root = still
    assert root.id is not None
    root_how = how if root is copy else f"{how} (with video half {copy.id})"
    catalog.resolve_review(root.id, date=value, how=root_how)
    affected: list[CopyRecord] = [] if root is copy else [root]
    for other, other_review in catalog.held_for_review(copy.account):
        if other.id is None or other.id == root.id or other_review.resolved:
            continue
        other_decision = catalog.current_date_for(other)
        if other_decision is not None and other_decision.paired_with == root.id:
            catalog.resolve_review(other.id, date=value, how=f"{how} (with still {root.id})")
            if other.id != copy.id:
                affected.append(other)
    return affected


def _announce(copy: CopyRecord, affected: list[CopyRecord], value: str, stream: TextIO) -> None:
    print(f"{copy.account}: file {copy.id} will be placed under {value} by the next photoflow place", file=stream)
    for other in affected:
        half = "Live Photo still" if other.role == "original" else "Live Photo half"
        print(f"{copy.account}: file {other.id} ({half}) will be placed with it", file=stream)
