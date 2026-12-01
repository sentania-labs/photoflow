"""What Home says: the status logic without a window, and every state's words with one.

The words come from `photoflow.icloud.plain` and `photoflow.gui.home_status`.
The two promises this file keeps: each state says one thing with at most one
button, and no state, in either place, uses a term from the redesign report's
vocabulary table (section 6).
"""
import os
import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QLabel, QPushButton

from photoflow.catalog import StorageTotals
from photoflow.dashboard import StorageCard, VerifyCard
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.app import build_offline_config
from photoflow.gui.engine import Job, JobKind, JobResult
from photoflow.gui.home_status import (
    Working, build_view, clock, folder_words, last_checked_words, next_check_words,
)
from photoflow.gui.main_window import MainWindow
from photoflow.icloud.plain import Tone
from test_qt_layer import _dashboard, _problem_dashboard, _run, qapp

BANNED = re.compile(
    r"\b(sync\w*|source\w*|steps?|runs?|running|sessions?|workers?|catalog|staging|needs attention|nothing needs you|healthy|finished with problems|did not finish)\b",
    re.IGNORECASE,
)
NOW = datetime(2026, 10, 24, 15, 0, tzinfo=ZoneInfo("UTC"))
THROTTLED = "iCloud is temporarily refusing requests (throttled)."
from photoflow.icloud.reasons import Reason, message_for  # noqa: E402

NOT_READY = message_for(Reason.PROVIDER_NOT_ACTIVATED)
OLD_NOT_READY = "The iCloud Photo Library has not finished indexing."


def failed(*people, message=THROTTLED):
    steps = [{"source": name, "step": "download", "outcome": "failed", "message": message} for name in people]
    return _run(5, "*", "sync", status="incomplete", steps=steps)


# -- the clock and the folder, in a person's words ---------------------------------


def test_times_use_a_twelve_hour_clock_and_say_today_or_tonight():
    assert clock(datetime(2026, 11, 26, 9, 50)) == "9:50 AM"
    assert clock(datetime(2026, 11, 26, 0, 5)) == "12:05 AM"
    assert clock(datetime(2026, 11, 26, 13, 0)) == "1:00 PM"
    now = datetime(2026, 11, 26, 16, 0, tzinfo=ZoneInfo("America/Chicago"))
    assert last_checked_words("2026-11-26T15:50:00+00:00", "America/Chicago", now) == "today at 9:50 AM"
    assert last_checked_words("2026-11-25T15:50:00+00:00", "America/Chicago", now) == "yesterday at 9:50 AM"
    assert last_checked_words("2026-11-02T16:02:00+00:00", "America/Chicago", now) == "Nov 2 at 10:02 AM"
    assert last_checked_words(None, "UTC") == "" and last_checked_words("garbage", "UTC") == ""
    assert next_check_words("11/27/2026 2:00:00 AM", "America/Chicago", now) == "tonight at 2:00 AM"
    assert next_check_words("11/26/2026 8:00:00 PM", "America/Chicago", now) == "tonight at 8:00 PM"
    assert next_check_words("11/26/2026 5:00:00 PM", "America/Chicago", now) == "today at 5:00 PM"
    assert next_check_words("11/27/2026 9:00:00 AM", "America/Chicago", now) == "tomorrow at 9:00 AM"
    assert next_check_words("12/01/2026 2:00:00 AM", "America/Chicago", now) == "Dec 1 at 2:00 AM"
    assert next_check_words(None, "UTC") == "" and next_check_words("not a date", "UTC") == ""


def test_the_folder_is_named_by_its_last_two_parts_on_either_kind_of_path():
    assert folder_words("/example/OneDrive/Pictures/PhotoFlow") == "Pictures › PhotoFlow"
    assert folder_words("C:\\Example\\me\\OneDrive\\Pictures\\PhotoFlow") == "Pictures › PhotoFlow"
    assert folder_words("E:\\PhotoFlow") == "E: › PhotoFlow"
    assert folder_words("") == "your photos folder"


# -- the five states ---------------------------------------------------------------------


def test_all_good_is_green_with_one_button_and_no_second_thing():
    view = build_view(_dashboard(), build_offline_config(), now=NOW)
    message = view.message
    assert message.tone is Tone.GOOD and message.headline == "Your photos are up to date"
    assert message.detail == "Last checked today at 6:05 AM. 3 new photos came in this week."
    assert message.button.label == "Check now" and not view.also and view.nightly is None
    assert [(tile.name, tile.text, tile.tone) for tile in view.tiles][0] == ("personal", "Up to date", Tone.GOOD)
    assert view.next_check.startswith("Checks again ") and view.photos_title == "New this week"
    assert view.footer.startswith("3 photos in ")


def test_a_quiet_week_says_so():
    view = build_view(_dashboard(recent={7: 0, 30: 0}), build_offline_config(), now=NOW)
    assert view.message.detail.endswith("No new photos this week.")
    assert build_view(_dashboard(recent={7: 1, 30: 1}), build_offline_config(), now=NOW).message.detail.endswith("1 new photo came in this week.")


def test_a_person_who_must_sign_in_is_the_message_and_the_rest_is_listed_beneath():
    dashboard = _problem_dashboard()
    view = build_view(dashboard, build_offline_config(), now=NOW)
    message = view.message
    assert message.tone is Tone.YOUR_TURN and message.headline == "personal needs to sign in to iCloud again"
    assert message.button.label == "Sign in for personal" and message.button.kind == "sign_in" and message.button.arg == "personal"
    assert "iPhone nearby for a code" in message.detail and "wait safely in iCloud" in message.detail
    titles = [row.title for row in view.also]
    assert any("need a date" in title for title in titles)
    assert [tile.text for tile in view.tiles][0] == "Needs to sign in"


def test_you_is_a_person_like_the_others():
    from photoflow.dashboard import SourceHealth

    dashboard = replace(_dashboard(), sources=(SourceHealth("You", "icloud", _run(2, "You", "download", status="needs_sign_in"), None, 1, True),))
    message = build_view(dashboard, build_offline_config(), now=NOW).message
    assert message.headline == "You need to sign in to iCloud again"
    assert "Have your iPhone nearby" in message.detail and message.button.label == "Sign in"


def test_apples_trouble_is_grey_says_so_and_offers_try_again_with_a_door_to_detail():
    dashboard = _dashboard(last_sync=failed("personal", "family"))
    view = build_view(dashboard, build_offline_config(), now=NOW)
    message = view.message
    assert message.tone is Tone.WAIT and message.headline == "iCloud didn't send new photos today"
    assert "That's on Apple's side, and nothing on this computer is affected." in message.detail
    assert "PhotoFlow will try again" in message.detail
    assert message.button.label == "Try again" and message.button.kind == "check"
    assert message.apple_said == ("personal: iCloud asked PhotoFlow to slow down.", "family: iCloud asked PhotoFlow to slow down.")
    assert {tile.text for tile in view.tiles} == {"Waiting on iCloud"}


def test_try_again_in_a_little_while_when_nothing_is_scheduled():
    view = build_view(_dashboard(last_sync=failed("personal"), next_run=None), build_offline_config(), now=NOW)
    assert view.message.detail.endswith("Try again in a little while.")
    assert view.nightly is not None and view.nightly.title == "PhotoFlow only checks when you ask"
    assert view.nightly.button.label == "Turn on"


def test_two_different_apple_troubles_get_one_honest_headline():
    steps = [
        {"source": "personal", "step": "download", "outcome": "failed", "message": NOT_READY},
        {"source": "family", "step": "download", "outcome": "failed", "message": THROTTLED},
    ]
    view = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == "iCloud didn't send new photos today"
    assert len(view.message.apple_said) == 2
    single = build_view(_dashboard(last_sync=failed("personal", message=NOT_READY)), build_offline_config(), now=NOW)
    assert single.message.headline == "iCloud wouldn't list personal's photos just now"
    assert "Nothing is wrong with personal's photos or this computer" in single.message.detail
    assert "already downloaded are safe" in single.message.detail
    old = build_view(_dashboard(last_sync=failed("personal", message=OLD_NOT_READY)), build_offline_config(), now=NOW)
    assert old.message.headline == single.message.headline


def test_a_failure_that_is_not_one_of_ours_never_shows_its_own_words():
    steps = [{"source": "personal", "step": "download", "outcome": "crashed", "message": "RuntimeError; see the audit log"}]
    view = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == "Some photos didn't come through today"
    assert "RuntimeError" not in view.message.detail and view.message.apple_said == ()


def test_an_expired_link_is_shown_as_trouble_and_matches_the_tile():
    expired = "The download link iCloud issued for this asset had already expired by the time photoflow used it. Re-run to get a fresh link."
    steps = [{"source": "personal", "step": "download", "outcome": "failed", "message": expired}]
    view = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline != "Your photos are up to date"
    assert view.message.tone is Tone.WAIT
    assert view.message.button.label == "Try again" and view.message.apple_said
    assert [tile.text for tile in view.tiles if tile.name == "personal"] == ["Waiting on iCloud"]


def _later_step_failed(step, source, *, status="incomplete"):
    steps = [{"source": name, "step": "download", "outcome": "ok", "message": ""} for name in ("personal", "family")]
    steps.append({"source": source, "step": step, "outcome": "failed", "message": "OSError; see the audit log"})
    return _run(5, "*", "sync", status=status, steps=steps)


def test_photos_that_arrived_but_were_not_put_in_folders_are_not_up_to_date():
    for step in ("dates", "place"):
        view = build_view(_dashboard(last_sync=_later_step_failed(step, "personal")), build_offline_config(), now=NOW)
        message = view.message
        assert message.headline == "Your photos arrived but aren't in folders yet"
        assert message.detail.startswith("PhotoFlow couldn't finish putting them in folders. Nothing was lost.")
        assert message.button.label == "Try again" and message.button.kind == "check"
        assert message.apple_said == () and message.tone is Tone.YOUR_TURN
        tiles = {tile.name: tile.text for tile in view.tiles}
        assert tiles == {"personal": "Not in folders yet", "family": "Up to date"}


def test_a_pass_that_left_the_check_failing_in_an_older_check_is_not_a_check_that_did_not_finish():
    """the documented contract: book years, thumbnails and the rest are background work now, and an old row is read that way."""
    good = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="complete", steps=[])), build_offline_config(), now=NOW).message.headline
    for step, source in (("book-years", "library"), ("thumbnails", "personal"), ("verify", "family"), ("index", "personal")):
        view = build_view(_dashboard(last_sync=_later_step_failed(step, source)), build_offline_config(), now=NOW)
        assert view.message.headline == good, step
        assert view.message.headline not in ("Your photos arrived but aren't in folders yet", "PhotoFlow didn't finish its last check")
        assert {tile.text for tile in view.tiles} == {"Up to date"}
    # The steps behind the failed one were skipped in that row; they left the check too.
    steps = [{"source": "personal", "step": "download", "outcome": "ok", "message": ""},
             {"source": "personal", "step": "thumbnails", "outcome": "crashed", "message": "OSError; see the audit log"},
             {"source": "personal", "step": "classify", "outcome": "skipped", "message": "not run: thumbnails crashed"}]
    view = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == good


def test_a_check_that_ended_early_for_no_known_reason_is_never_up_to_date():
    steps = [{"source": "personal", "step": "download", "outcome": "ok", "message": ""}]
    view = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == "PhotoFlow didn't finish its last check"
    assert view.message.button.label == "Try again"


def test_a_later_good_check_clears_the_trouble():
    steps = [{"source": name, "step": step, "outcome": "ok", "message": ""} for name in ("personal", "family") for step in ("download", "dates", "place")]
    view = build_view(_dashboard(last_sync=_run(6, "*", "sync", status="complete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == "Your photos are up to date" and {tile.text for tile in view.tiles} == {"Up to date"}


def test_a_stopped_check_picks_up_where_it_left_off():
    steps = [{"source": "personal", "step": "download", "outcome": "stopped", "message": ""}]
    view = build_view(_dashboard(last_sync=_run(5, "*", "sync", status="stopped", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == "Getting photos was stopped" and view.message.button.label == "Check now"
    assert view.message.tone is Tone.WAIT


def test_before_the_first_check_there_is_one_button_and_nothing_alarming():
    dashboard = _dashboard(sources=(), last_sync=None, empty=True, recent={7: 0, 30: 0})
    view = build_view(dashboard, build_offline_config(), now=NOW)
    assert view.message.headline == "PhotoFlow hasn't checked for photos yet" and view.message.button.label == "Check now"


def test_blocked_on_this_computer_is_red_and_asks_for_the_folder():
    view = build_view(_dashboard(), build_offline_config(), now=NOW, problem="unable to open database file")
    assert view.message.tone is Tone.BLOCKED and view.message.button.label == "Choose folder"
    assert not view.also and not view.tiles


def test_changed_and_held_photos_are_counted_in_plain_numbers():
    verify = (VerifyCard("personal", _run(3, "personal", "verify", checked=9, ok=7, missing=2, outstanding=2)),)
    view = build_view(_dashboard(verify=verify, held_by_reason={"low": 3}), build_offline_config(), now=NOW)
    assert view.message.headline == "Your photos are up to date"
    assert [row.title for row in view.also] == ["3 photos need a date", "2 photos in your folders were changed or removed"]
    assert [row.button.label for row in view.also] == ["Choose dates", "Put them back"]


# -- photos that came in but are not in folders yet --------------------------------------


def test_photos_that_are_downloaded_but_not_in_folders_are_a_plain_count_not_zero():
    config = build_offline_config()
    waiting = _dashboard(storage=StorageCard(StorageTotals(3168, 1, 0, 0), ()))
    assert build_view(waiting, config, now=NOW).footer == "3,168 photos downloaded, waiting to go into folders on the next check"
    both = _dashboard(storage=StorageCard(StorageTotals(120, 1, 8412, 1), ()))
    assert build_view(both, config, now=NOW).footer.endswith("and 120 more waiting to go into folders on the next check")
    filing = build_view(both, config, now=NOW, working=Working(stage="folders")).footer
    assert filing.endswith("and 120 more on their way into folders")
    held = _dashboard(storage=StorageCard(StorageTotals(3, 1, 8412, 1), ()), held_by_reason={"low": 3})
    assert "waiting" not in build_view(held, config, now=NOW).footer
    none = _dashboard(storage=StorageCard(StorageTotals(0, 0, 0, 0), ()))
    assert build_view(none, config, now=NOW).footer.startswith("No photos in ")
    for view in (waiting, both, none):
        assert "0 photos" not in build_view(view, config, now=NOW).footer


def test_older_photos_sit_under_the_people_with_the_day_they_were_added():
    view = build_view(_dashboard(recent={7: 0, 30: 0}), build_offline_config(), now=NOW)
    assert view.photos_title == "Added Oct 24" and view.photos_below


# -- working -----------------------------------------------------------------------------


def test_working_is_blue_with_stop_as_the_only_button_and_the_count_so_far():
    work = Working(person="family", arrived={"personal": 41, "family": 171}, finished=("personal",), fraction=0.3)
    view = build_view(_dashboard(), build_offline_config(), now=NOW, working=work)
    assert view.working and view.message.tone is Tone.WORKING
    assert view.message.headline == "Getting new photos from family..."
    assert view.message.detail == "212 so far. personal's are done: 41 new. You can keep using your computer."
    assert view.message.button.label == "Stop" and not view.also and view.nightly is None
    tiles = {tile.name: (tile.text, tile.tone) for tile in view.tiles}
    assert tiles == {"personal": ("Done, 41 new", Tone.GOOD), "family": ("Getting photos...", Tone.WORKING)}
    assert view.photos_title == "Arriving now"


def test_working_in_folders_and_stopping_and_a_short_job():
    config = build_offline_config()
    folders = build_view(_dashboard(), config, now=NOW, working=Working(stage="folders", arrived={"personal": 5}, fraction=0.7))
    assert folders.message.headline == "Putting your photos in folders..."
    assert folders.message.detail.startswith("Sorting 5 new photos by year and month.")
    stopping = build_view(_dashboard(), config, now=NOW, working=Working(stopping=True))
    assert stopping.message.headline == "Stopping..." and stopping.message.button is None
    short = build_view(_dashboard(), config, now=NOW, working=Working(words="Putting your photos back", stoppable=False))
    assert short.message.headline == "Putting your photos back..." and short.message.button is None


def test_you_finishing_first_reads_naturally():
    from photoflow.dashboard import SourceHealth

    dashboard = replace(_dashboard(), sources=(SourceHealth("You", "icloud", None, None, 0, False), SourceHealth("Nora", "icloud", None, None, 0, False)))
    view = build_view(dashboard, build_offline_config(), now=NOW, working=Working(person="Nora", arrived={"You": 41, "Nora": 171}, finished=("You",)))
    assert view.message.detail == "212 so far. Yours are done: 41 new. You can keep using your computer."


# -- photos arrived and something else did not -----------------------------------------------


def _arrived_but_not_all(partial=False):
    refusal = message_for(Reason.PROVIDER_PARTIAL_LISTING if partial else Reason.PROVIDER_NOT_ACTIVATED)
    steps = [
        {"source": "personal", "step": "download", "outcome": "failed", "message": refusal, "counts": {"in_period": 0 if not partial else 40, "failed": 0}},
        {"source": "family", "step": "download", "outcome": "failed", "message": "", "counts": {"in_period": 12, "failed": 2}},
        {"source": "personal", "step": "place", "outcome": "ok", "message": "", "counts": {"placed": 5}},
        {"source": "family", "step": "place", "outcome": "ok", "message": "", "counts": {"placed": 8}},
        {"source": "library", "step": "book-years", "outcome": "ok", "message": ""},
    ]
    return _run(5, "*", "sync", status="incomplete", steps=steps)


def test_photos_that_arrived_are_the_headline_and_what_did_not_is_said_per_person():
    view = build_view(_dashboard(last_sync=_arrived_but_not_all()), build_offline_config(), now=NOW)
    message = view.message
    assert message.tone is Tone.WAIT and message.headline == "13 new photos are in your library"
    assert message.detail == (
        "That's 5 from personal and 8 from family. "
        "iCloud refused to list personal's photos just now, and 2 of family's 12 photos couldn't be downloaded. "
        "Nothing is wrong with personal's photos, and the photos already downloaded are safe. "
        "PhotoFlow will try again tonight at 2:00 AM."
    )
    assert message.button.label == "Try again" and message.button.kind == "check"
    tiles = {tile.name: tile.text for tile in view.tiles}
    assert tiles == {"personal": "iCloud refused, will retry", "family": "Got 8, 2 didn't come"}
    assert not any(word in tile for tile in tiles.values() for word in ("Waiting", "Not finished"))


def test_the_owner_is_told_plainly_when_icloud_would_only_give_a_partial_list():
    view = build_view(_dashboard(last_sync=_arrived_but_not_all(partial=True)), build_offline_config(), now=NOW)
    assert "iCloud would only give a partial list of personal's photos" in view.message.detail
    assert "PhotoFlow got what it could and will check again." in view.message.detail
    assert {tile.name: tile.text for tile in view.tiles}["personal"] == "Got 5, will check again"


def test_a_refusal_alone_is_still_not_a_dead_run():
    view = build_view(_dashboard(last_sync=failed("personal", message=NOT_READY)), build_offline_config(), now=NOW)
    assert view.message.headline == "iCloud wouldn't list personal's photos just now"
    assert view.message.tone is Tone.WAIT and view.message.button.label == "Try again"
    assert {tile.name: tile.text for tile in view.tiles}["personal"] == "iCloud refused"
    assert view.message.apple_said == ("personal: iCloud refused to list this library just now.",)


# -- the cards while a check is running -----------------------------------------------------


REFUSED_MID_RUN = {"personal": ("failed", NOT_READY, 0)}


def test_a_person_iCloud_already_refused_never_reads_as_waiting_while_the_check_goes_on():
    work = Working(person="family", arrived={"family": 41}, ended=REFUSED_MID_RUN, fraction=0.3)
    view = build_view(_dashboard(), build_offline_config(), now=NOW, working=work)
    tiles = {tile.name: (tile.text, tile.tone) for tile in view.tiles}
    assert tiles["personal"] == ("iCloud refused, will retry", Tone.WAIT)
    assert tiles["family"] == ("Getting photos...", Tone.WORKING)
    assert "iCloud wouldn't list personal's photos just now, so PhotoFlow will try again." in view.message.detail
    assert view.message.headline == "Getting new photos from family..."


def test_every_card_mid_run_is_not_started_getting_done_with_a_count_or_what_went_wrong():
    people = ("personal", "family", "third")
    from photoflow.dashboard import SourceHealth

    dashboard = replace(_dashboard(), sources=tuple(SourceHealth(name, "icloud", None, None, 0, False) for name in people))
    before = build_view(dashboard, build_offline_config(), now=NOW, working=Working(person="personal"))
    assert {tile.name: tile.text for tile in before.tiles} == {"personal": "Getting photos...", "family": "Not started yet", "third": "Not started yet"}
    work = Working(
        person="third", arrived={"personal": 12, "family": 899, "third": 3}, finished=("personal",),
        ended={"family": ("failed", "", 12)},
    )
    view = build_view(dashboard, build_offline_config(), now=NOW, working=work)
    assert {tile.name: tile.text for tile in view.tiles} == {
        "personal": "Done, 12 new", "family": "Got 899, 12 didn't come", "third": "Getting photos...",
    }
    sign_in = build_view(dashboard, build_offline_config(), now=NOW, working=Working(person="third", ended={"family": ("needs_sign_in", "", 0)}))
    assert {tile.name: (tile.text, tile.tone) for tile in sign_in.tiles}["family"] == ("Needs to sign in", Tone.YOUR_TURN)
    assert "Waiting" not in {tile.text for tile in view.tiles}


def test_when_the_folders_stage_starts_a_refused_person_still_says_so():
    work = Working(stage="folders", arrived={"family": 3}, finished=("family",), ended=REFUSED_MID_RUN)
    view = build_view(_dashboard(), build_offline_config(), now=NOW, working=work)
    assert {tile.name: tile.text for tile in view.tiles}["personal"] == "iCloud refused, will retry"


# -- no state uses a banned word ----------------------------------------------------------


def _every_state():
    config = build_offline_config()
    from photoflow.dashboard import SourceHealth

    states = {
        "good": _dashboard(),
        "good-no-nightly": _dashboard(next_run=None),
        "never-checked": _dashboard(sources=(), last_sync=None, empty=True, recent={7: 0, 30: 0}),
        "sign-in": _problem_dashboard(),
        "throttled": _dashboard(last_sync=failed("personal", "family")),
        "not-ready": _dashboard(last_sync=failed("personal", message=NOT_READY)),
        "unknown": _dashboard(last_sync=failed("personal", message="boom")),
        "arrived-but-not-all": _dashboard(last_sync=_arrived_but_not_all()),
        "partial-list": _dashboard(last_sync=_arrived_but_not_all(partial=True)),
        "not-in-folders": _dashboard(last_sync=_later_step_failed("place", "personal")),
        "unfinished": _dashboard(last_sync=_run(5, "*", "sync", status="failed", steps=[])),
        "stopped": _dashboard(last_sync=_run(5, "*", "sync", status="stopped", steps=[])),
        "waiting-photos": _dashboard(storage=StorageCard(StorageTotals(3168, 1, 0, 0), ())),
        "changed": _dashboard(verify=(VerifyCard("personal", _run(3, "personal", "verify", checked=9, ok=7, missing=2, outstanding=2)),), held_by_reason={"low": 3}),
        "folder": _dashboard(sources=(SourceHealth("Camera", "local", _run(4, "Camera", "local"), _run(4, "Camera", "local"), 0, False),)),
    }
    return config, states


def _all_texts(view):
    texts = [view.message.headline, view.message.detail, view.message.button.label if view.message.button else "",
             view.footer, view.next_check, view.photos_title, *view.message.apple_said]
    for row in (*view.also, *([view.nightly] if view.nightly else [])):
        texts += [row.title, row.detail, row.button.label if row.button else ""]
    texts += [tile.text for tile in view.tiles] + [tile.name for tile in view.tiles if False]
    return [text for text in texts if text]


def test_no_state_uses_a_word_a_person_would_not():
    config, states = _every_state()
    for name, dashboard in states.items():
        for working in (None, Working(person="personal", arrived={"personal": 3}), Working(person="family", ended=REFUSED_MID_RUN), Working(stage="folders"), Working(words="Checking your photos", stoppable=False), Working(stopping=True)):
            view = build_view(dashboard, config, now=NOW, working=working)
            for text in _all_texts(view):
                assert not BANNED.search(text), f"{name}: {text!r}"
                assert "\u2014" not in text
        for problem in ("database is locked", "unable to open database file", "disk I/O error"):
            for text in _all_texts(build_view(dashboard, config, now=NOW, problem=problem)):
                assert not BANNED.search(text), f"{name}/{problem}: {text!r}"


def test_every_state_has_at_most_one_button_in_its_message_and_the_on_screen_words_are_clean(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.show()
        config, states = _every_state()
        window.home.apple_open = True
        for name, dashboard in states.items():
            window.home.render(dashboard)
            QCoreApplication.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            texts = [w.text() for w in (*window.home.findChildren(QLabel), *window.home.findChildren(QPushButton)) if w.text() and w.isVisibleTo(window.home)]
            for text in texts:
                assert not BANNED.search(text), f"{name}: {text!r}"
            assert "0 photos" not in " ".join(texts), name
        job = Job(JobKind.SYNC, "*")
        window.home.on_started(job)
        window.home.on_audit("sync.step_started", {"step": "download", "source": "personal"})
        window.home.on_audit("asset.downloaded", {"account": "personal", "filename": "IMG_1.HEIC"})
        window.home.on_audit("sync.step", {"step": "download", "source": "personal", "outcome": "ok"})
        window.home.on_audit("sync.step_started", {"step": "place", "source": "personal"})
        QCoreApplication.processEvents()
        texts = [w.text() for w in (*window.home.findChildren(QLabel), *window.home.findChildren(QPushButton)) if w.text() and w.isVisibleTo(window.home)]
        texts.append(window.home_working_text.text())
        for text in texts:
            assert not BANNED.search(text), repr(text)
        assert not [text for text in texts if re.search(r"\d+ of \d+|steps?\b|Last file", text)]
        window.home.on_finished(JobResult(job, RunStatus.OK, ExitCode.OK))
    finally:
        window.close()


def test_home_has_no_pills_cards_strip_or_log_pane(qapp):
    window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        window.show()
        window.home.render(_dashboard(last_sync=failed("personal", "family")))
        QCoreApplication.processEvents()
        assert not hasattr(window, "activity") and not hasattr(window, "log_drawer")
        pills = [w for w in window.home.findChildren(QLabel) if w.property("lattice") == "pill"]
        sections = [w for w in window.home.findChildren(QLabel) if w.property("lattice") == "section-label"]
        assert not pills and not sections
        names = {"Show log", "Details", "Library health", "Manage sources", "Download", "Import", "Sync now", "Change", "Open in Photos"}
        assert not names & {w.text() for w in window.home.findChildren(QPushButton)}
    finally:
        window.close()


def test_a_person_whose_list_was_only_partial_is_not_told_they_were_refused_mid_run():
    partial = {"personal": ("failed", message_for(Reason.PROVIDER_PARTIAL_LISTING), 0)}
    work = Working(person="family", arrived={"family": 41, "personal": 5}, ended=partial, fraction=0.3)
    view = build_view(_dashboard(), build_offline_config(), now=NOW, working=work)
    assert "iCloud would only give a partial list of personal's photos, so PhotoFlow will try again." in view.message.detail
    assert "wouldn't list" not in view.message.detail


# -- a check the person stopped ----------------------------------------------------


def _stopped_check():
    """The recorded shape: one person's list was partial, the other's download was stopped, the rest skipped."""
    partial = message_for(Reason.PROVIDER_PARTIAL_LISTING)
    steps = [
        {"source": "personal", "step": "download", "outcome": "failed", "message": partial, "counts": {"in_period": 715, "downloaded": 385, "failed": 0}},
        {"source": "family", "step": "download", "outcome": "stopped", "message": "Stopped. 3 in-flight transfer(s) were cancelled and will resume on the next run.", "counts": {"downloaded": 2}},
        {"source": "family", "step": "dates", "outcome": "skipped", "message": "Stopped by request"},
    ]
    return _run(60, "*", "sync", status="incomplete", steps=steps)


def _own_download(run_id, account, status, message):
    return _run(run_id, account, "download", status=status, message=message)


def test_a_stopped_check_says_so_and_the_stopped_person_is_not_up_to_date():
    from photoflow.dashboard import SourceHealth

    sync = _stopped_check()
    # The check's own downloads were opened after its row, so their ids are higher.
    mine = _own_download(61, "personal", "incomplete", message_for(Reason.PROVIDER_CONNECTION_ERROR))
    theirs = _own_download(62, "family", "complete", "")
    dashboard = _dashboard(
        last_sync=sync,
        sources=(SourceHealth("personal", "icloud", mine, None, 0, False), SourceHealth("family", "icloud", theirs, None, 0, False)),
    )
    view = build_view(dashboard, build_offline_config(), now=NOW)
    assert [tile.text for tile in view.tiles] == ["Partial list", "Stopped"]
    assert "online" not in view.message.headline + view.message.detail
    assert "partial list" in view.message.headline
    assert "You stopped this check, and it picks up where it left off next time." in view.message.detail


def test_a_stopped_check_with_nothing_else_wrong_is_the_message():
    steps = [{"source": "personal", "step": "download", "outcome": "stopped", "message": "Stopped after the current photo."}]
    view = build_view(_dashboard(last_sync=_run(60, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline == "Getting photos was stopped" and view.message.button.label == "Check now"


def test_a_later_separate_run_still_speaks_for_a_person():
    from photoflow.dashboard import SourceHealth

    sync = _stopped_check()
    later = replace(_own_download(70, "family", "complete", ""), started_at="2026-10-24T09:00:00+00:00")
    dashboard = _dashboard(last_sync=sync, sources=(SourceHealth("family", "icloud", later, later, 0, False),))
    assert [tile.text for tile in build_view(dashboard, build_offline_config(), now=NOW).tiles] == ["Up to date"]


def test_a_step_that_broke_before_the_stop_keeps_its_warning_beside_the_stopped_note():
    steps = [
        {"source": "personal", "step": "download", "outcome": "ok", "message": "", "counts": {"downloaded": 3}},
        {"source": "personal", "step": "dates", "outcome": "failed", "message": "could not read a file"},
        {"source": "personal", "step": "verify", "outcome": "skipped", "message": "Stopped by request"},
    ]
    view = build_view(_dashboard(last_sync=_run(60, "*", "sync", status="incomplete", steps=steps)), build_offline_config(), now=NOW)
    assert view.message.headline != "Getting photos was stopped"
    assert view.message.tone is not Tone.GOOD
    assert "You stopped this check, and it picks up where it left off next time." in view.message.detail
