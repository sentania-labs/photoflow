'The one seam over the vendored iCloud library.'

from __future__ import annotations

from photoflow.stop import stop_requested

import copy
import hashlib
import inspect
import json
import sys
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from photoflow.icloud import listing_proof
from photoflow.icloud.ports import AuditSink, HashIndex
from photoflow.icloud.transfers import TransferRequest, TransferResult, stream_transfer
from photoflow.icloud.reasons import (
    EXCEPTION_FAMILY_ALLOWLIST,
    ContentClass,
    FailureStage,
    Reason,
    classify_content_type,
    exception_family,
    message_for,
    reason_for_exception,
    refine_reason,
    refusal_kind,
)
from photoflow.icloud.records import AssetObservation, project_asset
from photoflow.period import DateOrderMonitor, OrderObservation, Period, Placement, place

__all__ = [
    "AccountRef",
    "AssetSource",
    "AuthResult",
    "DownloadOutcome",
    "EnumerationResult",
    "HashOutcome",
    "ICloudAdapter",
    "open_upstream_source",
]

_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class AccountRef:
    """One configured iCloud account.

    `session_dir` holds upstream's cookie jar and session token. It is
    configurable and it lives outside the repository tree: the constitution
    forbids session state from entering this repo, and the example config
    points it at a path on the target machine.
    """

    name: str
    apple_id: str
    session_dir: Path


class AssetSource(Protocol):
    """The provider surface the adapter actually needs.

    Two methods, so an offline fake is a small class rather than a mock of
    upstream's object graph. `iter_records` yields raw `(master, asset)`
    CloudKit record pairs; the adapter does its own projection.
    """

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]: ...

    def fetch(self, url: str) -> Iterator[bytes]: ...


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    reason: Reason
    account: str
    #: Present only on success, and only so the caller can build a source.
    source: AssetSource | None = None

    @property
    def message(self) -> str:
        return message_for(self.reason)


@dataclass(frozen=True)
class DownloadOutcome:
    reason: Reason
    asset_id: str
    path: Path | None = None
    sha256: str | None = None
    byte_size: int | None = None
    #: True when these bytes were already recorded for a *different* source
    #: asset. The file is installed and recorded all the same (steering spec
    #: 3.3 preserves every source copy); this flags it as an exact duplicate.
    duplicate_hash: bool = False
    #: The recorded path of the earliest other copy, when `duplicate_hash`.
    duplicate_of: str | None = None
    #: True when the catalog already knew these bytes for this same source
    #: asset but the file was no longer at its recorded path, so this
    #: download put it back.
    restored: bool = False

    #: The Live Photo video half's own outcome, when this asset had one. It is
    #: a separate file with a separate hash and a separate way to fail, so it
    #: gets a separate outcome rather than being folded into the still's.
    complement: DownloadOutcome | None = None

    #: True only when this outcome came from the one-time refresh-and-retry
    #: after an expired-link failure the documented contract, not from the first
    #: attempt. Lets a caller count how often the retry actually fires.
    link_refreshed: bool = False

    @property
    def ok(self) -> bool:
        """Whether *this* file landed. Deliberately not conjoined with the
        complement's: a caller tallying downloads counts two files here, and
        `complement_ok` is how it asks about the second one."""
        return self.reason is Reason.SELECTED

    @property
    def complement_ok(self) -> bool:
        return self.complement is not None and self.complement.ok


@dataclass(frozen=True)
class HashOutcome:
    """What hashing one iCloud original (or its video half) for coverage came to.

    The bytes were streamed through a digest and dropped; only the hash and
    the byte count survive (slice 24, the documented contract.
    """

    reason: Reason
    asset_id: str
    sha256: str | None = None
    byte_size: int | None = None
    link_refreshed: bool = False
    #: The content version (`AssetObservation.content_version`) of the record
    #: the bytes were actually fetched from: after a link refresh that is the
    #: refreshed record's, never the observation the walk first read.
    version: str | None = None

    @property
    def ok(self) -> bool:
        return self.sha256 is not None


@dataclass
class EnumerationResult:
    """The coverage record for one account over one period.

    `complete` is the load-bearing field. It is True only when the iterator
    ran to its natural end *and* traversal was monotonic in `assetDate`. A
    throttled or errored enumeration sets it False, because a partial walk of
    a period cannot tell the difference between "there were no more photos"
    and "iCloud stopped answering". An `assetDate` order violation sets it
    False too, per the documented contract's runtime monotonicity assertion: coverage of
    a period is claimed on the strength of an order that did not hold, so the
    claim is not made.
    """

    period: Period
    account: str
    complete: bool = True
    reason: Reason = Reason.SELECTED
    observed: int = 0
    in_period: int = 0
    before_period: int = 0
    after_period: int = 0
    undated: int = 0
    defective: int = 0

    #: In-period assets iCloud offered no original download URL for. They are
    #: counted here because they are counted nowhere else: they never reach
    #: `selected`, so the download loop never sees them and they cannot show up
    #: in a failure tally derived from download outcomes. A period with a
    #: nonzero value here was not fully staged, whatever the download loop says.
    unavailable: int = 0
    selected: list[AssetObservation] = field(default_factory=list)
    selected_count: int = 0
    order: OrderObservation | None = None
    #: How the walk itself ended: `reached_end`, `stopped_on_error` or
    #: `stopped_by_request`. A readiness check that never passed clears `complete`
    #: unless the list proves itself whole (`listing_proof`: it reached its end and
    #: read plus skipped is iCloud's total); the position record asks the same.
    ended: str = "reached_end"

    def coverage_fields(self) -> dict[str, object]:
        """The compact per-run coverage record the documented contract default)."""
        fields: dict[str, object] = {
            "account": self.account,
            "complete": self.complete,
            "reason": str(self.reason),
            "observed": self.observed,
            "in_period": self.in_period,
            "before_period": self.before_period,
            "after_period": self.after_period,
            "undated": self.undated,
            "defective": self.defective,
            "unavailable": self.unavailable,
            "selected": self.selected_count,
        }
        fields.update(self.period.audit_fields())
        if self.order is not None:
            fields.update(self.order.audit_fields())
        return fields


#: Record fields the run-level histogram counts. Each is a closed vocabulary,
#: which is what bounds the bucket labels: `reason` is a `Reason`,
#: `failure_stage` a `FailureStage`, `content_class` a `ContentClass`,
#: `exception_family` an allowlisted class name or `other`, and `http_status`
#: an integer derived from control flow at the seam the documented contract, D4).
_HISTOGRAM_FIELDS: tuple[str, ...] = (
    "reason",
    "failure_stage",
    "exception_family",
    "content_class",
    "http_status",
)


class _StagedFailure(Exception):
    """Internal: an exception plus the stage of `_hash_url` it came out of.

    Carried rather than handled in place so the hashing loop keeps one exit
    path. It never escapes `_hash_url`, and it never carries the cause's text
    anywhere: only `reason_for_exception` and `exception_family` ever look at
    `cause`, and neither reads its message.
    """

    def __init__(self, cause: BaseException, stage: FailureStage) -> None:
        super().__init__(stage.value)
        self.cause = cause
        self.stage = stage


class _SelectionCallbackFailure(Exception):
    """Internal: an exception raised by one of `enumerate_period`'s callbacks.

    Both `on_selected` and `on_observed` are photoflow's own work (issue #5
    moved the download into the first; the inventory write lives in the
    second), so a disk, path, or catalog fault inside either is not evidence
    that the provider's enumeration failed. Wrapping it keeps the two apart
    at the one seam that sees both, and it never carries the cause's text
    anywhere.
    """

    def __init__(self, cause: BaseException) -> None:
        super().__init__("enumeration callback failed")
        self.cause = cause


#: The complete set of audit fields the adapter will accept from an
#: `AssetSource`'s fetch diagnostics, with the type each one must have.
#:
#: This is an allowlist on the way *in*, not a courtesy. `FetchDiagnostics`
#: (review's slice) is built at the vendored seam, which is the one
#: place in photoflow that holds raw provider material, and a field added
#: there later reaches this sink without anyone re-reading `audit.py`. A field
#: name that is not below, or a value whose type is not below, does not get
#: emitted. `content_class` additionally has to be a member of `ContentClass`,
#: checked in `_fetch_diagnostic_fields`, because `str` on its own would admit
#: a raw header.
_FETCH_DIAGNOSTIC_FIELDS: dict[str, type | tuple[type, ...]] = {
    "stale_rscd_401_cleared": bool,
    "rscd_present_after_request": bool,
    "http_status": int,
    "content_class": str,
}


def _fetch_diagnostic_fields(source: object) -> dict[str, object]:
    """The closed-vocabulary diagnostics of the most recent fetch on `source`.

    Duck-typed rather than declared on `AssetSource`, for two reasons. Sources
    that predate the documented contract (the offline fake, every stub in the suite, any
    source a future phase writes) stay valid without a no-op method. And the
    adapter treats the presence of diagnostics as a fact about the object it
    was handed rather than as a promise the type system made, which is the
    same posture the rest of this module takes toward upstream.

    Every failure mode here is silent and empty: diagnostics are an aid to
    reading the log, and no download outcome changes because they were
    unavailable. What is *not* silent is a rejected field, which sets
    `diagnostics_field_rejected` so the log says that something offered a
    field this allowlist refused rather than hiding it.
    """
    getter = getattr(source, "last_fetch_diagnostics", None)
    if getter is None:
        return {}
    try:
        diagnostics = getter()
    except Exception:
        return {}
    if diagnostics is None:
        return {}
    reader = getattr(diagnostics, "audit_fields", None)
    if reader is None:
        return {}
    try:
        offered = reader()
    except Exception:
        return {}
    if not isinstance(offered, Mapping):
        return {}

    accepted: dict[str, object] = {}
    rejected = False
    for name, value in offered.items():
        expected = _FETCH_DIAGNOSTIC_FIELDS.get(name)
        if expected is None or not isinstance(value, expected):
            rejected = True
            continue
        # `bool` is a subclass of `int`, so an `http_status` of True would
        # pass the isinstance check above. It is not a status.
        if expected is int and isinstance(value, bool):
            rejected = True
            continue
        if name == "content_class" and value not in tuple(ContentClass):
            rejected = True
            continue
        accepted[name] = value
    if rejected:
        accepted["diagnostics_field_rejected"] = True
    return accepted


class ICloudAdapter:
    """Authenticate, enumerate, download. One account at a time."""

    def __init__(self, account: AccountRef, sink: AuditSink) -> None:
        self._account = account
        self._sink = sink
        #: Asset id -> `time.monotonic_ns` at the moment the asset's signed
        #: download URL was projected out of its CloudKit record. The gap
        #: between that and the fetch is `url_age_ms`, which is the only
        #: measurement that tests mechanism M2 (URLs going stale across the
        #: enumeration walk) on an ordinary run rather than once.
        #:
        #: Only selected assets are kept, so this is bounded by the download
        #: set rather than by library size. The URL itself is never stored
        #: here; the key is an asset id and the value is an integer.
        self._url_minted_ns: dict[str, int] = {}
        self._histogram: dict[str, dict[str, int]] = {}
        #: How many times a `PROVIDER_LINK_EXPIRED` failure was followed by a
        #: refresh-and-retry attempt the documented contract, whatever the retry's own
        #: outcome. Surfaced in the run summary so an operator can see how
        #: often expiry is actually happening rather than inferring it from
        #: `downloaded` alone.
        self._link_refresh_retries = 0
        self._link_refresh_failures = 0
        self._page_clock_unavailable_reported = False
        self._reserved: set[Path] = set()

    @property
    def link_refresh_retries(self) -> int:
        return self._link_refresh_retries

    @property
    def link_refresh_failures(self) -> int:
        """How many expired-link refreshes produced no usable record.

        Counted alongside `link_refresh_retries` so a systematically missing
        re-fetch is visible as a number rather than as silence.
        """
        return self._link_refresh_failures

    def _mint_ns_for(self, source: object) -> int:
        """The best available timestamp for when a just-selected asset's
        signed URL actually came into existence.

        Duck-typed like `last_fetch_diagnostics`: a source that tracks page
        arrival (`_UpstreamSource`, per the documented contract reports the moment its
        whole page landed, which is when every URL in that page was minted,
        not just the one selected first out of it. Downloading blocks the walk
        the documented contract, so later assets in a page would otherwise be stamped
        with a mint time that is really "after the earlier assets in this page
        finished downloading", understating their true age. A source that does
        not track pages (an older fake, any future source) falls back to
        `time.monotonic_ns()` at the point of selection, the same
        approximation photoflow used before page tracking existed.

        A source that *claims* page tracking (`tracks_page_arrival`) but has
        no arrival to report is the degraded case, not the ordinary one: the
        fallback then quietly reinstates exactly the dishonest per-selection
        stamp the documented contract removed. That gets a record rather than silence.
        """
        getter = getattr(source, "last_page_arrival_ns", None)
        if getter is not None:
            try:
                value = getter()
            except Exception:
                value = None
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if getattr(source, "tracks_page_arrival", False):
                self._report_page_clock_unavailable(source)
        return time.monotonic_ns()

    def _report_page_clock_unavailable(self, source: object) -> None:
        """Say once per run that `url_age_ms` fell back to selection time."""
        if self._page_clock_unavailable_reported:
            return
        self._page_clock_unavailable_reported = True
        cause = getattr(source, "page_clock_unavailable_cause", None)
        self._emit(
            "enumeration.page_clock_unavailable",
            {
                "account": self._account.name,
                "cause": cause if isinstance(cause, str) else "no_page_arrival_recorded",
            },
        )

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def authenticate(
        self,
        *,
        password_provider: Callable[[], str | None],
        code_prompt: Callable[[], str | None] | None = None,
        open_source: Callable[..., AssetSource] | None = None,
    ) -> AuthResult:
        """Establish a session, pausing for a human if iCloud asks for a code.

        `code_prompt` is the human. It is supplied by `photoflow auth` when a
        terminal is there to type into, and by the window's own prompt. Every
        other command, and `auth` itself with no terminal, passes None, so a
        scheduled run that needs a code stops and says so (exit 2) instead of
        blocking forever on a prompt nobody will ever see. There is no code
        path that obtains a two-factor code from anywhere but a person at a
        terminal, and no config key that could hold one.
        """
        opener = open_source or open_upstream_source
        self._account.session_dir.mkdir(parents=True, exist_ok=True)
        try:
            source = opener(
                apple_id=self._account.apple_id,
                session_dir=self._account.session_dir,
                password_provider=password_provider,
                code_prompt=code_prompt,
            )
        except MFARejected:
            return self._auth_failure(Reason.AUTH_MFA_REJECTED)
        except MFARequired:
            return self._auth_failure(Reason.AUTH_MFA_REQUIRED)
        except VendoredDependencyMissing:
            raise
        except Exception as exc:  # provider exceptions are mapped, never echoed
            return self._auth_failure(reason_for_exception(exc), exc=exc)

        self._emit(
            "auth.ok",
            {"account": self._account.name, "reason": str(Reason.AUTH_OK)},
        )
        return AuthResult(ok=True, reason=Reason.AUTH_OK, account=self._account.name, source=source)

    def _auth_failure(self, reason: Reason, *, exc: BaseException | None = None) -> AuthResult:
        fields: dict[str, object] = {
            "account": self._account.name,
            "reason": str(reason),
            "message": message_for(reason),
        }
        if exc is not None:
            # Only on the mapped-provider-exception path. A two-factor
            # challenge is photoflow's own signal rather than a provider
            # fault, and reporting `MFARequired` as an unmodelled family would
            # be noise that reads like a defect.
            fields["exception_family"] = exception_family(exc)
        self._emit("auth.failed", fields)
        return AuthResult(ok=False, reason=reason, account=self._account.name)

    # ------------------------------------------------------------------
    # Enumeration
    # ------------------------------------------------------------------

    def enumerate_period(
        self,
        source: AssetSource,
        period: Period,
        *,
        limit: int | None = None,
        full_inventory: bool = False,
        retain_selected: bool = True,
        on_selected: Callable[[AssetObservation], None] | None = None,
        on_observed: Callable[[AssetObservation], None] | None = None,
    ) -> EnumerationResult:
        """Walk the whole library once, filtering client-side.

        `on_observed` fires once for every record the walk reads, in or out
        of period, before placement decides anything about it. It is how the
        catalog's iCloud inventory is kept (steering spec section 8), and it
        sees the same `AssetObservation` the audit trail is built from.
        `on_selected` fires only for assets chosen for download. Either
        callback raising makes the walk incomplete with `INTERNAL_ERROR`.

        Deliberately a full walk. the documented contract forbids early termination and
        rank binary search until a spike answers what the traversal sort key
        is and whether the period filter is monotonic along it. The cost is
        real, and review's restored risk 3 is exactly that cost: reaching
        a past book year means walking from the present.

        `retain_selected=False` lets a streaming caller retain only its bounded
        pending transactions; `selected_count` still records every selection.

        `limit` bounds *downloads*, not enumeration. When the limit is
        reached, later in-period assets are recorded as `limit_reached` and
        the walk continues, so the coverage record still describes the whole
        period. Truncating the walk to save time would make coverage lie.
        """
        set_timing_sink = getattr(source, "set_timing_sink", None)
        if set_timing_sink is not None:
            set_timing_sink(lambda event, fields: self._emit(
                event, {"account": self._account.name, **fields},
            ))
        result = EnumerationResult(period=period, account=self._account.name)
        ended: dict[str, object] = {"ended": "reached_end"}
        if hasattr(source, "accept_partial_listing"):
            # A walk that downloads (or counts coverage) goes ahead when iCloud's
            # own readiness check keeps saying "not ready" for a library its
            # website lists fine. Every other caller of a source keeps the
            # refusal. The result is marked incomplete below when this fired.
            source.accept_partial_listing = True
        monitor = DateOrderMonitor()
        try:
            records = iter(source.iter_records())
            while not stop_requested():
                try:
                    master_record, asset_record = next(records)
                except StopIteration:
                    break
                observation = project_asset(master_record, asset_record)
                result.observed += 1
                if on_observed is not None:
                    try:
                        on_observed(observation)
                    except Exception as exc:
                        raise _SelectionCallbackFailure(exc) from exc
                monitor.observe(observation.asset_date_utc, observation.added_date_utc)
                if observation.defects:
                    result.defective += 1
                placement = place(observation.asset_date_utc, period)
                reason = self._record_placement(
                    result,
                    observation,
                    placement,
                    limit=limit,
                    full_inventory=full_inventory,
                )
                if reason is Reason.SELECTED:
                    # Stamped here rather than in `records.py` because a
                    # monotonic clock reading is not a property of the
                    # CloudKit record, and because this is the one place both
                    # a per-selection reading and the source's own
                    # page-arrival reading are available to choose between.
                    #
                    # NOT "the moment the URL becomes photoflow's to use", as
                    # an earlier version of this comment claimed (decision
                    # 013, the external review on PR #9's P1): the real
                    # provider mints every URL in a page at once, when that
                    # page's CloudKit response arrives, not one at a time as
                    # each asset in it gets selected. Synchronous transfer or
                    # bounded-pool backpressure can block `on_selected`, so
                    # stamping `time.monotonic_ns()` here directly would make
                    # every asset after the first in a page look freshly
                    # minted regardless of how long the page has actually
                    # been sitting on already-downloaded URLs.
                    # `_mint_ns_for` prefers the source's own page-arrival
                    # clock when it has one and only falls back to reading the
                    # clock here otherwise.
                    self._url_minted_ns[observation.asset_id] = self._mint_ns_for(source)
                    result.selected_count += 1
                    if retain_selected:
                        result.selected.append(observation)
                    if on_selected is not None:
                        try:
                            on_selected(observation)
                        except Exception as exc:
                            raise _SelectionCallbackFailure(exc) from exc
        except Exception as exc:
            cause = exc.cause if isinstance(exc, _SelectionCallbackFailure) else exc
            ended = {
                "ended": "stopped_on_error",
                "exception_family": exception_family(cause),
                "reason": str(reason_for_exception(cause)),
            }
            if isinstance(exc, _SelectionCallbackFailure):
                # Not a request to iCloud: photoflow's own download step failed.
                ended["failed_request"] = "photoflow_download_step"
            result.complete = False
            result.reason = (
                Reason.INTERNAL_ERROR
                if isinstance(exc, _SelectionCallbackFailure)
                else reason_for_exception(exc)
            )
            incomplete_fields: dict[str, object] = {
                "account": self._account.name,
                "reason": str(result.reason),
                "message": message_for(result.reason),
                "observed": result.observed,
                "exception_family": exception_family(cause),
            }
            kind = refusal_kind(cause)
            if kind is not None:
                # Four conditions share this one reason; the log keeps them apart.
                incomplete_fields["refusal_kind"] = kind
            self._emit("enumeration.incomplete", incomplete_fields)

        if stop_requested():
            result.complete = False
            if ended["ended"] == "reached_end":
                ended = {"ended": "stopped_by_request"}
        result.ended = str(ended.get("ended") or "reached_end")
        self._emit_listing_summary(source, result, ended)
        result.order = monitor.result()
        if result.complete and not result.order.asset_date_monotonic:
            # the documented contract: the runtime date-monotonicity assertion is real,
            # and a violated assertion makes the run incomplete rather than
            # falling back silently. This overrides the implementation note
            # that previously argued for recording it without failing; that
            # Regression: failures must be classified and reported without private data.
            #
            # For the record, and only as a prediction to be checked against a
            # real library rather than as a reason to soften the behavior: the
            # synthesis' own working hypothesis is that traversal is keyed on
            # `addedDate` while the filter is on `assetDate`, which predicts
            # this fires on an ordinary run. If it does, that is a fact about
            # the corpus that the sort-key spike has to answer, and exit 3 is
            # how it becomes visible instead of staying buried in a log.
            result.complete = False
            result.reason = Reason.ORDER_VIOLATION
            self._emit(
                "enumeration.order_violation",
                {
                    "account": self._account.name,
                    "reason": str(Reason.ORDER_VIOLATION),
                    "message": message_for(Reason.ORDER_VIOLATION),
                    **result.order.audit_fields(),
                },
            )
        partial = getattr(source, "listing_may_be_partial", False) is True
        if partial and result.complete and self._list_proves_itself(source, result):
            # iCloud's readiness check never passed, but the list was read to its end and what was
            # read plus what was deliberately skipped is iCloud's own total, to the photo. A list
            # that cannot be short is not partial. The check's answers are still recorded as they
            # were (`provider.indexing_answer`); this only says they did not decide the verdict.
            partial = False
            self._emit(
                "enumeration.listing_proved_complete",
                {
                    "account": self._account.name,
                    "observed": result.observed,
                    "indexing": str(getattr(source, "indexing_note", "") or "unknown"),
                },
            )
        if partial:
            # iCloud's readiness check never passed and the walk went ahead
            # (`accept_partial_listing`), so what it listed may be short. A
            # short list cannot say a photo is gone from iCloud, and cannot
            # say the period was covered: `complete` is the one field every
            # consumer reads for both, so this is the only place that needs
            # to say so. The next run looks at the same period again.
            if result.complete or result.reason is Reason.PROVIDER_CONNECTION_ERROR:
                # A connection that dropped part-way through a list iCloud
                # already said was short is still a short list: the person's
                # network was up (iCloud answered), so the plain message is the
                # partial-list one, not "is this computer online?". The
                # `enumeration.incomplete` record above keeps the exception.
                result.complete = False
                result.reason = Reason.PROVIDER_PARTIAL_LISTING
            self._emit(
                "enumeration.partial_listing",
                {
                    "account": self._account.name,
                    "reason": str(Reason.PROVIDER_PARTIAL_LISTING),
                    "message": message_for(Reason.PROVIDER_PARTIAL_LISTING),
                    "observed": result.observed,
                    "indexing": str(getattr(source, "indexing_note", "") or "unknown"),
                },
            )
        self._emit("enumeration.coverage", result.coverage_fields())
        return result

    @staticmethod
    def _list_proves_itself(source: Any, result: EnumerationResult) -> bool:
        """True when the walk reached the end and read plus skipped is iCloud's own total (`listing_proof`)."""
        facts_of = getattr(source, "listing_facts", None)
        if not callable(facts_of):
            return False
        try:
            facts = dict(facts_of())
        except Exception:  # noqa: BLE001 - no proof is the strict answer
            return False
        return listing_proof.proven_complete(
            facts, read=result.observed, reached_end=result.ended == listing_proof.REACHED_END
        )

    def _emit_listing_summary(
        self, source: Any, result: EnumerationResult, ended: Mapping[str, object]
    ) -> None:
        """One record per listing: iCloud's own total beside what was read and skipped, and how the walk ended.

        Recording only. Nothing reads this to decide whether the listing is complete.
        """
        facts_of = getattr(source, "listing_facts", None)
        facts: dict[str, object] = {}
        if callable(facts_of):
            try:
                facts = dict(facts_of())
            except Exception:  # noqa: BLE001 - the record must never end the listing
                facts = {}
        fields: dict[str, object] = {
            "account": self._account.name,
            "read": result.observed,
            **facts,
            **ended,
        }
        if ended.get("ended") == "stopped_on_error" and "failed_request" not in ended:
            fields["failed_request"] = facts.get("last_request")
        self._emit("enumeration.listing_summary", fields)

    def _record_placement(
        self,
        result: EnumerationResult,
        observation: AssetObservation,
        placement: Placement,
        *,
        limit: int | None,
        full_inventory: bool,
    ) -> Reason:
        """Count the asset, decide its reason, and emit if it warrants a record.

        the documented contract: a compact coverage record by default, terminal
        records only for selected assets, full per-asset inventory behind the
        diagnostic flag. Two categories are emitted regardless of the flag,
        because neither is routine and both are the sort of thing a silent
        skip would bury: an undated asset, and an asset whose record photoflow
        could not fully read.
        """
        if placement is Placement.UNDATED:
            result.undated += 1
            # Never silently dropped (constitution invariant). It cannot be
            # placed in a period, so it is not downloaded, but it is always on
            # the record with the reason it could not be placed.
            self._emit_asset("asset.undated", observation, Reason.UNDATED)
            return Reason.UNDATED

        if placement is Placement.BEFORE_PERIOD:
            result.before_period += 1
            if full_inventory:
                self._emit_asset("asset.observed", observation, Reason.OUT_OF_PERIOD)
            return Reason.OUT_OF_PERIOD

        if placement is Placement.AFTER_PERIOD:
            result.after_period += 1
            if full_inventory:
                self._emit_asset("asset.observed", observation, Reason.OUT_OF_PERIOD)
            return Reason.OUT_OF_PERIOD

        result.in_period += 1
        if not observation.is_downloadable:
            result.unavailable += 1
            self._emit_asset("asset.unavailable", observation, Reason.NO_ORIGINAL_VERSION)
            return Reason.NO_ORIGINAL_VERSION
        if limit is not None and result.selected_count >= limit:
            self._emit_asset("asset.skipped", observation, Reason.LIMIT_REACHED)
            return Reason.LIMIT_REACHED
        if observation.defects and full_inventory:
            self._emit_asset("asset.observed", observation, Reason.SELECTED)
        return Reason.SELECTED

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    def download(
        self, source: AssetSource, observation: AssetObservation,
        destination: Path, index: HashIndex,
    ) -> DownloadOutcome:
        """Drive the same staging transaction synchronously (one-worker mode)."""
        return self._drive_steps(source, self.download_steps(source, observation, destination, index))

    def _drive_steps(self, source, steps) -> DownloadOutcome:
        result = None
        try:
            while True:
                request = steps.send(result)
                result = stream_transfer(request, source, progress=self._transfer_progress)
        except StopIteration as completed:
            return completed.value
        finally:
            steps.close()

    def _transfer_progress(self, fields: dict[str, object]) -> None:
        self._emit("transfer.progress", {"account": self._account.name, **fields})

    def download_steps(
        self,
        source: AssetSource,
        observation: AssetObservation,
        destination: Path,
        index: HashIndex,
    ) -> Generator[TransferRequest, TransferResult, DownloadOutcome]:
        """Fetch one original into staging, hash-verified.

        The invariants this method exists to honor:

        * **Idempotency is hash-grade.** A destination that already holds a
          file is a skip only when the index has a verified hash for that path
          *and the bytes on disk still hash to it*. A recorded hash describes
          what was written once; it is not evidence about what is there now.
          A file that no longer matches is reported as modified rather than
          skipped, and one with no hash on record at all is a collision. In
          neither case does photoflow overwrite it, delete it, or claim it as
          a duplicate.

          The skip path therefore rehashes unconditionally, with no size or
          mtime shortcut and no flag to turn it off. A pre-check on metadata
          would re-introduce exactly the trust this is removing: an in-place
          overwrite by a sync client (OneDrive is in this file's future) can
          preserve both size and mtime while changing every byte. The cost is
          a local read on a path that is already skipping a network fetch,
          which is the cheap side of the trade.
        * **Idempotent per source asset, never per content.** Bytes the index
          already holds *for this same source asset* are not installed a
          second time: the partial is discarded and the asset is reported as
          already recorded, with the path of the copy that stands. Bytes the
          index holds only for a *different* source asset are installed and
          recorded as their own file, flagged as an exact duplicate of the
          earlier copy (steering spec 3.3). Nothing is ever discarded on the
          strength of another source's copy.
        * **The row is written before the file is installed.** A crash
          between the two leaves a row whose file is missing, which the next
          run repairs by re-staging under the same identity. The reverse
          order would leave a file no row vouches for, which is a collision
          no later run can clear on its own.
        * **Nothing is renamed into place before it is verified.** Bytes land
          on a `.partial` sibling, the sha256 is computed on the write stream,
          and the size is checked against what iCloud reported. A crash
          mid-run leaves a `.partial` that no later run mistakes for a
          complete file.
        * **An expired link gets exactly one second chance.** A
          `PROVIDER_LINK_EXPIRED` failure re-fetches this one asset's record
          and retries once with the fresh URL the documented contract, rather than
          asking an operator to re-run the whole period for a link that was
          simply too old. A link still expired after the retry is reported as
          expired, not retried again: no loop, no guessing at how many
          attempts Apple's actual timeout would tolerate.
        """
        if not observation.original_url:
            return self._download_failure(observation, Reason.NO_ORIGINAL_VERSION)

        still = yield from self._stage_steps(
            source,
            observation,
            destination,
            index,
            url=observation.original_url,
            expected_size=observation.byte_size,
            event_prefix="asset",
        )
        complement_observation = observation
        refresh_attempted = False
        if still.reason is Reason.PROVIDER_LINK_EXPIRED:
            refresh_attempted = True
            refreshed = self._refresh_observation(source, observation)
            if refreshed is not None:
                # The complement shares this asset's record, so the same
                # refresh already carries a fresh complement URL too: no
                # separate refresh call for it below.
                complement_observation = refreshed
            if refreshed is not None and refreshed.original_url:
                self._link_refresh_retries += 1
                still = replace(
                    (yield from self._stage_steps(
                        source,
                        refreshed,
                        destination,
                        index,
                        url=refreshed.original_url,
                        expected_size=refreshed.byte_size,
                        event_prefix="asset",
                    )),
                    link_refreshed=True,
                )
            elif refreshed is not None:
                self._refresh_failed(observation, "no_fresh_url")

        # Beside the still where it actually landed (or already sits), which
        # may be a distinct name if the requested one belonged to another
        # asset. Pairing by stem on disk would otherwise point at that
        # other asset's still.
        if still.reason is Reason.CANCELLED:
            return still
        still_path = still.path if still.path is not None else destination
        complement = yield from self._stage_complement(source, complement_observation, still_path, index)
        if (
            complement is not None
            and complement.reason is Reason.PROVIDER_LINK_EXPIRED
            and not refresh_attempted
        ):
            # The still's own URL was fine; only the complement's expired.
            # That is its own independent expiry, so it gets its own refresh.
            refreshed = self._refresh_observation(source, observation)
            if refreshed is not None:
                retried = yield from self._stage_complement(source, refreshed, still_path, index)
                if retried is not None:
                    self._link_refresh_retries += 1
                    complement = replace(retried, link_refreshed=True)
                else:
                    self._refresh_failed(observation, "no_fresh_url")

        if complement is None:
            return still
        return replace(still, complement=complement)

    def hash_asset(
        self,
        source: AssetSource,
        observation: AssetObservation,
        *,
        complement: bool = False,
    ) -> HashOutcome:
        """Fetch one original (or the Live Photo video half) and keep only its SHA-256.

        For the coverage layer (slice 24): the bytes go through a digest and
        nowhere else, no file is written and nothing is installed or
        recorded as a copy. The size is checked against what iCloud
        reported, so a short stream is a failure and never a hash. An
        expired link gets the one refresh-and-retry download gets
        the documented contract. A failure is returned with its closed-vocabulary
        reason and audited like a download's; nothing here reads a
        provider's message.
        """
        url, expected = self._hash_target(observation, complement)
        if not url:
            return HashOutcome(Reason.NO_ORIGINAL_VERSION, observation.asset_id)
        role = "complement" if complement else "original"
        outcome = replace(self._hash_url(source, observation, url, expected), version=observation.content_version(role))
        if outcome.reason is Reason.PROVIDER_LINK_EXPIRED:
            refreshed = self._refresh_observation(source, observation)
            fresh, fresh_size = self._hash_target(refreshed, complement) if refreshed is not None else (None, None)
            if refreshed is not None and fresh:
                self._link_refresh_retries += 1
                outcome = replace(
                    self._hash_url(source, refreshed, fresh, fresh_size),
                    link_refreshed=True,
                    version=refreshed.content_version(role),
                )
            elif refreshed is not None:
                self._refresh_failed(observation, "no_fresh_url")
        return outcome

    @staticmethod
    def _hash_target(observation: AssetObservation, complement: bool) -> tuple[str | None, int | None]:
        if complement:
            half = observation.video_complement
            return (half.url, half.byte_size) if half is not None else (None, None)
        return observation.original_url, observation.byte_size

    def _hash_url(
        self,
        source: AssetSource,
        observation: AssetObservation,
        url: str,
        expected_size: int | None,
    ) -> HashOutcome:
        digest = hashlib.sha256()
        written = 0
        started_ns = time.monotonic_ns()
        stage = FailureStage.PROVIDER_REQUEST
        try:
            try:
                chunks = iter(source.fetch(url))
            except Exception as exc:
                raise _StagedFailure(exc, FailureStage.PROVIDER_REQUEST) from exc
            while True:
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                except Exception as exc:
                    raise _StagedFailure(exc, stage) from exc
                digest.update(chunk)
                written += len(chunk)
                stage = FailureStage.PROVIDER_STREAM
        except _StagedFailure as staged:
            fetch_fields = self._fetch_fields(source, observation, started_ns)
            http_status = fetch_fields.get("http_status")
            reason = refine_reason(
                reason_for_exception(staged.cause),
                http_status if isinstance(http_status, int) else None,
            )
            self._emit_hash_failure(observation, reason, staged.stage, staged.cause, fetch_fields)
            return HashOutcome(reason, observation.asset_id)
        fetch_fields = self._fetch_fields(source, observation, started_ns)
        if expected_size is not None and written != expected_size:
            self._emit_hash_failure(observation, Reason.SIZE_MISMATCH, FailureStage.CONTENT_VERIFY, None, fetch_fields)
            return HashOutcome(Reason.SIZE_MISMATCH, observation.asset_id)
        outcome = HashOutcome(Reason.SELECTED, observation.asset_id, digest.hexdigest(), written)
        self._emit(
            "coverage.hashed",
            {
                "account": self._account.name,
                "reason": str(Reason.SELECTED),
                **observation.audit_fields(),
                "sha256": outcome.sha256,
                "downloaded_bytes": written,
                **fetch_fields,
            },
        )
        return outcome

    def _emit_hash_failure(
        self,
        observation: AssetObservation,
        reason: Reason,
        stage: FailureStage,
        exc: BaseException | None,
        fetch_fields: Mapping[str, object],
    ) -> None:
        fields: dict[str, object] = {
            "account": self._account.name,
            "reason": str(reason),
            "message": message_for(reason),
            **observation.audit_fields(),
            "failure_stage": str(stage),
            **fetch_fields,
        }
        if exc is not None:
            fields["exception_family"] = exception_family(exc)
        self._emit("coverage.hash_failed", fields)

    def _refresh_observation(
        self, source: AssetSource, observation: AssetObservation
    ) -> AssetObservation | None:
        """Re-fetch one asset's CloudKit record to get a fresh signed URL.

        Duck-typed like `last_fetch_diagnostics` and `last_page_arrival_ns`: a
        source that does not support a targeted refresh (an older fake, any
        future source that predates the documented contract returns nothing here, and
        the caller reports the expired-link failure exactly as it always did.
        `_UpstreamSource.refresh_record` re-issues the same already-exercised
        paged CloudKit query the ordinary walk relies on, anchored at this one
        asset's remembered rank, rather than a new, unverified request shape.

        A record coming back here is not yet a retry: the caller counts
        `_link_refresh_retries` only where it actually re-issues a fetch with
        the fresh URL, so the counter never reports a retry that never ran.
        """
        self._emit("transfer.retry", {
            "account": self._account.name, "asset_id": observation.asset_id,
            "retry_cause": str(Reason.PROVIDER_LINK_EXPIRED),
        })
        getter = getattr(source, "refresh_record", None)
        if getter is None:
            return self._refresh_failed(observation, "unsupported")
        try:
            fresh = getter(observation.asset_id)
        except Exception:
            return self._refresh_failed(observation, "errored")
        if fresh is None:
            return self._refresh_failed(observation, "refused")
        master_record, asset_record = fresh
        refreshed = project_asset(master_record, asset_record)
        # A refresh fetches this one record, so the clock read here is that
        # URL's honest mint moment. The source's page clock is deliberately
        # not consulted (and deliberately not written by the refresh): it
        # still describes the page the suspended walk is part way through.
        self._url_minted_ns[refreshed.asset_id] = time.monotonic_ns()
        self._emit(
            "asset.link_refreshed",
            {"account": self._account.name, "asset_id": refreshed.asset_id},
        )
        return refreshed

    def _refresh_failed(self, observation: AssetObservation, cause: str) -> AssetObservation | None:
        """Record a refresh that did not produce a record, and why.

        Without this, a run where every offset-anchored re-fetch misses looks
        exactly like a run with no expired links at all, and the evidence
        the documented contract says a live run would produce could never reach the
        operator. `cause` is a closed vocabulary: `unsupported` (the source
        has no refresh capability), `refused` (the record at that rank was no
        longer this asset, or the source had no rank for it), `errored` (the
        re-fetch itself raised), `no_fresh_url` (a record came back, but it
        carried no URL for the half being retried, so nothing was re-fetched).
        """
        self._link_refresh_failures += 1
        self._emit(
            "asset.link_refresh_failed",
            {
                "account": self._account.name,
                "asset_id": observation.asset_id,
                "cause": cause,
            },
        )
        return None

    def _stage_complement(
        self,
        source: AssetSource,
        observation: AssetObservation,
        destination: Path,
        index: HashIndex,
    ) -> Generator[TransferRequest, TransferResult, DownloadOutcome | None]:
        """Stage the Live Photo's MOV half beside the still, if there is one.

        Attempted regardless of how the still fared, and that is deliberate:
        the common case for a *missing* sidecar is a destination staged by an
        earlier run that never fetched one. If a skipped still meant a skipped
        complement, the corpus downloaded before this fix could only be
        repaired by deleting it and starting over.

        The sidecar is a full citizen of the download invariants, not a
        best-effort extra: same `.partial` staging, same streamed hash, same
        size check, same index. A Live Photo MOV is an original that Phase 2
        will sort and that Phase 1b will pair by Content Identifier, so
        "roughly downloaded" is not a state it is allowed to be in.
        """
        complement = observation.video_complement
        if complement is None or not complement.url:
            return None
        return (yield from self._stage_steps(
            source,
            observation,
            _complement_destination(destination, complement.file_type),
            index,
            url=complement.url,
            expected_size=complement.byte_size,
            event_prefix="complement",
        ))

    def _stage(
        self, source: AssetSource, observation: AssetObservation,
        destination: Path, index: HashIndex, *, url: str,
        expected_size: int | None, event_prefix: str,
    ) -> DownloadOutcome:
        """Synchronous single-file entry point used by diagnose's held-URL probe."""
        return self._drive_steps(source, self._stage_steps(
            source, observation, destination, index,
            url=url, expected_size=expected_size, event_prefix=event_prefix,
        ))

    def _stage_steps(
        self,
        source: AssetSource,
        observation: AssetObservation,
        destination: Path,
        index: HashIndex,
        *,
        url: str,
        expected_size: int | None,
        event_prefix: str,
    ) -> Generator[TransferRequest, TransferResult, DownloadOutcome]:
        """Fetch one URL to one destination under the download invariants.

        Shared by the still and its video complement so the two cannot drift:
        a sidecar staged by a second, simpler code path would be exactly the
        place a missing hash check or a missing `.partial` would hide.
        """
        destination.parent.mkdir(parents=True, exist_ok=True)

        # The requested name can already be taken by a *different* source
        # asset: two assets Apple named alike whose ids share the fragment
        # the caller put in the name. Skipping on the strength of that file
        # would silently drop this asset (it is not the same photograph), so
        # the adapter steps aside to a distinct name derived from this
        # asset's full identity. Deterministic, so a rerun finds the same
        # alternate and recognises it as this asset's own copy below.
        # Set when the name is this asset's own recorded path and the file is
        # gone: the fetch below restores *that row*, whatever other copies of
        # this asset the index still holds intact elsewhere.
        own_missing = False
        for candidate in (destination, _distinct_destination(destination, self._account.name, observation)):
            destination = candidate
            dest_key = destination.as_posix()
            # Ownership first, existence second: another asset's row that
            # still points here while its file is gone owns the name just
            # as much as one whose file is present, and the catalog would
            # refuse the write after the fetch.
            if destination in self._reserved:
                continue
            owner = index.copy_for_path(dest_key)
            if owner is None:
                # Unrecorded. A free name is used; a file with no row to
                # vouch for it is a collision below: not trusted, not
                # overwritten, not stepped around. A person decides what it is.
                break
            if (owner.account, owner.asset_id) == (self._account.name, observation.asset_id):
                if not destination.exists():
                    # This asset's own row, file gone: re-stage it here.
                    own_missing = True
                    break
                # This asset's own recorded file. The catalog says what these
                # bytes *were*, not what they are. Hash the file that is
                # actually on disk before believing it, the same standard the
                # move guard already holds itself to.
                actual = _hash_existing(destination)
                if actual == owner.sha256:
                    outcome = DownloadOutcome(
                        reason=Reason.ALREADY_RECORDED,
                        asset_id=observation.asset_id,
                        path=destination,
                        sha256=owner.sha256,
                    )
                    self._emit_download(f"{event_prefix}.skipped", observation, outcome)
                    return outcome
                # Truncated, corrupted, or replaced since it was recorded.
                # Nothing is written and nothing is deleted: photoflow does not
                # know which copy is authoritative, and destroying evidence of
                # the divergence is worse than reporting it.
                outcome = DownloadOutcome(
                    reason=Reason.DESTINATION_MODIFIED,
                    asset_id=observation.asset_id,
                    path=destination,
                    sha256=actual,
                )
                self._emit_download(f"{event_prefix}.modified", observation, outcome)
                return outcome
            # Owned by another source asset: try the distinct name next.
        if destination.exists() or destination in self._reserved:
            outcome = DownloadOutcome(
                reason=Reason.DESTINATION_COLLISION,
                asset_id=observation.asset_id,
                path=destination,
            )
            self._emit_download(f"{event_prefix}.collision", observation, outcome)
            return outcome

        partial = _free_partial(destination)
        self._reserved.add(destination)
        request = TransferRequest(
            partial, url, observation.asset_id, event_prefix,
            self._url_minted_ns.get(observation.asset_id),
        )
        try:
            transfer = yield request
        except BaseException:
            # The pool joins the worker before closing these steps. Never
            # delete a partial whose exclusive creation failed.
            if request.created.is_set():
                partial.unlink(missing_ok=True)
            raise
        finally:
            self._reserved.discard(destination)
        fetch_fields = transfer.fields
        written = transfer.written
        if transfer.error is not None or transfer.cancelled:
            if transfer.owns_partial:
                partial.unlink(missing_ok=True)
            if transfer.error is None:
                outcome = DownloadOutcome(reason=Reason.CANCELLED, asset_id=observation.asset_id)
                self._emit_download(f"{event_prefix}.cancelled", observation, outcome, extra=fetch_fields)
                return outcome
            return self._download_failure(
                observation,
                refine_reason(reason_for_exception(transfer.error), fetch_fields.get("http_status")),
                event_prefix=event_prefix,
                failure_stage=transfer.stage,
                exc=transfer.error,
                extra=fetch_fields,
            )

        if expected_size is not None and written != expected_size:
            partial.unlink(missing_ok=True)
            return self._download_failure(
                observation,
                Reason.SIZE_MISMATCH,
                event_prefix=event_prefix,
                failure_stage=FailureStage.CONTENT_VERIFY,
                extra=fetch_fields,
            )

        sha256 = transfer.sha256
        assert sha256 is not None
        role = "complement" if event_prefix == "complement" else "original"
        duplicate_of: str | None = None
        restored = False
        # Schema v25: bytes the owner settled by hand in the library folder
        # (deleted the file, or edited it so these were its original bytes)
        # are a repeat of what the catalog remembers, never a new photo and
        # never put back. Optional on the index, like `is_set_aside` below.
        owner_settled = getattr(index, "owner_settled_copy", None)
        settled = owner_settled(self._account.name, observation.asset_id, sha256) if owner_settled else None
        if settled is not None:
            partial.unlink(missing_ok=True)
            outcome = DownloadOutcome(
                reason=Reason.ALREADY_RECORDED,
                asset_id=observation.asset_id,
                path=Path(settled.path),
                sha256=sha256,
                byte_size=written,
            )
            self._emit_download(
                f"{event_prefix}.skipped", observation, outcome, extra={**fetch_fields, "owner_settled": True}
            )
            return outcome
        for copy in index.copies_of(sha256):
            # Matched by source asset and bytes, never by role: a still and
            # its video half never share bytes, and a role label a catalog
            # migration had to guess must not stop the file it describes
            # from being recognised.
            same_source = (
                copy.account == self._account.name
                and copy.asset_id == observation.asset_id
            )
            if not same_source:
                if duplicate_of is None:
                    duplicate_of = copy.path
                continue
            # This very source asset was staged before. If that copy is
            # still intact where the catalog says, this download is a repeat
            # of it: discard the partial and let the recorded copy stand.
            # If it is gone or changed, fall through and re-stage it here
            # under the same identity: that is the "missing managed file"
            # repair the steering spec asks for (3.2), made visible below.
            # Unless the destination is itself one of this asset's rows with
            # its file gone: then that row is what is being restored, and an
            # intact second copy of the same bytes at another recorded path
            # (two versions of this tool staged the asset twice) is not a
            # reason to leave the first row pointing at nothing.
            recorded_path = Path(copy.path)
            is_set_aside = getattr(index, "is_set_aside", None)
            if is_set_aside is not None and is_set_aside(copy):
                # Slice 15: the owner's consolidation moved this copy into
                # the set-aside folder, and whether it is still there is the
                # owner's business (the folder is his to empty). It is never
                # re-staged: that would put his decision back in the library
                # on the next place run. The download is a repeat of it.
                partial.unlink(missing_ok=True)
                outcome = DownloadOutcome(
                    reason=Reason.ALREADY_RECORDED,
                    asset_id=observation.asset_id,
                    path=recorded_path,
                    sha256=sha256,
                    byte_size=written,
                )
                self._emit_download(
                    f"{event_prefix}.skipped", observation, outcome, extra={**fetch_fields, "set_aside": True}
                )
                return outcome
            if own_missing:
                restored = True
                continue
            if recorded_path.exists() and _hash_existing(recorded_path) == sha256:
                partial.unlink(missing_ok=True)
                outcome = DownloadOutcome(
                    reason=Reason.ALREADY_RECORDED,
                    asset_id=observation.asset_id,
                    path=recorded_path,
                    sha256=sha256,
                    byte_size=written,
                )
                self._emit_download(
                    f"{event_prefix}.skipped", observation, outcome, extra=fetch_fields
                )
                return outcome
            restored = True

        if destination.exists():
            partial.unlink(missing_ok=True)
            return self._download_failure(
                observation, Reason.DESTINATION_COLLISION, event_prefix=event_prefix,
                extra=fetch_fields,
            )
        catalog_started = time.monotonic_ns()
        try:
            index.record(
                sha256=sha256,
                path=dest_key,
                account=self._account.name,
                asset_id=observation.asset_id,
                byte_size=written,
                role=role,
                version=observation.content_version(role),
            )
        except Exception as exc:
            # The bytes are verified but the catalog will not own this path
            # for them (another row already does). Installing anyway would
            # put a file on disk that no row vouches for, so the partial is
            # dropped and the asset is reported, not installed.
            fetch_fields["catalog_ms"] = (time.monotonic_ns() - catalog_started) / 1_000_000
            partial.unlink(missing_ok=True)
            return self._download_failure(
                observation,
                Reason.INTERNAL_ERROR,
                event_prefix=event_prefix,
                failure_stage=FailureStage.CATALOG_RECORD,
                exc=exc,
                extra=fetch_fields,
            )

        fetch_fields["catalog_ms"] = (time.monotonic_ns() - catalog_started) / 1_000_000
        rename_started = time.monotonic_ns()
        partial.replace(destination)
        fetch_fields["rename_ms"] = (time.monotonic_ns() - rename_started) / 1_000_000
        outcome = DownloadOutcome(
            reason=Reason.SELECTED,
            asset_id=observation.asset_id,
            path=destination,
            sha256=sha256,
            byte_size=written,
            duplicate_hash=duplicate_of is not None,
            duplicate_of=duplicate_of,
            restored=restored,
        )
        self._emit_download(
            f"{event_prefix}.downloaded", observation, outcome, extra=fetch_fields
        )
        return outcome

    def _fetch_fields(
        self,
        source: AssetSource,
        observation: AssetObservation,
        started_ns: int,
    ) -> dict[str, object]:
        """The per-fetch diagnostic fields for one attempt on one URL.

        `url_age_ms` is measured to the moment the fetch was issued, not to
        the moment it failed, because the question it answers is how old the
        signed URL was when it was presented. A stream that ran for a minute
        and then died does not make the URL a minute staler at presentation
        time.
        """
        fields = _fetch_diagnostic_fields(source)
        minted_ns = self._url_minted_ns.get(observation.asset_id)
        if minted_ns is not None:
            fields["url_age_ms"] = max(0, (started_ns - minted_ns) // 1_000_000)
        return fields

    def _download_failure(
        self,
        observation: AssetObservation,
        reason: Reason,
        *,
        event_prefix: str = "asset",
        failure_stage: FailureStage | None = None,
        exc: BaseException | None = None,
        extra: Mapping[str, object] | None = None,
    ) -> DownloadOutcome:
        outcome = DownloadOutcome(reason=reason, asset_id=observation.asset_id)
        fields: dict[str, object] = dict(extra or {})
        if failure_stage is not None:
            fields["failure_stage"] = str(failure_stage)
        if exc is not None:
            # Allowlisted class name or the literal `other`. Never `str(exc)`,
            # never `repr(exc)`, and never the class name unchecked: decision
            # 008 ruled the bare name safe-only-by-promise, 4-0.
            fields["exception_family"] = exception_family(exc)
        self._emit_download(f"{event_prefix}.failed", observation, outcome, extra=fields)
        return outcome

    # ------------------------------------------------------------------
    # Audit emission
    # ------------------------------------------------------------------

    def _emit(self, event: str, fields: Mapping[str, object]) -> None:
        payload = dict(fields)
        self._tally(payload)
        self._sink.emit(event, payload)

    def _tally(self, fields: Mapping[str, object]) -> None:
        """Count the closed-vocabulary fields of one record.

        Every record passes through here, so the histogram cannot fall behind
        the log the way a hand-maintained counter in the download loop would.
        Only the fields named in `_HISTOGRAM_FIELDS` are counted, and each is
        a closed vocabulary, so the bucket labels are bounded by photoflow's
        own sets rather than by anything a provider sent.
        """
        for name in _HISTOGRAM_FIELDS:
            value = fields.get(name)
            if value is None:
                continue
            buckets = self._histogram.setdefault(f"{name}_counts", {})
            key = str(value)
            buckets[key] = buckets.get(key, 0) + 1

    def histogram(self) -> dict[str, dict[str, int]]:
        'Counts per closed vocabulary, for the `run.finished` record.'
        return {name: dict(buckets) for name, buckets in sorted(self._histogram.items())}

    def _emit_asset(self, event: str, observation: AssetObservation, reason: Reason) -> None:
        self._emit(
            event,
            {
                "account": self._account.name,
                "reason": str(reason),
                **observation.audit_fields(),
            },
        )

    def _emit_download(
        self,
        event: str,
        observation: AssetObservation,
        outcome: DownloadOutcome,
        *,
        extra: Mapping[str, object] | None = None,
    ) -> None:
        payload: dict[str, object] = {
            "account": self._account.name,
            "reason": str(outcome.reason),
            **observation.audit_fields(),
        }
        if outcome.path is not None:
            payload["path"] = outcome.path.as_posix()
        if outcome.sha256 is not None:
            payload["sha256"] = outcome.sha256
        if outcome.byte_size is not None:
            payload["downloaded_bytes"] = outcome.byte_size
        if outcome.duplicate_hash:
            payload["duplicate_hash"] = True
        if outcome.duplicate_of is not None:
            payload["duplicate_of"] = outcome.duplicate_of
        if outcome.restored:
            payload["restored"] = True
        if not outcome.ok:
            payload["message"] = message_for(outcome.reason)
        if extra:
            payload.update(extra)
        self._emit(event, payload)


#: Apple's uniform type for the Live Photo video half. Only the extension is
#: photoflow's business here; Phase 2 decides what the file *is* from its own
#: inspection, not from a name this function chose.
_COMPLEMENT_SUFFIX = ".MOV"


def _complement_destination(destination: Path, file_type: str | None) -> Path:
    """Where the Live Photo's MOV half is staged, given the still's path.

    Beside the still and sharing its stem, which is what makes the pair
    obvious on disk and what lets Phase 1b check Content Identifier pairing
    against a naming convention it can predict. The stem already carries the
    asset-id fragment that keeps two `IMG_0001` assets apart, so the sidecar
    inherits that uniqueness rather than needing its own.
    """
    suffix = _COMPLEMENT_SUFFIX
    if file_type and file_type.rpartition(".")[2].isalnum():
        # Trust Apple's declared type when it is a clean token, so a corpus
        # that turns out to carry something other than QuickTime is staged
        # under its own extension instead of a guessed one.
        suffix = "." + file_type.rpartition(".")[2].upper()
    return destination.with_suffix(suffix)


def _free_partial(destination: Path) -> Path:
    """The `.partial` sibling the bytes stream into: a name nothing occupies.

    `<name>.partial` when it is free. When something already sits there (a
    file a person put down, a leftover of a run that died mid-install, a
    folder), it is never opened for writing: `wb` would truncate it, and a
    file photoflow did not just write is not photoflow's to destroy. The
    stream goes to `<name>.2.partial`, `<name>.3.partial`, the first free
    one, and whatever was there stays exactly as found for `photoflow
    verify` to report as unrecorded. The partial this stage writes is
    renamed into place or deleted, so it never survives the stage; only
    what was already there (a dead run's leftover included) is left for a
    person, and the next stage steps past it again.
    """
    candidate = destination.with_name(destination.name + ".partial")
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        counter += 1
        candidate = destination.with_name(f"{destination.name}.{counter}.partial")
    return candidate


def _distinct_destination(destination: Path, account: str, observation: AssetObservation) -> Path:
    """A second name for `destination` that only this source asset maps to.

    Used when the requested name is already owned by a different asset. The
    suffix is the first twelve hex digits of the sha256 of the account name
    and the full asset id, so it is stable across runs and cannot be shared
    by two assets whose ids agree on the fragment the caller used.
    """
    identity = hashlib.sha256(f"{account}\n{observation.asset_id}".encode()).hexdigest()[:12]
    return destination.with_name(f"{destination.stem}-{identity}{destination.suffix}")


def _hash_existing(path: Path) -> str | None:
    """The sha256 of a file already on disk, or None if it cannot be read.

    None is deliberately not a match: an unreadable destination is a file
    photoflow cannot vouch for, and the caller treats it the same as one whose
    bytes diverged rather than skipping past it.
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(_CHUNK_BYTES):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _request_code_delivery(service: Any) -> None:
    """Ask Apple to push a two-factor code to the account's trusted devices.

    Best effort by design, and never fatal. Upstream treats a failed trigger as
    non-fatal too, because a code may still arrive by another path (SMS, or a
    push Apple sent on its own), and refusing to prompt in that case would
    strand a human who is holding a valid code. A provider that predates the
    method is handled the same way: prompt anyway rather than fail the sign-in.
    """
    trigger = getattr(service, "trigger_push_notification", None)
    if trigger is None:
        return
    try:
        trigger()
    except Exception:
        # Swallowed, not logged: upstream raises this one with the triggering
        # response attached, and `reasons.py` exists because provider exception
        # text is not safe to carry. The human is about to be prompted either
        # way, so there is no decision this outcome changes.
        return


class MFARequired(Exception):
    """iCloud wants a two-factor code and no human was available to give one."""


class MFARejected(Exception):
    """iCloud rejected the two-factor code."""


class NoStoredPasswordAvailable(Exception):
    """The saved session expired and the caller had no password to renew it.

    The class name is the contract: `reasons._BY_TYPE_NAME` maps it to
    `AUTH_NO_PASSWORD`, a sign-in-needed outcome.
    """


class VendoredTreeMissing(RuntimeError):
    """The vendored closure is absent or incomplete.

    Raised rather than papered over: without `{pyicloud_ipd, foundation,
    icloudpd}` on the path there is no provider, and pretending otherwise
    would produce a run that enumerated nothing and exited 0.
    """


class VendoredDependencyMissing(RuntimeError):
    """A dependency needed to import the vendored closure is not installed."""


def _accepts_rejected(prompt: Callable[..., str | None]) -> bool:
    """True for a prompt that can be told its last answer was refused."""
    try:
        return "rejected" in inspect.signature(prompt).parameters
    except (TypeError, ValueError):
        return False


def open_upstream_source(
    *,
    apple_id: str,
    session_dir: Path,
    password_provider: Callable[[], str | None],
    code_prompt: Callable[[], str | None] | None,
) -> AssetSource:
    """Authenticate against iCloud and return a fresh full-library source.

    This function, and only this function, touches the vendored tree.
    """
    upstream = _import_upstream()

    # Upstream v1.34.0 raises PyiCloudFailedLoginException when the saved
    # session is no longer valid and the provider has no password to give
    # (v1.32.3 returned quietly and failed later on a bare KeyError). That is
    # "a person has to sign in", not "Apple refused a password", so a provider
    # that came back empty is reported under its own reason.
    password_withheld = False

    def tracked_password_provider() -> str | None:
        nonlocal password_withheld
        password = password_provider()
        password_withheld = not password
        return password

    try:
        service = upstream.PyiCloudService(
            "com",
            apple_id,
            tracked_password_provider,
            cookie_directory=str(session_dir),
        )
    except Exception as exc:
        if password_withheld and type(exc).__name__ == "PyiCloudFailedLoginException":
            raise NoStoredPasswordAvailable(
                "the saved session is not valid and no password was supplied"
            ) from exc
        raise

    # Upstream exposes both the modern (2fa) and legacy (2sa) challenges.
    # Either one means a human has to act; neither is ever satisfied from
    # config, a file, or an environment variable.
    if service.requires_2fa or service.requires_2sa:
        if code_prompt is None:
            raise MFARequired
        # Ask Apple to *deliver* a code before asking a human to type one.
        # Apple's 2026 flow does not necessarily push a code on sign-in alone;
        # it wants a PUT to /verify/trusteddevice/securitycode first, which is
        # what upstream's own flow does before it prompts
        # (`request_2fa` in icloudpd/authentication.py). Without this, the prompt asks
        # for a code that was never sent.
        #
        # This requests delivery. It does not obtain, read, guess, or store the
        # code. The code still comes from the user's physical device, typed at a
        # terminal, and nothing here shortens that step. Making the human step
        # possible is the opposite of automating it away.
        _request_code_delivery(service)
        retries = _accepts_rejected(code_prompt)
        for attempt in range(1, 4 if retries else 2):
            code = code_prompt(rejected=True) if attempt > 1 else code_prompt()
            if code is None:
                raise MFARequired
            code = code.strip()
            if service.validate_2fa_code(code):
                service.trust_session()
                break
        else:
            if retries:
                raise MFARejected("Apple stopped accepting codes for now; try again in a few minutes")
            raise MFARequired

    return _UpstreamSource(service)


#: The readiness states a record can show and the one failure of the check itself. Anything else is `other`.
_ANSWER_STATES = frozenset({"FINISHED", "RUNNING", "FAILED", "REQUEST_FAILED"})


def _answer_kind(state: str, kind: object) -> str | None:
    """A readiness answer's fixed kind: the missing-index failure, an allowlisted exception class, or nothing."""
    if kind == "failed_missing_index":
        return "failed_missing_index"
    if state == "REQUEST_FAILED":
        return kind if isinstance(kind, str) and kind in EXCEPTION_FAMILY_ALLOWLIST else "other"
    return None


def _token_digest(response: Any) -> str | None:
    """A short digest of the sync token in one query response, or None. Never raises."""
    try:
        token = response.json().get("syncToken")
    except Exception:  # noqa: BLE001 - recording must never end the listing
        return None
    if not isinstance(token, str) or not token:
        return None
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()[:16]


class _UpstreamSource:
    """Adapts upstream's photos service to `AssetSource`.

    A *fresh* `photos.all` album is built per enumeration. Upstream's `.all`
    property constructs a new `PhotoAlbum` on every access with its rank
    offset back at zero (`PhotoAlbum.__init__` sets `offset = 0`, `PhotoLibrary.all`), which is
    exactly the fresh full iterator the documented contract requires. Nothing here caches
    an album between runs, and nothing resumes a previous walk.
    """

    #: This source tracks page arrival, so a run in which the page clock
    #: never gets set is a degradation worth recording rather than the
    #: ordinary no-paging case.
    tracks_page_arrival = True

    def __init__(self, service: Any) -> None:
        self._service = service
        self._timing_sink = None
        self._last_fetch_diagnostics = None
        self.stale_rscd_401_present = (
            getattr(self._service, "session_data", {}).get("apple_rscd") == "401"
        )
        #: Set by `_stamp_page_arrivals`' wrapper around the album's
        #: `photos_request`, the moment each CloudKit page's HTTP response
        #: returns, before any asset of that page is yielded. Vendored
        #: `PhotoAlbum.photos` fetches and
        #: parses one whole page per round trip, `page_size` records at a
        #: time (default 100, `PhotoAlbum.__init__`), so every signed URL
        #: in a page is minted in that one response, not one at a time as the
        #: generator hands each asset onward. This is the true mint moment
        #: for the whole page, not just its first asset the documented contract.
        self._page_arrival_ns: int | None = None
        #: Why the page clock is not running, when it is not. `None` means
        #: page tracking is live. Read by `ICloudAdapter._mint_ns_for` so a
        #: fallback to the per-selection stamp is recorded, not silent.
        self.page_clock_unavailable_cause: str | None = None
        #: asset id -> its rank in the walk (CloudKit's `startRank`), captured
        #: as each record is yielded. `refresh_record` uses it to re-issue the
        #: exact same paged query at that one rank, rather than a new,
        #: unexercised CloudKit request shape.
        self._record_offsets: dict[str, int] = {}
        #: What the listing saw, for the audit log and the help report (recording only,
        #: nothing here changes how a walk ends). See `listing_facts`.
        self._album: Any = None
        self.current_request = ""
        self._pages = 0
        self._skipped_same_master = 0
        self._server_count: int | None = None
        self._server_count_error: str | None = None
        #: Where the walk is, for the position record (recording only): the
        #: asset id, its rank (CloudKit's `startRank`) and its asset record's
        #: id, for the record most recently handed on; and the first and last
        #: rank handed on. See `listing_positions`.
        self.last_position: tuple[str, int, str | None] | None = None
        self._first_rank: int | None = None
        self._last_rank: int | None = None
        #: The first page's sync token, and the newest page's response (its
        #: token is read once, when asked). Only a digest ever leaves this class.
        self._token_first: str | None = None
        self._last_response: Any = None

    #: Set by `ICloudAdapter.enumerate_period` before the walk. Upstream builds the
    #: Photos service (and runs iCloud's indexing check) the first time it is
    #: touched, which is the first line of `iter_records`, so the option is read
    #: from here at that moment and a source nobody opted in stays strict.
    accept_partial_listing = False

    @property
    def listing_may_be_partial(self) -> bool:
        """True when the walk went ahead past a readiness check that never passed."""
        library = getattr(self._service, "_photos", None)
        return bool(
            getattr(library, "indexing_state_ignored", False)
            or getattr(library, "indexing_check_failed_on_missing_index", False)
        )

    @property
    def indexing_note(self) -> str:
        """Which answer iCloud kept giving: `running` or `failed_missing_index`. Fixed words only."""
        library = getattr(self._service, "_photos", None)
        if getattr(library, "indexing_check_failed_on_missing_index", False):
            return "failed_missing_index"
        return "running" if getattr(library, "indexing_state_ignored", False) else ""

    def _emit_timing(self, event: str, fields: Mapping[str, object]) -> None:
        if self._timing_sink is not None:
            self._timing_sink(event, dict(fields))

    def _record_indexing_answers(self, answers: Any) -> None:
        """One audit record per answer iCloud gave to the readiness question, not only the verdict."""
        for answer in answers or ():
            if isinstance(answer, Mapping):
                state = answer.get("state")
                state = state if state in _ANSWER_STATES else "other"
                self._emit_timing("provider.indexing_answer", {
                    "attempt": answer.get("attempt"),
                    "state": state,
                    "kind": _answer_kind(state, answer.get("kind")),
                    "at": answer.get("at"),
                })

    def _record_server_count(self, album: Any) -> None:
        """Ask iCloud how many items the library holds, once, before the walk. A failure is recorded, never raised."""
        self.current_request = "count"
        fields: dict[str, object] = {"count_kind": str(getattr(album, "obj_type", "") or "unknown")[:80]}
        try:
            self._server_count = int(len(album))
        except Exception as exc:  # noqa: BLE001 - recording must never end the listing
            self._server_count_error = exception_family(exc)
            fields.update(ok=False, error_family=self._server_count_error,
                          http_status=_safe_http_status(getattr(getattr(exc, "response", None), "status_code", None)))
        else:
            fields.update(ok=True, server_count=self._server_count)
        self._emit_timing("provider.library_count", fields)

    def listing_facts(self) -> dict[str, object]:
        """What the listing read and skipped, next to iCloud's own total. Fixed words and numbers only."""
        album = self._album
        walked = getattr(album, "offset", None)
        missing = getattr(album, "skipped_missing_master", 0)
        facts: dict[str, object] = {
            "server_count": self._server_count,
            "server_count_asked": self._album is not None,
            "walked": walked if isinstance(walked, int) else None,
            "skipped_same_master": self._skipped_same_master,
            "skipped_master_missing": missing if isinstance(missing, int) else 0,
            "pages": self._pages,
            "last_request": self.current_request or None,
            "first_rank": self._first_rank,
            "last_rank": self._last_rank,
        }
        if self._server_count_error is not None:
            facts["server_count_error_family"] = self._server_count_error
        return facts

    def iter_records(self) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        if self.accept_partial_listing:
            self._service.ignore_indexing_state = True
        self.current_request = "readiness_check"
        try:
            album = self._service.photos.all
        except Exception as exc:
            self._record_indexing_answers(getattr(exc, "indexing_answers", None))
            raise
        self._album = album
        self._record_indexing_answers(
            getattr(getattr(self._service, "_photos", None), "indexing_answers", None)
        )
        self._record_server_count(album)
        self.current_request = "page"
        self._stamp_page_arrivals(album)
        # Upstream yields one `PhotoAsset` per CPLAsset since v1.34.0, so two
        # assets that share one master (Photos' "Duplicate" copies the asset,
        # not the original file) arrive as two records with the same
        # `asset.id`, which is the master's recordName. photoflow identifies a
        # download by that id and stages one file per id, so only the first of
        # a group is yielded, which is what one-record-per-master upstream
        # produced before.
        seen_masters: set[str] = set()
        offset = 0
        for asset in album:
            # The album's own rank counter is exact at this point (upstream
            # advances it after the consumer resumes, and also for an asset it
            # skipped for want of a master record); a local count of yielded
            # records would drift past such a skip.
            rank = getattr(album, "offset", None)
            rank = rank if isinstance(rank, int) else offset
            offset += 1
            if asset.id in seen_masters:
                self._skipped_same_master += 1
                continue
            seen_masters.add(asset.id)
            self._record_offsets[asset.id] = rank
            record_id = asset._asset_record.get("recordName")
            self.last_position = (asset.id, rank, record_id if isinstance(record_id, str) else None)
            self._first_rank = rank if self._first_rank is None else self._first_rank
            self._last_rank = rank
            yield asset._master_record, asset._asset_record

    def _stamp_page_arrivals(self, album: Any, *, refresh: bool = False) -> None:
        """Stamp the page clock when each CloudKit response actually lands.

        Wraps the album's own public `photos_request`
        (`PhotoAlbum.photos_request`, vendored and untouched) rather than
        inferring page boundaries from photoflow's yield counter. A response
        carrying fewer master records than `page_size` would desynchronize
        such a counter permanently, from then on stamping every later page
        one asset late; an observed response boundary cannot drift.
        """
        request = getattr(album, "photos_request", None)
        if request is None:
            self.page_clock_unavailable_cause = "no_photos_request"
            return

        def stamped(*args: Any, **kwargs: Any) -> Any:
            started = time.monotonic_ns()
            if not refresh:
                self.current_request = "page"
            try:
                response = request(*args, **kwargs)
                if not refresh:
                    self._page_arrival_ns = time.monotonic_ns()
                    self._pages += 1
                    if self._pages == 1:
                        self._token_first = _token_digest(response)
                    self._last_response = response
                return response
            finally:
                if self._timing_sink is not None:
                    self._timing_sink("provider.page", {
                        "page_request_ms": (time.monotonic_ns() - started) / 1_000_000,
                        "request_kind": "refresh" if refresh else "enumeration",
                    })

        try:
            album.photos_request = stamped
        except (AttributeError, TypeError):
            self.page_clock_unavailable_cause = "photos_request_not_assignable"
            return
        self.page_clock_unavailable_cause = None

    def last_page_arrival_ns(self) -> int | None:
        return self._page_arrival_ns

    def sync_token_digests(self) -> tuple[str | None, str | None]:
        """A digest of the library's sync token as the first page and the newest page showed it, or None where one did not.

        Only the digests leave this class, and only to be compared with each
        other: the token itself is never kept, logged or reported.
        """
        return self._token_first, _token_digest(self._last_response)

    def refresh_record(
        self, asset_id: str
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
        """Re-fetch one asset's record, for a fresh signed URL.

        No new CloudKit request shape: `PhotoAlbum`'s own paged query
        (`photos_request`/`_list_query_gen`, unchanged, vendored) is already
        anchored on `offset` (CloudKit's `startRank`). Setting a fresh
        album's offset to this asset's remembered rank and taking its first
        result re-issues the exact query the ordinary walk already relies on,
        with no vendored code touched. It is not cheaper than a page: the
        query's `resultsLimit` is `page_size * 2`
        (`PhotoAlbum._list_query_gen`), so a refresh costs a whole page fetched
        and parsed, of which only the record at this rank is used. An
        expired link therefore adds one extra page query inside the walk.
        If the record at that rank is no longer this asset
        (something in the library changed since the walk observed it), this
        refuses rather than trusting the wrong asset's URL.
        """
        offset = self._record_offsets.get(asset_id)
        if offset is None:
            return None
        album = self._service.photos.all
        album.offset = offset
        self._stamp_page_arrivals(album, refresh=True)
        first = next(iter(album), None)
        if first is None or first.id != asset_id:
            return None
        # The page clock is deliberately left alone here: this fetch minted
        # one record's URL, not the whole page the suspended walk is still
        # part way through. `_refresh_observation` stamps the refreshed
        # asset's own mint time, so the rest of that page keeps the real
        # arrival time its URLs were actually minted at.
        return first._master_record, first._asset_record

    def set_timing_sink(self, sink) -> None:
        self._timing_sink = sink

    def transfer_source(self):
        """Owner-only snapshot, never share pyicloud's mutable session."""
        return _TransferSource(self._service)

    def prepare_transfer(self, transport) -> None:
        """Refresh an idle lane's cookies/settings while reusing its HTTP pool."""
        transport.reset(self._service)

    def accept_transfer(self, transport) -> None:
        """Apply only response deltas on the owner, not a stale cookie snapshot."""
        for cookie in transport.response_cookies:
            self._service.session.cookies.set_cookie(copy.copy(cookie))
        self._service.session_data.update(transport.response_session_data)
        if transport.response_cookies:
            self._service.session.cookies.save(ignore_discard=True, ignore_expires=True)
        if transport.response_session_data:
            with open(self._service.session_path, "w", encoding="utf-8") as handle:
                json.dump(self._service.session_data, handle)

    def fetch(self, url: str) -> Iterator[bytes]:
        from photoflow.icloud.diagnostics import FetchDiagnostics

        session_data = self._service.session_data
        stale_rscd_401_cleared = session_data.get("apple_rscd") == "401"
        if stale_rscd_401_cleared:
            del session_data["apple_rscd"]

        self._last_fetch_diagnostics = FetchDiagnostics(
            stale_rscd_401_cleared=stale_rscd_401_cleared
        )
        captured_content_class: ContentClass | None = None
        captured_http_status: int | None = None
        response_captured = False
        captured_response = None

        def capture_response(response: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal captured_content_class, captured_http_status, response_captured, captured_response
            captured_content_class = classify_content_type(
                response.headers.get("Content-Type")
            )
            captured_http_status = _safe_http_status(response.status_code)
            response_captured = True
            captured_response = response
            return response

        try:
            try:
                response = self._service.session.get(
                    url, stream=True, hooks={"response": capture_response}
                )
            except BaseException:
                if captured_response is not None:
                    close = getattr(captured_response, "close", None)
                    if close is not None:
                        try:
                            close()
                        except Exception:
                            # Cleanup must not mask the provider failure.
                            pass
                if response_captured:
                    rscd_present = session_data.get("apple_rscd") is not None
                    self._last_fetch_diagnostics = FetchDiagnostics(
                        stale_rscd_401_cleared=stale_rscd_401_cleared,
                        rscd_present_after_request=rscd_present,
                        http_status=None if rscd_present else captured_http_status,
                        content_class=captured_content_class,
                    )
                raise

            rscd_present = session_data.get("apple_rscd") is not None
            self._last_fetch_diagnostics = FetchDiagnostics(
                stale_rscd_401_cleared=stale_rscd_401_cleared,
                rscd_present_after_request=rscd_present,
                http_status=(
                    None
                    if rscd_present
                    else _safe_http_status(response.status_code)
                    if not response.ok
                    else None
                ),
                content_class=captured_content_class,
            )
            try:
                response.raise_for_status()
            except BaseException:
                response.close()
                raise
            return _ClosingChunks(response)
        finally:
            if stale_rscd_401_cleared and "apple_rscd" not in session_data:
                session_data["apple_rscd"] = "401"
                try:
                    with open(
                        self._service.session_path, "w", encoding="utf-8"
                    ) as outfile:
                        json.dump(session_data, outfile)
                except Exception:
                    # Diagnostics must never replace the request's outcome.
                    # The in-memory value is restored even if persistence fails.
                    pass

    def last_fetch_diagnostics(self) -> Any:
        return self._last_fetch_diagnostics


class _ClosingChunks:
    """Close a response even if cancellation precedes the first iterator next."""

    def __init__(self, response):
        self.response = response
        self.chunks = iter(response.iter_content(chunk_size=_CHUNK_BYTES))

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self.chunks)
        except BaseException:
            self.close()
            raise

    def close(self):
        close = getattr(self.response, "close", None)
        if close is not None:
            close()


class _TransferSource:
    """Private requests transport with the vendored CDN response policy.

    The owner copies request settings and domain/path scoped cookies explicitly.
    Response state is returned as deltas for the owner to persist. No worker
    references the authenticated service, its cookie file or its page clocks.
    """

    def __init__(self, service):
        import requests

        self.client = requests.Session()
        self.reset(service)

    def reset(self, service):
        # Called only on the owner after the preceding response is closed.
        self.client.cookies.clear()
        for name in ("headers", "params", "auth", "proxies", "verify", "cert",
                     "trust_env", "max_redirects"):
            setattr(self.client, name, copy.deepcopy(getattr(service.session, name)))
        for cookie in service.session.cookies:
            self.client.cookies.set_cookie(copy.copy(cookie))
        self.timeout = service.http_timeout
        self.session_data = dict(service.session_data)
        self.stale = self.session_data.pop("apple_rscd", None) == "401"
        if not self.stale and "apple_rscd" in service.session_data:
            self.session_data["apple_rscd"] = service.session_data["apple_rscd"]
        self.requires_2sa = service.requires_2sa
        self.response_cookies = []
        self.response_session_data = {}
        self._last_fetch_diagnostics = None

    def fetch(self, url):
        from photoflow.icloud.diagnostics import FetchDiagnostics
        from pyicloud_ipd.session import HEADER_DATA
        from pyicloud_ipd.utils import handle_connection_error, throw_on_503

        response = None
        def capture(current, *args, **kwargs):
            # Called for redirects as well, before requests follows them.
            nonlocal response
            response = current
            self.response_cookies.extend(copy.copy(c) for c in current.cookies)
            return current

        self._last_fetch_diagnostics = FetchDiagnostics(stale_rscd_401_cleared=self.stale)
        try:
            response = handle_connection_error(self.client.get)(
                url, stream=True, timeout=self.timeout, hooks={"response": capture},
            )
            if response.status_code != 503:
                for header, key in HEADER_DATA.items():
                    if response.headers.get(header):
                        self.response_session_data[key] = response.headers[header]
            self.session_data.update(self.response_session_data)
            rscd_present = self.session_data.get("apple_rscd") is not None
            self._last_fetch_diagnostics = FetchDiagnostics(
                stale_rscd_401_cleared=self.stale,
                rscd_present_after_request=rscd_present,
                http_status=None if rscd_present or response.ok else _safe_http_status(response.status_code),
                content_class=classify_content_type(response.headers.get("Content-Type")),
            )
            throw_on_503(response)
            self._validate(response)
            response.raise_for_status()
            return _ClosingChunks(response)
        except BaseException:
            if response is not None:
                rscd_present = self.session_data.get("apple_rscd") is not None
                self._last_fetch_diagnostics = FetchDiagnostics(
                    stale_rscd_401_cleared=self.stale,
                    rscd_present_after_request=rscd_present,
                    http_status=None if rscd_present else _safe_http_status(response.status_code),
                    content_class=classify_content_type(response.headers.get("Content-Type")),
                )
                response.close()
            raise

    def _validate(self, response):
        # Match PyiCloudSession.request's response policy without its logging,
        # auth mutations or persistence. Error bodies never enter the audit.
        content_type = response.headers.get("Content-Type", "").split(";")[0]
        is_json = content_type in ("application/json", "text/json")
        if not response.ok and (not is_json or response.status_code in (421, 450, 500)):
            self._raise_error(str(response.status_code), response.reason)
        if not is_json:
            if self.session_data.get("apple_rscd") == "401":
                self._raise_error("401", "Invalid username/password combination.")
            return
        try:
            data = response.json() if response.status_code != 204 else {}
        except ValueError:
            return
        if isinstance(data, dict):
            if data.get("hasError"):
                errors = data.get("service_errors")
                error = errors[0] if errors else {}
                self._raise_error(error.get("code") or "Unknown", error.get("message") or "Unknown")
            elif not data.get("success"):
                reason = data.get("errorMessage") or data.get("reason") or data.get("errorReason")
                reason = reason or (data.get("error") if isinstance(data.get("error"), str) else None)
                if not reason and data.get("error"):
                    reason = "Unknown reason"
                code = data.get("errorCode") or data.get("serverErrorCode") or data.get("error")
                if reason:
                    self._raise_error(code or "Unknown", reason)

    def _raise_error(self, code, reason):
        from pyicloud_ipd.exceptions import (
            PyiCloud2SARequiredException, PyiCloudAPIResponseException,
            PyiCloudServiceNotActivatedException,
        )
        if self.requires_2sa and reason == "Missing X-APPLE-WEBAUTH-TOKEN cookie":
            raise PyiCloud2SARequiredException("transfer")
        if code in ("ZONE_NOT_FOUND", "AUTHENTICATION_FAILED"):
            raise PyiCloudServiceNotActivatedException("transfer rejected", code)
        raise PyiCloudAPIResponseException("transfer rejected", code)

    def last_fetch_diagnostics(self):
        return self._last_fetch_diagnostics

    def close(self):
        self.client.close()


def _safe_http_status(raw: object) -> int | None:
    """Return a log-safe HTTP status without propagating conversion errors."""
    try:
        status = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return status if 100 <= status <= 599 else None


def _import_upstream() -> Any:
    """Import the vendored `pyicloud_ipd.base` module.

    the documented contract vendors the import closure as unchanged **top-level**
    packages: `pyicloud_ipd` imports `foundation` and `icloudpd` absolutely,
    and re-homing the tree under `photoflow.vendor.*` would not rewrite those
    imports. So the tree is imported by its own names, with `third_party/`
    placed on the path here if it is not already (pytest adds it from the
    project configuration; an application process does not).
    """
    vendor_root = _vendor_root()
    missing_packages = [
        package
        for package in vendored_packages()
        if vendor_root is None or not (vendor_root / package).is_dir()
    ]
    if missing_packages:
        raise VendoredTreeMissing(
            "the vendored tree is absent or incomplete. Expected "
            "third_party/{pyicloud_ipd,foundation,icloudpd} at the pinned ref "
            "47039b6ec264f03ec55083eb8d8d6063a1d8f4fa; missing: "
            + ", ".join(missing_packages)
        )

    if str(vendor_root) not in sys.path:
        sys.path.insert(0, str(vendor_root))
    try:
        import pyicloud_ipd.base as upstream_base  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split(".")[0] in vendored_packages():
            raise VendoredTreeMissing(
                f"the vendored tree is incomplete: import requires {exc.name!r}. "
                "Restore third_party from the pinned ref "
                "47039b6ec264f03ec55083eb8d8d6063a1d8f4fa."
            ) from exc
        raise VendoredDependencyMissing(
            f"the vendored tree is present, but dependency {exc.name!r} is not "
            "installed. Install the project dependencies with "
            "`python -m pip install -e '.[dev]'`."
        ) from exc
    return upstream_base


def _vendor_root() -> Path | None:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "third_party"
        if candidate.is_dir():
            return candidate
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "third_party"
        if candidate.is_dir():
            return candidate
    return None


def vendored_packages() -> Sequence[str]:
    """The closure the documented contract fixed, for the seam test and for diagnostics."""
    return ("pyicloud_ipd", "foundation", "icloudpd")
