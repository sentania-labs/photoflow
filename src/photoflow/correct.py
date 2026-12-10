"""Correct a placed file's date, reversibly: `review set|accept` on a library file, `review undo`.

Roadmap slice 12, Milestone 3 (steering spec section 6.2, the metadata
correction workflow). Slice 5 let the owner set or accept a date only for
a file still held in Needs Review. This module is the same two answers for
a file already in the library, and their reversal:

    photoflow review set <id> <date>       correct the date of a placed file
    photoflow review accept <id> <source>  one of its candidates was right
    photoflow review undo <id>             put the previous decision back

The inspector offers the same three actions through the engine
(`photoflow.gui.correction_model`), and the CLI dispatches `set` and
`accept` here when the file is placed (`photoflow.cli.run_review_command`),
so the window and the console disagree about nothing.

The owner's rules, and how each is kept:

* **Never rewrite metadata inside the original.** A correction is a new
  `dates` row with source `owner` and confidence `high`. No file's bytes
  are touched; the sha256 is what it was.
* **Nothing is lost.** The decision the correction replaces is copied,
  verbatim, to `date_history` (superseded by the correction) in the same
  transaction that writes the new one (`Catalog.record_correction`), and
  `date_corrections` names every file the correction covered. An undo
  copies the owner's decision to the history too (superseded by the undo)
  and makes the replaced one current again. Rows are only ever appended,
  so correct, undo, correct again never drops a link of the chain, and the
  inspector shows the whole of it.
* **Every move goes through the journal `place` uses.** The file (and the
  rest of its set, below) is moved to the `YYYY/MM` folder of the new
  date by `photoflow.place.move_placed`, which is `place`'s own journaled
  copy-verify-delete from the library path to the new library path. A
  crash at any step leaves an open journal row that the next run, a place
  pass or a correction, finishes or rolls back exactly as `place` does
  (`place.recover_open_moves`). A crash between the decision and the
  journal row leaves a corrected file sitting under the wrong folder, and
  `place.replace_corrected` moves it on the next run: a placed file whose
  decision the owner has changed is kept under its decision's folder.
  The thumbnail cache and the variants table are keyed by `files.id` and
  the bytes, so they follow the file without recomputing anything.
* **The owner wins.** A `dates` pass never overwrites an `owner` decision
  made from the file's bytes (`Catalog.record_dates`), and the Live Photo
  rule treats a corrected still as settled (`photoflow.dates`).

What moves together: the file named, the other half of its Live Photo
(the pairing either decision records), and every library copy of its
bytes and of its variant group's bytes whose current decision agrees
with the file's within `[dates] tolerance_seconds` (they share the
decision, so they share the correction). Each gets its own owner
decision and its own journaled move; a member not yet in the library
gets the decision and is placed under it by the next `place`. An undo
restores every member the correction covered whose decision is still
that correction's; one corrected again since is left as it is and named
in the audit line.

One `review.corrected` or `review.undone` audit record carries the file,
the date, what it replaced and every other file covered; each move is a
`place.item` with reason `corrected` or `correction_undone`.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.catalog import DATE_SOURCE_OWNER, Catalog, CopyRecord, CorrectionRow, DateRow
from photoflow.exit_codes import RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.naming import DEFAULT_FOLDER_LAYOUT, DEFAULT_NAME_FORMAT
from photoflow.metadata import (
    AGREE,
    CONFIDENCE_HIGH,
    DateCandidate,
    DateDecision,
    compare,
)
from photoflow.place import (
    OUTCOME_PLACED,
    PlaceReport,
    folder_tracks_date,
    name_tracks_date,
    placed_under,
    recover_open_moves,
    replace_corrected,
    wanted_date,
    year_month,
)
from photoflow.review import ReviewError, parse_review_date

__all__ = [
    "HOW_SET",
    "correct_date",
    "correction_members",
    "is_settled",
    "settle",
    "undo_correction",
]

#: `date_corrections.how` for a typed date; an accepted candidate is `accepted:<source>:<key>`.
HOW_SET = "set"


def correct_date(
    config,
    *,
    file_id: int,
    date_text: str | None = None,
    source: str | None = None,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """Correct the date of one placed file, by a typed date or an accepted candidate. See the module docstring.

    Exactly one of `date_text` and `source` is given. `config` is
    `photoflow.cli.Config`, typed loosely; `library_root`, `period.timezone`
    and `dates.tolerance` are read. Returns `INCOMPLETE` when a move did not
    finish (the decision stands; the next run moves the file).
    """
    copy, decision = _placed(catalog, file_id)
    if date_text is not None:
        value = parse_review_date(date_text)
        how = HOW_SET
    else:
        assert source is not None
        candidate = _candidate(DateDecision.candidates_from_json(decision.candidates_json), source)
        value = candidate.value
        how = f"accepted:{candidate.source}:{candidate.key}"
    zone = ZoneInfo(config.period.timezone)
    tolerance: timedelta = config.dates.tolerance
    report = PlaceReport(status=RunStatus.OK)

    # What an earlier process left open is finished first, as a place run
    # would, so the file's path is settled before it is moved again.
    _recover(copy.account, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    copy, decision = _placed(catalog, file_id)

    members = correction_members(catalog, copy, decision, tolerance=tolerance, zone=zone)
    for account in sorted({member.account for member, _old in members} - {copy.account}):
        # A copy of the same bytes in another account is covered too: its
        # account's open moves are settled before it is touched.
        _recover(account, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    members = correction_members(catalog, copy, decision, tolerance=tolerance, zone=zone)
    replaced = [(old, _owner_row(old, value, how)) for _member, old in members]
    correction_id = catalog.record_correction(file_id=file_id, chosen=value, how=how, replaced=replaced)
    sink.emit(
        "review.corrected",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "correction_id": correction_id,
            "how": how,
            "date": value,
            "previous_date": decision.chosen,
            "previous_confidence": decision.confidence,
            "previous_source": decision.source,
            "also_file_ids": [member.id for member, _old in members[1:]],
        },
    )
    moved = _move_members(members, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    _announce(copy, value, members, moved, catalog, stream, verb="corrected to")
    return RunStatus.INCOMPLETE if report.failed else RunStatus.OK


def undo_correction(
    config,
    *,
    file_id: int,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """Put back the decision the file's correction replaced, for every file it covered, and move them back."""
    copy = _copy(catalog, file_id)
    correction = catalog.active_correction_for(copy)
    if correction is None:
        raise ReviewError(
            f"file {file_id} has no correction to undo; its date is "
            f"{_describe(catalog.current_date_for(copy))}"
        )
    zone = ZoneInfo(config.period.timezone)
    report = PlaceReport(status=RunStatus.OK)
    _recover(copy.account, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    copy = _copy(catalog, file_id)

    for account in sorted(
        {member.account for member in map(catalog.copy_by_id, correction.member_ids) if member is not None}
        - {copy.account}
    ):
        _recover(account, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    restored: list[tuple[DateRow, DateRow]] = []
    members: list[tuple[CopyRecord, DateRow]] = []
    skipped: list[int] = []
    for member_id in correction.member_ids:
        member = catalog.copy_by_id(member_id)
        current = catalog.current_date_for(member) if member is not None else None
        previous = catalog.replaced_by_correction(member_id, correction.id)
        in_effect = member is not None and catalog.active_correction_for(member)
        if (
            member is None
            or current is None
            or previous is None
            or in_effect is None
            or in_effect.id != correction.id
        ):
            # Gone, re-staged with other bytes, or corrected again since:
            # this correction is no longer what its decision rests on.
            skipped.append(member_id)
            continue
        restored.append((current, previous.as_date_row()))
        members.append((member, previous.as_date_row()))
    if not restored:
        raise ReviewError(f"file {file_id}: nothing is left to restore from correction {correction.id}")
    catalog.undo_correction(correction.id, restored)
    sink.emit(
        "review.undone",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "correction_id": correction.id,
            "undone_date": correction.chosen,
            "date": _restored_for(file_id, members),
            "also_file_ids": [member.id for member, _row in members if member.id != file_id],
            "skipped_file_ids": skipped,
        },
    )
    moved = _move_members(members, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    _announce(copy, _restored_for(file_id, members), members, moved, catalog, stream, verb="restored to")
    for member_id in skipped:
        print(
            f"{copy.account}: file {member_id} was covered by this correction but has been "
            f"corrected again since, or is gone; it was left as it is",
            file=stream,
        )
    return RunStatus.INCOMPLETE if report.failed else RunStatus.OK


def is_settled(
    catalog: Catalog, copy: CopyRecord, *, zone, name_format: str = DEFAULT_NAME_FORMAT,
    folder_layout: str = DEFAULT_FOLDER_LAYOUT,
) -> bool:
    """Whether a placed file's folder agrees with its current decision and no move of it is open.

    A correction or an undo is done for a file once its decision is
    recorded and the file sits under that decision's year and month with
    no journal row open. A decision recorded whose move was interrupted
    (a crash between the decision and the journal, or in the middle of
    the copy) leaves the file unsettled; `settle` finishes it. A file
    that is not placed, or whose decision says nothing about a folder,
    has nothing to settle and is settled. Under a `name_format` that
    carries the date, a file whose name still shows the old date is not
    settled either, though its folder agrees.
    """
    if copy.id is None or not catalog.is_placed(copy) or catalog.is_adopted(copy):
        # An adopted file is the owner's own placement: its folder is not PhotoFlow's to settle.
        return True
    if any(row.file_id == copy.id for row in catalog.open_placements(copy.account)):
        return False
    decision = catalog.current_date_for(copy)
    if decision is None:
        return True
    chosen = wanted_date(copy, decision, catalog)
    current = placed_under(copy, catalog)
    if chosen is None or current is None:
        return True
    try:
        return not folder_tracks_date(folder_layout, current, chosen, zone) and not name_tracks_date(
            name_format, current, chosen, zone
        )
    except ValueError:
        return True


def settle(
    config,
    *,
    file_id: int,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """Finish the filesystem work a correction or an undo of this file left undone, and say where it is now.

    The recovery a single action runs before it acts (`recover_open_moves`
    for an open journal row, `replace_corrected` for a decision whose
    folder disagrees), run on its own: what a rerun of an interrupted
    batch does for a file whose decision is already the batch's answer
    (`photoflow.batch`). Returns `INCOMPLETE` when a move did not finish.
    """
    copy = _copy(catalog, file_id)
    zone = ZoneInfo(config.period.timezone)
    report = PlaceReport(status=RunStatus.OK)
    _recover(copy.account, config=config, zone=zone, catalog=catalog, sink=sink, report=report)
    now = catalog.copy_by_id(file_id)
    where = now.path if now is not None else copy.path
    # Judged by this file alone: the recovery walks the whole account, and
    # another file's failed move is that file's to report.
    name_format = getattr(config, "name_format", DEFAULT_NAME_FORMAT)
    if now is not None and not is_settled(
        catalog, now, zone=zone, name_format=name_format,
        folder_layout=getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
    ):
        print(f"{copy.account}: file {file_id}: the move did not finish; it is at {where} and the next run retries", file=stream)
        return RunStatus.INCOMPLETE
    print(f"{copy.account}: file {file_id} moved to {where}", file=stream)
    return RunStatus.OK


# ----------------------------------------------------------------------
# What a correction covers
# ----------------------------------------------------------------------


def correction_members(
    catalog: Catalog,
    copy: CopyRecord,
    decision: DateRow,
    *,
    tolerance: timedelta,
    zone,
) -> list[tuple[CopyRecord, DateRow]]:
    """The file and every other file its correction covers, each with its current decision. The file first.

    The other half of a Live Photo, by either decision's pairing, always.
    Then every library copy of the same bytes and of the bytes in the same
    variant group whose current decision agrees with this one within the
    tolerance (`metadata.compare`), and those files' Live Photo halves in
    turn; the expansion runs from every member found, so a half's own
    group is covered whichever half the owner names. A file with no
    current decision is never covered: there is no decision to replace,
    and nothing to restore.
    """
    out: list[tuple[CopyRecord, DateRow]] = [(copy, decision)]
    seen = {copy.id}

    def add(other_id: int | None) -> None:
        if other_id is None or other_id in seen:
            return
        other = catalog.copy_by_id(other_id)
        other_decision = catalog.current_date_for(other) if other is not None else None
        if other is None or other_decision is None:
            return
        seen.add(other_id)
        out.append((other, other_decision))
        _add_halves(other, other_decision)

    def _add_halves(member: CopyRecord, member_decision: DateRow) -> None:
        if member_decision.paired_with is not None:
            add(member_decision.paired_with)
        if member.id is not None:
            for video_id in catalog.paired_file_ids(member.id):
                add(video_id)

    _add_halves(copy, decision)

    def shares(other: CopyRecord) -> bool:
        other_decision = catalog.current_date_for(other)
        if other_decision is None or other_decision.chosen is None or decision.chosen is None:
            return False
        mine = DateCandidate(decision.source or "chosen", "chosen", decision.chosen)
        theirs = DateCandidate(other_decision.source or "chosen", "chosen", other_decision.chosen)
        return compare(mine, theirs, tolerance, zone=zone) == AGREE

    # Expand through every member so far, not the named file alone: the
    # Live Photo half's own bytes and variant group are covered too, so the
    # correction reaches the same files whichever half the owner names.
    hashes_done: set[str] = set()
    index = 0
    while index < len(out):
        member, _row = out[index]
        index += 1
        if member.sha256 in hashes_done:
            continue
        hashes_done.add(member.sha256)
        hashes = [member.sha256]
        group = catalog.variant_group_of(member.sha256)
        if group is not None:
            hashes.extend(other.sha256 for other in group.members if other.sha256 != member.sha256)
        for sha256 in hashes:
            for other in catalog.library_copies_of(sha256, exclude_file_id=member.id):
                if other.id not in seen and shares(other):
                    add(other.id)
    return out


def _owner_row(old: DateRow, value: str, how: str) -> DateRow:
    """The owner's decision for one file: `high`, source `owner`, the old candidates kept for a later look."""
    was = f"{old.chosen or 'none'} ({old.confidence}, from {old.source or 'no source'})"
    return DateRow(
        file_id=old.file_id,
        sha256=old.sha256,
        confidence=CONFIDENCE_HIGH,
        chosen=value,
        source=DATE_SOURCE_OWNER,
        candidates_json=old.candidates_json,
        content_identifier=old.content_identifier,
        paired_with=old.paired_with,
        note=f"corrected by the owner ({how}); was {was}",
    )


# ----------------------------------------------------------------------
# Lookups and refusals
# ----------------------------------------------------------------------


def _copy(catalog: Catalog, file_id: int) -> CopyRecord:
    copy = catalog.copy_by_id(file_id)
    if copy is None:
        raise ReviewError(f"no file with id {file_id} in the catalog")
    return copy


def _placed(catalog: Catalog, file_id: int) -> tuple[CopyRecord, DateRow]:
    copy = _copy(catalog, file_id)
    if not catalog.is_placed(copy):
        raise ReviewError(
            f"file {file_id} is not in the library; photoflow review set and accept correct a "
            f"placed file, and answer for a held one"
        )
    decision = catalog.current_date_for(copy)
    if decision is None:
        raise ReviewError(
            f"file {file_id} has no date decision made from its current bytes; "
            f"run photoflow dates (or photoflow verify if the file changed) first"
        )
    return copy, decision


def _candidate(candidates: tuple[DateCandidate, ...], source: str) -> DateCandidate:
    wanted = source.strip()
    if not candidates:
        raise ReviewError("this file has no candidate dates to accept; use review set <id> <date>")
    for candidate in candidates:
        if wanted in (candidate.source, f"{candidate.source}:{candidate.key}"):
            return candidate
    offered = ", ".join(f"{c.source}:{c.key}" for c in candidates)
    raise ReviewError(f"no candidate {source!r}; the candidates are {offered}")


def _move_members(
    members: list[tuple[CopyRecord, DateRow]], *, config, zone, catalog: Catalog, sink: AuditSink, report: PlaceReport
) -> list[tuple[CopyRecord, object]]:
    """Move every covered file to its decision's folder, account by account (a copy may live in another account)."""
    moved: list[tuple[CopyRecord, object]] = []
    by_account: dict[str, set[int]] = {}
    for member, _row in members:
        if member.id is not None:
            by_account.setdefault(member.account, set()).add(member.id)
    for account, ids in sorted(by_account.items()):
        moved.extend(
            replace_corrected(
                account, library_root=config.library_root, zone=zone, catalog=catalog, sink=sink,
                report=report, only=frozenset(ids), name_format=getattr(config, "name_format", DEFAULT_NAME_FORMAT),
                folder_layout=getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
                still_open={row.file_id for row in catalog.open_placements(account)},
                videos_root=getattr(config, "videos_root", None),
            )
        )
    return moved


def _recover(account: str, *, config, zone, catalog: Catalog, sink: AuditSink, report: PlaceReport) -> None:
    recover_open_moves(account, catalog=catalog, sink=sink, report=report)
    replace_corrected(
        account, library_root=config.library_root, zone=zone, catalog=catalog, sink=sink, report=report,
        still_open={row.file_id for row in catalog.open_placements(account)},
        name_format=getattr(config, "name_format", DEFAULT_NAME_FORMAT),
        folder_layout=getattr(config, "folder_layout", DEFAULT_FOLDER_LAYOUT),
        videos_root=getattr(config, "videos_root", None),
    )


def _describe(decision: DateRow | None) -> str:
    if decision is None:
        return "not decided"
    return f"{decision.chosen or 'none'} ({decision.confidence}, from {decision.source or 'no source'})"


def _restored_for(file_id: int, members: list[tuple[CopyRecord, DateRow]]) -> str | None:
    for member, row in members:
        if member.id == file_id:
            return row.chosen
    return members[0][1].chosen if members else None


def _announce(
    copy: CopyRecord,
    value: str | None,
    members: list[tuple[CopyRecord, DateRow]],
    moved: list[tuple[CopyRecord, object]],
    catalog: Catalog,
    stream: TextIO,
    *,
    verb: str,
) -> None:
    outcomes = {member.id: outcome for member, outcome in moved}
    for member, _row in members:
        assert member.id is not None
        now = catalog.copy_by_id(member.id)
        where = now.path if now is not None else member.path
        outcome = outcomes.get(member.id)
        if outcome is None:
            tail = f"already under that folder at {where}" if catalog.is_placed(member) else "in staging; the next place run moves it"
        elif outcome is OUTCOME_PLACED:
            tail = f"moved to {where}"
        else:
            tail = f"move did not finish ({outcome}); the next run retries"
        who = "" if member.id == copy.id else " (with it)"
        print(f"{copy.account}: file {member.id}{who} {verb} {value or 'its previous decision'}; {tail}", file=stream)
