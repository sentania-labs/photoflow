"""Everything the catalog knows about one file, as one value. No Qt.

Roadmap slice 10, steering spec section 6.2 ("metadata inspection") and
the Milestone 2 exit: the owner must be able to read what photoflow knows
about a photo without opening a log or walking the disk. `build_inspector`
gathers it from the catalog (`files`, `dates`, `placements`,
`needs_review`, `duplicates`, `verify_results`, and since slice 11 the
variant group of its bytes with the evidence and the suggested keeper,
and its iCloud coverage verdict from `photoflow.cloud_coverage`)
and from the JSONL audit log (every line that names the file by id,
newest first), and returns an `InspectorFacts` the inspector pane renders
line by line.

Reads only. Nothing here opens a photo or video, hashes anything, or
writes a row: the two actions a held file accepts (set a date, accept a
candidate) go through `photoflow.gui.review_model.NeedsReviewModel` and
the engine, the same path the Dashboard's Needs Review table uses, and
`InspectorFacts.review_item` is the row that model takes. Since slice 12
a placed file accepts the same two words as a correction, and a corrected
file accepts an undo, through `photoflow.gui.correction_model.
CorrectionModel`; `InspectorFacts.correction_item` is its row, and
`InspectorFacts.history` the chain of decisions the pane shows.

The engine runs this on its worker thread (`JobKind.INSPECT`) because the
catalog connection lives there and because the audit log can be large:
scanning it belongs off the UI thread.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from photoflow.audit import log_files
from photoflow.browser import DAMAGED_CLASSES, MEDIA_LIVE, MEDIA_PHOTO, MEDIA_VIDEO
from photoflow.catalog import (
    ALBUM_KIND_BOOK_YEAR,
    ALBUM_KIND_EVENT,
    DATE_SOURCE_OWNER,
    PLACEMENT_DONE,
    PLACEMENT_OPEN_STATES,
    Catalog,
    CopyRecord,
)
from photoflow.classify import iter_evidence
from photoflow.cloud_coverage import DEFAULT_MAX_AGE_DAYS, build_cloud_coverage
from photoflow.consolidate import ConsolidateError, GroupRef, group_for_file, load_group, members_to_move
from photoflow.dashboard import ReviewItem, VariantGroup, format_bytes, variant_group_from_row
from photoflow.metadata import DateDecision
from photoflow.place import HOLD_REASONS, Hold
from photoflow.thumbnails import KIND_VIDEO, media_kind

__all__ = [
    "FaceFact",
    "AuditLine",
    "ConsolidationFacts",
    "CorrectionItem",
    "GroupItem",
    "KindItem",
    "DecisionLink",
    "InspectorFacts",
    "RelatedCopy",
    "build_inspector",
    "read_audit_lines",
]

#: How many audit lines the inspector keeps for one file: the newest.
AUDIT_LIMIT = 200

#: Fields the audit line's summary leaves out: shown elsewhere in the pane
#: or attached by the sink to every record.
_AUDIT_HIDDEN = frozenset({"event", "ts", "run_id", "file_id"})


@dataclass(frozen=True)
class RelatedCopy:
    """Another row that relates to the inspected file: a copy of its bytes, or its Live Photo half."""

    file_id: int
    account: str
    role: str
    path: str
    placed: bool


@dataclass(frozen=True)
class DecisionLink:
    """One earlier decision of the file (slice 12): what it said and what replaced it."""

    chosen: str | None
    confidence: str
    source: str | None
    decided_at: str
    superseded_at: str
    #: `correction` (the owner corrected the date) or `undo` (the owner undid one).
    superseded_by: str
    correction_id: int

    @property
    def summary(self) -> str:
        how = "corrected by you" if self.superseded_by == "correction" else "undone by you"
        source = "you" if self.source == DATE_SOURCE_OWNER else (self.source or "no source")
        return f"{self.chosen or 'none'} ({self.confidence}, from {source}), {how} {self.superseded_at}"


@dataclass(frozen=True)
class CorrectionItem:
    """One placed file as the correction actions take it (slice 12).

    `candidates` are the current decision's, `(source, key, value)` each,
    the ones "accept" offers; `corrected` says an undo is available.
    """

    file_id: int
    source: str
    path: str
    chosen: str | None
    confidence: str | None
    candidates: tuple[tuple[str, str, str], ...]
    corrected: bool

    @property
    def candidate_labels(self) -> tuple[str, ...]:
        """`source:key` per candidate, the form `review accept` takes."""
        return tuple(f"{source}:{key}" for source, key, _value in self.candidates)


@dataclass(frozen=True)
class KindItem:
    """What the inspector's kind block takes (slice 13): the file and what it shows now.

    `kind` is what is shown (the owner's word, else the judgement);
    `judged_kind` the pass's own word (None when not judged yet) and
    `owner_kind` the owner's (None when the owner has not spoken).
    """

    file_id: int
    source: str
    path: str
    kind: str | None
    judged_kind: str | None
    judged_confidence: str | None
    owner_kind: str | None


@dataclass(frozen=True)
class ConsolidationFacts:
    """The consolidation in effect on the inspected file's group (slice 15): keeper, set-aside copies, who, when."""

    consolidation_id: int
    group_id: str
    group_kind: str
    keeper_file_id: int
    keeper_path: str
    who: str
    via: str
    created_at: str
    note: str
    #: `(file_id, path, state)` per copy the consolidation moved: the path
    #: it sits at now, and `set_aside`, `restored` or `gone`.
    members: tuple[tuple[int, str, str], ...]
    #: A set-aside copy is still at its set-aside path by the journal, so
    #: Undo has something to put back.
    undoable: bool


@dataclass(frozen=True)
class GroupItem:
    """What the inspector's consolidation block takes (slice 15): this file's group and what may be done.

    `refusal` is why "keep this file" would be refused (a copy still in
    staging, the file not in the library), None when it would run;
    `consolidation_id` the consolidation in effect on the group, if any.
    """

    file_id: int
    source: str
    path: str
    group_id: str
    group_kind: str
    member_ids: tuple[int, ...]
    suggested_keeper: int | None
    placed: bool
    refusal: str | None = None
    consolidation_id: int | None = None
    keeper_file_id: int | None = None
    undoable: bool = False

    @property
    def others(self) -> int:
        """How many other files the group holds."""
        return max(len(self.member_ids) - 1, 0)


@dataclass(frozen=True)
class FaceFact:
    """One face in the inspected file: the name the owner gave it, that it has none yet, or that it was dismissed."""

    face_id: int
    score: float
    person_id: int | None
    person_label: str | None
    state: str
    description: str = ""
    crop_key: str = ""

    @property
    def summary(self) -> str:
        if self.state == "rejected":
            who = "dismissed by you"
        elif self.person_id is None:
            who = "no name yet"
        else:
            who = f"{self.person_label}"
        text = f"face {self.face_id}: {who}, score {self.score:.2f}"
        if self.description:
            text += f"; {self.description}"
        return text


@dataclass(frozen=True)
class AuditLine:
    """One audit record that named the file, with the fields the pane shows."""

    ts: str
    event: str
    fields: dict[str, object] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        """`event key=value ...`, the fields in the order the record carried them."""
        parts = [f"{key}={_short(value)}" for key, value in self.fields.items() if key not in _AUDIT_HIDDEN]
        return self.event + (" " + " ".join(parts) if parts else "")


@dataclass(frozen=True)
class InspectorFacts:
    """What the inspector pane shows for one file. Every field a plain value."""

    file_id: int
    account: str
    asset_id: str
    role: str
    name: str
    path: str
    placed: bool
    staging_path: str | None
    library_path: str | None
    byte_size: int | None
    sha256: str
    media: str
    #: The date decision: the current one (made from the file's bytes) or,
    #: when `date_stale`, the one made from other bytes, shown as such.
    confidence: str | None = None
    chosen: str | None = None
    date_source: str | None = None
    candidates: tuple[tuple[str, str, str], ...] = ()
    date_note: str = ""
    decided_at: str | None = None
    date_stale: bool = False
    content_identifier: str | None = None
    #: The newest placement journal row for the file, and how many there are.
    placement_state: str | None = None
    placement_reason: str | None = None
    placement_dest: str | None = None
    placement_note: str = ""
    placement_finished_at: str | None = None
    placement_history: int = 0
    #: The hold, when there is one made from the current bytes.
    held: bool = False
    review_reason: str | None = None
    review_message: str = ""
    review_note: str = ""
    review_candidates: tuple[tuple[str, str, str], ...] = ()
    review_resolved_date: str | None = None
    review_resolved_how: str | None = None
    #: The duplicate mark and the group: every row holding these bytes, this file included.
    duplicate_of: int | None = None
    duplicate_library_path: str | None = None
    group: tuple[RelatedCopy, ...] = ()
    #: The other half of a Live Photo pair, when the catalog knows one.
    pair: RelatedCopy | None = None
    #: The last verify's word, when made from the current bytes.
    verify_class: str | None = None
    verify_reason: str | None = None
    verify_checked_at: str | None = None
    verify_stale: bool = False
    #: The inventory still shows the asset in its iCloud account, so a damaged copy can be restored from there.
    repair_from_icloud: bool = False
    #: The file came from a configured folder source, not an iCloud account.
    local_source: bool = False
    #: Slice 11: the variant group these bytes belong to, with the evidence, when there is one.
    variant_group: VariantGroup | None = None
    #: Slice 12: the current decision is the owner's correction, and the
    #: decisions it (and earlier corrections and undos) replaced, oldest first.
    corrected: bool = False
    correction_id: int | None = None
    history: tuple[DecisionLink, ...] = ()
    #: Slice 13: the kind `photoflow classify` gave (None when not judged),
    #: its confidence and evidence, whether the judgement was made from
    #: other bytes than the file's current ones, and the owner's word.
    judged_kind: str | None = None
    kind_confidence: str | None = None
    kind_evidence: tuple[str, ...] = ()
    kind_stale: bool = False
    owner_kind: str | None = None
    #: Slice 15: the file sits in the set-aside folder; the consolidation
    #: in effect on its group (as keeper or as a set-aside copy); the group
    #: it belongs to and what a consolidation keeping it would do.
    set_aside: bool = False
    consolidation: ConsolidationFacts | None = None
    group_id: str | None = None
    group_kind: str | None = None
    group_member_ids: tuple[int, ...] = ()
    suggested_keeper: int | None = None
    consolidate_refusal: str | None = None
    #: Slice 16: the albums the file is in, `(kind, name)` each, book
    #: years first then the owner's (`photoflow.catalog.ALBUM_KIND_*`).
    albums: tuple[tuple[str, str], ...] = ()
    #: Slice 18: the faces the pass found in this file, each with its
    #: person and state; `faces_scanned` False when the file was never
    #: scanned (AI off, or the pass has not reached it).
    faces: tuple[FaceFact, ...] = ()
    faces_scanned: bool = False
    faces_stale: bool = False
    #: Slice 20: the tags the owner accepted for the file.
    tags: tuple[str, ...] = ()
    #: Audit lines naming this file, newest first, at most `AUDIT_LIMIT`.
    audit: tuple[AuditLine, ...] = ()
    #: The audit log could not be read (absent is not an error: no lines).
    audit_error: str | None = None
    #: The folder holding the audit record, set only with `audit_error` so the pane can offer to open it.
    audit_folder: str | None = None
    width: int | None = None
    height: int | None = None
    export_excluded: bool = False
    cloud_status: str | None = None
    cloud_accounts: tuple[str, ...] = ()
    cloud_date: str | None = None

    @property
    def review_item(self) -> ReviewItem | None:
        """The row `NeedsReviewModel` takes, when the file is held; None otherwise."""
        if not self.held or self.review_reason is None:
            return None
        return ReviewItem(
            file_id=self.file_id,
            source=self.account,
            path=self.path,
            reason=self.review_reason,
            message=self.review_message,
            candidates=self.review_candidates,
            note=self.review_note,
        )

    @property
    def correction_item(self) -> CorrectionItem | None:
        """The row `CorrectionModel` takes: the file when it is placed with a current decision; None otherwise."""
        if not self.placed or self.confidence is None or self.date_stale:
            return None
        return CorrectionItem(
            file_id=self.file_id,
            source=self.account,
            path=self.path,
            chosen=self.chosen,
            confidence=self.confidence,
            candidates=self.candidates,
            corrected=self.corrected,
        )

    @property
    def consolidation_item(self) -> GroupItem | None:
        """The row the consolidation block takes: the file's group, when it has one; None otherwise."""
        if self.group_id is None or self.group_kind is None:
            return None
        return GroupItem(
            file_id=self.file_id,
            source=self.account,
            path=self.path,
            group_id=self.group_id,
            group_kind=self.group_kind,
            member_ids=self.group_member_ids,
            suggested_keeper=self.suggested_keeper,
            placed=self.placed,
            refusal=self.consolidate_refusal,
            consolidation_id=self.consolidation.consolidation_id if self.consolidation is not None else None,
            keeper_file_id=self.consolidation.keeper_file_id if self.consolidation is not None else None,
            undoable=self.consolidation.undoable if self.consolidation is not None else False,
        )

    @property
    def damaged(self) -> bool:
        """The last verify found this copy missing or changed, made from the current bytes."""
        return self.verify_class in DAMAGED_CLASSES and not self.verify_stale

    @property
    def kind(self) -> str | None:
        """The kind shown: the owner's word, else the judgement of the current bytes, else None."""
        if self.owner_kind is not None:
            return self.owner_kind
        return None if self.kind_stale else self.judged_kind

    @property
    def kind_item(self) -> KindItem:
        """The row `KindModel` takes: every file has one (the owner may speak before the pass has)."""
        return KindItem(
            file_id=self.file_id,
            source=self.account,
            path=self.path,
            kind=self.kind,
            judged_kind=None if self.kind_stale else self.judged_kind,
            judged_confidence=None if self.kind_stale else self.kind_confidence,
            owner_kind=self.owner_kind,
        )

    @property
    def state_label(self) -> str:
        """One phrase for the placement state the pane leads with."""
        if self.placed:
            return "placed in the library"
        if self.set_aside:
            if self.consolidation is None:
                return "in Removed; Put back, in Removed, returns it to your photos"
            return f"set aside by consolidation {self.consolidation.consolidation_id}; Undo consolidation puts it back"
        if self.duplicate_of is not None:
            return f"duplicate, kept in staging (the library holds file {self.duplicate_of})"
        if self.held:
            return f"Needs Review ({self.review_reason})"
        if self.placement_state in PLACEMENT_OPEN_STATES:
            return f"placement in progress ({self.placement_state})"
        if self.confidence is None:
            return "in staging, date not decided"
        return "in staging, waiting for a place run"

    def lines(self) -> list[tuple[str, str]]:
        """`(label, value)` rows, in the order the pane shows them. The tests read these too."""
        out: list[tuple[str, str]] = [
            ("File", self.name),
            ("State", self.state_label),
            ("Source", f"{self.account}, asset {self.asset_id}, {self.role}"),
            ("Type", {MEDIA_PHOTO: "photo", MEDIA_VIDEO: "video", MEDIA_LIVE: "Live Photo"}.get(self.media, self.media)),
            ("Size", format_bytes(self.byte_size) if self.byte_size is not None else "unknown"),
            ("SHA-256", self.sha256),
            ("Staging path", self.staging_path or "none"),
            ("Library path", self.library_path or "not placed"),
        ]
        if self.confidence is None:
            out.append(("Date", "not decided yet (run dates)"))
        else:
            stale = " (made from other bytes; undecided now)" if self.date_stale else ""
            chosen = self.chosen or "none"
            source = "you" if self.date_source == DATE_SOURCE_OWNER else (self.date_source or "no source")
            out.append(("Date", f"{chosen} ({self.confidence}, from {source}){stale}"))
            if self.date_note:
                out.append(("Date note", self.date_note))
            if self.decided_at:
                out.append(("Decided", self.decided_at))
        if self.corrected:
            out.append(("Corrected", f"by you (correction {self.correction_id}); Undo correction puts the previous date back"))
        for link in reversed(self.history):
            out.append(("Previously", link.summary))
        for source, key, value in self.candidates:
            out.append(("Candidate", f"{source}:{key} {value}"))
        if self.content_identifier:
            out.append(("Content identifier", self.content_identifier))
        if self.placement_state is not None:
            placement = f"{self.placement_state} ({self.placement_reason}) to {self.placement_dest}"
            if self.placement_finished_at:
                placement += f", {self.placement_finished_at}"
            if self.placement_history > 1:
                placement += f"; {self.placement_history} journal rows"
            out.append(("Placement", placement))
            if self.placement_note:
                out.append(("Placement note", self.placement_note))
        if self.review_reason is not None:
            held = "held" if self.held else "answered"
            out.append(("Review", f"{held}: {self.review_message or self.review_reason}"))
            if self.review_note:
                out.append(("Review note", self.review_note))
            if self.review_resolved_date:
                out.append(("Review answer", f"{self.review_resolved_date} ({self.review_resolved_how})"))
        if len(self.group) > 1:
            out.append(("Duplicate group", f"{len(self.group)} copies of these bytes"))
            for copy in self.group:
                where = "library" if copy.placed else "staging"
                me = " (this file)" if copy.file_id == self.file_id else ""
                out.append(("Copy", f"file {copy.file_id}, {copy.account}, {where}: {copy.path}{me}"))
        if self.duplicate_library_path:
            out.append(("Library copy", self.duplicate_library_path))
        if self.pair is not None:
            half = "video half" if media_kind(self.pair.path) == KIND_VIDEO else "still"
            out.append(("Live Photo", f"{half} is file {self.pair.file_id}: {self.pair.path}"))
        if self.variant_group is not None:
            group = self.variant_group
            keeper = "this file" if group.keeper_file_id == self.file_id or any(
                member.keeper and member.sha256 == self.sha256 for member in group.members
            ) else f"file {group.keeper_file_id}"
            out.append(
                (
                    "Variant group",
                    f"group {group.group_id}: {group.size} pictures within {group.max_distance} bits, "
                    f"suggested keeper {keeper} (a suggestion; nothing moves)",
                )
            )
            for member in group.members:
                me = " (this file)" if member.sha256 == self.sha256 else ""
                star = " [suggested keeper]" if member.keeper else ""
                where = member.copies[0][1] if member.copies else ""
                copies = f", {len(member.copies)} copies" if len(member.copies) > 1 else ""
                out.append(("Variant", f"file {member.file_id}, {member.evidence}{copies}: {where}{me}{star}"))
        if self.group_id is not None and self.group_kind is not None:
            label = f"{self.group_kind} group {self.group_id}"
            others = max(len(self.group_member_ids) - 1, 0)
            suggested = (
                "this file" if self.suggested_keeper == self.file_id
                else f"file {self.suggested_keeper}" if self.suggested_keeper is not None else "none in the library"
            )
            if self.consolidation is None:
                what = (
                    f"keep this file and set the other {others} aside (reversible)"
                    if self.consolidate_refusal is None else f"refused: {self.consolidate_refusal}"
                )
                out.append(("Consolidate", f"{label}, suggested keeper {suggested}; {what}"))
        if self.consolidation is not None:
            c = self.consolidation
            kept = "this file" if c.keeper_file_id == self.file_id else f"file {c.keeper_file_id}"
            out.append(
                (
                    "Consolidation",
                    f"{c.consolidation_id}: kept {kept} ({c.keeper_path}), {len(c.members)} set aside, "
                    f"by {c.who} from the {c.via} {c.created_at}; "
                    + ("Undo consolidation puts them back" if c.undoable else "nothing left to put back"),
                )
            )
            for file_id, path, state in c.members:
                me = " (this file)" if file_id == self.file_id else ""
                out.append(("Set-aside copy", f"file {file_id} {state}: {path}{me}"))
            if c.note:
                out.append(("Consolidation note", c.note))
        if self.media != MEDIA_VIDEO:
            if self.judged_kind is None:
                judged = "not judged yet (run classify)"
            else:
                stale = " (judged as other bytes; not judged now)" if self.kind_stale else ""
                judged = f"{self.judged_kind} ({self.kind_confidence}){stale}"
            if self.owner_kind is not None:
                out.append(("Kind", f"{self.owner_kind}, your word (the pass says {judged})"))
            else:
                out.append(("Kind", judged))
            if not self.kind_stale:
                for sentence in self.kind_evidence:
                    out.append(("Kind evidence", sentence))
        if self.verify_class is None:
            out.append(("Verify", "never verified"))
        else:
            stale = " (checked as other bytes)" if self.verify_stale else ""
            out.append(("Verify", f"{self.verify_class} ({self.verify_reason}), {self.verify_checked_at or ''}{stale}".rstrip(", ")))
        book_years = [name for kind, name in self.albums if kind == ALBUM_KIND_BOOK_YEAR]
        events = [name for kind, name in self.albums if kind == ALBUM_KIND_EVENT]
        user_albums = [name for kind, name in self.albums if kind not in (ALBUM_KIND_BOOK_YEAR, ALBUM_KIND_EVENT)]
        out.append(("Book year", ", ".join(book_years) if book_years else "none (no date, held, or set aside; rebuilt after place)"))
        out.append(("Albums", ", ".join(user_albums) if user_albums else "none"))
        out.append(("Events", ", ".join(events) if events else "none"))
        out.append(("PhotoFlow noticed", ", ".join(self.tags) if self.tags else "none"))
        if self.media != MEDIA_VIDEO:
            if not self.faces_scanned:
                out.append(("Faces", "not scanned (the faces pass runs with [ai] enabled and a faces provider)"))
            elif not self.faces:
                out.append(("Faces", "none found" + (" (scanned as other bytes)" if self.faces_stale else "")))
            else:
                out.append(("Faces", f"{len(self.faces)} found" + (" (scanned as other bytes)" if self.faces_stale else "")))
                for face in self.faces:
                    out.append(("Face", face.summary))
        return out


def build_inspector(
    config,
    catalog: Catalog,
    file_id: int,
    *,
    audit_path: Path | None = None,
    audit_limit: int = AUDIT_LIMIT,
) -> InspectorFacts | None:
    """The facts for one file, or None when the catalog has no such row.

    `config` is `photoflow.cli.Config`, typed loosely and unused beyond
    being the engine's calling convention; everything comes from `catalog`
    and `audit_path`.
    """
    copy = catalog.copy_by_id(file_id)
    if copy is None or copy.id is None:
        return None

    scan = catalog.face_scan(file_id)
    placements = catalog.placements_for_file(file_id)
    placed = catalog.is_placed(copy)
    newest = placements[-1] if placements else None
    staging_path: str | None = copy.path
    library_path: str | None = None
    if placed:
        library_path = copy.path
        done = [row for row in placements if row.state == PLACEMENT_DONE and row.dest_path == copy.path]
        staging_path = done[-1].source_path if done else None
    elif newest is not None and newest.state in PLACEMENT_OPEN_STATES:
        library_path = newest.dest_path

    decision = catalog.date_for(file_id)
    date_stale = decision is not None and decision.sha256 != copy.sha256
    candidates = DateDecision.candidates_from_json(decision.candidates_json) if decision is not None else ()

    review = catalog.review_for(file_id)
    duplicate = catalog.current_duplicate_for(copy)
    held = (
        review is not None
        and review.sha256 == copy.sha256
        and not review.resolved
        and not placed
        and duplicate is None
    )
    review_candidates = DateDecision.candidates_from_json(review.candidates_json) if review is not None else ()
    message = ""
    if review is not None:
        message = Hold(review.reason, None).message if review.reason in HOLD_REASONS else review.reason

    group = tuple(
        RelatedCopy(
            file_id=other.id or 0, account=other.account, role=other.role, path=other.path, placed=catalog.is_placed(other)
        )
        for other in catalog.copies_of(copy.sha256)
    )
    pair = _pair_of(catalog, copy, decision.paired_with if decision is not None and not date_stale else None)
    video = media_kind(copy.path) == KIND_VIDEO
    media = MEDIA_LIVE if pair is not None else (MEDIA_VIDEO if video else MEDIA_PHOTO)

    verify = catalog.verify_result_for(file_id)
    history = tuple(
        DecisionLink(
            chosen=row.chosen,
            confidence=row.confidence,
            source=row.source,
            decided_at=row.decided_at,
            superseded_at=row.superseded_at,
            superseded_by=row.superseded_by,
            correction_id=row.correction_id,
        )
        for row in catalog.date_history_for(file_id)
    )
    correction = catalog.active_correction_for(copy)
    classification = catalog.classification_for(file_id)
    kind_stale = classification is not None and classification.judged and classification.sha256 != copy.sha256
    group_row = catalog.variant_group_of(copy.sha256)
    variant_group = variant_group_from_row(catalog, group_row) if group_row is not None else None
    set_aside = catalog.is_set_aside(copy)
    consolidation_facts = _consolidation_facts(catalog, file_id)
    ref = group_for_file(catalog, copy)
    loaded = load_group(catalog, ref) if ref is not None else None
    refusal: str | None = None
    if loaded is not None and loaded.consolidation is None:
        try:
            members_to_move(catalog, loaded, file_id)
        except ConsolidateError as exc:
            refusal = str(exc)
    ph = catalog.perceptual_hash_for(file_id)
    if ph is not None and ph.sha256 != copy.sha256:
        ph = None
    width = ph.width if ph is not None else None
    height = ph.height if ph is not None else None
    export_excluded = file_id in catalog.export_excluded_ids()
    cloud_status: str | None = None
    cloud_accounts: tuple[str, ...] = ()
    cloud_date: str | None = None
    account_names: list[str] = []
    if hasattr(config, "account_names") and callable(config.account_names):
        account_names = config.account_names()
    elif hasattr(config, "accounts"):
        account_names = list(config.accounts.keys()) if isinstance(config.accounts, dict) else [a.name for a in config.accounts]
    is_local = copy.account in {source.name for source in getattr(config, "local_sources", ())}
    if account_names and not is_local:
        try:
            coverage = build_cloud_coverage(
                catalog,
                account_names,
                max_age_days=getattr(config, "coverage_max_age_days", DEFAULT_MAX_AGE_DAYS),
                sha256=copy.sha256,
            )
            verdict = coverage.verdict(copy.sha256)
            cloud_status = verdict.status
            cloud_accounts = verdict.accounts
            for acc in verdict.accounts:
                state = coverage.states.get(acc)
                if state and state.walk_at:
                    cloud_date = state.walk_at
                    break
        except sqlite3.Error:
            pass
    audit: tuple[AuditLine, ...] = ()
    audit_error: str | None = None
    audit_folder: str | None = None
    if audit_path is not None:
        try:
            audit = read_audit_lines(audit_path, file_id, limit=audit_limit)
        except OSError:
            logging.getLogger(__name__).warning("Could not read the audit record at %s", audit_path, exc_info=True)
            audit_error = (
                "Could not read the audit record because its location is occupied or unreadable, "
                "for example a folder is using the same name as the record."
            )
            audit_folder = str(audit_path.parent)

    return InspectorFacts(
        file_id=file_id,
        account=copy.account,
        asset_id=copy.asset_id,
        local_source=is_local,
        role=copy.role,
        name=Path(copy.path).name,
        path=copy.path,
        placed=placed,
        staging_path=staging_path,
        library_path=library_path,
        byte_size=copy.byte_size,
        sha256=copy.sha256,
        media=media,
        width=width,
        height=height,
        export_excluded=export_excluded,
        cloud_status=cloud_status,
        cloud_accounts=cloud_accounts,
        cloud_date=cloud_date,
        confidence=decision.confidence if decision is not None else None,
        chosen=decision.chosen if decision is not None else None,
        date_source=decision.source if decision is not None else None,
        candidates=tuple((c.source, c.key, c.value) for c in candidates),
        date_note=decision.note if decision is not None else "",
        decided_at=decision.decided_at if decision is not None else None,
        date_stale=date_stale,
        content_identifier=decision.content_identifier if decision is not None else None,
        placement_state=newest.state if newest is not None else None,
        placement_reason=newest.reason if newest is not None else None,
        placement_dest=newest.dest_path if newest is not None else None,
        placement_note=newest.note if newest is not None else "",
        placement_finished_at=newest.finished_at if newest is not None else None,
        placement_history=len(placements),
        held=held,
        review_reason=review.reason if review is not None else None,
        review_message=message,
        review_note=review.note if review is not None else "",
        review_candidates=tuple((c.source, c.key, c.value) for c in review_candidates),
        review_resolved_date=review.resolved_date if review is not None else None,
        review_resolved_how=review.resolved_how if review is not None else None,
        duplicate_of=duplicate.duplicate_of if duplicate is not None else None,
        duplicate_library_path=duplicate.library_path if duplicate is not None else None,
        group=group,
        pair=pair,
        verify_class=verify.verify_class if verify is not None else None,
        verify_reason=verify.reason if verify is not None else None,
        verify_checked_at=verify.checked_at if verify is not None else None,
        verify_stale=verify is not None and verify.sha256 != copy.sha256,
        repair_from_icloud=not is_local and bool(copy.asset_id) and catalog.inventory_present(copy.account, copy.asset_id),
        variant_group=variant_group,
        corrected=correction is not None,
        correction_id=correction.id if correction is not None else None,
        history=history,
        judged_kind=None if classification is None or _owner_only(classification) else classification.kind,
        kind_confidence=None if classification is None or _owner_only(classification) else classification.confidence,
        kind_evidence=tuple(iter_evidence(classification)) if classification is not None else (),
        kind_stale=kind_stale,
        owner_kind=classification.owner_kind if classification is not None else None,
        set_aside=set_aside,
        consolidation=consolidation_facts,
        group_id=loaded.ref.id if loaded is not None else None,
        group_kind=loaded.ref.kind if loaded is not None else None,
        group_member_ids=loaded.member_ids if loaded is not None else (),
        suggested_keeper=loaded.suggested_keeper if loaded is not None else None,
        consolidate_refusal=refusal,
        albums=tuple((album.kind, album.name) for album in catalog.albums_of_file(file_id)),
        faces=tuple(_face_facts(catalog, file_id)),
        faces_scanned=scan is not None,
        faces_stale=scan is not None and scan.sha256 != copy.sha256,
        tags=catalog.tags_of_file(file_id),
        audit=audit,
        audit_error=audit_error,
        audit_folder=audit_folder,
    )


def _face_facts(catalog: Catalog, file_id: int) -> list[FaceFact]:
    people = {person.id: person.label for person in catalog.people()}
    out: list[FaceFact] = []
    for face in catalog.faces_for_file(file_id):
        state = "rejected" if face.rejected else (face.link_state or "unsorted")
        out.append(
            FaceFact(
                face_id=face.id, score=face.score, person_id=face.person_id,
                person_label=people.get(face.person_id) if face.person_id is not None else None,
                state=state, description=face.description, crop_key=face.crop_key,
            )
        )
    return out


def _consolidation_facts(catalog: Catalog, file_id: int) -> ConsolidationFacts | None:
    """The consolidation in effect on this file (as keeper or as a copy it moved), from the catalog alone."""
    row = catalog.consolidation_for_file(file_id)
    if row is None:
        return None
    keeper = catalog.copy_by_id(row.keeper_file_id)
    members: list[tuple[int, str, str]] = []
    undoable = False
    for member in row.members:
        copy = catalog.copy_by_id(member.file_id)
        path = copy.path if copy is not None else member.set_aside_path
        members.append((member.file_id, path, member.state))
        if member.state == "set_aside" and copy is not None and catalog.is_set_aside(copy):
            undoable = True
        elif member.state == "restored":
            # Back already but the row is still active: an undo that died
            # before marking the row undone. Undo finishes it.
            undoable = True
    return ConsolidationFacts(
        consolidation_id=row.id,
        group_id=GroupRef(row.group_kind, row.group_key).id,
        group_kind=row.group_kind,
        keeper_file_id=row.keeper_file_id,
        keeper_path=keeper.path if keeper is not None else "",
        who=row.who,
        via=row.via,
        created_at=row.created_at,
        note=row.note,
        members=tuple(members),
        undoable=undoable,
    )


def _owner_only(row) -> bool:
    """A row `set_owner_kind` made before any pass: the owner spoke, the pass has not judged."""
    return not row.judged


def _pair_of(catalog: Catalog, copy: CopyRecord, paired_with: int | None) -> RelatedCopy | None:
    """The other half of a Live Photo: by the decision's pairing, else by the shared source asset."""
    other: CopyRecord | None = None
    if paired_with is not None and paired_with != copy.id:
        other = catalog.copy_by_id(paired_with)
    if other is None and copy.id is not None:
        for video_id in catalog.paired_file_ids(copy.id):
            other = catalog.copy_by_id(video_id)
            if other is not None:
                break
    if other is None:
        video = media_kind(copy.path) == KIND_VIDEO
        for sibling in catalog.copies_for_source(copy.account, copy.asset_id):
            if sibling.id == copy.id:
                continue
            sibling_video = media_kind(sibling.path) == KIND_VIDEO
            if sibling_video != video and (copy.role == "complement" or sibling.role == "complement"):
                other = sibling
                break
    if other is None or other.id is None:
        return None
    return RelatedCopy(
        file_id=other.id, account=other.account, role=other.role, path=other.path, placed=catalog.is_placed(other)
    )


def read_audit_lines(path: Path, file_id: int, *, limit: int = AUDIT_LIMIT) -> tuple[AuditLine, ...]:
    """Every record in the JSONL log whose `file_id` is this file, newest first, at most `limit`.

    A missing log is no lines. The log is the active file and the rotated
    files beside it; the newest is read first and the older ones only while
    the limit is not yet filled. Each file is read once, line by line; a line
    is parsed only when it carries the id as text, so a large log costs
    one pass of substring checks rather than one JSON parse per record.
    A line that is not JSON (a crash mid-write) is skipped.
    """
    needles = (f'"file_id": {file_id},', f'"file_id": {file_id}}}')
    found: list[AuditLine] = []
    for file in reversed(log_files(path)):
        here: list[AuditLine] = []
        try:
            with file.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not any(needle in line for needle in needles):
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or record.get("file_id") != file_id:
                        continue
                    here.append(
                        AuditLine(
                            ts=str(record.get("ts", "")),
                            event=str(record.get("event", "")),
                            fields={key: value for key, value in record.items() if key not in _AUDIT_HIDDEN},
                        )
                    )
        except OSError:
            if file == path:
                raise
            continue  # a rotated file deleted or locked under us
        here.reverse()
        found += here
        if len(found) >= limit:
            break
    return tuple(found[:limit])


def _short(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value)
    return text if len(text) <= 80 else text[:77] + "..."
