"""What a check came to, in the words of the person who owns the photos. No Qt.

A check can move and verify every photo it got and still have one account's
download refused or a few downloads fail. The step list says "failed" for
those, and reading it as a whole makes a check that put thousands of photos in
the library look dead. This module reads the step results the check recorded
(the same dicts `SyncReport.counts()` stores and the `sync.step` event
carries) and says, per person, what is true: how many new photos are in the
library, how many could not be downloaded, and whose photos iCloud refused to
list. Home, the tiles, the toast and the activity line all ask here, so a
refusal reads the same everywhere. The full detail stays in the log.

Nothing here reads a provider's own words: a refusal is recognised by the
fixed message `icloud/reasons.py` stored for it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from photoflow.icloud.plain import PLAIN, REFUSED_TILE, plain_for_message, reason_for_message
from photoflow.icloud.reasons import Reason

__all__ = [
    "CHECK_STEPS",
    "Facts",
    "REFUSAL_REASONS",
    "Summary",
    "broken_steps",
    "card_words",
    "check_itself_finished",
    "facts_from_steps",
    "is_partial",
    "is_refusal",
    "plain_line",
    "summarize",
    "toast_words",
]

#: Reasons that mean iCloud answered the request to list a library with a refusal. An answer PhotoFlow could not read, or a service that was down, is not one: that may be PhotoFlow's side.
REFUSAL_REASONS = frozenset({Reason.PROVIDER_NOT_ACTIVATED})
GETTING_STEPS = ("download", "import-local")
#: The steps of a check the documented contract; `photoflow.sync.STEPS`). A check row
#: written before that decision also lists the passes that have since left
#: the check (`book-years`, `verify`, `thumbnails`, `classify`, `variants`,
#: `faces`, `index`). One of those failing is not a check that did not
#: finish: the photos were got and filed, and the pass is the background
#: preparation's to do again.
CHECK_STEPS = (*GETTING_STEPS, "dates", "place")
_BROKEN = ("failed", "crashed")


def broken_steps(steps: Iterable[Mapping]) -> list[Mapping]:
    """The steps of a check that failed or crashed. A pass that is no longer a step of a check is never one."""
    return [
        step
        for step in steps
        if isinstance(step, Mapping) and step.get("outcome") in _BROKEN and step.get("step") in CHECK_STEPS
    ]


@dataclass(frozen=True)
class Facts:
    """What one person's photos did in a check."""

    key: str
    #: New photos that reached the library in this check.
    arrived: int = 0
    #: Photos in the period iCloud listed, so "12 of 911" can be said.
    in_period: int = 0
    #: Photos that could not be downloaded.
    failed: int = 0
    #: iCloud declined to list this person's photos at all.
    refused: bool = False
    #: iCloud would only give a partial list, so PhotoFlow got what it could.
    partial: bool = False
    #: The download step broke for a reason that is neither a refusal nor a partial list (a lost connection, a rejected sign-in).
    other: bool = False

    @property
    def trouble(self) -> bool:
        return self.refused or self.partial or self.other or self.failed > 0

    @property
    def declined(self) -> bool:
        """iCloud declined to list this person's photos and nothing else went wrong for them."""
        return (self.refused or self.partial) and not self.other and self.failed == 0


@dataclass(frozen=True)
class Summary:
    headline: str
    detail: str

    def line(self) -> str:
        return f"{self.headline}. {self.detail}".strip()


def is_partial(message: str | None) -> bool:
    """True for a stored step message that says iCloud would only give a partial list."""
    return reason_for_message(message) is Reason.PROVIDER_PARTIAL_LISTING


def is_refusal(message: str | None) -> bool:
    """True for a stored step message that says iCloud declined to list or answer."""
    return reason_for_message(message) in REFUSAL_REASONS


def check_itself_finished(steps: Iterable[Mapping]) -> bool:
    """True when every step that did not end well is a pass that has since left the check.

    A check row written before the documented contract is `incomplete` when, say, its
    thumbnail step failed and the steps behind it were skipped, although
    every photo was got and filed. Such a row is a finished check with
    background work left over, and reads as one. False when nothing went
    wrong at all (there is then nothing to explain away) and when any step
    of the check proper did not end `ok`.
    """
    troubled = [step for step in steps if isinstance(step, Mapping) and step.get("outcome") != "ok"]
    return bool(troubled) and all(step.get("step") not in CHECK_STEPS for step in troubled)


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def facts_from_steps(steps: Iterable[Mapping]) -> dict[str, Facts]:
    """One `Facts` per person from the step dicts of a check, in the order they first appear."""
    arrived: dict[str, int] = {}
    in_period: dict[str, int] = {}
    failed: dict[str, int] = {}
    refused: set[str] = set()
    partial: set[str] = set()
    other: set[str] = set()
    order: list[str] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        key = str(step.get("source") or "")
        name = step.get("step")
        counts = step.get("counts") if isinstance(step.get("counts"), Mapping) else {}
        if name in GETTING_STEPS:
            if key not in order:
                order.append(key)
            in_period[key] = _int(counts.get("in_period"))
            failed[key] = _int(counts.get("failed"))
            if step.get("outcome") in _BROKEN and is_refusal(str(step.get("message") or "")):
                refused.add(key)
            elif step.get("outcome") in _BROKEN and is_partial(str(step.get("message") or "")):
                partial.add(key)
            elif step.get("outcome") in _BROKEN and not failed[key]:
                other.add(key)
        elif name == "place":
            arrived[key] = _int(counts.get("placed"))
            if key not in order:
                order.append(key)
    return {
        key: Facts(key, arrived.get(key, 0), in_period.get(key, 0), failed.get(key, 0), key in refused, key in partial, key in other)
        for key in order
        if key
    }


def _display(name_of: Callable[[str], str] | None) -> Callable[[str], str]:
    return name_of if name_of is not None else _default_name


def _default_name(key: str) -> str:
    """How a person is named when no window has given them another name.

    The same rule as `photoflow.gui.names` (an account an older install called
    `primary` is "You"); the window passes its own renames in as `name_of`.
    The core cannot import the window, so the one rule is repeated here.
    """
    return "You" if key.strip().casefold() == "primary" else key


def _whose(name: str) -> str:
    return "your" if name == "You" else f"{name}'s"


def _count(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _join(parts: list[str], *, clauses: bool = False) -> str:
    """"a", "a and b", "a, b and c"; with `clauses`, "a, and b" so two whole clauses read apart."""
    if len(parts) <= 1:
        return "".join(parts)
    if len(parts) == 2:
        return f"{parts[0]}, and {parts[1]}" if clauses else f"{parts[0]} and {parts[1]}"
    return ", ".join(parts[:-1]) + (", and " if clauses else " and ") + parts[-1]


def _trouble_clause(facts: Facts, name: str) -> list[str]:
    whose = _whose(name)
    clauses = []
    if facts.refused:
        clauses.append(f"iCloud refused to list {whose} photos just now")
    if facts.partial:
        clauses.append(f"iCloud would only give a partial list of {whose} photos")
    if facts.other:
        clauses.append(f"PhotoFlow couldn't get {whose} photos this time")
    if facts.failed:
        of = f"{facts.failed:,} of {whose} {facts.in_period:,} photos" if facts.in_period >= facts.failed else f"{facts.failed:,} of {whose} photos"
        clauses.append(f"{of} couldn't be downloaded")
    return clauses


def _trouble_pieces(troubled: list[Facts], show: Callable[[str], str], retry: str) -> list[str]:
    """What did not come, whether it is safe, and what happens next, for every person who had trouble."""
    clauses = [clause for item in troubled for clause in _trouble_clause(item, show(item.key))]
    sentence = _join(clauses, clauses=True)
    pieces = [(sentence if sentence.startswith(("iCloud", "PhotoFlow")) else sentence[0].upper() + sentence[1:]) + "."]
    refused = [_whose(show(item.key)) for item in troubled if item.refused]
    if refused:
        # "or this computer" is only said when nothing in the run failed for a reason PhotoFlow cannot name.
        unknown = any(item.failed or item.other for item in troubled)
        pieces.append(f"Nothing is wrong with {_join(refused)} photos{'' if unknown else ' or this computer'}, and the photos already downloaded are safe.")
    if any(item.partial for item in troubled):
        pieces.append("PhotoFlow got what it could and will check again.")
    else:
        pieces.append(retry)
    return pieces


def summarize(
    facts: Mapping[str, Facts],
    *,
    name_of: Callable[[str], str] | None = None,
    retry: str = "PhotoFlow will try again.",
) -> Summary | None:
    """The plain words for a check where photos arrived and something else did not, or None.

    None means there is nothing to say beyond the usual messages: nobody had
    trouble, or no photo arrived (a refusal with nothing placed has its own
    plain sentence in `icloud/plain.py`).
    """
    show = _display(name_of)
    troubled = [item for item in facts.values() if item.trouble]
    total = sum(item.arrived for item in facts.values())
    if not troubled or total == 0:
        return None
    headline = f"{_count(total, 'new photo is', 'new photos are')} in your library"
    pieces = []
    givers = [item for item in facts.values() if item.arrived]
    if len(givers) > 1:
        shares = [f"{item.arrived:,} from {'you' if show(item.key) == 'You' else show(item.key)}" for item in givers]
        pieces.append(f"That's {_join(shares)}.")
    pieces.extend(_trouble_pieces(troubled, show, retry))
    return Summary(headline, " ".join(pieces))


def card_words(outcome: str, message: str, arrived: int, failed: int) -> tuple[str, str]:
    """A person's card once their photos have been asked for in this check: (words, tone).

    `tone` is "good", "wait" or "your_turn", the same values as `plain.Tone`.
    A person iCloud refused never reads as waiting: it says so and that it
    will be tried again.
    """
    if outcome == "ok":
        return f"Done, {arrived:,} new", "good"
    if outcome == "needs_sign_in":
        return "Needs to sign in", "your_turn"
    if is_partial(message):
        return (f"Got {arrived:,}, will check again" if arrived else "Partial list, will check again"), "wait"
    if is_refusal(message):
        return REFUSED_TILE + ", will retry", "wait"
    if failed and arrived:
        return f"Got {arrived:,}, {failed:,} didn't come", "wait"
    if failed:
        return f"{failed:,} didn't come, will retry", "wait"
    plain = plain_for_message(message)
    return plain.tile, plain.tone.value


def _sign_in_words(steps: list[Mapping], show: Callable[[str], str]) -> str:
    """The sentence for people whose photos could not be asked for until they sign in again, or empty."""
    names = []
    for step in steps:
        if step.get("outcome") == "needs_sign_in" and step.get("step") in GETTING_STEPS:
            name = show(str(step.get("source") or ""))
            if name and name not in names:
                names.append(name)
    if not names:
        return ""
    if len(names) == 1:
        you = names[0] == "You"
        return (
            f"{names[0]} {'need' if you else 'needs'} to sign in to iCloud again. "
            f"Have {_whose(names[0])} iPhone nearby for a code. The new photos wait safely in iCloud until then."
        )
    joined = _join(names)
    return f"{joined} need to sign in to iCloud again. Have your iPhones nearby for a code. The new photos wait safely in iCloud until then."


def plain_line(steps: Iterable[Mapping], *, stopped: bool = False, name_of: Callable[[str], str] | None = None) -> str:
    """The one line a person reads about a finished check, in place of the machine summary."""
    steps = list(steps)
    sign_in = _sign_in_words(steps, _display(name_of))
    if sign_in:
        # Signing in is the person's turn, so it leads; any other trouble follows it.
        rest = plain_line([step for step in steps if step.get("outcome") != "needs_sign_in"], stopped=stopped, name_of=name_of)
        return sign_in if rest == "Your photos are up to date." else f"{sign_in} {rest}"
    broken = broken_steps(steps)
    if stopped and not broken:
        return "Stopped after the current photo. Check again to continue."
    if not broken:
        return "Your photos are up to date."
    summary = summarize(facts_from_steps(steps), name_of=name_of)
    if summary is not None and all(step.get("step") in GETTING_STEPS for step in broken):
        return summary.line()
    if all(step.get("step") in GETTING_STEPS for step in broken):
        show = _display(name_of)
        troubled = [item for item in facts_from_steps(steps).values() if item.trouble]
        if len(troubled) == 1 and troubled[0].declined:
            who, item = show(troubled[0].key), troubled[0]
            plain = PLAIN[Reason.PROVIDER_PARTIAL_LISTING if item.partial else Reason.PROVIDER_NOT_ACTIVATED]
            return f"{plain.headline.format(whose=_whose(who))}. {plain.detail.format(whose=_whose(who), retry='PhotoFlow will try again.')}"
        if troubled:
            return " ".join(_trouble_pieces(troubled, show, "PhotoFlow will try again."))
    return "PhotoFlow didn't finish its last check. Nothing was lost. PhotoFlow will try again."


def toast_words(steps: Iterable[Mapping], *, name_of: Callable[[str], str] | None = None) -> tuple[str, str]:
    """(title, body) for the notice a person sees when a check ended with trouble."""
    steps = list(steps)
    broken = broken_steps(steps)
    facts = facts_from_steps(steps)
    if any(step.get("outcome") == "needs_sign_in" for step in steps) and not broken:
        return "PhotoFlow needs a sign-in", plain_line(steps, name_of=name_of)
    if broken and all(step.get("step") in GETTING_STEPS for step in broken):
        total = sum(item.arrived for item in facts.values())
        if total:
            return "PhotoFlow added your new photos", plain_line(steps, name_of=name_of)
        troubled = [item for item in facts.values() if item.trouble]
        if troubled and all(item.declined for item in troubled):
            return "iCloud wouldn't send photos just now", plain_line(steps, name_of=name_of)
    return "PhotoFlow didn't finish its last check", plain_line(steps, name_of=name_of)
