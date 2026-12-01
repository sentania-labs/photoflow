'Sanitized, closed reason codes.'

from __future__ import annotations

import builtins
from enum import StrEnum

__all__ = [
    "EXCEPTION_FAMILY_ALLOWLIST",
    "LINK_EXPIRED_HTTP_STATUS",
    "ContentClass",
    "FailureStage",
    "SIGN_IN_REASONS",
    "Reason",
    "VerifyClass",
    "classify_content_type",
    "exception_family",
    "message_for",
    "refusal_kind",
    "reason_for_exception",
    "refine_reason",
]


class Reason(StrEnum):
    """The complete photoflow reason vocabulary for Phase 1a."""

    # Authentication.
    AUTH_OK = "auth_ok"
    AUTH_MFA_REQUIRED = "auth_mfa_required"
    AUTH_MFA_REJECTED = "auth_mfa_rejected"
    AUTH_FAILED = "auth_failed"
    AUTH_NO_PASSWORD = "auth_no_password"

    # Provider-level failures during enumeration or download.
    PROVIDER_THROTTLED = "provider_throttled"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_NOT_ACTIVATED = "provider_not_activated"
    PROVIDER_CONNECTION_ERROR = "provider_connection_error"
    PROVIDER_RESPONSE_INVALID = "provider_response_invalid"
    PROVIDER_UNEXPECTED_ERROR = "provider_unexpected_error"
    #: iCloud's own readiness check kept saying the library was still indexing
    #: (or its index was missing). The walk went ahead anyway and may not have
    #: listed everything, so it claims nothing about the period.
    PROVIDER_PARTIAL_LISTING = "provider_partial_listing"
    #: HTTP 410 on a download fetch: the signed URL itself expired before
    #: photoflow used it. Distinct from `PROVIDER_RESPONSE_INVALID` because a
    #: 410 is a perfectly readable response, not one photoflow failed to
    #: parse; see `refine_reason`.
    PROVIDER_LINK_EXPIRED = "provider_link_expired"

    #: Traversal was not monotonic in `assetDate`. the documented contract requires a
    #: runtime date-monotonicity assertion and rules that a violated assertion
    #: makes the run incomplete rather than falling back silently.
    ORDER_VIOLATION = "order_violation"

    # Per-asset selection outcomes.
    SELECTED = "selected"
    OUT_OF_PERIOD = "out_of_period"
    UNDATED = "undated"
    LIMIT_REACHED = "limit_reached"

    # Per-asset skip and failure outcomes.
    ALREADY_RECORDED = "already_recorded"
    DESTINATION_COLLISION = "destination_collision"
    DESTINATION_MODIFIED = "destination_modified"
    NO_ORIGINAL_VERSION = "no_original_version"
    PROJECTION_FAILED = "projection_failed"
    DOWNLOAD_FAILED = "download_failed"
    CANCELLED = "cancelled"
    SIZE_MISMATCH = "size_mismatch"

    # Verify outcomes (roadmap slice 3). The class of a verified item is a
    # `VerifyClass`; the reason says why it landed in that class, which is
    # where two classes with one reason each would have hidden a distinction
    # (a modified file is one whose bytes diverged, or one photoflow could
    # not read at all).
    HASH_MATCH = "hash_match"
    FILE_MISSING = "file_missing"
    HASH_MISMATCH = "hash_mismatch"
    FILE_UNREADABLE = "file_unreadable"
    NO_CATALOG_ROW = "no_catalog_row"
    FOLDER_UNREADABLE = "folder_unreadable"

    # Repair outcomes. `REPAIRED` is confirmed by re-hashing the re-staged
    # file, never inferred from the download outcome alone.
    REPAIRED = "repaired"
    QUARANTINED = "quarantined"
    QUARANTINE_FAILED = "quarantine_failed"
    SOURCE_NOT_IN_INVENTORY = "source_not_in_inventory"
    SOURCE_NOT_OBSERVED = "source_not_observed"

    # Anything photoflow itself got wrong.
    INTERNAL_ERROR = "internal_error"


#: The authentication outcomes that mean "a person has to sign in": iCloud
#: wants a two-factor code, the code or the password was refused, or the saved
#: session has expired and there is no password in the environment to renew it
#: with. A download run records one of these as `needs_sign_in`, a coverage
#: hash run does the same, and coverage says "sign in needed" only for these.
#: A provider fault is not one: signing in does not clear it.
SIGN_IN_REASONS: frozenset[Reason] = frozenset(
    {
        Reason.AUTH_MFA_REQUIRED,
        Reason.AUTH_NO_PASSWORD,
        Reason.AUTH_MFA_REJECTED,
        Reason.AUTH_FAILED,
    }
)

_MESSAGES: dict[Reason, str] = {
    Reason.AUTH_OK: "Session is valid.",
    # Both routes, because this one string is read from three surfaces and
    # only one of them has a terminal: the console CLI, the Accounts tab, and
    # the audit records a windowed `PhotoFlow.exe` writes. Naming only the
    # terminal sent the exe's operator to a console that build does not have.
    Reason.AUTH_MFA_REQUIRED: (
        "iCloud requires a two-factor code. Sign in to this account in the "
        "PhotoFlow window, or run photoflow auth for this account from a "
        "terminal, with the Apple device to hand."
    ),
    Reason.AUTH_MFA_REJECTED: "iCloud rejected the two-factor code.",
    Reason.AUTH_FAILED: "iCloud rejected the sign-in.",
    Reason.AUTH_NO_PASSWORD: "No password was supplied for this account.",
    Reason.PROVIDER_THROTTLED: "iCloud is temporarily refusing requests (throttled).",
    Reason.PROVIDER_UNAVAILABLE: "iCloud is unavailable.",
    Reason.PROVIDER_NOT_ACTIVATED: (
        "iCloud refused to list the photo library just now. It reported the library as not ready, "
        "or would not answer the request for it."
    ),
    Reason.PROVIDER_CONNECTION_ERROR: "Could not reach iCloud.",
    Reason.PROVIDER_RESPONSE_INVALID: "iCloud returned a response photoflow could not read.",
    Reason.PROVIDER_UNEXPECTED_ERROR: "iCloud returned an unexpected error.",
    Reason.PROVIDER_PARTIAL_LISTING: (
        "iCloud would only give a partial list of the photo library. "
        "photoflow got what it could and will check this period again."
    ),
    Reason.PROVIDER_LINK_EXPIRED: (
        "The download link iCloud issued for this asset had already expired "
        "by the time photoflow used it. Re-run to get a fresh link."
    ),
    Reason.ORDER_VIOLATION: (
        "iCloud returned assets out of asset-date order, so photoflow cannot vouch "
        "that this period was fully covered. Nothing was lost; re-run to retry."
    ),
    Reason.SELECTED: "Selected for download.",
    Reason.OUT_OF_PERIOD: "Outside the selected period.",
    Reason.UNDATED: "iCloud reported no usable asset date.",
    Reason.LIMIT_REACHED: "The download limit for this run was already reached.",
    Reason.ALREADY_RECORDED: "Already downloaded and hash-verified by an earlier run.",
    Reason.DESTINATION_COLLISION: (
        "A file already occupies the destination path with no verified hash on record. "
        "Nothing was written or deleted."
    ),
    Reason.DESTINATION_MODIFIED: (
        "The file at the destination path no longer matches the hash recorded for it, "
        "or could not be read to check. It was left exactly as found; re-download it "
        "to a clean staging path once you have decided which copy is authoritative."
    ),
    Reason.NO_ORIGINAL_VERSION: "iCloud reported no original version for this asset.",
    Reason.PROJECTION_FAILED: "iCloud's record for this asset was missing fields photoflow needs.",
    Reason.DOWNLOAD_FAILED: "The download did not complete.",
    Reason.CANCELLED: "The download was cancelled by a stop request and will resume on the next run.",
    Reason.SIZE_MISMATCH: "The downloaded bytes did not match the size iCloud reported.",
    Reason.HASH_MATCH: "The file on disk hashes to what the catalog recorded for it.",
    Reason.FILE_MISSING: "The catalog records a file at this path and nothing is there.",
    Reason.HASH_MISMATCH: (
        "The file on disk no longer hashes to what the catalog recorded for it."
    ),
    Reason.FILE_UNREADABLE: "The file at this path could not be read to check its hash.",
    Reason.NO_CATALOG_ROW: (
        "A file sits in the staging tree with no catalog row to vouch for it. "
        "It was left exactly as found."
    ),
    Reason.FOLDER_UNREADABLE: (
        "A folder inside the staging tree could not be listed, so the files under "
        "it were not inspected for catalog rows. The run is incomplete until it can be."
    ),
    Reason.REPAIRED: "Re-staged from iCloud and re-hashed against the catalog.",
    Reason.QUARANTINED: (
        "The modified copy was moved aside, under its original name, into the "
        "quarantine folder inside the staging root before a fresh copy was staged."
    ),
    Reason.QUARANTINE_FAILED: (
        "The modified copy could not be moved aside into quarantine (the copy, its "
        "hash check, or the delete of the original failed). Nothing was re-staged "
        "for it; re-run to retry once the file is free."
    ),
    Reason.SOURCE_NOT_IN_INVENTORY: (
        "The source asset is not in the iCloud inventory, or a complete walk no "
        "longer showed it, so there is nothing to re-stage from. Nothing was changed."
    ),
    Reason.SOURCE_NOT_OBSERVED: (
        "The iCloud inventory lists the source asset but the repair walk did not "
        "reach it. Nothing was changed; re-run to retry."
    ),
    Reason.INTERNAL_ERROR: "photoflow hit an internal error.",
}

# Exception class name -> reason. Names are matched against the whole MRO, so
# a subclass upstream adds later still lands on its base's reason instead of
# falling through to PROVIDER_UNEXPECTED_ERROR. Names come from the pinned
# tree's exceptions.py at 47039b6ec264f03ec55083eb8d8d6063a1d8f4fa.
_BY_TYPE_NAME: dict[str, Reason] = {
    "PyiCloudFailedLoginException": Reason.AUTH_FAILED,
    "PyiCloudFailedMFAException": Reason.AUTH_MFA_REJECTED,
    "PyiCloud2SARequiredException": Reason.AUTH_MFA_REQUIRED,
    "PyiCloud2SARequiredError": Reason.AUTH_MFA_REQUIRED,
    "PyiCloudNoStoredPasswordAvailableException": Reason.AUTH_NO_PASSWORD,
    "NoStoredPasswordAvailable": Reason.AUTH_NO_PASSWORD,
    "PyiCloudServiceUnavailableException": Reason.PROVIDER_THROTTLED,
    "PyiCloudServiceNotActivatedException": Reason.PROVIDER_NOT_ACTIVATED,
    "PyiCloudServiceNotActivatedErrror": Reason.PROVIDER_NOT_ACTIVATED,
    "PyiCloudConnectionErrorException": Reason.PROVIDER_CONNECTION_ERROR,
    "PyiCloudConnectionException": Reason.PROVIDER_CONNECTION_ERROR,
    "ConnectionError": Reason.PROVIDER_CONNECTION_ERROR,
    "Timeout": Reason.PROVIDER_CONNECTION_ERROR,
    "TimeoutError": Reason.PROVIDER_CONNECTION_ERROR,
    "PyiCloudAPIResponseException": Reason.PROVIDER_RESPONSE_INVALID,
    "PyiCloudAPIResponseError": Reason.PROVIDER_RESPONSE_INVALID,
    "PyiCloudException": Reason.PROVIDER_UNEXPECTED_ERROR,
    # Record-shape failures. Apple moving a field, or upstream's unguarded
    # accesses (`PhotoAsset.added_date`) surfacing as a bare lookup error.
    "KeyError": Reason.PROVIDER_RESPONSE_INVALID,
    "IndexError": Reason.PROVIDER_RESPONSE_INVALID,
    "ValueError": Reason.PROVIDER_RESPONSE_INVALID,
    "TypeError": Reason.PROVIDER_RESPONSE_INVALID,
}

#: 503 is Apple's throttle signal. Upstream turns it into
#: PyiCloudServiceUnavailableException (`throw_on_503` in utils.py) and does not retry,
#: so a throttled enumeration raises out mid-iteration. review's risk 3,
#: restored as live by the documented contract, is that walking back to a past book year
#: makes this the expected failure rather than an exotic one.
THROTTLE_STATUS_CODES = frozenset({429, 503})


def message_for(reason: Reason) -> str:
    """The fixed, credential-free text for a reason code."""
    return _MESSAGES[reason]


def reason_for_exception(exc: BaseException) -> Reason:
    """Map a provider exception onto a photoflow reason code.

    The exception's own message is deliberately not consulted and not
    propagated. Upstream renders `PyiCloudFailedLoginException` with the
    triggering response attached (`pyicloud_ipd/base.py` raises it with two args),
    so its str() can carry response material. Nothing here reads it.
    """
    for cls in type(exc).__mro__:
        reason = _BY_TYPE_NAME.get(cls.__name__)
        if reason is not None:
            return reason
    return Reason.PROVIDER_UNEXPECTED_ERROR


#: Which refusal a `PROVIDER_NOT_ACTIVATED` exception was. Upstream raises the one
#: exception class for four different conditions and tells them apart only by
#: its `code`: none for iCloud's indexing check, the CloudKit error code for the
#: other two, the webservice key when the account lists no Photos service. The
#: result is one of these fixed words, never any of the exception's own text.
REFUSAL_KIND_INDEXING = "indexing_check"
REFUSAL_KIND_ZONE_NOT_FOUND = "zone_not_found"
REFUSAL_KIND_SIGN_IN_REFUSED = "sign_in_refused"
REFUSAL_KIND_NO_PHOTOS_SERVICE = "no_photos_service"
REFUSAL_KIND_OTHER = "other"


def refusal_kind(exc: BaseException) -> str | None:
    """Which kind of "not activated" refusal `exc` was, or None when it is not one."""
    if reason_for_exception(exc) is not Reason.PROVIDER_NOT_ACTIVATED:
        return None
    code = getattr(exc, "code", None)
    if code is None:
        return REFUSAL_KIND_INDEXING
    return {
        "ZONE_NOT_FOUND": REFUSAL_KIND_ZONE_NOT_FOUND,
        "AUTHENTICATION_FAILED": REFUSAL_KIND_SIGN_IN_REFUSED,
        "ckdatabasews": REFUSAL_KIND_NO_PHOTOS_SERVICE,
    }.get(code, REFUSAL_KIND_OTHER) if isinstance(code, str) else REFUSAL_KIND_OTHER


#: Apple's signal that a signed download URL is gone, not merely unreadable.
LINK_EXPIRED_HTTP_STATUS = 410


def refine_reason(reason: Reason, http_status: int | None) -> Reason:
    """Reclassify a type-based reason using the HTTP status the fetch saw.

    `reason_for_exception` is deliberately type-only (see the module
    docstring): it has no way to tell an unparseable response apart from a
    perfectly readable one that just says "gone". `PyiCloudAPIResponseException`
    covers both, so both land on `PROVIDER_RESPONSE_INVALID` from the type
    mapping alone. This is the one place that distinction gets made, using a
    value (`http_status`) the fetch seam already captures and sanitizes, never
    the exception's own message.
    """
    if reason is Reason.PROVIDER_RESPONSE_INVALID and http_status == LINK_EXPIRED_HTTP_STATUS:
        return Reason.PROVIDER_LINK_EXPIRED
    return reason


# ----------------------------------------------------------------------
# Diagnosability vocabularies the documented contract, D3)
# ----------------------------------------------------------------------


class FailureStage(StrEnum):
    """Where in photoflow's own control flow a download attempt died.

    Chosen by photoflow, derived from no provider value at all, which is what
    makes it the strongest of the fields the documented contract added. Before it, a
    single `try` in `_stage` spanned the partial-file open, the request, the
    streaming read, the local write, and the hash, so a full disk and a dead
    CDN produced the same audit record.

    The set is exactly six members and closing it is deliberate: a stage that
    is not one of these is a stage photoflow does not have.
    """

    #: Opening the `.partial` sibling for writing. Local, always.
    PARTIAL_OPEN = "partial_open"
    #: Issuing the fetch, up to and including the first chunk. A source whose
    #: `fetch` is a generator does no work until the first `next`, so the
    #: first chunk belongs to the request rather than to the stream.
    PROVIDER_REQUEST = "provider_request"
    #: Reading any chunk after the first. Bytes were already flowing.
    PROVIDER_STREAM = "provider_stream"
    #: Writing a chunk that was already received. Local, always.
    LOCAL_WRITE = "local_write"
    #: The post-transfer size check. Local, and about content rather than
    #: transport: the bytes arrived, and they were not the bytes promised.
    CONTENT_VERIFY = "content_verify"
    #: Writing the catalog row for verified bytes, before they are installed.
    #: Local, always: the bytes are intact in the partial, and the catalog
    #: refused to own the destination path for them.
    CATALOG_RECORD = "catalog_record"


class VerifyClass(StrEnum):
    """What `photoflow verify` found at one path (roadmap slice 3).

    Four members, closed. `ok`, `missing` and `modified` are the three
    states a catalog row's file can be in; `unrecorded` is a file in the
    staging tree that no row describes. Every item a verify walks gets an
    audit line carrying one of these and a `Reason` saying why.
    """

    OK = "ok"
    MISSING = "missing"
    MODIFIED = "modified"
    UNRECORDED = "unrecorded"


class ContentClass(StrEnum):
    """What kind of thing a response's `Content-Type` claimed to be.

    Five members, and `UNKNOWN` is the load-bearing one. See
    `classify_content_type`.
    """

    JSON = "json"
    BINARY = "binary"
    TEXT = "text"
    MISSING = "missing"
    UNKNOWN = "unknown"


#: Prefix -> class. Matched against the lowercased media type with any
#: parameters (`; charset=...`) already discarded, longest prefix first, so
#: `application/json` beats `application/`.
_CONTENT_TYPE_PREFIXES: tuple[tuple[str, ContentClass], ...] = (
    ("application/json", ContentClass.JSON),
    ("text/json", ContentClass.JSON),
    ("application/octet-stream", ContentClass.BINARY),
    ("image/", ContentClass.BINARY),
    ("video/", ContentClass.BINARY),
    ("audio/", ContentClass.BINARY),
    ("application/xml", ContentClass.TEXT),
    ("text/", ContentClass.TEXT),
)


def classify_content_type(raw: object) -> ContentClass:
    """Map a raw `Content-Type` header onto the closed `ContentClass` set.

    **The default branch is why this function is safe, and it is therefore the
    line to review hardest.** Every path out of here returns a `ContentClass`
    member. There is no path that returns, embeds, logs, or re-raises the
    argument, so the header's own text cannot reach an audit record through
    this function no matter what Apple, a CDN, or a proxy put in it. A value
    that matches nothing is `unknown`, which is a real answer rather than a
    fallback: it says photoflow saw a media type it does not model, and it
    says it in four characters that came from this file.

    `raw` is typed `object` on purpose. The caller is holding whatever a
    headers mapping handed it, and a non-string (None, bytes, a list from a
    duplicated header) must not raise here and must not be coerced with
    `str()`, since `str()` is exactly the operation that would carry the value
    forward. A missing header is `missing`; anything else unusable is
    `unknown`.
    """
    if raw is None:
        return ContentClass.MISSING
    if not isinstance(raw, str):
        return ContentClass.UNKNOWN
    media_type = raw.split(";", 1)[0].strip().lower()
    if not media_type:
        return ContentClass.MISSING
    for prefix, content_class in _CONTENT_TYPE_PREFIXES:
        if media_type.startswith(prefix):
            return content_class
    return ContentClass.UNKNOWN


#: Every exception class name the interpreter itself defines. Derived from
#: `builtins` rather than typed out, so it cannot drift from the interpreter,
#: and it is closed for the same reason: the builtins namespace is fixed
#: before photoflow imports anything.
_BUILTIN_EXCEPTION_NAMES: frozenset[str] = frozenset(
    name
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
)

#: The complete set of exception class names photoflow will name in a log.
#:
#: the documented contract rejected bare `type(exc).__name__` 4-0. The name of an
#: exception class is true of today's vendored and builtin classes, but
#: emitting it unconditionally is a promise about every class any future
#: dependency, plugin, or `type()` call can put on that path, and a class
#: constructed with provider text in its name would walk straight into the
#: audit log. Membership in this set is a construction instead of a promise.
#:
#: Derived from `_BY_TYPE_NAME` rather than restated, so a name added to the
#: reason mapping is allowlisted by the same edit. `tests/audit` fails if that
#: derivation is ever replaced by a hand-written list that falls behind.
EXCEPTION_FAMILY_ALLOWLIST: frozenset[str] = frozenset(_BY_TYPE_NAME) | _BUILTIN_EXCEPTION_NAMES

#: What an exception outside the allowlist is called. A member of the
#: vocabulary in its own right, not a sentinel: "photoflow saw an exception
#: class it does not model" is the honest reading.
EXCEPTION_FAMILY_OTHER = "other"


def exception_family(exc: BaseException) -> str:
    """The exception's class name if it is allowlisted, else `other`.

    Matched on the exact class name rather than walked up the MRO, unlike
    `reason_for_exception`. Walking would let an unmodelled subclass be
    reported under its base's name, which reads as a stronger claim than
    photoflow can make: the reason code already carries the base's meaning,
    and this field's whole job is to say which concrete class was raised.
    """
    name = type(exc).__name__
    return name if name in EXCEPTION_FAMILY_ALLOWLIST else EXCEPTION_FAMILY_OTHER
