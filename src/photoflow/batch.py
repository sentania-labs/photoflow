"""Batch review: one answer applied to many files, each through the single action's own code path. No Qt.

Roadmap slice 14, Milestone 3 (steering spec section 5.3, "apply
corrections to selected batches"). The owner may have hundreds of files
held in Needs Review for one reason: a camera dump with no timezone, a
folder of scans. Answering them one at a time from the inspector does not
scale. This module takes one answer and a list of file ids and applies the
answer to every file:

    accept   the candidate from one source is right (exif, quicktime,
             icloud_asset_date, filesystem, filename) for every held file
    set      one date for every held file
    kind     one kind for every file (photo, screenshot, document)
    correct  one date for every placed file, the slice 12 correction
    undo     reverse the corrections the selected files carry, named by
             their ids so a rerun never undoes an older one as well
    consolidate  (slice 15) keep the suggested keeper of every duplicate
             or variant group the selected files belong to and set the
             other library copies aside, one consolidation per group
             through `photoflow.consolidate.consolidate_selection`; every
             selected file gets its group's outcome, and a file in no
             group is refused
    album_add    (slice 16) put every file in one of the owner's albums,
             named by `value` (created first when there is none of that
             name: "Add to album, new or existing"); a file already in it
             is `already_applied`
    album_remove (slice 16) take every file out of the album `value`
             names; a file not in it is `already_applied`. A book year
             refuses both: its members follow the files' dates
    suggest_accept, suggest_decline  (slice 20) the owner's answer to many
             suggestions at once: the ids are suggestion ids, not file
             ids, each through `photoflow.suggest.accept_suggestion` or
             `decline_suggestion`; a suggestion already answered the same
             way is `already_applied`, one answered the other way or an
             unnamed event (which needs a name) is refused with the reason

Nothing here acts on a file itself. Each file goes through the function
the single action uses (`photoflow.review.accept_candidate`,
`review.set_date`, `photoflow.classify.set_owner_kind`,
`photoflow.correct.correct_date`, `correct.undo_correction`), so a batch
and a single click disagree about nothing, and every one of those writes
its own audit record as before. Around each, this module writes one
`review.batch.item` audit line with the outcome, and one `review.batch`
line at the end with the counts.

A file the answer does not fit is **refused** and listed with the reason
("no exif candidate", "already placed, use correct", "owner kind already
set to photo"), never silently skipped; a file whose action raised is
**failed** with the exception's words; the rest are **applied**. A file
that already carries this very answer (the batch's hold answered with the
same candidate, the owner's kind already this word, the correction
already in effect, the named correction already undone) is
`already_applied`: not refused, because it is what a rerun after an
interruption finds. Every single action commits for its own file (the
catalog connection is in autocommit, and a correction's transaction
covers that file's set), so an interruption anywhere leaves every file
either done or untouched, and rerunning the same batch applies only to
the untouched ones. Two things make that true for the two actions that
also move files:

* An `undo` request names the corrections it undoes (`value`, the
  `date_corrections` ids, comma separated). A request given without them
  is pinned to the corrections its files carry when the batch starts
  (`pin_undo`), and the pins are kept in a `runs` row (kind `batch`,
  account `batch`, the identity as JSON in `period`) that stays open
  until the batch ends: a rerun of the same action over the same files,
  from the selection bar or the console, finds the open row and resumes
  with its pins (`open_undo_run`). The report's request carries the pins
  too, and the console prints them with the `--correction` form. A file
  whose named correction is already undone is `already_applied` even
  though an older correction is now in effect for it; one carrying a
  correction the batch did not name is refused.
* A `correct` or `undo` whose decision is recorded but whose move was
  interrupted (a crash between the decision and the journal row, or in
  the middle of the copy) is not done: the rerun finishes the move
  through the same recovery the single action runs first
  (`photoflow.correct.settle`), and the file is `applied` only once it
  sits under its decision's folder.

Exit code 0 when nothing was refused or failed, `INCOMPLETE` (3) otherwise.

The GUI's engine runs `run_batch` on its worker (`JobKind.BATCH`), and
the console runs it through `photoflow review accept --source SRC --ids`,
`review set --ids --date`, `review undo --ids`, `classify set --ids
--kind`, with `--filter` naming the Browser's filters instead of ids.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow.albums import AlbumError, add_member, ensure_user_album, remove_member, resolve_album
from photoflow.browser import BrowserFilter, items_from_rows, select_items
from photoflow.catalog import (
    DATE_SOURCE_OWNER,
    HISTORY_UNDO,
    RUN_COMPLETE,
    RUN_INCOMPLETE,
    RUN_KIND_BATCH,
    Catalog,
    RunRecord,
)
from photoflow.classify import KINDS, OWNER_CLEAR, ClassifyError, set_owner_kind
from photoflow.consolidate import VIA_BATCH, consolidate_selection
from photoflow.correct import correct_date, is_settled, settle, undo_correction
from photoflow.naming import DEFAULT_NAME_FORMAT
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import DateDecision
from photoflow.review import ReviewError, accept_candidate, parse_review_date, set_date

__all__ = [
    "ACTIONS",
    "ACTION_ACCEPT",
    "ACTION_ALBUM_ADD",
    "ACTION_ALBUM_REMOVE",
    "ACTION_CONSOLIDATE",
    "ACTION_CORRECT",
    "ACTION_KIND",
    "ACTION_SET",
    "ACTION_SUGGEST_ACCEPT",
    "ACTION_SUGGEST_DECLINE",
    "ACTION_UNDO",
    "SUGGEST_ACTIONS",
    "ACTION_LABELS",
    "BATCH_KINDS",
    "CANDIDATE_SOURCES",
    "OUTCOMES",
    "OUTCOME_ALREADY",
    "OUTCOME_APPLIED",
    "OUTCOME_FAILED",
    "OUTCOME_REFUSED",
    "BatchError",
    "BatchItem",
    "BatchReport",
    "BatchRequest",
    "check_file",
    "describe_request",
    "BATCH_RUN_ACCOUNT",
    "file_ids_for_filter",
    "open_undo_run",
    "parse_filter",
    "pin_undo",
    "run_batch",
    "validate_request",
]

ACTION_ACCEPT = "accept"
ACTION_SET = "set"
ACTION_KIND = "kind"
ACTION_CORRECT = "correct"
ACTION_UNDO = "undo"
ACTION_CONSOLIDATE = "consolidate"
ACTION_ALBUM_ADD = "album_add"
ACTION_ALBUM_REMOVE = "album_remove"
ACTION_SUGGEST_ACCEPT = "suggest_accept"
ACTION_SUGGEST_DECLINE = "suggest_decline"
ACTIONS = (
    ACTION_ACCEPT, ACTION_SET, ACTION_KIND, ACTION_CORRECT, ACTION_UNDO, ACTION_CONSOLIDATE,
    ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE, ACTION_SUGGEST_ACCEPT, ACTION_SUGGEST_DECLINE,
)
#: Slice 20: the two actions whose ids are suggestion ids rather than file ids.
SUGGEST_ACTIONS = frozenset({ACTION_SUGGEST_ACCEPT, ACTION_SUGGEST_DECLINE})
ACTION_LABELS = {
    ACTION_ACCEPT: "accept candidate",
    ACTION_SET: "set date",
    ACTION_KIND: "set kind",
    ACTION_CORRECT: "correct date",
    ACTION_UNDO: "undo correction",
    ACTION_CONSOLIDATE: "consolidate, keeping the suggested keeper",
    ACTION_ALBUM_ADD: "add to album",
    ACTION_ALBUM_REMOVE: "remove from album",
    ACTION_SUGGEST_ACCEPT: "accept suggestions",
    ACTION_SUGGEST_DECLINE: "decline suggestions",
}

#: The candidate sources `accept` offers, in the order the selection bar
#: lists them (`photoflow.metadata` vocabulary).
CANDIDATE_SOURCES = ("exif", "quicktime", "icloud_asset_date", "filesystem", "filename")

#: The kinds a batch may set. `unknown` is the pass's word for "no idea"
#: and `auto` a withdrawal; neither is an answer the owner gives many
#: files at once.
BATCH_KINDS = tuple(kind for kind in KINDS if kind != "unknown")

OUTCOME_APPLIED = "applied"
OUTCOME_ALREADY = "already_applied"
OUTCOME_REFUSED = "refused"
OUTCOME_FAILED = "failed"
OUTCOMES = (OUTCOME_APPLIED, OUTCOME_ALREADY, OUTCOME_REFUSED, OUTCOME_FAILED)
#: `check_file`'s word for a file to look at again after the rest of the
#: batch: a Live Photo half without the candidate whose other half, also
#: in the batch, has it. Never in a report; `run_batch` resolves it.
_DEFER = "defer"

#: The filter keys `--filter` takes: the Browser's own fields.
FILTER_KEYS = BrowserFilter.FIELDS

#: The `runs.account` an undo batch's row is filed under: not a source,
#: so no source card or status line counts it.
BATCH_RUN_ACCOUNT = "batch"


class BatchError(Exception):
    """A request the batch cannot run at all: no files, a bad action, a bad value or filter. Exit 1, nothing changed."""


#: `value` on a `consolidate` request: each file names its exact copies only and is the copy kept.
CONSOLIDATE_EXACT = "exact"


@dataclass(frozen=True)
class BatchRequest:
    """One answer over many files. `value` is the candidate source, the date, the kind, or for `undo` the
    correction ids (comma separated; None until `pin_undo` names them)."""

    action: str
    file_ids: tuple[int, ...]
    value: str | None = None

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise BatchError(f"{self.action!r} is not a batch action; use one of {', '.join(ACTIONS)}")
        object.__setattr__(self, "file_ids", tuple(int(file_id) for file_id in self.file_ids))

    @property
    def label(self) -> str:
        count = len(self.file_ids)
        noun = "suggestion" if self.action in SUGGEST_ACTIONS else "file"
        files = f"{count} {noun}{'s' if count != 1 else ''}"
        return f"batch {describe_request(self.action, self.value)} over {files}"

    @property
    def correction_ids(self) -> tuple[int, ...]:
        """For `undo`: the corrections the batch undoes, as pinned. Empty until pinned."""
        if self.action != ACTION_UNDO or not self.value:
            return ()
        return tuple(int(part) for part in str(self.value).split(",") if part.strip())


@dataclass(frozen=True)
class BatchItem:
    """What happened to one file: its outcome and, for a refusal or a failure, the reason."""

    file_id: int
    outcome: str
    reason: str = ""
    account: str = ""
    path: str = ""


@dataclass
class BatchReport:
    """The batch's result: every file's item in request order, and the counts."""

    request: BatchRequest
    items: list[BatchItem] = field(default_factory=list)

    def count(self, outcome: str) -> int:
        return sum(1 for item in self.items if item.outcome == outcome)

    @property
    def applied(self) -> int:
        return self.count(OUTCOME_APPLIED)

    @property
    def already(self) -> int:
        return self.count(OUTCOME_ALREADY)

    @property
    def refused(self) -> int:
        return self.count(OUTCOME_REFUSED)

    @property
    def failed(self) -> int:
        return self.count(OUTCOME_FAILED)

    @property
    def refused_ids(self) -> tuple[int, ...]:
        """The files to re-select: refused and failed, in request order."""
        return tuple(item.file_id for item in self.items if item.outcome in (OUTCOME_REFUSED, OUTCOME_FAILED))

    @property
    def refused_items(self) -> tuple[BatchItem, ...]:
        return tuple(item for item in self.items if item.outcome in (OUTCOME_REFUSED, OUTCOME_FAILED))

    @property
    def ok(self) -> bool:
        return self.refused == 0 and self.failed == 0

    @property
    def status(self) -> RunStatus:
        return RunStatus.OK if self.ok else RunStatus.INCOMPLETE

    @property
    def exit_code(self) -> ExitCode:
        return ExitCode.OK if self.ok else ExitCode.INCOMPLETE

    def counts(self) -> dict[str, int]:
        return {
            "requested": len(self.request.file_ids),
            "applied": self.applied,
            "already_applied": self.already,
            "refused": self.refused,
            "failed": self.failed,
        }

    def summary_line(self) -> str:
        """One line: `batch accept exif over 12 files: applied 10, refused 2, failed 0`."""
        parts = [f"applied {self.applied}"]
        if self.already:
            parts.append(f"already applied {self.already}")
        parts.append(f"refused {self.refused}")
        parts.append(f"failed {self.failed}")
        return f"{self.request.label}: {', '.join(parts)}"

    def lines(self) -> list[str]:
        """The summary line, then one line per refused or failed file with its reason."""
        out = [self.summary_line()]
        for item in self.refused_items:
            out.append(f"  {item.outcome} {item.file_id}: {item.reason}")
        return out


def describe_request(action: str, value: str | None) -> str:
    label = ACTION_LABELS.get(action, action)
    if action == ACTION_UNDO:
        ids = [part.strip() for part in str(value or "").split(",") if part.strip()]
        if not ids:
            return label
        return f"undo correction{'s' if len(ids) != 1 else ''} {', '.join(ids)}"
    return label if value is None else f"{label} {value}"


def validate_request(action: str, value: str | None, file_ids: Iterable[int]) -> BatchRequest:
    """Check the words before anything runs. A bad action, value or an empty list is a `BatchError`."""
    ids = tuple(int(file_id) for file_id in file_ids)
    if not ids:
        if action in SUGGEST_ACTIONS:
            raise BatchError("no suggestions selected; a batch needs at least one suggestion id")
        raise BatchError("no files selected; a batch needs at least one file id")
    if action in SUGGEST_ACTIONS and value:
        raise BatchError(f"{action.replace('_', ' ')} takes no value; accept one event with a name through photoflow suggest accept ID --name")
    if action == ACTION_ACCEPT:
        if not value or not value.strip():
            raise BatchError("accept needs a candidate source (exif, quicktime, icloud_asset_date, filesystem, filename)")
        value = value.strip()
    elif action in (ACTION_SET, ACTION_CORRECT):
        if not value:
            raise BatchError(f"{action} needs a date")
        try:
            value = parse_review_date(value)
        except ReviewError as exc:
            raise BatchError(str(exc)) from exc
    elif action == ACTION_KIND:
        word = (value or "").strip().lower()
        if word not in BATCH_KINDS:
            raise BatchError(f"{value!r} is not a kind a batch sets; use one of {', '.join(BATCH_KINDS)}")
        value = word
    elif action == ACTION_UNDO:
        value = _correction_ids_text(value)
    elif action == ACTION_CONSOLIDATE:
        if value and value != CONSOLIDATE_EXACT:
            raise BatchError(
                f"consolidate takes no value (it keeps the suggested keeper of each group) or {CONSOLIDATE_EXACT!r} "
                "(each file names its exact copies only and is the copy kept)"
            )
        value = value or None
    elif action in (ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE):
        word = " ".join((value or "").split())
        if not word:
            raise BatchError(f"{action.replace('_', ' ')} needs an album name (or #<id>)")
        value = word
    return BatchRequest(action=action, file_ids=ids, value=value)


def _correction_ids_text(value: str | Iterable[int] | None) -> str | None:
    """The pinned correction ids as the request's value: sorted, unique, comma separated; None for none."""
    if value is None:
        return None
    parts = str(value).split(",") if isinstance(value, str) else [str(v) for v in value]
    ids: set[int] = set()
    for part in parts:
        word = part.strip()
        if not word:
            continue
        try:
            ids.add(int(word))
        except ValueError as exc:
            raise BatchError(f"undo names corrections by id; {word!r} is not one") from exc
    return ",".join(str(i) for i in sorted(ids)) if ids else None


def open_undo_run(catalog: Catalog, request: BatchRequest) -> RunRecord | None:
    """The run row of an undo batch over exactly these files that began and never ended, newest first, or None.

    What a rerun resumes: the pins are its `value`. A request that already
    names its corrections resumes only a row with the same ones.
    """
    if request.action != ACTION_UNDO:
        return None
    wanted = set(request.file_ids)
    for run in catalog.runs_for(BATCH_RUN_ACCOUNT, RUN_KIND_BATCH):
        if run.finished_at is not None:
            continue
        identity = _identity_of(run)
        if identity is None or identity.get("action") != ACTION_UNDO or set(identity.get("file_ids", ())) != wanted:
            continue
        if request.value and identity.get("value") != request.value:
            continue
        return run
    return None


def _identity_of(run: RunRecord) -> dict | None:
    import json

    try:
        identity = json.loads(run.period)
    except (TypeError, ValueError):
        return None
    return identity if isinstance(identity, dict) else None


def _identity_text(request: BatchRequest) -> str:
    import json

    return json.dumps({"action": request.action, "file_ids": list(request.file_ids), "value": request.value}, sort_keys=True)


def pin_undo(catalog: Catalog, request: BatchRequest) -> BatchRequest:
    """Name the corrections an `undo` request undoes: the one in effect for each of its files.

    A request already pinned is returned as it is. One that is not takes
    the pins of the batch's open run row when there is one (the rerun of
    an interrupted batch, from the selection bar or the console), else
    the corrections its files carry now. The pins are what let a rerun
    tell a file whose correction this batch already undid (now carrying
    an older one, or none) from one it has not reached.
    """
    if request.action != ACTION_UNDO or request.value:
        return request
    earlier = open_undo_run(catalog, request)
    if earlier is not None:
        identity = _identity_of(earlier) or {}
        return BatchRequest(action=request.action, file_ids=request.file_ids, value=_correction_ids_text(identity.get("value")))
    found: set[int] = set()
    for file_id in request.file_ids:
        copy = catalog.copy_by_id(file_id)
        correction = catalog.active_correction_for(copy) if copy is not None else None
        if correction is not None:
            found.add(correction.id)
    return BatchRequest(action=request.action, file_ids=request.file_ids, value=_correction_ids_text(found))


# ----------------------------------------------------------------------
# The check before the act: what the answer does not fit
# ----------------------------------------------------------------------


def check_file(catalog: Catalog, request: BatchRequest, file_id: int) -> tuple[str | None, str]:
    """Answer `(outcome, reason)` for one file before acting: `(None, "")` to act,
    `(OUTCOME_ALREADY, why)` when the file already carries the answer,
    `(OUTCOME_REFUSED, why)` when the answer does not fit it.

    These are the batch's refusals, said in the owner's words. What the
    single action itself refuses when it runs (a Live Photo video half
    whose still is placed, a decision gone stale) is caught as a refusal
    too, with the action's own words.
    """
    copy = catalog.copy_by_id(file_id)
    if copy is None or copy.id is None:
        return OUTCOME_REFUSED, f"no file with id {file_id} in the catalog"
    placed = catalog.is_placed(copy)
    if request.action in (ACTION_ACCEPT, ACTION_SET):
        if placed:
            return OUTCOME_REFUSED, "already placed, use correct"
        review = catalog.current_review_for(copy)
        if review is None:
            return OUTCOME_REFUSED, "not held for review"
        if request.action == ACTION_ACCEPT:
            source = str(request.value)
            if review.resolved:
                # Answered already: by an earlier run of this batch, or by
                # its Live Photo partner a moment ago (`review._resolve`
                # answers both halves at once, and the video half carries
                # its own candidates, so this is tested before the
                # candidate below). The same source is "already applied",
                # whichever half the candidate came from.
                how = review.resolved_how or ""
                wanted_source = source.split(":", 1)[0]
                if how.startswith(f"accepted:{source}:") or how.startswith(f"accepted:{source} ") or how.startswith(f"accepted:{wanted_source}:"):
                    return OUTCOME_ALREADY, f"already answered with {wanted_source}; run photoflow place"
                return OUTCOME_REFUSED, f"already answered ({review.resolved_date}, {how}); run photoflow place"
            candidates = DateDecision.candidates_from_json(review.candidates_json)
            if not any(source in (c.source, f"{c.source}:{c.key}") for c in candidates):
                if _partner_in_batch_has(catalog, copy, request, source):
                    return _DEFER, ""
                return OUTCOME_REFUSED, f"no {source} candidate"
            return None, ""
        if review.resolved:
            if (review.resolved_how or "").startswith("set") and review.resolved_date == request.value:
                return OUTCOME_ALREADY, "already answered with this date; run photoflow place"
            return OUTCOME_REFUSED, f"already answered ({review.resolved_date}, {review.resolved_how}); run photoflow place"
        return None, ""
    if request.action == ACTION_KIND:
        row = catalog.classification_for(copy.id)
        if row is not None and row.owner_kind is not None:
            if row.owner_kind == request.value:
                return OUTCOME_ALREADY, f"owner kind already {request.value}"
            return OUTCOME_REFUSED, f"owner kind already set to {row.owner_kind}; withdraw it with classify set {file_id} {OWNER_CLEAR} first"
        return None, ""
    if request.action == ACTION_CORRECT:
        if not placed:
            return OUTCOME_REFUSED, "not placed, use set"
        decision = catalog.current_date_for(copy)
        if decision is None:
            return OUTCOME_REFUSED, "no date decision made from its current bytes; run photoflow dates first"
        if decision.source == DATE_SOURCE_OWNER and decision.chosen == request.value:
            return OUTCOME_ALREADY, "already corrected to this date"
        return None, ""
    if request.action in (ACTION_ALBUM_ADD, ACTION_ALBUM_REMOVE):
        try:
            album = resolve_album(catalog, str(request.value))
        except AlbumError as exc:
            return OUTCOME_REFUSED, str(exc)
        if album.book_year:
            return OUTCOME_REFUSED, f"{album.label} is a book year; membership follows the file's date, correct the date instead"
        member = catalog.in_album(album.id, copy.id)
        if request.action == ACTION_ALBUM_ADD and member:
            return OUTCOME_ALREADY, f"already in {album.name!r}"
        if request.action == ACTION_ALBUM_REMOVE and not member:
            return OUTCOME_ALREADY, f"not in {album.name!r}"
        return None, ""
    if request.action == ACTION_UNDO:
        pinned = set(request.correction_ids)
        active = catalog.active_correction_for(copy)
        if active is not None and active.id in pinned:
            return None, ""
        undone = {
            row.correction_id
            for row in catalog.date_history_for(copy.id)
            if row.superseded_by == HISTORY_UNDO and row.correction_id in pinned
        }
        if undone:
            which = ", ".join(str(i) for i in sorted(undone))
            return OUTCOME_ALREADY, f"correction {which} already undone"
        if active is not None:
            return OUTCOME_REFUSED, f"carries correction {active.id}, not one this batch undoes"
        return OUTCOME_REFUSED, "no correction to undo"
    return OUTCOME_REFUSED, f"unknown action {request.action!r}"


def _partner_in_batch_has(catalog: Catalog, copy, request: BatchRequest, source: str) -> bool:
    """Does the other half of this held Live Photo, also in the batch, carry the candidate?

    The still carries the exif candidates and the video half the quicktime
    ones, and `review._resolve` answers both halves from either. A half
    without the candidate is looked at again once the rest of the batch
    has run, when its partner will have answered for it.
    """
    assert copy.id is not None
    decision = catalog.current_date_for(copy)
    partners: list[int] = []
    if decision is not None and decision.paired_with is not None and decision.paired_with != copy.id:
        partners.append(decision.paired_with)
    for other, other_review in catalog.held_for_review(copy.account):
        if other.id is None or other.id == copy.id or other_review.resolved:
            continue
        other_decision = catalog.current_date_for(other)
        if other_decision is not None and other_decision.paired_with == copy.id:
            partners.append(other.id)
    for partner_id in partners:
        if partner_id not in request.file_ids:
            continue
        partner = catalog.copy_by_id(partner_id)
        review = catalog.current_review_for(partner) if partner is not None else None
        if partner is None or review is None or catalog.is_placed(partner):
            continue
        candidates = DateDecision.candidates_from_json(review.candidates_json)
        if any(source in (c.source, f"{c.source}:{c.key}") for c in candidates):
            return True
    return False


# ----------------------------------------------------------------------
# The batch
# ----------------------------------------------------------------------

Action = Callable[..., RunStatus]


def _default_actions() -> dict[str, Action]:
    return {
        ACTION_ACCEPT: lambda config, copy, request, catalog, sink, stream: accept_candidate(
            config, file_id=copy.id, source=str(request.value), catalog=catalog, sink=sink, stream=stream
        ),
        ACTION_SET: lambda config, copy, request, catalog, sink, stream: set_date(
            config, file_id=copy.id, date_text=str(request.value), catalog=catalog, sink=sink, stream=stream
        ),
        ACTION_KIND: lambda config, copy, request, catalog, sink, stream: set_owner_kind(
            config, file_id=copy.id, kind=str(request.value), catalog=catalog, sink=sink, stream=stream
        ),
        ACTION_CORRECT: lambda config, copy, request, catalog, sink, stream: correct_date(
            config, file_id=copy.id, date_text=str(request.value), catalog=catalog, sink=sink, stream=stream
        ),
        ACTION_UNDO: lambda config, copy, request, catalog, sink, stream: undo_correction(
            config, file_id=copy.id, catalog=catalog, sink=sink, stream=stream
        ),
        ACTION_ALBUM_ADD: lambda config, copy, request, catalog, sink, stream: add_member(
            config, file_id=copy.id, album=str(request.value), catalog=catalog, sink=sink, stream=stream
        ),
        ACTION_ALBUM_REMOVE: lambda config, copy, request, catalog, sink, stream: remove_member(
            config, file_id=copy.id, album=str(request.value), catalog=catalog, sink=sink, stream=stream
        ),
    }


def run_batch(
    config,
    request: BatchRequest,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
    actions: Mapping[str, Action] | None = None,
) -> BatchReport:
    """Apply `request` to every file in order. See the module docstring.

    `actions` is a seam for the tests (a failing action, an interrupting
    one); the default is the real single action per kind. Each file's
    action runs with its own quiet stream, so the console sees the batch's
    summary and the refusals, not one announcement per file; what each
    action printed is kept in the item's audit line as `said`.
    """
    if request.action == ACTION_CONSOLIDATE:
        return _run_consolidate(config, request, catalog=catalog, sink=sink, stream=stream)
    if request.action in SUGGEST_ACTIONS:
        return _run_suggestions(config, request, catalog=catalog, sink=sink, stream=stream)
    chosen = dict(_default_actions())
    if actions:
        chosen.update(actions)
    request = pin_undo(catalog, request)
    if request.action == ACTION_ALBUM_ADD:
        # "Add to album, new or existing": the album is made once, before
        # the first file, so every file in the batch lands in the same one
        # and the name is checked (not a book year) before anything is
        # written. A refusal here is the whole batch's, with no items.
        try:
            album, created = ensure_user_album(str(request.value), catalog=catalog, sink=sink, stream=stream)
        except AlbumError as exc:
            raise BatchError(str(exc)) from exc
        if album.name != request.value:
            request = BatchRequest(action=request.action, file_ids=request.file_ids, value=album.name)
    run_id: int | None = None
    if request.action == ACTION_UNDO:
        earlier = open_undo_run(catalog, request)
        run_id = earlier.id if earlier is not None else catalog.start_run(
            account=BATCH_RUN_ACCOUNT, period=_identity_text(request), kind=RUN_KIND_BATCH
        )
    report = BatchReport(request=request)
    done: dict[int, BatchItem] = {}
    deferred: list[int] = []
    for file_id in request.file_ids:
        if file_id in done:
            # An id given twice: one item, one audit line.
            continue
        item = _one(config, request, file_id, catalog=catalog, sink=sink, action=chosen[request.action])
        if item is None:
            deferred.append(file_id)
            continue
        done[file_id] = item
        _emit_item(sink, request, item)
    for file_id in deferred:
        # The partner has had its turn; a half still unanswered is refused.
        item = _one(config, request, file_id, catalog=catalog, sink=sink, action=chosen[request.action], final=True)
        assert item is not None
        done[file_id] = item
        _emit_item(sink, request, item)
    report.items = [done[file_id] for file_id in dict.fromkeys(request.file_ids)]
    sink.emit(
        "review.batch",
        {
            "action": request.action,
            "value": request.value,
            **report.counts(),
            "refused_file_ids": list(report.refused_ids),
        },
    )
    if run_id is not None:
        catalog.finish_run(run_id, status=RUN_COMPLETE if report.ok else RUN_INCOMPLETE, counts=report.counts())
    for line in report.lines():
        print(line, file=stream)
    return report


def _run_consolidate(config, request: BatchRequest, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> BatchReport:
    """The consolidate batch (slice 15): one consolidation per group the selected files belong to.

    Every selected file is an item carrying its group's outcome, so the
    selection bar's "Re-select refused" names exactly the files whose
    group was refused. The consolidations themselves write their own
    audit records and journal rows; this adds the batch lines as before.
    """
    report = BatchReport(request=request)
    quiet = io.StringIO()
    outcomes = consolidate_selection(
        config, request.file_ids, via=VIA_BATCH, exact=request.value == CONSOLIDATE_EXACT, catalog=catalog, sink=sink, stream=quiet
    )
    by_file: dict[int, BatchItem] = {}
    for outcome in outcomes:
        for file_id in outcome.file_ids:
            copy = catalog.copy_by_id(file_id)
            by_file[file_id] = BatchItem(
                file_id, outcome.outcome, outcome.reason,
                copy.account if copy is not None else "", copy.path if copy is not None else "",
            )
    report.items = [by_file[file_id] for file_id in dict.fromkeys(request.file_ids) if file_id in by_file]
    for item in report.items:
        _emit_item(sink, request, item)
    sink.emit(
        "review.batch",
        {"action": request.action, "value": request.value, **report.counts(), "refused_file_ids": list(report.refused_ids)},
    )
    for line in report.lines():
        print(line, file=stream)
    return report


def _run_suggestions(config, request: BatchRequest, *, catalog: Catalog, sink: AuditSink, stream: TextIO) -> BatchReport:
    """The suggestion batch (slice 20): every id through the single accept or decline, each writing its own audit line.

    An id that is not a suggestion is refused; one already in the state
    asked for is `already_applied`; one the owner answered the other way
    is refused with the date; an unnamed event is refused because it
    needs a name, which the single form takes.
    """
    from photoflow.catalog import SUGGESTION_ACCEPTED, SUGGESTION_DECLINED
    from photoflow.suggest import SuggestError, accept_suggestion, decline_suggestion

    report = BatchReport(request=request)
    wanted = SUGGESTION_ACCEPTED if request.action == ACTION_SUGGEST_ACCEPT else SUGGESTION_DECLINED
    done: dict[int, BatchItem] = {}
    for suggestion_id in request.file_ids:
        if suggestion_id in done:
            continue
        row = catalog.ai_suggestion(suggestion_id)
        if row is None:
            item = BatchItem(suggestion_id, OUTCOME_REFUSED, f"no suggestion with id {suggestion_id}")
        elif row.state == wanted:
            item = BatchItem(suggestion_id, OUTCOME_ALREADY, f"already {wanted} on {row.decided_at}")
        else:
            quiet = io.StringIO()
            try:
                if request.action == ACTION_SUGGEST_ACCEPT:
                    accept_suggestion(config, suggestion_id=suggestion_id, catalog=catalog, sink=sink, stream=quiet, via="batch")
                else:
                    decline_suggestion(config, suggestion_id=suggestion_id, catalog=catalog, sink=sink, stream=quiet, via="batch")
                said = quiet.getvalue().strip().splitlines()
                item = BatchItem(suggestion_id, OUTCOME_APPLIED, said[0] if said else "")
            except SuggestError as exc:
                item = BatchItem(suggestion_id, OUTCOME_REFUSED, str(exc))
            except Exception as exc:  # noqa: BLE001 - one suggestion's failure never stops the batch
                item = BatchItem(suggestion_id, OUTCOME_FAILED, f"{type(exc).__name__}: {exc}")
        done[suggestion_id] = item
        _emit_item(sink, request, item)
    report.items = [done[suggestion_id] for suggestion_id in dict.fromkeys(request.file_ids)]
    sink.emit(
        "review.batch",
        {"action": request.action, "value": request.value, **report.counts(), "refused_file_ids": list(report.refused_ids)},
    )
    for line in report.lines():
        print(line, file=stream)
    return report


def _emit_item(sink: AuditSink, request: BatchRequest, item: BatchItem) -> None:
    sink.emit(
        "review.batch.item",
        {
            "action": request.action,
            "value": request.value,
            "file_id": item.file_id,
            "account": item.account,
            "path": item.path,
            "outcome": item.outcome,
            "reason": item.reason,
        },
    )


def _one(
    config, request: BatchRequest, file_id: int, *, catalog: Catalog, sink: AuditSink, action: Action, final: bool = False
) -> BatchItem | None:
    """One file's item, or None to look at it again after the rest (`final` turns that into a refusal)."""
    copy = catalog.copy_by_id(file_id)
    account = copy.account if copy is not None else ""
    path = copy.path if copy is not None else ""
    outcome, reason = check_file(catalog, request, file_id)
    if outcome == _DEFER:
        if not final:
            return None
        outcome, reason = OUTCOME_REFUSED, f"no {request.value} candidate"
    if outcome == OUTCOME_ALREADY and request.action in (ACTION_CORRECT, ACTION_UNDO) and copy is not None:
        # The decision is this batch's answer, but was the file moved under
        # it? An interrupted run leaves the decision recorded and the move
        # half done; the file is done only once it sits where it belongs.
        zone = ZoneInfo(config.period.timezone)
        if not is_settled(
            catalog, copy, zone=zone, name_format=getattr(config, "name_format", DEFAULT_NAME_FORMAT),
            folder_layout=getattr(config, "folder_layout", "{year}/{month}"),
        ):
            return _finish_move(config, copy, catalog=catalog, sink=sink)
    if outcome is not None:
        return BatchItem(file_id, outcome, reason, account, path)
    assert copy is not None
    quiet = io.StringIO()
    try:
        status = action(config, copy, request, catalog, sink, quiet)
    except (ReviewError, ClassifyError, AlbumError) as exc:
        return BatchItem(file_id, OUTCOME_REFUSED, str(exc), account, path)
    except Exception as exc:  # noqa: BLE001 - one file's failure never stops the batch
        return BatchItem(file_id, OUTCOME_FAILED, f"{type(exc).__name__}: {exc}", account, path)
    said = quiet.getvalue().strip().splitlines()
    if status == RunStatus.INCOMPLETE:
        # A correction whose move did not finish: the decision stands and
        # the next run moves the file, which the action already said.
        return BatchItem(file_id, OUTCOME_FAILED, said[-1] if said else "the move did not finish", account, path)
    return BatchItem(file_id, OUTCOME_APPLIED, said[0] if said else "", account, path)


def _finish_move(config, copy, *, catalog: Catalog, sink: AuditSink) -> BatchItem:
    """The rerun's work for a corrected or restored file left under the wrong folder: the move, then the item."""
    assert copy.id is not None
    quiet = io.StringIO()
    try:
        status = settle(config, file_id=copy.id, catalog=catalog, sink=sink, stream=quiet)
    except Exception as exc:  # noqa: BLE001 - one file's failure never stops the batch
        return BatchItem(copy.id, OUTCOME_FAILED, f"{type(exc).__name__}: {exc}", copy.account, copy.path)
    said = quiet.getvalue().strip().splitlines()
    now = catalog.copy_by_id(copy.id)
    path = now.path if now is not None else copy.path
    if status == RunStatus.INCOMPLETE:
        return BatchItem(copy.id, OUTCOME_FAILED, said[-1] if said else "the move did not finish", copy.account, path)
    return BatchItem(copy.id, OUTCOME_APPLIED, said[0] if said else "", copy.account, path)


# ----------------------------------------------------------------------
# `--filter`: the Browser's filters on the console
# ----------------------------------------------------------------------


def parse_filter(text: str) -> BrowserFilter:
    """`key=value,key=value` into a `BrowserFilter`; the keys are the Browser's fields.

    `state=needs_review,source=personal,year=2025`. A key that is not a
    field, or a pair with no `=`, is a `BatchError`.
    """
    fields: dict[str, object] = {}
    for raw in text.split(","):
        pair = raw.strip()
        if not pair:
            continue
        if "=" not in pair:
            raise BatchError(f"--filter needs key=value pairs; {pair!r} has no '='. Keys: {', '.join(FILTER_KEYS)}")
        key, _eq, value = pair.partition("=")
        key = key.strip()
        if key not in FILTER_KEYS:
            raise BatchError(f"--filter has no key {key!r}; the keys are {', '.join(FILTER_KEYS)}")
        fields[key] = value.strip()
    if not fields:
        raise BatchError(f"--filter is empty; give key=value pairs with keys {', '.join(FILTER_KEYS)}")
    chosen = BrowserFilter(**fields)
    if not chosen.active:
        raise BatchError("--filter narrows nothing; give at least one value")
    return chosen


def file_ids_for_filter(config, catalog: Catalog, browser_filter: BrowserFilter) -> tuple[int, ...]:
    """Every file the Browser would show under this filter, in the Browser's order, before grouping.

    A `query=` filter (slice 19) is answered on the baseline here: the
    structured terms and the plain words over catalog words, no provider
    asked, so a batch over a search never sends anything anywhere.
    """
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(config.period.timezone)
    items = items_from_rows(catalog.browser_rows(), zone, catalog.file_people())
    return tuple(item.file_id for item in select_items(config, catalog, items, browser_filter).items)
