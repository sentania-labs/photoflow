"""`photoflow dates`: decide a date and a confidence for every staged file.

Roadmap slice 4, Milestone 1. The reading and the deciding are the pure
functions in `photoflow.metadata`; this module is the walk that applies
them to the catalog and writes the `dates` table (schema v5). It places
nothing, moves nothing, and talks to nobody.

For one account, every `files` row with no current decision
(`Catalog.undecided_files`: no `dates` row, or one made from other bytes)
is read from disk and given one `DateDecision` from these candidates:

* the file's own EXIF or QuickTime dates (`exif`, `quicktime`),
* the asset date iCloud reported for the source asset, from the inventory
  (`icloud_asset_date`),
* a date written into the original filename (`filename`),
* the staged file's modification time (`filesystem`).

A decision is attributed to the bytes it was made from, never to the
catalog's word for them: the bytes read are hashed and must match the
`files` row, or the file is left undecided and reported `dates.unreadable`
like a missing one. A repair that restores the recorded bytes then makes
the row undecided again, and a decision can never outlive the bytes that
produced it.

Live Photo halves are paired by what the bytes say, not by how the catalog
grouped them: every decided file that carries an Apple Content Identifier
is matched against the other files of the account with the same identifier,
in this pass or already decided on an earlier one (`Catalog.decided_with_identifier`),
and the still is the file whose container is an image, the video the one
whose container is QuickTime. Each video pairs with its still (the only
still under the identifier, else the one from its own source asset, else
the one its row already names), shares that still's decision, and a pair
whose halves disagree is a `conflict` on both (`metadata.pair_live_photo`).
A counterpart decided earlier is decided again from its own bytes so the
pair is judged whole, and both rows are written in one transaction; one
that cannot be read now leaves the new half undecided for the rerun. A
counterpart whose decision is the owner's own correction (slice 12,
source `owner`) is not read again: the owner wins, the new half takes the
corrected date, and `Catalog.record_dates` leaves the owner's row as it
is in any case.

Resumable by construction: each asset's decisions are committed as soon as
they are made, and a rerun asks the catalog again for what is still
undecided. One `dates.item` audit record per file carries the source, the
confidence, the chosen value, the Content Identifier and every candidate.
A file that cannot be read (missing, not a regular file, or not the bytes
the catalog recorded) is left undecided and reported `dates.unreadable`;
it is `photoflow verify`'s job to say why, and the run is `incomplete` so
it is not mistaken for done.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import TextIO
from zoneinfo import ZoneInfo

from photoflow import __version__
from photoflow.catalog import (
    DATE_SOURCE_OWNER,
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_DATES,
    RUN_STOPPED,
    Catalog,
    CopyRecord,
    DateRow,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import (
    CONFIDENCE_CONFLICT,
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    CONFIDENCE_NONE,
    SOURCE_FILESYSTEM,
    SOURCE_ICLOUD,
    DateCandidate,
    DateDecision,
    candidates_from_metadata,
    capture_zone,
    decide_date,
    filename_candidate,
    pair_live_photo,
    read_metadata,
)
from photoflow.stop import stop_requested

__all__ = [
    "DATES_SCOPE",
    "KIND_STILL",
    "KIND_UNKNOWN",
    "KIND_VIDEO",
    "DatesReport",
    "FileDecision",
    "Unreadable",
    "decide_file",
    "run_dates",
]

#: The `runs.period` text for a dates pass. Like a verify it has no date
#: range: its scope is every undecided row the catalog holds for the account.
DATES_SCOPE = "all undecided files"

#: What a file's container says it is, for the Live Photo rule. A still is
#: a JPEG or an ISO BMFF image; a video is a QuickTime or MP4 container.
KIND_STILL = "still"
KIND_VIDEO = "video"
KIND_UNKNOWN = "unknown"
_CONTAINER_KINDS = {"jpeg": KIND_STILL, "heif": KIND_STILL, "quicktime": KIND_VIDEO}
#: For a half the owner settled (not read again from its bytes), the name says which it is.
_VIDEO_SUFFIXES = frozenset({".mov", ".mp4", ".m4v"})


@dataclass
class DatesReport:
    """The numeric outcome of one dates pass, as `dates.finished` and the run row carry it."""

    status: RunStatus
    #: Files the catalog listed as undecided when the pass started.
    undecided: int = 0
    #: Files decided and written this pass.
    decided: int = 0
    high: int = 0
    medium: int = 0
    low: int = 0
    conflict: int = 0
    none: int = 0
    #: Video halves that took their still's decision.
    paired: int = 0
    #: Files that could not be read and were left undecided.
    unreadable: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "undecided": self.undecided,
            "decided": self.decided,
            "high": self.high,
            "medium": self.medium,
            "low": self.low,
            "conflict": self.conflict,
            "none": self.none,
            "paired": self.paired,
            "unreadable": self.unreadable,
        }


@dataclass(frozen=True)
class FileDecision:
    """One file's decision together with what kind of media its bytes were."""

    copy: CopyRecord
    decision: DateDecision
    kind: str
    #: The owner's decision, standing in for the pairing only (slice 12):
    #: not written again, not counted, no audit line of its own.
    settled: bool = False
    capture_zone: tzinfo | None = None


@dataclass(frozen=True)
class Unreadable:
    """Why one file was left undecided, in words for the audit line."""

    message: str


def run_dates(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
) -> DatesReport:
    """Decide every undecided file of one account. See the module docstring.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI it is called from; `account`, `dates.tolerance` and
    `period.timezone` are read. The run row is opened before the walk and
    closed from the actual outcome, or as interrupted or failed if the
    process escapes, the contract `run_download` and `run_verify` keep.
    """
    account = config.source(account_name)
    tolerance: timedelta = config.dates.tolerance
    zone = ZoneInfo(config.period.timezone)
    run_id = catalog.start_run(account=account.name, period=DATES_SCOPE, kind=RUN_KIND_DATES)
    sink.emit(
        "dates.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "tolerance_seconds": int(tolerance.total_seconds()),
            "timezone": config.period.timezone,
            "run_row": run_id,
        },
    )
    try:
        return _run_dates(
            account=account.name,
            tolerance=tolerance,
            zone=zone,
            sink=sink,
            catalog=catalog,
            run_id=run_id,
            stream=stream,
        )
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


def _run_dates(
    *,
    account: str,
    tolerance: timedelta,
    zone: tzinfo,
    sink: AuditSink,
    catalog: Catalog,
    run_id: int,
    stream: TextIO,
) -> DatesReport:
    report = DatesReport(status=RunStatus.OK)
    undecided = catalog.undecided_files(account)
    report.undecided = len(undecided)

    # By source asset, in first-row order: the asset's inventory row is read
    # once, and an asset's own files commit together.
    groups: dict[str, list[CopyRecord]] = {}
    for copy in undecided:
        groups.setdefault(copy.asset_id, []).append(copy)

    assets: dict[str, tuple[list[DateCandidate], str | None]] = {}

    def asset_evidence(asset_id: str) -> tuple[list[DateCandidate], str | None]:
        if asset_id not in assets:
            inventory = catalog.inventory_entry(account, asset_id)
            assets[asset_id] = (
                _shared_candidates(inventory),
                inventory.filename if inventory is not None else None,
            )
        return assets[asset_id]

    def decide(copy: CopyRecord) -> FileDecision | Unreadable:
        shared, original_name = asset_evidence(copy.asset_id)
        return decide_file(
            copy, shared=shared, original_name=original_name, tolerance=tolerance, zone=zone
        )

    #: Confidence written for each file this run, so a file rewritten by a
    #: later asset's pairing is counted once, under its final decision.
    written: dict[int, str] = {}
    #: Video halves whose final decision this run is a shared, non-conflict one.
    paired: set[int] = set()

    stopped = False
    for asset_id, copies in groups.items():
        if stop_requested():
            # Between assets: an asset's files commit together below, so every
            # asset before this one is decided whole and the rest stay undecided.
            stopped = True
            break
        decided: dict[int, FileDecision] = {}
        for copy in copies:
            result = decide(copy)
            if isinstance(result, Unreadable):
                report.unreadable += 1
                sink.emit(
                    "dates.unreadable",
                    {
                        "account": account,
                        "asset_id": asset_id,
                        "role": copy.role,
                        "file_id": copy.id,
                        "path": copy.path,
                        "message": result.message,
                    },
                )
                continue
            assert copy.id is not None
            decided[copy.id] = result

        adopted = _pair_live_photos(
            decided, fresh=set(decided), account=account, catalog=catalog, decide=decide,
            tolerance=tolerance, zone=zone, report=report, sink=sink,
        )

        rows: list[DateRow] = []
        joined: dict[int, list[tuple[DateRow, DateRow]]] = {}
        for file_id, item in decided.items():
            if item.settled:
                continue
            row = _date_row(item.copy, item.decision)
            if file_id in adopted:
                # The half took a corrected still's date (slice 12): it joins
                # the still's correction, its own decision kept in the chain,
                # so an undo restores the pair together.
                own, correction_id = adopted[file_id]
                joined.setdefault(correction_id, []).append((_date_row(item.copy, own), row))
            else:
                rows.append(row)
            if file_id in written:
                _count(report, written[file_id], -1)
                report.decided -= 1
            written[file_id] = item.decision.confidence
            _count(report, item.decision.confidence, 1)
            if item.decision.paired_with is not None and not item.decision.is_conflict:
                paired.add(file_id)
            else:
                paired.discard(file_id)
            _emit_item(sink, account, item.copy, item.decision)
        catalog.record_dates(rows)
        for correction_id, replaced in joined.items():
            catalog.extend_correction(correction_id, replaced)
        report.decided += len(rows) + sum(len(replaced) for replaced in joined.values())
        report.paired = len(paired)

    if report.unreadable:
        report.status = RunStatus.INCOMPLETE
        report.message = (
            f"{report.unreadable} file(s) could not be read and are still undecided. "
            f"Run: photoflow verify --account {account}"
        )
    if stopped:
        report.status = RunStatus.STOPPED
        report.message = "Stopped after the current photo. Run it again to continue."
    return _finish(sink, account, report, stream, catalog, run_id)


def _pair_live_photos(
    decided: dict[int, FileDecision],
    *,
    fresh: set[int],
    account: str,
    catalog: Catalog,
    decide,
    tolerance: timedelta,
    zone: tzinfo,
    report: DatesReport,
    sink: AuditSink,
) -> dict[int, tuple[DateDecision, int]]:
    """The Live Photo rule over one asset's fresh decisions. See the module docstring.

    Returns the video halves that took a corrected still's date (slice 12):
    the decision each had on its own and the still's correction id, for
    the caller to record them under that correction.

    Counterparts are found by Content Identifier among the files decided
    here and those the catalog already holds a current decision for,
    whatever asset or role the catalog filed them under. A counterpart
    decided earlier is decided again from its own bytes and rewritten with
    the pair, so a still restored after its video, or a video re-staged
    after its still, never leaves the other half with a decision the pair
    no longer supports.

    Each video pairs with one still: the only still under the identifier,
    else the still from the video's own source asset, else the still its
    current row already names. A still no video claims (a JPEG export
    beside the HEIC it was made from) is decided on its own. When a still
    ends in conflict every video paired with it is in conflict too.

    A counterpart that cannot be read now (missing, or its bytes changed)
    cannot be judged against the new half, so the new half is left
    undecided (`fresh` names the files decided this asset) and the
    counterpart is reported `dates.unreadable`: the run is `incomplete`,
    and the rerun after the repair judges the pair whole.
    """
    adopted: dict[int, tuple[DateDecision, int]] = {}
    corrections: dict[int, int] = {}
    by_identifier: dict[str, list[int]] = {}
    for file_id, item in decided.items():
        if item.decision.content_identifier:
            by_identifier.setdefault(item.decision.content_identifier, []).append(file_id)

    for identifier, members in by_identifier.items():
        for prior in catalog.decided_with_identifier(account, identifier):
            if prior.id is None or prior.id in decided:
                continue
            settled = catalog.current_date_for(prior)
            if settled is not None and settled.source == DATE_SOURCE_OWNER:
                # The owner corrected this half (slice 12): it is not judged
                # again from its bytes. It joins the pairing as it stands, so
                # a new video half takes the owner's date rather than
                # contradicting it, and the still itself is left alone.
                decided[prior.id] = _settled_decision(prior, settled)
                members.append(prior.id)
                correction = catalog.active_correction_for(prior)
                if correction is not None:
                    corrections[prior.id] = correction.id
                continue
            again = decide(prior)
            if isinstance(again, Unreadable):
                deferred = [i for i in members if i in fresh and i in decided]
                for file_id in deferred:
                    del decided[file_id]
                report.unreadable += 1
                sink.emit(
                    "dates.unreadable",
                    {
                        "account": account,
                        "asset_id": prior.asset_id,
                        "role": prior.role,
                        "file_id": prior.id,
                        "path": prior.path,
                        "content_identifier": identifier,
                        "deferred_file_ids": deferred,
                        "message": (
                            f"Live Photo counterpart could not be judged: {again.message}; "
                            f"its other half is left undecided until it can be"
                        ),
                    },
                )
                members.clear()
                break
            decided[prior.id] = again
            members.append(prior.id)

        stills = [i for i in members if decided[i].kind == KIND_STILL]
        videos = [i for i in members if decided[i].kind == KIND_VIDEO]
        if not stills or not videos:
            continue
        paired: dict[int, list[int]] = {}
        for video_id in videos:
            still_id = _still_for(video_id, stills, decided, catalog)
            if still_id is not None:
                paired.setdefault(still_id, []).append(video_id)
        for still_id, its_videos in paired.items():
            own = {video_id: decided[video_id].decision for video_id in its_videos}
            _pair(still_id, its_videos, decided, tolerance=tolerance, zone=zone)
            if decided[still_id].decision.is_conflict:
                # The still fell into conflict with one video: every video
                # sharing it shares the conflict, not an earlier high.
                _pair(still_id, its_videos, decided, tolerance=tolerance, zone=zone)
            if decided[still_id].settled and still_id in corrections:
                # The half's own decision, paired (the pairing is a fact of
                # the bytes; only the date was the owner's), kept for an undo.
                for video_id in its_videos:
                    if not decided[video_id].settled:
                        adopted[video_id] = (replace(own[video_id], paired_with=still_id), corrections[still_id])
    return adopted


def _still_for(
    video_id: int, stills: list[int], decided: dict[int, FileDecision], catalog: Catalog
) -> int | None:
    if len(stills) == 1:
        return stills[0]
    same_asset = [i for i in stills if decided[i].copy.asset_id == decided[video_id].copy.asset_id]
    if len(same_asset) == 1:
        return same_asset[0]
    current = catalog.date_for(video_id)
    if current is not None and current.paired_with in stills:
        return current.paired_with
    return None


def _settled_decision(copy: CopyRecord, row: DateRow) -> FileDecision:
    """An owner's decision as a `FileDecision`, for the pairing, with the kind read from the name."""
    decision = DateDecision(
        confidence=row.confidence,
        chosen=row.chosen,
        source=row.source,
        candidates=DateDecision.candidates_from_json(row.candidates_json),
        content_identifier=row.content_identifier,
        paired_with=row.paired_with,
        note=row.note,
    )
    suffix = Path(copy.path).suffix.lower()
    kind = KIND_VIDEO if suffix in _VIDEO_SUFFIXES else KIND_STILL
    return FileDecision(copy=copy, decision=decision, kind=kind, settled=True)


def _pair(
    still_id: int,
    videos: list[int],
    decided: dict[int, FileDecision],
    *,
    tolerance: timedelta,
    zone: tzinfo,
) -> None:
    for video_id in videos:
        still, video = decided[still_id], decided[video_id]
        new_still, new_video = pair_live_photo(
            still.decision, video.decision, still_file_id=still_id,
            tolerance=tolerance, zone=still.capture_zone or zone,
        )
        decided[still_id] = replace(still, decision=new_still)
        decided[video_id] = replace(video, decision=new_video)


def decide_file(
    copy: CopyRecord,
    *,
    shared: list[DateCandidate],
    original_name: str | None,
    tolerance: timedelta,
    zone: tzinfo | None = None,
) -> FileDecision | Unreadable:
    """One file's decision from its bytes plus the asset-level candidates.

    `Unreadable` when the file cannot be read at all, or when the bytes on
    disk are not the bytes the catalog recorded for it (a decision is only
    ever attributed to the hash it was made from); everything else,
    including a file whose bytes mean nothing to the reader, gets a
    decision.
    """
    path = Path(copy.path)
    try:
        if not path.is_file():
            return Unreadable("the file could not be read; run photoflow verify")
        data = path.read_bytes()
        mtime = path.stat().st_mtime
    except (OSError, MemoryError):
        # MemoryError: a video larger than free memory. Left undecided and
        # reported, never a crash that every rerun repeats.
        return Unreadable("the file could not be read; run photoflow verify")
    if hashlib.sha256(data).hexdigest() != copy.sha256:
        return Unreadable(
            "the file's bytes are not the bytes the catalog recorded; run photoflow verify"
        )
    meta = read_metadata(data, filename=path.name)
    candidates = candidates_from_metadata(meta)
    candidates.extend(shared)
    named = filename_candidate(original_name) or filename_candidate(path.name)
    if named is not None:
        candidates.append(named)
    candidates.append(
        DateCandidate(
            SOURCE_FILESYSTEM,
            "mtime",
            datetime.fromtimestamp(mtime, UTC).isoformat(timespec="seconds"),
        )
    )
    position = (
        (meta.latitude, meta.longitude)
        if meta.latitude is not None and meta.longitude is not None else None
    )
    located, _ = capture_zone(candidates, position, tolerance=tolerance, zone=zone)
    decision = decide_date(
        candidates, tolerance=tolerance, content_identifier=meta.content_identifier, zone=zone,
        position=position,
    )
    if meta.defects:
        note = "; ".join(meta.defects)
        decision = replace(decision, note=f"{decision.note} ({note})" if decision.note else note)
    return FileDecision(
        copy=copy, decision=decision, kind=_CONTAINER_KINDS.get(meta.container, KIND_UNKNOWN),
        capture_zone=located,
    )


def _shared_candidates(inventory) -> list[DateCandidate]:
    """The candidates that belong to the source asset rather than to one file."""
    if inventory is None or not inventory.asset_date:
        return []
    try:
        moment = datetime.fromisoformat(inventory.asset_date)
    except ValueError:
        return []
    return [DateCandidate(SOURCE_ICLOUD, "asset_date", moment.isoformat())]


def _date_row(copy: CopyRecord, decision: DateDecision) -> DateRow:
    assert copy.id is not None
    return DateRow(
        file_id=copy.id,
        sha256=copy.sha256,
        confidence=decision.confidence,
        chosen=decision.chosen,
        source=decision.source,
        candidates_json=decision.candidates_json(),
        content_identifier=decision.content_identifier,
        paired_with=decision.paired_with,
        note=decision.note,
    )


def _count(report: DatesReport, confidence: str, step: int) -> None:
    if confidence == CONFIDENCE_HIGH:
        report.high += step
    elif confidence == CONFIDENCE_MEDIUM:
        report.medium += step
    elif confidence == CONFIDENCE_LOW:
        report.low += step
    elif confidence == CONFIDENCE_CONFLICT:
        report.conflict += step
    elif confidence == CONFIDENCE_NONE:
        report.none += step


def _emit_item(sink: AuditSink, account: str, copy: CopyRecord, decision: DateDecision) -> None:
    fields: dict[str, object] = {
        "account": account,
        "asset_id": copy.asset_id,
        "role": copy.role,
        "file_id": copy.id,
        "path": copy.path,
        "confidence": decision.confidence,
        "source": decision.source,
        "chosen": decision.chosen,
        "content_identifier": decision.content_identifier,
        "candidates": [c.to_json() for c in decision.candidates],
        "note": decision.note,
    }
    if decision.paired_with is not None:
        fields["paired_with"] = decision.paired_with
    sink.emit("dates.item", fields)


def _finish(
    sink: AuditSink,
    account: str,
    report: DatesReport,
    stream: TextIO,
    catalog: Catalog,
    run_id: int,
) -> DatesReport:
    counts: Mapping[str, object] = report.counts()
    ledger_status = RUN_STOPPED if report.status is RunStatus.STOPPED else RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE
    catalog.finish_run(run_id, status=ledger_status, counts={**counts, "run_status": str(report.status)})
    sink.emit(
        "dates.finished",
        {"account": account, "status": str(report.status), "run_row": run_id, **counts},
    )
    print(
        f"{account}: dates {report.status} "
        f"(undecided {report.undecided}, decided {report.decided}, high {report.high}, "
        f"medium {report.medium}, low {report.low}, conflict {report.conflict}, "
        f"paired {report.paired}, unreadable {report.unreadable})",
        file=stream,
    )
    if report.message:
        print(report.message, file=stream)
    return report
