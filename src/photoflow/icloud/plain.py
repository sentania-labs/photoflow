"""One map from a stored reason to the words a person at home reads.

`reasons.py` keeps the closed vocabulary the engine records, with fixed text
written for an operator ("iCloud is temporarily refusing requests
(throttled)."). A sync step stores that text, not the code, so Home needs a way
back from the stored text to the code and from the code to plain words. This
module is both halves, and it is the only place those words live: Home asks
here and never writes its own sentence about a failure.

The voice follows the redesign report, section 4. The subject is people and
photos, never the machinery. Every message ends with what the person has to do:
nothing, one button, or when it will sort itself out. Blame goes to the right
party: Apple's service when it misbehaved, this computer when it is the
computer. Red is only for something on this computer that is blocked or lost.

Nothing here reads a provider's own message. The text that reaches a person is
this file's, so a credential or a URL cannot slip through on the way.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from photoflow.icloud.reasons import Reason, message_for

__all__ = [
    "Action",
    "FALLBACK",
    "NOT_IN_FOLDERS",
    "PLAIN",
    "PlainReason",
    "PARTIAL_HEADLINE",
    "PARTIAL_TILE",
    "REFUSED_HEADLINE",
    "REFUSED_TILE",
    "Tone",
    "UNFINISHED",
    "plain_for_message",
    "plain_for_reason",
    "reason_for_message",
]


class Tone(StrEnum):
    """The five moods Home can be in, and the colour each one gets."""

    GOOD = "good"  # green: up to date
    WORKING = "working"  # blue: getting photos now
    YOUR_TURN = "your_turn"  # amber: there is one thing for the person to do
    WAIT = "wait"  # grey: someone else has to move, nothing to do here
    BLOCKED = "blocked"  # red: this computer cannot do something


class Action(StrEnum):
    """The one button a reason can ask for. Home turns each into a real button."""

    NONE = "none"
    SIGN_IN = "sign_in"
    TRY_AGAIN = "try_again"


@dataclass(frozen=True)
class PlainReason:
    """What one reason becomes on screen.

    `headline` and `detail` may use `{name}` (the person), `{who}` (the person, or "you" mid-sentence for You), `{whose}` ("your" or "Nora's"), `{needs}` ("need" for You, else "needs") and `{retry}` (when
    PhotoFlow will try again, written by Home from the nightly check).
    `apple_said` is the one plain line behind "What Apple said". `tile` is the
    two or three words under a person's name.
    """

    tone: Tone
    headline: str
    detail: str
    apple_said: str
    tile: str
    action: Action = Action.NONE


_SIGN_IN_DETAIL = (
    "Apple asks for this every few months. Have {whose} iPhone nearby for a code. "
    "The new photos wait safely in iCloud until then."
)
_APPLE_BUSY = "iCloud didn't send new photos today"
_ON_APPLE = "That's on Apple's side, and nothing on this computer is affected. {retry}"
_DID_NOT_ALL_COME = "Some of {whose} photos didn't come through"
_TRY_TONIGHT = "Nothing was lost. {retry}"
#: What a person reads when iCloud refused to list their photos. Shared with the
#: outcome words so a refusal reads the same on Home, in a tile and in a toast.
REFUSED_HEADLINE = "iCloud wouldn't list {whose} photos just now"
REFUSED_TILE = "iCloud refused"
PARTIAL_HEADLINE = "iCloud would only give a partial list of {whose} photos"
PARTIAL_TILE = "Partial list"
_CHANGED = "Some photos in your folders were changed or removed"

_SIGN_IN = PlainReason(
    Tone.YOUR_TURN,
    "{name} {needs} to sign in to iCloud again",
    _SIGN_IN_DETAIL,
    "iCloud needs {who} to sign in again.",
    "Needs to sign in",
    Action.SIGN_IN,
)
_SOME_MISSED = PlainReason(
    Tone.WAIT,
    _DID_NOT_ALL_COME,
    _TRY_TONIGHT,
    "iCloud didn't hand over every photo.",
    "Waiting on iCloud",
    Action.TRY_AGAIN,
)
_FILES_CHANGED = PlainReason(
    Tone.YOUR_TURN,
    _CHANGED,
    "PhotoFlow noticed when it checked. Your other photos are fine.",
    "",
    "Up to date",
)
_NOTHING_TO_SAY = PlainReason(
    Tone.GOOD,
    "Your photos are up to date",
    "",
    "",
    "Up to date",
)

#: Every member of `Reason` has an entry, so no stored reason can reach a
#: person as a raw code or as the operator text. `tests/gui/test_home_plain.py`
#: holds that line.
PLAIN: dict[Reason, PlainReason] = {
    # Signing in is the person's turn. One wording for all four.
    Reason.AUTH_MFA_REQUIRED: _SIGN_IN,
    Reason.AUTH_MFA_REJECTED: PlainReason(
        Tone.YOUR_TURN,
        "{name} {needs} to sign in to iCloud again",
        _SIGN_IN_DETAIL,
        "iCloud didn't accept the code. A fresh one is needed.",
        "Needs to sign in",
        Action.SIGN_IN,
    ),
    Reason.AUTH_FAILED: PlainReason(
        Tone.YOUR_TURN,
        "{name} {needs} to sign in to iCloud again",
        _SIGN_IN_DETAIL,
        "iCloud didn't accept the sign-in.",
        "Needs to sign in",
        Action.SIGN_IN,
    ),
    Reason.AUTH_NO_PASSWORD: _SIGN_IN,
    # Apple's side. Grey, never alarmed, always says when it tries again.
    Reason.PROVIDER_THROTTLED: PlainReason(
        Tone.WAIT,
        _APPLE_BUSY,
        "Apple's service was busy and asked PhotoFlow to wait. " + _ON_APPLE,
        "iCloud asked PhotoFlow to slow down.",
        "Waiting on iCloud",
        Action.TRY_AGAIN,
    ),
    Reason.PROVIDER_UNAVAILABLE: PlainReason(
        Tone.WAIT,
        _APPLE_BUSY,
        "iCloud isn't working properly right now. " + _ON_APPLE,
        "iCloud isn't working properly right now.",
        "Waiting on iCloud",
        Action.TRY_AGAIN,
    ),
    Reason.PROVIDER_UNEXPECTED_ERROR: PlainReason(
        Tone.WAIT,
        _APPLE_BUSY,
        "iCloud isn't working properly right now. " + _ON_APPLE,
        "iCloud had a problem it didn't explain.",
        "Waiting on iCloud",
        Action.TRY_AGAIN,
    ),
    Reason.PROVIDER_RESPONSE_INVALID: PlainReason(
        Tone.WAIT,
        _APPLE_BUSY,
        "iCloud isn't working properly right now. " + _ON_APPLE,
        "iCloud sent something PhotoFlow couldn't read.",
        "Waiting on iCloud",
        Action.TRY_AGAIN,
    ),
    # iCloud answered the request to list this library with a refusal. Its own
    # website lists the same library, so it is never "still being prepared".
    Reason.PROVIDER_NOT_ACTIVATED: PlainReason(
        Tone.WAIT,
        REFUSED_HEADLINE,
        "Nothing is wrong with {whose} photos or this computer, and the photos already downloaded are safe. {retry}",
        "iCloud refused to list this library just now.",
        REFUSED_TILE,
        Action.TRY_AGAIN,
    ),
    # iCloud's readiness check never passed, so PhotoFlow listed what it could
    # anyway. Grey and calm: what came down is safe and the same period is
    # looked at again.
    Reason.PROVIDER_PARTIAL_LISTING: PlainReason(
        Tone.WAIT,
        PARTIAL_HEADLINE,
        "PhotoFlow got what it could and will check again. Nothing is wrong with {whose} photos or this computer. {retry}",
        "iCloud would only give a partial list of this library.",
        PARTIAL_TILE,
        Action.TRY_AGAIN,
    ),
    # This one can be the person's own network, so it is a gentle ask.
    Reason.PROVIDER_CONNECTION_ERROR: PlainReason(
        Tone.YOUR_TURN,
        "PhotoFlow couldn't reach iCloud",
        "Is this computer online? Your photos are safe. {retry}",
        "PhotoFlow couldn't reach iCloud.",
        "Couldn't reach iCloud",
        Action.TRY_AGAIN,
    ),
    # A link that went stale or a list that came back out of order.
    Reason.PROVIDER_LINK_EXPIRED: PlainReason(
        Tone.WAIT,
        _DID_NOT_ALL_COME,
        _TRY_TONIGHT,
        "A download link had already expired.",
        "Waiting on iCloud",
        Action.TRY_AGAIN,
    ),
    Reason.ORDER_VIOLATION: PlainReason(
        Tone.WAIT,
        _DID_NOT_ALL_COME,
        _TRY_TONIGHT,
        "iCloud listed the photos in an odd order.",
        "Waiting on iCloud",
        Action.TRY_AGAIN,
    ),
    # Per-photo choices. None of these is trouble on its own.
    Reason.SELECTED: _NOTHING_TO_SAY,
    Reason.OUT_OF_PERIOD: _NOTHING_TO_SAY,
    Reason.ALREADY_RECORDED: _NOTHING_TO_SAY,
    Reason.LIMIT_REACHED: _NOTHING_TO_SAY,
    Reason.UNDATED: PlainReason(
        Tone.YOUR_TURN,
        "Some photos need a date",
        "PhotoFlow couldn't tell when they were taken.",
        "",
        "Up to date",
    ),
    Reason.AUTH_OK: _NOTHING_TO_SAY,
    Reason.CANCELLED: PlainReason(
        Tone.WAIT,
        "Getting photos was stopped",
        "Check now picks up where it left off.",
        "",
        "Stopped",
    ),
    # A photo that did not come through whole. Retrying is the whole answer.
    Reason.NO_ORIGINAL_VERSION: _SOME_MISSED,
    Reason.PROJECTION_FAILED: _SOME_MISSED,
    Reason.DOWNLOAD_FAILED: _SOME_MISSED,
    Reason.SIZE_MISMATCH: _SOME_MISSED,
    # This computer: a file was already in the way, or could not be put back.
    Reason.DESTINATION_COLLISION: PlainReason(
        Tone.BLOCKED,
        "A photo wasn't copied because a different file was in the way",
        "PhotoFlow left both files alone, so nothing was lost.",
        "",
        "Needs a look",
        Action.TRY_AGAIN,
    ),
    Reason.DESTINATION_MODIFIED: PlainReason(
        Tone.BLOCKED,
        "A photo in your folders doesn't match what PhotoFlow saved",
        "PhotoFlow left it exactly as it was, so nothing was lost.",
        "",
        "Needs a look",
        Action.TRY_AGAIN,
    ),
    # What the check of your own folders can find.
    Reason.HASH_MATCH: _NOTHING_TO_SAY,
    Reason.REPAIRED: _NOTHING_TO_SAY,
    Reason.FILE_MISSING: _FILES_CHANGED,
    Reason.HASH_MISMATCH: _FILES_CHANGED,
    Reason.FILE_UNREADABLE: _FILES_CHANGED,
    Reason.NO_CATALOG_ROW: _FILES_CHANGED,
    Reason.QUARANTINED: _NOTHING_TO_SAY,
    Reason.QUARANTINE_FAILED: PlainReason(
        Tone.BLOCKED,
        "PhotoFlow couldn't put a changed photo aside",
        "Nothing was lost. Try again in a little while.",
        "",
        "Needs a look",
        Action.TRY_AGAIN,
    ),
    Reason.FOLDER_UNREADABLE: PlainReason(
        Tone.BLOCKED,
        "PhotoFlow couldn't read one of your folders",
        "Is the drive plugged in? Nothing was lost.",
        "",
        "Needs a look",
        Action.TRY_AGAIN,
    ),
    Reason.SOURCE_NOT_IN_INVENTORY: _FILES_CHANGED,
    Reason.SOURCE_NOT_OBSERVED: _SOME_MISSED,
    Reason.INTERNAL_ERROR: PlainReason(
        Tone.BLOCKED,
        "PhotoFlow ran into a problem on this computer",
        "Nothing was lost. Try again, and if it keeps happening, tell whoever helps you with PhotoFlow.",
        "",
        "Needs a look",
        Action.TRY_AGAIN,
    ),
}

#: Anything stored that is not one of the fixed messages: a step that crashed,
#: or text written by an older version. Never the raw words.
FALLBACK = PlainReason(
    Tone.WAIT,
    "Some photos didn't come through today",
    _TRY_TONIGHT,
    "",
    "Not finished",
    Action.TRY_AGAIN,
)

#: The photos came down fine, but the steps that put them in folders did not
#: finish. Not stored as a reason (it is about the whole check, not one
#: request), so it lives here beside the ones that are.
NOT_IN_FOLDERS = PlainReason(
    Tone.YOUR_TURN,
    "Your photos arrived but aren't in folders yet",
    "PhotoFlow couldn't finish putting them in folders. Nothing was lost. {retry}",
    "",
    "Not in folders yet",
    Action.TRY_AGAIN,
)

#: The last check ended early and nothing above says why.
UNFINISHED = PlainReason(
    Tone.WAIT,
    "PhotoFlow didn't finish its last check",
    "Nothing was lost. {retry}",
    "",
    "Not finished",
    Action.TRY_AGAIN,
)

_BY_MESSAGE: dict[str, Reason] = {message_for(reason): reason for reason in Reason}
#: Wording an older version stored in the catalog. Still a refusal to list the library.
_BY_MESSAGE["The iCloud Photo Library has not finished indexing."] = Reason.PROVIDER_NOT_ACTIVATED


def reason_for_message(text: str | None) -> Reason | None:
    """The reason a stored step message came from, or None when it is not one of ours.

    A sync step keeps `message_for(reason)`, so the way back is an exact match
    on that fixed text. Nothing is parsed out of a provider's own words.
    """
    return _BY_MESSAGE.get((text or "").strip())


def plain_for_reason(reason: Reason) -> PlainReason:
    return PLAIN[reason]


def plain_for_message(text: str | None) -> PlainReason:
    """The words for a stored message, or `FALLBACK` for text that is not a known reason."""
    reason = reason_for_message(text)
    return PLAIN[reason] if reason is not None else FALLBACK
