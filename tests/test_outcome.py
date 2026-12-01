"""What a check says it came to, in the owner's words (`photoflow.outcome`).

The scenario is the one from the 0.7.5 run: one account refused (nothing listed),
the other with 12 of 911 downloads failed, and every photo that did come down moved
and verified. The check must read as "photos arrived, and this is what did not".
"""

from __future__ import annotations

import re

from photoflow.icloud.plain import PLAIN
from photoflow.icloud.reasons import Reason, message_for
from photoflow.outcome import (
    card_words,
    facts_from_steps,
    is_partial,
    is_refusal,
    plain_line,
    summarize,
    toast_words,
)

NAMES = {"primary": "You", "Nora": "Nora"}.get
RETRY = "PhotoFlow will try again tonight."
#: Words that mean the machinery, not the photos (the redesign's vocabulary table).
MACHINE = re.compile(r"\b(sync\w*|steps?|exit|catalog|staging|failing|failed|download primary|did not finish)\b", re.IGNORECASE)


def _step(source, step, outcome="ok", message="", **counts):
    return {"source": source, "step": step, "outcome": outcome, "message": message, "counts": counts}


def run_0_7_5(*, refusal=message_for(Reason.PROVIDER_NOT_ACTIVATED)):
    return [
        _step("primary", "download", "failed", refusal, observed=0, in_period=0, failed=0),
        _step("Nora", "download", "failed", "", observed=47745, in_period=911, downloaded=899, failed=12),
        _step("primary", "place", placed=5000),
        _step("Nora", "place", placed=1544),
        _step("primary", "verify"),
        _step("Nora", "verify"),
    ]


def test_facts_come_from_the_step_counts_per_person():
    facts = facts_from_steps(run_0_7_5())
    assert facts["primary"].arrived == 5000 and facts["primary"].refused and facts["primary"].failed == 0
    assert facts["Nora"].arrived == 1544 and not facts["Nora"].refused
    assert (facts["Nora"].failed, facts["Nora"].in_period) == (12, 911)


def test_the_run_that_moved_everything_reads_as_photos_arrived_not_as_a_dead_run():
    summary = summarize(facts_from_steps(run_0_7_5()), name_of=NAMES, retry=RETRY)
    assert summary.headline == "6,544 new photos are in your library"
    assert summary.detail == (
        "That's 5,000 from you and 1,544 from Nora. "
        "iCloud refused to list your photos just now, and 12 of Nora's 911 photos couldn't be downloaded. "
        "Nothing is wrong with your photos, and the photos already downloaded are safe. "
        + RETRY
    )
    assert not MACHINE.search(summary.line())


def test_it_names_the_account_iCloud_refused_and_not_the_one_that_only_lost_a_few():
    steps = run_0_7_5()
    steps[1] = _step("Nora", "download", "ok", "", in_period=911, downloaded=911)
    summary = summarize(facts_from_steps(steps), name_of=NAMES, retry=RETRY)
    assert "iCloud refused to list your photos just now" in summary.detail
    assert "Nora" not in summary.detail.replace("1,544 from Nora", "")


def test_a_single_download_failure_is_said_in_singular_free_words():
    steps = [_step("Nora", "download", "failed", "", in_period=3, failed=1), _step("Nora", "place", placed=2)]
    summary = summarize(facts_from_steps(steps), name_of=NAMES, retry=RETRY)
    assert summary.headline == "2 new photos are in your library"
    assert "1 of Nora's 3 photos couldn't be downloaded" in summary.detail
    assert "Nothing was lost" not in summary.detail and "computer" not in summary.detail
    assert summary.detail.endswith(RETRY)


def test_nothing_to_say_when_no_photo_arrived_or_nobody_had_trouble():
    assert summarize(facts_from_steps([_step("Nora", "download", "ok", in_period=3), _step("Nora", "place", placed=3)]), name_of=NAMES) is None
    refused_only = [_step("primary", "download", "failed", message_for(Reason.PROVIDER_NOT_ACTIVATED)), _step("primary", "place", placed=0)]
    assert summarize(facts_from_steps(refused_only), name_of=NAMES) is None


def test_the_run_summary_and_the_toast_use_the_same_plain_words():
    steps = run_0_7_5()
    line = plain_line(steps, name_of=NAMES)
    assert line.startswith("6,544 new photos are in your library.")
    title, body = toast_words(steps, name_of=NAMES)
    assert title == "PhotoFlow added your new photos" and body == line
    for text in (title, body):
        assert not MACHINE.search(text) and "\u2014" not in text


def test_a_clean_check_and_a_stopped_one_have_their_own_plain_lines():
    assert plain_line([_step("Nora", "download", in_period=1), _step("Nora", "place", placed=1)]) == "Your photos are up to date."
    assert plain_line([], stopped=True).startswith("Stopped after the current photo.")


def test_a_refusal_with_nothing_placed_says_whose_photos_iCloud_would_not_list():
    steps = [_step("Nora", "download", "failed", message_for(Reason.PROVIDER_NOT_ACTIVATED)), _step("Nora", "place", placed=0)]
    line = plain_line(steps, name_of=NAMES)
    assert line.startswith("iCloud wouldn't list Nora's photos just now.")
    assert "Nothing is wrong with Nora's photos or this computer" in line
    assert toast_words(steps, name_of=NAMES)[0] == "iCloud wouldn't send photos just now"


def test_a_failure_that_is_not_a_download_never_shows_step_names():
    steps = [_step("Nora", "download"), _step("Nora", "place", "failed", "OSError; see the audit log")]
    line = plain_line(steps, name_of=NAMES)
    assert line == "PhotoFlow didn't finish its last check. Nothing was lost. PhotoFlow will try again."
    assert not MACHINE.search(line.replace("didn't finish", ""))


def test_a_partial_list_is_told_the_way_the_owner_asked():
    partial = message_for(Reason.PROVIDER_PARTIAL_LISTING)
    assert is_partial(partial) and not is_refusal(partial)
    steps = [_step("Nora", "download", "failed", partial, in_period=40, downloaded=40), _step("Nora", "place", placed=40)]
    summary = summarize(facts_from_steps(steps), name_of=NAMES, retry=RETRY)
    assert summary.headline == "40 new photos are in your library"
    assert "iCloud would only give a partial list of Nora's photos." in summary.detail
    assert summary.detail.endswith("PhotoFlow got what it could and will check again.")


def test_every_card_while_a_check_runs_says_what_is_true_for_that_person():
    refused = message_for(Reason.PROVIDER_NOT_ACTIVATED)
    assert card_words("ok", "", 41, 0) == ("Done, 41 new", "good")
    assert card_words("failed", refused, 0, 0) == ("iCloud refused, will retry", "wait")
    assert card_words("failed", refused, 5000, 0)[0] == "iCloud refused, will retry"
    assert card_words("failed", "", 899, 12) == ("Got 899, 12 didn't come", "wait")
    assert card_words("failed", "", 0, 12) == ("12 didn't come, will retry", "wait")
    assert card_words("needs_sign_in", "", 0, 0) == ("Needs to sign in", "your_turn")
    assert card_words("failed", message_for(Reason.PROVIDER_PARTIAL_LISTING), 0, 0)[0] == "Partial list, will check again"
    for outcome, message in (("failed", refused), ("failed", ""), ("crashed", "boom")):
        assert "wait" not in card_words(outcome, message, 0, 0)[0].lower().split()


def test_the_old_indexing_sentence_still_reads_as_a_refusal_on_older_records():
    assert is_refusal("The iCloud Photo Library has not finished indexing.")


def test_the_plain_words_for_a_refusal_never_say_the_library_is_being_prepared():
    plain = PLAIN[Reason.PROVIDER_NOT_ACTIVATED]
    for text in (plain.headline, plain.detail, plain.apple_said, plain.tile):
        assert not re.search(r"\bready\b|indexing|getting|prepar|finished|can take a day", text, re.IGNORECASE)
    assert plain.headline == "iCloud wouldn't list {whose} photos just now"
    assert "Nothing is wrong with {whose} photos or this computer" in plain.detail
    assert "{retry}" in plain.detail and "already downloaded are safe" in plain.detail


def test_a_connection_failure_is_never_called_a_refusal_or_a_missed_photo():
    lost = message_for(Reason.PROVIDER_CONNECTION_ERROR)
    for reason in (Reason.PROVIDER_UNAVAILABLE, Reason.PROVIDER_UNEXPECTED_ERROR, Reason.PROVIDER_RESPONSE_INVALID, Reason.PROVIDER_THROTTLED):
        assert not is_refusal(message_for(reason))
    words = card_words("failed", lost, 100, 0)
    assert words == (PLAIN[Reason.PROVIDER_CONNECTION_ERROR].tile, "your_turn")
    assert "refused" not in words[0] and "didn't come" not in words[0]


def test_a_person_whose_download_broke_another_way_is_still_named_beside_the_other():
    lost = message_for(Reason.PROVIDER_CONNECTION_ERROR)
    steps = [
        _step("primary", "download", "failed", lost, in_period=0, failed=0),
        _step("Nora", "download", "failed", "", in_period=911, downloaded=899, failed=12),
        _step("primary", "place", placed=100),
        _step("Nora", "place", placed=1544),
    ]
    summary = summarize(facts_from_steps(steps), name_of=NAMES, retry=RETRY)
    assert "PhotoFlow couldn't get your photos this time" in summary.detail
    assert "12 of Nora's 911 photos couldn't be downloaded" in summary.detail
    assert "refused" not in summary.line()

    nothing = [_step("primary", "download", "failed", lost, in_period=0, failed=0), _step("Nora", "download", "failed", message_for(Reason.PROVIDER_NOT_ACTIVATED))]
    title, body = toast_words(nothing, name_of=NAMES)
    assert title == "PhotoFlow didn't finish its last check"
    assert "PhotoFlow couldn't get your photos this time" in body and "iCloud refused to list Nora's photos just now" in body


def test_with_nothing_placed_every_troubled_person_is_still_named():
    refused = message_for(Reason.PROVIDER_NOT_ACTIVATED)
    steps = [
        _step("primary", "download", "failed", refused, in_period=0, failed=0),
        _step("Nora", "download", "failed", "", in_period=911, downloaded=899, failed=12),
    ]
    title, body = toast_words(steps, name_of=NAMES)
    assert "iCloud refused to list your photos just now" in body
    assert "12 of Nora's 911 photos couldn't be downloaded" in body
    assert not MACHINE.search(body)
    assert plain_line(steps, name_of=NAMES) == body


def test_the_toast_blames_iCloud_only_when_iCloud_declined():
    only_failed = [_step("primary", "download", "failed", "", in_period=50, failed=12)]
    title, body = toast_words(only_failed, name_of=NAMES)
    assert "iCloud" not in title and "12 of your 50 photos couldn't be downloaded" in body
    declined = [_step("primary", "download", "failed", message_for(Reason.PROVIDER_NOT_ACTIVATED))]
    assert toast_words(declined, name_of=NAMES)[0] == "iCloud wouldn't send photos just now"


def test_the_reassurance_names_only_the_refused_person_and_claims_nothing_about_other_failures():
    steps = run_0_7_5()
    detail = summarize(facts_from_steps(steps), name_of=NAMES, retry=RETRY).detail
    assert "Nothing is wrong with your photos, and" in detail and "computer" not in detail
    lost = [_step("Nora", "download", "failed", "", in_period=911, failed=12), _step("Nora", "place", placed=5)]
    detail = summarize(facts_from_steps(lost), name_of=NAMES, retry=RETRY).detail
    assert "computer" not in detail and "Nothing was lost" not in detail and detail.endswith(RETRY)


def test_a_refusal_next_to_unexplained_failures_does_not_vouch_for_this_computer():
    steps = [
        _step("Nora", "download", "failed", message_for(Reason.PROVIDER_NOT_ACTIVATED)),
        _step("primary", "download", "failed", "", in_period=911, failed=12),
    ]
    line = plain_line(steps, name_of=NAMES)
    assert "Nothing is wrong with Nora's photos, and" in line and "computer" not in line
    assert "12 of your 911 photos couldn't be downloaded" in line


def test_a_check_that_needs_a_sign_in_never_reads_as_up_to_date():
    steps = [_step("Nora", "download", "needs_sign_in", ""), _step("Nora", "place", placed=0)]
    line = plain_line(steps, name_of=NAMES)
    assert line != "Your photos are up to date."
    assert line.startswith("Nora needs to sign in to iCloud again.")
    assert "iPhone nearby for a code" in line and "wait safely in iCloud" in line
    assert toast_words(steps, name_of=NAMES)[0] == "PhotoFlow needs a sign-in"
    assert not MACHINE.search(line)


def test_the_owner_who_needs_to_sign_in_is_addressed_as_you():
    line = plain_line([_step("primary", "download", "needs_sign_in", "")], name_of=NAMES)
    assert line.startswith("You need to sign in to iCloud again. Have your iPhone nearby")


def test_two_people_who_need_to_sign_in_are_named_together():
    steps = [_step("primary", "download", "needs_sign_in", ""), _step("Nora", "download", "needs_sign_in", "")]
    assert plain_line(steps, name_of=NAMES).startswith("You and Nora need to sign in to iCloud again.")


def test_a_sign_in_leads_and_other_trouble_in_the_same_check_still_follows():
    steps = [
        _step("Nora", "download", "needs_sign_in", ""),
        _step("primary", "download", "failed", message_for(Reason.PROVIDER_NOT_ACTIVATED)),
        _step("primary", "place", placed=7),
    ]
    line = plain_line(steps, name_of=NAMES)
    assert line.startswith("Nora needs to sign in to iCloud again.")
    arrived = line.index("7 new photos are in your library")
    refused = line.index("iCloud refused to list your photos just now")
    assert line.index("Nora needs to sign in") < arrived < refused
