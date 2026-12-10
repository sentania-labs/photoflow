"""The Dashboard's numbers: every card, from catalog queries alone. No Qt.

Roadmap slice 8, steering spec section 6.1. The Dashboard tab is the first
screen of the library: what is healthy, what needs a person, and one click
from each problem to the workflow that fixes it. Everything on it comes from
this module, and this module reads only the catalog (and, when asked, the
Task Scheduler's next run time the caller passes in). Nothing here opens a
file in staging or the library, hashes anything, or walks a folder: a paint
of the dashboard costs a few SQL queries, whatever the library's size.

`build_dashboard` is run by the GUI's engine on its worker thread, because
the catalog connection lives there (`photoflow.gui.engine`), and the
`Dashboard` it returns is a plain value the UI thread can render. The same
function is what the tests call against synthetic catalogs: an empty one, a
healthy one, and one for every problem class a card can show.

The counts reuse `photoflow.status`'s queries where one exists (the status
command and the dashboard must never disagree about a last run) and the
slice 8 catalog queries (`held_by_reason`, `assets_imported_since`,
`interrupted_runs`, `storage_totals`, `library_dates`) where `status` had no
number to offer.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from photoflow.catalog import (
    AiSuggestionCounts,
    AiIndexCounts,
    PREPARE_ACCOUNT,
    RUN_KIND_DOWNLOAD,
    RUN_KIND_LOCAL,
    RUN_KIND_SYNC,
    RUN_KIND_VERIFY,
    RUN_NEEDS_SIGN_IN,
    SYNC_ACCOUNT,
    Catalog,
    RunRecord,
    StorageTotals,
    VariantGroupRow,
    run_was_interrupted,
    PeopleCounts,
)
from photoflow.cloud_coverage import ABSENT, DEFAULT_MAX_AGE_DAYS, PRESENT, UNAVAILABLE, UNKNOWN, CloudCoverage, build_cloud_coverage
from photoflow.metadata import DateDecision
from photoflow.mismatch import left_count as wrong_folder_left_count
from photoflow.mismatch import open_count as wrong_folder_count
from photoflow.place import HOLD_REASONS, Hold, year_month
from photoflow.providers import AiConfig, NoCredentialStore, ai_summary_line, build_ai_status, choose_profile
from photoflow.status import _local

__all__ = [
    "Dashboard",
    "DuplicateGroup",
    "IndexCard",
    "SuggestionsCard",
    "ReviewItem",
    "CoverageCard",
    "SetAsideCard",
    "SourceHealth",
    "StorageCard",
    "VariantGroup",
    "VariantMember",
    "VerifyCard",
    "build_dashboard",
    "format_bytes",
    "format_when",
    "problem_count",
]

#: The two "recently imported" windows the dashboard shows, in days.
RECENT_WINDOWS = (7, 30)


@dataclass(frozen=True)
class SourceHealth:
    """One card: the import health of one source (an iCloud account or a local folder)."""

    name: str
    #: `icloud` or `local` (`photoflow.cli.SOURCE_ICLOUD`, `SOURCE_LOCAL`).
    kind: str
    #: The newest import of any outcome and the newest that finished `complete`.
    last_run: RunRecord | None
    last_successful: RunRecord | None
    #: Imports of this source's kind that did not reach their end (never
    #: reached `finish_run`, finished `incomplete`, or closed by the
    #: interrupt path) and not run past since.
    interrupted_runs: int
    #: The last import got no session because iCloud wants a person to sign
    #: in. The card's button opens the sign-in flow.
    needs_sign_in: bool
    #: Files of this source whose bytes no iCloud account holds. None for an
    #: iCloud account, where the question has no meaning.
    local_only: int | None = None

    @property
    def import_kind(self) -> str:
        return RUN_KIND_LOCAL if self.kind == "local" else RUN_KIND_DOWNLOAD


@dataclass(frozen=True)
class ReviewItem:
    """One held file as the Needs Review table shows it, with the candidates."""

    file_id: int
    source: str
    path: str
    reason: str
    #: The hold reason in a person's words (`place.Hold.message`).
    message: str
    #: `(source, key, value)` per candidate date, in the reader's order.
    candidates: tuple[tuple[str, str, str], ...]
    note: str = ""

    @property
    def candidate_labels(self) -> tuple[str, ...]:
        """`source:key` per candidate, the form `review accept` takes."""
        return tuple(f"{source}:{key}" for source, key, _value in self.candidates)


@dataclass(frozen=True)
class DuplicateGroup:
    """One exact-duplicate group: every `(source, path)` holding the same bytes."""

    sha256: str
    copies: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class VariantMember:
    """One byte-set of a variant group as the Variants view lists it (slice 11).

    `copies` are every `(source, path)` holding these bytes; `distance`
    is the Hamming distance of its hash to the keeper's; `keeper` marks
    the suggested keeper. `evidence` is the one-line summary the view and
    the inspector print.
    """

    file_id: int
    sha256: str
    distance: int
    width: int | None
    height: int | None
    format: str
    byte_size: int | None
    keeper: bool
    copies: tuple[tuple[str, str], ...]

    @property
    def evidence(self) -> str:
        size = f"{self.width}x{self.height}" if self.width and self.height else "size unknown"
        fmt = self.format or "unknown format"
        bytes_ = format_bytes(self.byte_size) if self.byte_size is not None else "unknown size"
        return f"{size} {fmt}, {bytes_}, distance {self.distance}"


@dataclass(frozen=True)
class VariantGroup:
    """One variant group: the same picture at another size, quality or format (slice 11), keeper first."""

    group_id: int
    keeper_file_id: int
    max_distance: int
    members: tuple[VariantMember, ...]

    @property
    def size(self) -> int:
        return len(self.members)


@dataclass(frozen=True)
class VerifyCard:
    """The last verify of one source, as the verify report page shows it.

    `run` is the newest verify of any state and `finished` the newest that
    reached its own end (`Catalog.last_finished_run`). They are the same run
    unless the newest verify was cut short (still running, killed, or closed
    by the interrupt path with only an `interrupted` or `crashed` marker):
    then `run` says so and the counts still come from `finished`, the last
    check that actually reported, because a verify that was cut short has
    neither repaired anything nor shown the files clean.
    """

    source: str
    run: RunRecord | None
    #: Defaults to `run` itself when that run reached its own end.
    finished: RunRecord | None = None
    #: the documented contract: files the background check (a few at a time, apart from
    #: any check of this source) has found missing or modified since. A full
    #: check of the source takes them over into its own counts.
    found_missing: int = 0
    found_modified: int = 0

    def __post_init__(self) -> None:
        run = self.run
        if self.finished is None and run is not None and run.finished and not run_was_interrupted(run.counts):
            object.__setattr__(self, "finished", run)

    @property
    def unfinished(self) -> bool:
        """The newest verify was cut short, so its result is unknown."""
        if self.run is None:
            return False
        return self.finished is None or self.finished.id != self.run.id

    @property
    def missing(self) -> int:
        return _count(self.finished, "missing") + self.found_missing

    @property
    def modified(self) -> int:
        return _count(self.finished, "modified") + self.found_modified

    @property
    def outstanding(self) -> int:
        """Damaged rows still damaged when the last finished verify ended.

        A verify with repair records `outstanding` itself; a check-only one
        records none, and every damaged row is outstanding. With no finished
        verify nothing is known, and the card says so rather than claiming
        a clean result.
        """
        found = self.found_missing + self.found_modified
        if self.finished is None:
            return found
        value = self.finished.counts.get("outstanding")
        if isinstance(value, int):
            return value + found
        return self.missing + self.modified


@dataclass(frozen=True)
class SetAsideCard:
    """The "Set aside" card (slice 15): what the owner's consolidations moved aside, and where.

    `folder` is the set-aside folder's path as text; the card shows it and
    never opens it. PhotoFlow never empties the folder.
    """

    files: int
    bytes: int
    folder: str
    #: Consolidations still in effect (undo available from the inspector).
    consolidations: int = 0


@dataclass(frozen=True)
class IndexCard:
    """The "Indexed" card (slice 19): how much of the semantic index exists and which profile and model made it.

    `counts` are the catalog's; `caption_profile` and `embed_profile` are
    the profiles the two tasks would use now (`choose_profile`), as
    `name (model)`, or the reason there is none. `enabled` is `[ai]
    enabled`; with it false the card says the index is off and the
    baseline search still works.
    """

    counts: AiIndexCounts
    enabled: bool
    caption_profile: str
    embed_profile: str

    @property
    def made_by(self) -> str:
        """`spark (llava), embeddings nomic (nomic-embed)`: who made the rows that exist."""
        parts = []
        if self.counts.caption_models:
            parts.append("captions by " + ", ".join(f"{name} ({model})" for name, model in self.counts.caption_models))
        if self.counts.embedding_models:
            parts.append("embeddings by " + ", ".join(f"{name} ({model})" for name, model in self.counts.embedding_models))
        return "; ".join(parts) if parts else "nothing indexed yet"

    def lines(self) -> list[str]:
        counts = self.counts
        if not self.enabled:
            head = (
                f"AI is off, so no caption or embedding is made; the Browser's search still reads names, dates, albums, "
                f"kinds and people. {counts.captioned} caption(s) and {counts.embedded} embedding(s) are kept from before."
                if counts.captioned or counts.embedded
                else "AI is off, so no caption or embedding is made; the Browser's search still reads names, dates, albums, kinds and people."
            )
            return [head]
        return [
            f"{counts.captioned} of {counts.files} file(s) captioned, {counts.embedded} embedded; {self.made_by}.",
            f"Caption task: {self.caption_profile}. Embed task: {self.embed_profile}.",
            "photoflow index runs the pass (sync runs it last); Settings > AI's Forget AI index deletes every caption and vector.",
        ]


@dataclass(frozen=True)
class SuggestionsCard:
    """The "Suggestions" card (slice 20): how many suggestions wait for the owner, and what he has accepted.

    `counts` are the catalog's; `enabled` is `[ai] enabled`; `profile` is
    the `suggest` task's profile as `name (model)` or the reason there is
    none. The card is a button to the Suggestions page when anything is
    open.
    """

    counts: AiSuggestionCounts
    enabled: bool
    profile: str

    @property
    def open(self) -> int:
        return self.counts.open

    def lines(self) -> list[str]:
        return [f"{self.open} occasions to name." if self.open else "No new occasions to name."]



@dataclass(frozen=True)
class StorageCard:
    totals: StorageTotals
    #: Files in the library by the year folder they sit under, ascending.
    by_year: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class CoverageCard:
    """The Coverage card (slice 24): how many files iCloud is verified to hold, and how far to trust the rest.

    `counts` is files by coverage word (distinct bytes); `by_account` the
    files verified in each account; `states` one line per account about its
    walk. Read from the catalog alone.
    """

    accounts: tuple[str, ...] = ()
    counts: dict[str, int] = field(default_factory=dict)
    by_account: dict[str, int] = field(default_factory=dict)
    states: tuple[str, ...] = ()
    #: Accounts whose newest run needs a person to sign in.
    sign_in: tuple[str, ...] = ()

    @property
    def files(self) -> int:
        return sum(self.counts.values())

    @property
    def not_verified(self) -> int:
        return self.files - self.counts.get(PRESENT, 0)

    def lines(self) -> list[str]:
        if not self.accounts:
            return ["No iCloud account is configured, so nothing can be verified in iCloud."]
        if not self.files:
            return ["No files yet. Coverage compares each file's bytes with what iCloud holds once files are imported."]
        head = (
            f"{self.counts.get(PRESENT, 0)} of {self.files} file(s) verified in iCloud"
            + (" (" + ", ".join(f"{a} {self.by_account.get(a, 0)}" for a in self.accounts) + ")" if len(self.accounts) > 1 else "")
            + f"; {self.counts.get(ABSENT, 0)} verified not in iCloud, {self.counts.get(UNKNOWN, 0)} not yet verified"
            + (f", {self.counts.get(UNAVAILABLE, 0)} waiting on a sign-in" if self.counts.get(UNAVAILABLE, 0) else "")
            + "."
        )
        return [head, *self.states, "photoflow coverage hash --account NAME downloads originals only to hash them. Nothing is uploaded."]


def coverage_card(config, catalog: Catalog, *, now: datetime | None = None) -> CoverageCard:
    """The Coverage card from the catalog: SQL only, no network, no file read."""
    accounts = tuple(config.account_names())
    coverage: CloudCoverage = build_cloud_coverage(
        catalog,
        accounts,
        now=now,
        max_age_days=getattr(config, "coverage_max_age_days", DEFAULT_MAX_AGE_DAYS),
    )
    counts: Counter[str] = Counter()
    by_account: Counter[str] = Counter()
    seen: set[str] = set()
    for row in catalog.browser_rows():
        if row.sha256 in seen:
            continue
        seen.add(row.sha256)
        verdict = coverage.verdict(row.sha256)
        counts[verdict.status] += 1
        for account in verdict.accounts:
            by_account[account] += 1
    return CoverageCard(
        accounts=accounts,
        counts=dict(counts),
        by_account=dict(by_account),
        states=tuple(state.describe() for state in coverage.states.values()),
        sign_in=tuple(state.account for state in coverage.states.values() if state.sign_in),
    )


@dataclass(frozen=True)
class Dashboard:
    """Everything the Dashboard tab renders, as one value built off the UI thread."""

    timezone: str
    sources: tuple[SourceHealth, ...]
    #: The last `photoflow sync` of any outcome, and the task's next run time
    #: as Task Scheduler prints it (None off Windows or with no task).
    last_sync: RunRecord | None
    next_run: str | None
    #: Source assets the import runs of the last N days brought in, keyed by
    #: N (`RECENT_WINDOWS`).
    recent: dict[int, int]
    #: Runs of every kind, every source and the sync itself, that were
    #: incomplete or interrupted and not run past since
    #: (`Catalog.interrupted_runs`).
    incomplete_runs: int
    #: Needs Review: held files by reason across every source, and the items.
    held_by_reason: dict[str, int]
    review_items: tuple[ReviewItem, ...]
    duplicate_groups: tuple[DuplicateGroup, ...]
    verify: tuple[VerifyCard, ...]
    storage: StorageCard
    #: The catalog holds no file and no run: a first launch. The tab shows
    #: the first-run card instead of a grid of zeros.
    empty: bool
    #: Slice 11: every variant group `photoflow variants` recorded, with the evidence.
    variant_groups: tuple[VariantGroup, ...] = ()
    #: Slice 12: files whose current date is the owner's correction, every source.
    corrected: int = 0
    #: Slice 13: how many files show each kind (`photoflow.classify.KINDS`),
    #: the owner's word first, every source. A kind nobody has is absent.
    kinds: dict[str, int] = field(default_factory=dict)
    #: Slice 15: the set-aside folder's count, size and path.
    set_aside: SetAsideCard = field(default_factory=lambda: SetAsideCard(0, 0, ""))
    #: Slice 17: the one AI line, `AI: off`, `AI: local ...` or `AI: cloud
    #: authorized: ...` (`photoflow.providers.ai_summary_line`), from the
    #: config's `[ai]` table and the catalog's profiles and authorizations.
    #: No keyring is consulted for it.
    ai_line: str = "AI: off"
    #: Slice 18: the People card's numbers (`Catalog.people_counts`) and
    #: whether AI is on, which decides whether the card is a button to the
    #: People page or a sentence saying the page is hidden.
    people: PeopleCounts = field(default_factory=PeopleCounts)
    ai_enabled: bool = False
    #: Slice 19: the Indexed card, how much of the semantic index exists
    #: and who made it. The default is an empty, off index.
    index: IndexCard = field(
        default_factory=lambda: IndexCard(AiIndexCounts(0, 0, 0), False, "none", "none")
    )
    #: Slice 20: the Suggestions card, what waits for the owner's answer.
    suggestions: SuggestionsCard = field(default_factory=lambda: SuggestionsCard(AiSuggestionCounts(), False, "none"))
    #: Slice 24: the Coverage card, iCloud coverage by the four words.
    coverage: CoverageCard = field(default_factory=CoverageCard)
    #: How many photos the owner added by hand sit in a month folder that does
    #: not match their date and have not been left there (`photoflow.mismatch`).
    wrong_folder: int = 0
    #: How many the owner chose to leave there: Home keeps a way back to the "See them" list while any exist.
    wrong_folder_left: int = 0
    #: Videos the folder scan found in the photos folder and moved to the
    #: videos folder, that Home has not shown the owner yet (`photoflow.videos`).
    videos_found: int = 0
    #: The videos folder is set and cannot be reached; `videos_waiting` is how
    #: many downloaded videos wait in the meantime.
    videos_unreachable: bool = False
    videos_waiting: int = 0
    #: When this value was built, as a UTC instant.
    built_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    @property
    def held(self) -> int:
        return sum(self.held_by_reason.values())

    @property
    def damaged(self) -> int:
        """Missing or modified files outstanding after the last verify, every source."""
        return sum(card.outstanding for card in self.verify)

    @property
    def not_photos(self) -> int:
        """Screenshots and documents together: the "Screenshots and documents" card's number."""
        return self.kinds.get("screenshot", 0) + self.kinds.get("document", 0)

    @property
    def problems(self) -> int:
        """How many cards are buttons: Needs Review, duplicates, variants, damage, and each sign-in.

        The "Screenshots and documents" card (slice 13) is a button too when
        it has a count, opening the Browser filtered to them; it is not a
        problem, so it is not counted here.

        Interrupted runs are shown but have no workflow to open (the next
        run of the step is the fix), so they are not counted here.
        """
        return (
            problem_count(self.held)
            + problem_count(len(self.duplicate_groups))
            + problem_count(len(self.variant_groups))
            + problem_count(self.damaged)
            + sum(1 for source in self.sources if source.needs_sign_in)
        )


def build_dashboard(
    config,
    catalog: Catalog,
    *,
    next_run: str | None = None,
    now: datetime | None = None,
) -> Dashboard:
    """Read every card's numbers from the catalog, in one pass.

    `config` is `photoflow.cli.Config`, typed loosely so this module does not
    import the CLI. `next_run` is the Task Scheduler answer the caller
    already has (`photoflow.schedule.next_run_time`); this module runs no
    command. `now` is injectable so the recent-import windows are testable.
    """
    moment = now if now is not None else datetime.now(UTC)
    zone = _zone(config.period.timezone)
    icloud = list(config.account_names())

    sources: list[SourceHealth] = []
    held_by_reason: Counter[str] = Counter()
    items: list[ReviewItem] = []
    verify: list[VerifyCard] = []
    incomplete = catalog.interrupted_runs(SYNC_ACCOUNT)
    found_since = catalog.verify_findings_by(PREPARE_ACCOUNT)
    for name in config.source_names():
        source = config.source(name)
        kind = RUN_KIND_LOCAL if source.kind == "local" else RUN_KIND_DOWNLOAD
        last_run = catalog.last_run(name, kind)
        sources.append(
            SourceHealth(
                name=name,
                kind=source.kind,
                last_run=last_run,
                last_successful=catalog.last_successful_run(name, kind),
                interrupted_runs=catalog.interrupted_runs(name, kind),
                needs_sign_in=last_run is not None and last_run.status == RUN_NEEDS_SIGN_IN,
                local_only=len(catalog.local_only(name, icloud)) if source.kind == "local" else None,
            )
        )
        incomplete += catalog.interrupted_runs(name)
        held_by_reason.update(catalog.held_by_reason(name))
        items.extend(_review_items(catalog, name))
        verify.append(
            VerifyCard(
                source=name,
                run=catalog.last_run(name, RUN_KIND_VERIFY),
                finished=catalog.last_finished_run(name, RUN_KIND_VERIFY),
                found_missing=found_since.get(name, {}).get("missing", 0),
                found_modified=found_since.get(name, {}).get("modified", 0),
            )
        )

    groups = tuple(
        DuplicateGroup(
            sha256=copies[0].sha256,
            copies=tuple((copy.account, copy.path) for copy in copies),
        )
        for copies in catalog.duplicate_groups()
    )
    recent = {
        days: catalog.assets_imported_since(_stamp(moment - timedelta(days=days)))
        for days in RECENT_WINDOWS
    }
    totals = catalog.storage_totals()
    by_year: Counter[str] = Counter()
    for chosen in catalog.library_dates():
        try:
            by_year[year_month(chosen, zone)[0]] += 1
        except ValueError:
            by_year["unknown"] += 1

    empty = (
        totals.staging_files == 0
        and totals.library_files == 0
        and all(source.last_run is None for source in sources)
        and catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC) is None
    )
    return Dashboard(
        timezone=config.period.timezone,
        sources=tuple(sources),
        last_sync=catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC),
        next_run=next_run,
        recent=recent,
        incomplete_runs=incomplete,
        held_by_reason={reason: held_by_reason[reason] for reason in sorted(held_by_reason)},
        review_items=tuple(items),
        duplicate_groups=groups,
        verify=tuple(verify),
        storage=StorageCard(totals=totals, by_year=tuple(sorted(by_year.items()))),
        empty=empty,
        variant_groups=tuple(variant_group_from_row(catalog, row) for row in catalog.variant_groups()),
        corrected=catalog.corrected_count(),
        kinds=catalog.kind_counts(),
        set_aside=_set_aside_card(config, catalog),
        ai_line=ai_summary_line(
            build_ai_status(ai=getattr(config, "ai", AiConfig()), catalog=catalog, credentials=NoCredentialStore())
        ),
        people=catalog.people_counts(),
        ai_enabled=bool(getattr(getattr(config, "ai", None), "enabled", False)),
        index=index_card(getattr(config, "ai", AiConfig()), catalog),
        suggestions=suggestions_card(getattr(config, "ai", AiConfig()), catalog),
        coverage=coverage_card(config, catalog, now=moment),
        wrong_folder=wrong_folder_count(config, catalog) if getattr(config, "library_root", None) is not None else 0,
        wrong_folder_left=wrong_folder_left_count(config, catalog) if getattr(config, "library_root", None) is not None else 0,
        **_videos_numbers(config, catalog),
    )


def _videos_numbers(config, catalog: Catalog) -> dict[str, object]:
    """The videos folder's three numbers for Home. All zero with no videos folder set."""
    from photoflow.place import is_video, root_available

    root = getattr(config, "videos_root", None)
    if root is None:
        return {}
    found = len(catalog.found_video_ids())
    if root_available(root):
        return {"videos_found": found}
    waiting = sum(1 for name in config.source_names() for copy in catalog.unplaced_files(name) if is_video(copy))
    return {"videos_found": found, "videos_unreachable": True, "videos_waiting": waiting}


def suggestions_card(ai: AiConfig, catalog: Catalog) -> SuggestionsCard:
    """The Suggestions card from the catalog's counts and the `suggest` task's choice. No provider is contacted."""
    choice = choose_profile("suggest", ai=ai, catalog=catalog)
    if choice.profile is None:
        profile = choice.reason
    else:
        profile = f"{choice.profile.name} ({choice.profile.model}, {choice.locality})"
    count = catalog.conn.execute("SELECT COUNT(*) FROM event_occasions WHERE state = 'waiting' AND shown > 0").fetchone()[0]
    return SuggestionsCard(counts=AiSuggestionCounts(events=min(14, count)), enabled=bool(ai.enabled), profile=profile)


def index_card(ai: AiConfig, catalog: Catalog) -> IndexCard:
    """The Indexed card from the catalog's counts and the per-task choice. No provider is contacted."""

    def chosen(task: str) -> str:
        choice = choose_profile(task, ai=ai, catalog=catalog)
        if choice.profile is None:
            return f"none ({choice.reason})"
        return f"{choice.profile.name} ({choice.profile.model}, {choice.locality})"

    return IndexCard(counts=catalog.ai_index_counts(), enabled=bool(ai.enabled), caption_profile=chosen("caption"), embed_profile=chosen("embed"))


def _set_aside_card(config, catalog: Catalog) -> SetAsideCard:
    from photoflow.consolidate import set_aside_root

    totals = catalog.set_aside_totals()
    return SetAsideCard(
        files=totals.files,
        bytes=totals.bytes,
        folder=set_aside_root(config.library_root).as_posix(),
        consolidations=len(catalog.consolidations(active_only=True)),
    )


def variant_group_from_row(catalog: Catalog, row: VariantGroupRow) -> VariantGroup:
    """A catalog group row as the view shows it: every copy of each member named."""
    return VariantGroup(
        group_id=row.id,
        keeper_file_id=row.keeper_file_id,
        max_distance=row.max_distance,
        members=tuple(
            VariantMember(
                file_id=member.file_id,
                sha256=member.sha256,
                distance=member.distance,
                width=member.width,
                height=member.height,
                format=member.format,
                byte_size=member.byte_size,
                keeper=member.keeper,
                copies=tuple((copy.account, copy.path) for copy in catalog.copies_of(member.sha256)),
            )
            for member in row.members
        ),
    )


def _review_items(catalog: Catalog, source: str) -> list[ReviewItem]:
    out: list[ReviewItem] = []
    for copy, review in catalog.held_for_review(source):
        assert copy.id is not None
        candidates = DateDecision.candidates_from_json(review.candidates_json)
        out.append(
            ReviewItem(
                file_id=copy.id,
                source=copy.account,
                path=copy.path,
                reason=review.reason,
                message=Hold(review.reason, None).message if review.reason in HOLD_REASONS else review.reason,
                candidates=tuple((c.source, c.key, c.value) for c in candidates),
                note=review.note,
            )
        )
    return out


def problem_count(value: int) -> int:
    """1 when a card is a problem (a button), 0 when it is plain text."""
    return 1 if value > 0 else 0


def format_when(stamp: str | None, timezone: str) -> str:
    """A catalog UTC stamp as the owner's local clock, or `never`."""
    if not stamp:
        return "never"
    return _local(stamp, timezone)


def format_bytes(count: int) -> str:
    """`1.2 GB` style, base 1000, which is what Windows Explorer's neighbours print."""
    value = float(count)
    unit = "B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            break
        value /= 1000
    return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"


def _count(run: RunRecord | None, key: str) -> int:
    if run is None:
        return 0
    value = run.counts.get(key)
    return value if isinstance(value, int) else 0


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        return UTC
