"""What Home says, decided without any widget.

`build_view` turns the catalog's `Dashboard` (plus what the window knows about a
check in progress) into a `HomeView`: one status message with at most one
button, an "also" list that only exists when there is a second thing to do, a
tile per person, and the footer. `home.py` draws it and does nothing else, so
every sentence a person can read on Home is decided here or in
`photoflow.icloud.plain`, and the tests can read all of them without a window.

The voice is the redesign report's (section 4): people and photos, never the
machinery; every message ends in nothing to do, one button, or when it will
sort itself out. The report's vocabulary table (section 6) is the list of words
that must not appear; `tests/gui/test_home_plain.py` enforces it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import PurePath
from zoneinfo import ZoneInfo

from photoflow.gui import mismatch_model
from photoflow.gui.names import YOU, person_name
from photoflow.icloud.plain import (
    FALLBACK,
    NOT_IN_FOLDERS,
    PARTIAL_HEADLINE,
    PLAIN,
    REFUSED_HEADLINE,
    UNFINISHED,
    Action,
    PlainReason,
    Tone,
    plain_for_message,
)
from photoflow.icloud.reasons import Reason
from photoflow.outcome import (
    Facts,
    broken_steps,
    card_words,
    check_itself_finished,
    facts_from_steps,
    is_partial,
    is_refusal,
    summarize,
)

__all__ = [
    "AlsoRow",
    "Do",
    "HomeView",
    "Message",
    "Tile",
    "Working",
    "build_view",
    "busy_line",
    "clock",
    "folder_words",
    "last_checked_words",
    "next_check_words",
    "parse_scheduler_time",
]

#: Buttons Home can show, by what pressing them does. Home maps each to a call.
CHECK, SIGN_IN, STOP, DATES, REPAIR, REVIEW_FILES, CHOOSE_FOLDER, TURN_ON, SETTINGS, REFRESH, WRONG_FOLDER, SEE_LEFT = (
    "check",
    "sign_in",
    "stop",
    "dates",
    "repair",
    "review_files",
    "choose_folder",
    "turn_on",
    "settings",
    "refresh",
    "wrong_folder",
    "see_left",
)
#: The videos the folder scan moved out of the photos folder: show them, with the way to put them back.
VIDEOS_FOUND = "videos_found"

STOPPED_NOTE = "You stopped this check, and it picks up where it left off next time."
SCHEDULER_FORMATS = ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S")
#: A steady check every night is what "tonight" means up to this hour of the next morning.
SMALL_HOURS = 5
EVENING_HOUR = 18


@dataclass(frozen=True)
class Do:
    """A button: its words, what it does, and who it is for."""

    label: str
    kind: str
    arg: str | None = None


@dataclass(frozen=True)
class Message:
    """The one status message at the top of Home."""

    tone: Tone
    headline: str
    detail: str = ""
    button: Do | None = None
    #: One plain line per person, behind "What Apple said". Empty means no door.
    apple_said: tuple[str, ...] = ()


@dataclass(frozen=True)
class AlsoRow:
    """A second thing to do (or the nightly-check offer): a line, its reason and one button."""

    icon: str
    title: str
    detail: str
    button: Do | None
    tone: Tone = Tone.YOUR_TURN


@dataclass(frozen=True)
class Tile:
    """One person (or folder): a name, a coloured dot and two or three words."""

    name: str
    text: str
    tone: Tone


@dataclass(frozen=True)
class Working:
    """What the window knows about a check in progress. Home keeps this up to date from the engine's events."""

    #: "photos" while getting them, "folders" while putting them in folders, "other" for a single short job.
    stage: str = "photos"
    #: The person being fetched right now, if any.
    person: str = ""
    #: New photos so far, per person, and the people whose photos are all in.
    arrived: dict[str, int] = field(default_factory=dict)
    finished: tuple[str, ...] = ()
    #: Fraction of the whole check done, 0 to 1, or None when it cannot be told.
    fraction: float | None = None
    #: For a short job that is not getting photos ("Putting your photos back").
    words: str = ""
    stopping: bool = False
    stoppable: bool = True
    #: People whose photos were asked for and did not end well in this check: `{person: (outcome, message, failed)}`.
    #: A person iCloud refused is here, so their card never reads as still waiting.
    ended: dict[str, tuple[str, str, int]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.arrived.values())


#: How Home's line under a greyed button ends.
BUTTONS_COME_BACK = "The buttons here come back when it is done."


def busy_line(words: str, *, waiting: bool = False) -> str:
    """The one line under a greyed button: what is going on right now, and that the buttons come back.

    `words` is the work in a person's words ("Saving a photo's date"), or
    empty when Home was not told what it is. `waiting` says the work has
    not started yet: it is behind something else PhotoFlow is doing.
    """
    if not words:
        what = "PhotoFlow is finishing something"
    else:
        what = f"{words} is waiting its turn" if waiting else f"{words} right now"
    return f"{what}. {BUTTONS_COME_BACK}"


#: The background preparation's pass in hand, in a person's words the documented contract.
PREPARING_WORDS = {
    "library": "looking through your folders",
    "albums": "book years",
    "thumbnails": "pictures",
    "classify": "screenshots and documents",
    "variants": "look-alikes",
    "faces": "faces",
    "index": "search words",
    "suggest": "event ideas",
}
#: The slow re-hash of every file is not "getting ready": it has its own sentence.
_CHECKING_STAGE = "verify"


@dataclass(frozen=True)
class PrepareLine:
    """Home's one line about the background preparation: the words, how full the bar is, and what the button does."""

    text: str
    #: 0 to 1, or None when there is no "of how many" to show.
    fraction: float | None
    paused: bool

    @property
    def button(self) -> str:
        return "Resume" if self.paused else "Pause"


def prepare_line(progress) -> PrepareLine | None:
    """The line for a `photoflow.prepare.Progress`, or None when there is nothing to say.

    "Getting your photos ready: pictures, 12,400 of 31,000". Plain words
    and counts only, never a path or a file name.
    """
    if progress is None or not getattr(progress, "active", False):
        return None
    paused = progress.state == "paused"
    stage, done, total = progress.stage, int(progress.done), int(progress.total)
    counts = f"{done:,} of {total:,}" if total > 0 else ""
    fraction = min(1.0, done / total) if total > 0 else None
    if stage == _CHECKING_STAGE:
        text = "Making sure every photo is still in its place" + (f": {counts}" if counts else "")
        if paused:
            text = "Paused. " + text
        return PrepareLine(text, fraction, paused)
    words = PREPARING_WORDS.get(stage, "")
    detail = ", ".join(part for part in (words, counts) if part)
    if paused:
        text = "Getting your photos ready is paused" + (f": {detail}" if detail else ".")
    else:
        text = "Getting your photos ready" + (f": {detail}" if detail else "...")
    return PrepareLine(text, fraction, paused)


@dataclass(frozen=True)
class HomeView:
    message: Message
    also: tuple[AlsoRow, ...] = ()
    nightly: AlsoRow | None = None
    tiles: tuple[Tile, ...] = ()
    #: "8,412 photos in Pictures › PhotoFlow", or the plain count of photos that have not reached folders.
    footer: str = ""
    #: "Checks again tonight at 2:00 AM", or empty.
    next_check: str = ""
    #: The newest-photos heading ("New this week", "Added Nov 2"), or empty when there is nothing to show.
    photos_title: str = ""
    #: True when those photos are not from this week, so they sit under the people tiles.
    photos_below: bool = False
    #: How many of the newest photos the dashboard says arrived, so Home knows how many to draw.
    photos_count: int = 0
    working: bool = False


# ----------------------------------------------------------------------
# Time, in the computer's own style (12-hour clock, "today at 9:50 AM")
# ----------------------------------------------------------------------


def clock(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def _day(moment: datetime, now: datetime) -> str:
    gap = (moment.date() - now.date()).days
    if gap == 0:
        return "today"
    if gap == -1:
        return "yesterday"
    if gap == 1:
        return "tomorrow"
    text = f"{moment:%b} {moment.day}"
    return text if moment.year == now.year else f"{text}, {moment.year}"


def last_checked_words(stamp: str | None, timezone: str, now: datetime | None = None) -> str:
    """"today at 9:50 AM", "yesterday at 9:50 AM", "Nov 2 at 9:50 AM"; empty when there is no stamp."""
    if not stamp:
        return ""
    zone = ZoneInfo(timezone)
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    moment = moment.astimezone(zone)
    return f"{_day(moment, now or datetime.now(zone))} at {clock(moment)}"


def parse_scheduler_time(text: str | None) -> datetime | None:
    """A time as Task Scheduler prints it (local, no zone), or None."""
    for pattern in SCHEDULER_FORMATS:
        try:
            return datetime.strptime((text or "").strip(), pattern)
        except ValueError:
            continue
    return None


def next_check_words(text: str | None, timezone: str, now: datetime | None = None) -> str:
    """"tonight at 2:00 AM", "tomorrow at 2:00 AM", "Nov 30 at 2:00 AM"; empty when no check is planned."""
    moment = parse_scheduler_time(text)
    if moment is None:
        return ""
    local_now = (now or datetime.now(ZoneInfo(timezone))).replace(tzinfo=None)
    gap = (moment.date() - local_now.date()).days
    if gap == 0 and moment.hour >= EVENING_HOUR or gap == 1 and moment.hour < SMALL_HOURS:
        day = "tonight"
    else:
        day = _day(moment, local_now)
    return f"{day} at {clock(moment)}"


def folder_words(path) -> str:
    """The last two folders of a path, the way a person names it: "Pictures › PhotoFlow"."""
    parts = [part for part in PurePath(str(path).replace("\\", "/")).parts if part not in ("/", "\\")]
    parts = [part.rstrip(":") + (":" if part.endswith(":") else "") for part in parts]
    return " › ".join(parts[-2:]) if parts else "your photos folder"


def _count(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _names(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


# ----------------------------------------------------------------------
# One person's state, from the last check
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class _State:
    name: str
    plain: PlainReason
    tile: str
    tone: Tone
    #: True when this is trouble worth a message (not a fresh person, not a stopped check).
    trouble: bool


def _steps(run) -> list[dict]:
    steps = run.counts.get("steps") if run is not None else None
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _import_step(run, name: str) -> dict | None:
    for step in _steps(run):
        if step.get("source") == name and step.get("step") in ("download", "import-local"):
            return step
    return None


#: The steps that put downloaded photos in their folders. One of them failing means photos arrived and are not where they belong.
#: The book years are not one of them any more the documented contract: they are albums, made in the background, and move no photo.
LANDING_STEPS = ("dates", "place")
_BROKEN = ("failed", "crashed")


def _landing_failures(run) -> list[str]:
    """The sources (a person, or `library` for the book years) whose photos-into-folders step broke in this check."""
    return [str(step.get("source")) for step in _steps(run) if step.get("step") in LANDING_STEPS and step.get("outcome") in _BROKEN]


_GOOD = PLAIN[Reason.AUTH_OK]
_STOPPED = PLAIN[Reason.CANCELLED]


def _state_from_outcome(name: str, outcome: str, message: str, facts: Facts | None = None) -> _State | None:
    if outcome == "ok":
        return _State(name, _GOOD, "Up to date", Tone.GOOD, False)
    if outcome == "needs_sign_in":
        plain = PLAIN[Reason.AUTH_MFA_REQUIRED]
        return _State(name, plain, plain.tile, plain.tone, True)
    if outcome == "stopped" or (outcome == "skipped" and message == "Stopped by request"):
        return _State(name, _STOPPED, _STOPPED.tile, Tone.WAIT, False)
    if outcome in ("failed", "crashed"):
        plain = plain_for_message(message)
        tile = plain.tile
        if facts is not None and (facts.failed or facts.arrived):
            # What came in and what did not is the true thing to say about this person.
            tile = card_words(outcome, message, facts.arrived, facts.failed)[0]
        return _State(name, plain, tile, plain.tone, True)
    return None


def _after(run, last_sync) -> bool:
    """True when `run` is a later, separate run than the check, not one of the check's own downloads.

    A check opens its own row first, so its downloads always have higher ids.
    They are the check's steps, and the steps say how each ended (including
    "stopped"), so only a run that started after the check ended is newer.
    """
    if run.id <= last_sync.id:
        return False
    if not last_sync.finished_at or not run.started_at:
        return True
    try:
        began = datetime.fromisoformat(run.started_at)
        ended = datetime.fromisoformat(last_sync.finished_at)
    except ValueError:
        return True
    if began.tzinfo is None:
        began = began.replace(tzinfo=UTC)
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=UTC)
    return began > ended


def _was_stopped(last_sync) -> bool:
    """True when the person stopped the latest check, however its other steps ended."""
    if last_sync is None:
        return False
    if last_sync.status == "stopped":
        return True
    return any(
        step.get("outcome") == "stopped" or (step.get("outcome") == "skipped" and step.get("message") == "Stopped by request")
        for step in _steps(last_sync)
    )


def _has_broken_step(last_sync) -> bool:
    """True when any step of the check failed or crashed, whoever it belonged to.

    Only the steps a check has (`outcome.CHECK_STEPS`): an older check's
    row also lists the passes that are now background preparation, and one
    of those failing never meant the photos were not got and filed.
    """
    return bool(broken_steps(_steps(last_sync)))


def _source_state(source, last_sync, signed_in_since) -> _State:
    name = source.name
    if source.needs_sign_in and not signed_in_since(source):
        plain = PLAIN[Reason.AUTH_MFA_REQUIRED]
        return _State(name, plain, plain.tile, plain.tone, True)
    if source.needs_sign_in:
        # Signed in since that check: the photos are still to come, nothing is wrong.
        return _State(name, _GOOD, "Ready to check", Tone.WAIT, False)
    run = source.last_run
    newer = run is not None and (last_sync is None or _after(run, last_sync))
    if not newer:
        step = _import_step(last_sync, name)
        if step is not None:
            state = _state_from_outcome(
                name, str(step.get("outcome")), str(step.get("message") or ""), facts_from_steps(_steps(last_sync)).get(name)
            )
            if state is not None:
                if state.tone is Tone.GOOD and name in _landing_failures(last_sync):
                    return _State(name, NOT_IN_FOLDERS, NOT_IN_FOLDERS.tile, NOT_IN_FOLDERS.tone, True)
                return state
    if run is None or not run.finished:
        return _State(name, FALLBACK, "Not checked yet", Tone.WAIT, False)
    if run.status == "complete":
        return _State(name, _GOOD, "Up to date", Tone.GOOD, False)
    if run.status == "stopped":
        return _State(name, _STOPPED, _STOPPED.tile, Tone.WAIT, False)
    if run.status == "needs_sign_in":
        plain = PLAIN[Reason.AUTH_MFA_REQUIRED]
        return _State(name, plain, plain.tile, plain.tone, True)
    message = str(run.counts.get("message") or "")
    plain = plain_for_message(message)
    return _State(name, plain, plain.tile, plain.tone, True)


# ----------------------------------------------------------------------
# The view
# ----------------------------------------------------------------------


def _waiting_words(working, into: str = "") -> str:
    """Where downloaded photos not yet in folders stand: on their way only while a run is filing them."""
    if working is not None:
        return f"on their way into {into}" if into else "on their way into folders"
    return "waiting to go into folders on the next check"


def _retry_words(next_check: str) -> str:
    return f"PhotoFlow will try again {next_check}." if next_check else "Try again in a little while."



def _fill(text: str, key: str, retry: str) -> str:
    """Fill a plain-words template. "You" is a person like the others, so the grammar follows it."""
    name = person_name(key)
    whose = "your" if name == YOU else f"{name}'s"
    who = "you" if name == YOU else name
    return text.format(name=name, who=who, whose=whose, needs="need" if name == YOU else "needs", retry=retry).strip()


def _sign_in_label(key: str) -> str:
    name = person_name(key)
    return "Sign in" if name == YOU else f"Sign in for {name}"


def catalog_problem(problem: str) -> Message:
    reason = (problem or "").lower()
    if "locked" in reason:
        return Message(
            Tone.YOUR_TURN,
            "PhotoFlow is open in another window",
            "Close it, then try again. Nothing is lost.",
            Do("Try again", REFRESH),
        )
    if "unable to open" in reason or "no such file" in reason or "cannot open" in reason:
        return Message(
            Tone.BLOCKED,
            "PhotoFlow can't find your photos folder",
            "Is the drive plugged in? Your photos aren't lost.",
            Do("Choose folder", CHOOSE_FOLDER),
        )
    return Message(
        Tone.BLOCKED,
        "PhotoFlow can't read its list of your photos",
        "Your photos aren't lost. Try again, and if it keeps happening, tell whoever helps you with PhotoFlow.",
        Do("Try again", REFRESH),
    )


def working_message(work: Working, tiles_names: list[str]) -> Message:
    stop = Do("Stop", STOP) if work.stoppable and not work.stopping else None
    if work.stopping:
        return Message(Tone.WORKING, "Stopping...", "Finishing the photo it is on, so nothing is left half done.")
    if work.words:
        return Message(Tone.WORKING, work.words + "...", "You can keep using your computer.", stop)
    if work.stage == "folders":
        count = work.total
        detail = f"Sorting {_count(count, 'new photo', 'new photos')} by year and month. " if count else ""
        return Message(Tone.WORKING, "Putting your photos in folders...", detail + "You can keep using your computer.", stop)
    shown_person = person_name(work.person) if work.person else ""
    if shown_person == YOU:
        head = "Getting your new photos..."
    else:
        head = f"Getting new photos from {shown_person}..." if shown_person else "Getting new photos..."
    parts = []
    if work.total:
        parts.append(f"{work.total:,} so far.")
    done = [name for name in work.finished if name in work.arrived or name in tiles_names]
    if done:
        got = sum(work.arrived.get(name, 0) for name in done)
        shown_done = [person_name(name) for name in done]
        if shown_done == [YOU]:
            who = "Yours are"
        elif len(done) == 1:
            who = f"{shown_done[0]}'s are"
        else:
            who = f"{_names(shown_done)} are"
        parts.append(f"{who} done: {got:,} new.")
    for name, (outcome, message, _failed) in work.ended.items():
        if is_refusal(message) or is_partial(message):
            whose = "your" if person_name(name) == YOU else f"{person_name(name)}'s"
            headline = PARTIAL_HEADLINE if is_partial(message) else REFUSED_HEADLINE
            parts.append(f"{headline.format(whose=whose)}, so PhotoFlow will try again.")
    parts.append("You can keep using your computer.")
    return Message(Tone.WORKING, head, " ".join(parts), stop)


def _shown(tile: Tile) -> Tile:
    """The tile with the person's name as the window shows it. The stored key stays inside this module."""
    return Tile(person_name(tile.name), tile.text, tile.tone)


def _working_tile(name: str, work: Working, base: Tile) -> Tile:
    """One person's card while a check is going: not started, getting photos, done with a count, or what went wrong."""
    if name in work.finished:
        return Tile(name, f"Done, {work.arrived.get(name, 0):,} new", Tone.GOOD)
    if name in work.ended:
        outcome, message, failed = work.ended[name]
        text, tone = card_words(outcome, message, work.arrived.get(name, 0), failed)
        return Tile(name, text, Tone(tone))
    if name == work.person:
        return Tile(name, "Getting photos...", Tone.WORKING)
    if work.stage == "photos":
        return Tile(name, "Not started yet", Tone.WAIT)
    return Tile(name, base.text, base.tone)


def _files_rows(dashboard, local_names: set[str]) -> list[AlsoRow]:
    """Library files that were changed or removed: one row, the way the person counts them."""
    missing = changed = outstanding = 0
    repairable: list[str] = []
    for check in dashboard.verify:
        if not check.outstanding:
            continue
        outstanding += check.outstanding
        if check.outstanding != check.missing + check.modified:
            continue
        missing += check.missing
        changed += check.modified
        if check.missing and check.source not in local_names:
            repairable.append(check.source)
    if not outstanding:
        return []
    title = f"{_count(outstanding, 'photo', 'photos')} in your folders {'was' if outstanding == 1 else 'were'} changed or removed"
    if repairable and not changed:
        return [AlsoRow("files", title, "PhotoFlow can put them back from iCloud.", Do("Put them back", REPAIR, ",".join(repairable)))]
    return [AlsoRow("files", title, "PhotoFlow noticed when it last checked.", Do("Take a look", REVIEW_FILES))]


def build_view(
    dashboard,
    config,
    *,
    signed_in_since=lambda source: False,
    now: datetime | None = None,
    problem: str | None = None,
    working: Working | None = None,
    nightly_note: str = "",
) -> HomeView:
    """Everything Home shows, from the catalog read and what is happening right now.

    `signed_in_since(source)` says the person has signed that source in since
    its last check. `problem` is the catalog read's error text when it failed.
    `nightly_note` replaces the nightly row's second line (for example after a
    failed attempt to turn the check on).
    """
    zone = ZoneInfo(dashboard.timezone)
    now = now or datetime.now(zone)
    local_names = {source.name for source in dashboard.sources if source.kind == "local"}
    next_check = next_check_words(dashboard.next_run, dashboard.timezone, now)
    retry = _retry_words(next_check)

    states = [_source_state(source, dashboard.last_sync, signed_in_since) for source in dashboard.sources]
    tiles = [Tile(state.name, state.tile, state.tone) for state in states]
    names = [state.name for state in states]

    totals = dashboard.storage.totals
    waiting = max(0, totals.staging_files - dashboard.held)
    folder = folder_words(config.library_root) if config is not None else "your photos folder"
    if totals.library_files:
        footer = f"{_count(totals.library_files, 'photo', 'photos')} in {folder}"
        if waiting:
            footer += f", and {waiting:,} more {_waiting_words(working)}"
    elif waiting:
        footer = f"{_count(waiting, 'photo', 'photos')} downloaded, {_waiting_words(working, into=folder)}"
    else:
        footer = f"No photos in {folder} yet"

    added = dashboard.recent.get(7, 0)
    photos_title, photos_below = "", False
    if added:
        photos_title = "New this week"
    else:
        done = [state.last_successful for state in dashboard.sources if state.last_successful is not None]
        stamps = [run.finished_at or run.started_at for run in done]
        stamp = max(stamps) if stamps else ""
        if stamp and totals.library_files:
            try:
                moment = datetime.fromisoformat(stamp)
                moment = (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(zone)
                photos_title = f"Added {moment:%b} {moment.day}"
                photos_below = True
            except ValueError:
                pass

    if working is not None:
        message = working_message(working, names)
        tiles = [_working_tile(tile.name, working, tile) for tile in tiles]
        return HomeView(
            message,
            tiles=tuple(_shown(tile) for tile in tiles),
            footer=footer,
            photos_title="Arriving now" if working.total else photos_title,
            photos_below=False if working.total else photos_below,
            photos_count=added,
            working=True,
        )

    if problem is not None:
        return HomeView(catalog_problem(problem), footer=footer)

    # -- who needs what ---------------------------------------------------
    sign_ins = [state for state in states if state.plain.action is Action.SIGN_IN]
    others = [state for state in states if state.trouble and state.plain.action is not Action.SIGN_IN]
    last = dashboard.last_sync
    if not sign_ins and not others and last is not None:
        # The whole latest check decides, not just the downloads: a later step can fail on its own.
        if any(source not in names for source in _landing_failures(last)):
            others.append(_State("PhotoFlow", NOT_IN_FOLDERS, NOT_IN_FOLDERS.tile, NOT_IN_FOLDERS.tone, True))
        elif (
            last.status in ("incomplete", "failed")
            and not check_itself_finished(_steps(last))
            and (not _was_stopped(last) or _has_broken_step(last))
        ):
            # A stop never hides a step that broke: the warning stays and the stopped note joins it.
            # A check from before the documented contract whose only trouble was a pass that is now background
            # preparation got and filed every photo: it is not a check that did not finish.
            others.append(_State("PhotoFlow", UNFINISHED, UNFINISHED.tile, UNFINISHED.tone, True))
    rank = {Tone.BLOCKED: 0, Tone.YOUR_TURN: 1, Tone.WAIT: 2}
    others.sort(key=lambda state: rank.get(state.tone, 3))

    also: list[AlsoRow] = []
    apple_said: tuple[str, ...] = ()
    was_stopped = _was_stopped(last)
    stopped = was_stopped and not sign_ins and not others

    if sign_ins:
        first = sign_ins[0]
        message = Message(
            Tone.YOUR_TURN,
            _fill(first.plain.headline, first.name, retry),
            _fill(first.plain.detail, first.name, retry),
            Do(_sign_in_label(first.name), SIGN_IN, first.name),
        )
        for more in sign_ins[1:]:
            also.append(
                AlsoRow(
                    "person",
                    _fill(more.plain.headline, more.name, retry),
                    "Have their iPhone nearby for a code.",
                    Do(_sign_in_label(more.name), SIGN_IN, more.name),
                )
            )
        # A second, different trouble does not get its own headline; the tile says it.
    elif others and last is not None and all(state.plain.tone is Tone.WAIT for state in others) and (
        summary := summarize(facts_from_steps(_steps(last)), name_of=person_name, retry=retry)
    ):
        # Photos arrived, and something else did not: say both, per person, in one message.
        apple_said = tuple(
            f"{person_name(state.name)}: {_fill(state.plain.apple_said, state.name, retry)}"
            for state in others
            if state.plain.apple_said
        )
        message = Message(Tone.WAIT, summary.headline, summary.detail, Do("Try again", CHECK), apple_said)
    elif others:
        first = others[0]
        if len(others) > 1 and "{" in first.plain.headline:
            # Several people, and the first one's headline names them: say it for everyone.
            generic = PLAIN[Reason.PROVIDER_UNAVAILABLE]
            first = _State(first.name, generic, first.tile, generic.tone, True)
        said = tuple(
            f"{person_name(state.name)}: {_fill(state.plain.apple_said, state.name, retry)}"
            for state in others
            if state.plain.apple_said and state.plain.tone is Tone.WAIT
        )
        apple_said = said
        button = Do("Try again", CHECK) if first.plain.action is Action.TRY_AGAIN else None
        message = Message(
            first.tone,
            _fill(first.plain.headline, first.name, retry),
            _fill(first.plain.detail, first.name, retry),
            button,
            apple_said,
        )
    elif stopped:
        message = Message(
            Tone.WAIT,
            "Getting photos was stopped",
            "Check now picks up where it left off.",
            Do("Check now", CHECK),
        )
    elif dashboard.empty or (last is None and all(state.tile == "Not checked yet" for state in states)):
        message = Message(
            Tone.WAIT,
            "PhotoFlow hasn't checked for photos yet",
            "Check now to get your first photos.",
            Do("Check now", CHECK),
        )
    else:
        stamp = (last.finished_at or last.started_at) if last is not None else None
        if stamp is None:
            stamps = [
                run.finished_at or run.started_at
                for run in (source.last_successful for source in dashboard.sources)
                if run is not None
            ]
            stamp = max(stamps) if stamps else None
        when = last_checked_words(stamp, dashboard.timezone, now)
        lines = []
        if when:
            lines.append(f"Last checked {when}.")
        lines.append(
            f"{_count(added, 'new photo', 'new photos')} came in this week." if added else "No new photos this week."
        )
        message = Message(Tone.GOOD, "Your photos are up to date", " ".join(lines), Do("Check now", CHECK))

    if was_stopped and not stopped:
        # Trouble headlines the message, but the person still needs to hear the check was stopped.
        message = replace(message, detail=f"{message.detail} {STOPPED_NOTE}".strip())

    # -- a second thing to do ---------------------------------------------
    if dashboard.held:
        held = dashboard.held
        also.append(
            AlsoRow(
                "calendar",
                f"{_count(held, 'photo needs', 'photos need')} a date",
                "PhotoFlow couldn't tell when they were taken.",
                Do("Choose dates", DATES),
            )
        )
    wrong = getattr(dashboard, "wrong_folder", 0)
    if wrong:
        # Quiet: a row like the one above, never a problem message, no pop-up and no sound.
        also.append(
            AlsoRow(
                "folder",
                mismatch_model.notice_title(wrong),
                mismatch_model.notice_detail(wrong),
                Do("Take a look", WRONG_FOLDER),
                Tone.WAIT,
            )
        )
    elif getattr(dashboard, "wrong_folder_left", 0):
        # Nothing is in question, but photos were left where they are: keep the way back to take one back.
        left = dashboard.wrong_folder_left
        also.append(
            AlsoRow(
                "folder",
                mismatch_model.left_title(left),
                "PhotoFlow doesn't mention them. You can look at them again.",
                Do("See them", SEE_LEFT),
                Tone.WAIT,
            )
        )
    found = getattr(dashboard, "videos_found", 0)
    if found:
        also.append(
            AlsoRow(
                "folder",
                f"{_count(found, 'video', 'videos')} you put in your photos folder "
                f"{'was' if found == 1 else 'were'} moved to your videos folder",
                "Same year and month, in the videos folder. You can put them back.",
                Do("Show them", VIDEOS_FOUND),
                Tone.WAIT,
            )
        )
    if getattr(dashboard, "videos_unreachable", False):
        waiting = getattr(dashboard, "videos_waiting", 0)
        also.append(
            AlsoRow(
                "folder",
                "Your videos folder can't be reached",
                (f"{_count(waiting, 'new video is', 'new videos are')} waiting for it. " if waiting else "New videos will wait for it. ")
                + "Photos carry on as usual.",
                Do("Open Settings", SETTINGS),
                Tone.WAIT,
            )
        )
    also.extend(_files_rows(dashboard, local_names))
    # Trouble beyond the headline (another person, a different reason) is told by that person's tile.

    nightly = None
    if config is not None and not dashboard.next_run:
        nightly = AlsoRow(
            "moon",
            "PhotoFlow only checks when you ask",
            nightly_note or "Turn on nightly checks and new photos arrive on their own.",
            Do("Turn on", TURN_ON),
            Tone.WAIT,
        )

    return HomeView(
        message,
        also=tuple(also),
        nightly=nightly,
        tiles=tuple(_shown(tile) for tile in tiles),
        footer=footer,
        next_check=f"Checks again {next_check}" if next_check else "",
        photos_title=photos_title,
        photos_below=photos_below,
        photos_count=added,
    )
