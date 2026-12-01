"""The one map from a stored reason to the words a person reads.

Every reason the engine can store has words; the words use no term from the
redesign report's vocabulary table (section 6); and a step's stored message
finds its reason again, because that text is all a sync step keeps.
"""
import re

import pytest

from photoflow.icloud.plain import FALLBACK, NOT_IN_FOLDERS, PLAIN, UNFINISHED, Action, Tone, plain_for_message, reason_for_message
from photoflow.icloud.reasons import SIGN_IN_REASONS, Reason, message_for

#: Words that must not reach a person on Home (report section 6), whole words only.
BANNED = re.compile(
    r"\b(sync\w*|source\w*|steps?|runs?|running|sessions?|workers?|catalog|staging|needs attention|nothing needs you|healthy)\b",
    re.IGNORECASE,
)
EM_DASH = "\u2014"


def words(plain):
    """Every sentence a reason can put on screen, filled in for a person called Nora."""
    fields = (plain.headline, plain.detail, plain.apple_said, plain.tile)
    return [text.format(name="Nora", who="Nora", whose="Nora's", needs="needs", retry="PhotoFlow will try again tonight.") for text in fields]


def test_every_stored_reason_has_words():
    assert set(PLAIN) == set(Reason)
    for reason, plain in PLAIN.items():
        assert plain.headline and plain.tile, reason


def test_no_banned_word_or_dash_in_any_reason():
    for reason, plain in PLAIN.items():
        for text in words(plain):
            assert not BANNED.search(text), f"{reason}: {text!r}"
            assert EM_DASH not in text, f"{reason}: {text!r}"
    for extra in (FALLBACK, NOT_IN_FOLDERS, UNFINISHED):
        for text in words(extra):
            assert not BANNED.search(text) and EM_DASH not in text


def test_no_stored_operator_text_reaches_a_person():
    for reason, plain in PLAIN.items():
        operator = message_for(reason)
        for text in words(plain):
            assert text != operator, reason


def test_a_stored_message_finds_its_reason_again():
    for reason in Reason:
        assert reason_for_message(message_for(reason)) is reason
        assert plain_for_message(message_for(reason)) is PLAIN[reason]
    assert len({message_for(reason) for reason in Reason}) == len(Reason)


def test_text_that_is_not_ours_gets_the_fallback_never_the_raw_words():
    for stored in ("", None, "RuntimeError; see the audit log", "iCloud said: password hunter2"):
        assert reason_for_message(stored) is None
        assert plain_for_message(stored) is FALLBACK
    assert Action.TRY_AGAIN is FALLBACK.action


def test_signing_in_is_the_persons_turn_and_apples_trouble_is_not():
    for reason in SIGN_IN_REASONS:
        assert PLAIN[reason].tone is Tone.YOUR_TURN and PLAIN[reason].action is Action.SIGN_IN
    for reason in (Reason.PROVIDER_THROTTLED, Reason.PROVIDER_UNAVAILABLE, Reason.PROVIDER_NOT_ACTIVATED,
                   Reason.PROVIDER_UNEXPECTED_ERROR, Reason.PROVIDER_RESPONSE_INVALID):
        assert PLAIN[reason].tone is Tone.WAIT and PLAIN[reason].action is Action.TRY_AGAIN
        assert PLAIN[reason].apple_said, reason
    assert PLAIN[Reason.PROVIDER_CONNECTION_ERROR].tone is Tone.YOUR_TURN
    for reason in (Reason.PROVIDER_LINK_EXPIRED, Reason.ORDER_VIOLATION):
        assert PLAIN[reason].tone is Tone.WAIT and PLAIN[reason].action is Action.TRY_AGAIN


@pytest.mark.parametrize("reason", sorted(Reason, key=str))
def test_every_template_fills_for_a_person_called_you_too(reason):
    plain = PLAIN[reason]
    for text in (plain.headline, plain.detail, plain.apple_said):
        filled = text.format(name="You", who="you", whose="your", needs="need", retry="Try again in a little while.")
        assert " You " not in filled, (reason, filled)
