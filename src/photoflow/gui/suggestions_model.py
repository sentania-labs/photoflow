"""The Suggestions page's view model: the read the worker answers, the requests it runs, the rows. No Qt.

Roadmap slice 20. The page (`photoflow.gui.tabs.suggestions`) shows what
`photoflow suggest list` prints, as a table the owner can narrow by kind
and state, and offers the same actions: Run, Refresh, Accept, Decline,
Forget. A single action is one `SUGGEST_ACTION` job over a
`SuggestRequest` built here, through the same `cli.run_suggest_command`
the console uses; accepting or declining many at once is one `BATCH` job
over the slice 14 batch with the slice 20 actions, so the page, the
console and a batch disagree about nothing. `build_suggestions` is the
read (`SUGGEST_LIST`), from the catalog alone.

The read is one screenful, never the whole list. A library can have fifty
thousand suggestions waiting, and a page that read and drew every one of
them stopped the window answering for as long as that took. So the page
asks for the newest `PAGE_ROWS` rows the two filters keep (`SuggestQuery`),
and for the next rows below those when the list is scrolled to its end.
The counts come from the catalog, not from the rows in hand, so the page
can always say how many there are and how many of them it is showing.
What "Accept all" and "Decline all" would touch is read as ids only
(`Waiting`): every waiting suggestion the filters keep, on screen or not,
by kind, so the buttons can say the number before they are pressed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from photoflow.catalog import (
    SUGGESTION_ACCEPTED,
    SUGGESTION_DECLINED,
    SUGGESTION_KIND_ALBUM,
    SUGGESTION_KIND_EVENT,
    SUGGESTION_KIND_TAG,
    SUGGESTION_SUGGESTED,
    AiSuggestionCounts,
    AiSuggestionRow,
    Catalog,
)
from photoflow.providers import AiConfig
from photoflow.suggest import describe

__all__ = [
    "ASK_ABOVE",
    "COLUMNS",
    "KIND_CHOICES",
    "MOST_ROWS_REREAD",
    "PAGE_ROWS",
    "STATE_CHOICES",
    "SuggestQuery",
    "SuggestRequest",
    "Suggestions",
    "Waiting",
    "build_suggestions",
    "kinds_words",
    "row_cells",
    "shown_line",
    "summary_line",
]

#: How many rows one read brings: the first screenful, and each further one as the list is scrolled.
PAGE_ROWS = 200
#: A refresh reads again as many rows as were loaded, so the list does not jump back, but never more than this.
MOST_ROWS_REREAD = 2000
#: An answer over more suggestions than this asks first (rule: the number before anything that touches many).
ASK_ABOVE = 5

#: The table's columns, in order.
COLUMNS = ("Id", "Kind", "Suggestion", "Files", "Proposed by", "Confidence", "State", "When")
#: The kind filter's choices: `(label, kind or None for every kind)`.
KIND_CHOICES = (("All kinds", None), ("Events", SUGGESTION_KIND_EVENT), ("Tags", SUGGESTION_KIND_TAG), ("Albums", SUGGESTION_KIND_ALBUM))
#: The state filter's choices.
STATE_CHOICES = (
    ("Waiting for you", SUGGESTION_SUGGESTED), ("Accepted", SUGGESTION_ACCEPTED), ("Declined", SUGGESTION_DECLINED), ("Every state", None),
)


@dataclass(frozen=True)
class SuggestQuery:
    """What one read of the page asks for: the two filters, how many rows, and where to start.

    `before_id` is None for a read from the top (the page's first read
    and every refresh); with an id it is "the next rows below this one",
    which the page adds to what it already shows.
    """

    kind: str | None = None
    state: str | None = SUGGESTION_SUGGESTED
    limit: int = PAGE_ROWS
    before_id: int | None = None

    @property
    def filters(self) -> tuple[str | None, str | None]:
        return (self.kind, self.state)


@dataclass(frozen=True)
class SuggestRequest:
    """One `photoflow suggest` action for the worker: `run`, `refresh`, `accept`, `decline` or `forget`."""

    action: str
    ids: tuple[int, ...] = ()
    name: str | None = None
    include_declined: bool = False
    #: What the page has open, so the read that comes back with the action's result is of the same rows.
    #: Not part of what the action does, so two requests that do the same thing are equal whatever it is.
    query: SuggestQuery | None = field(default=None, compare=False)

    @property
    def label(self) -> str:
        if self.action in ("accept", "decline"):
            ids = ", ".join(str(i) for i in self.ids)
            return f"suggest {self.action} {ids}" + (f" --name {self.name!r}" if self.name else "")
        if self.action == "refresh" and self.include_declined:
            return "suggest refresh --declined"
        return f"suggest {self.action}"


@dataclass(frozen=True)
class Waiting:
    """Every waiting suggestion the filters keep, as ids by kind: what an answer to all of them touches.

    An event nobody has named cannot be accepted along with others (it
    needs a name, which one accept takes), so those are kept apart: a
    decline takes them, an accept leaves them waiting and says so.
    """

    events: tuple[int, ...] = ()
    unnamed_events: tuple[int, ...] = ()
    tags: tuple[int, ...] = ()
    albums: tuple[int, ...] = ()

    @property
    def count(self) -> int:
        return len(self.events) + len(self.unnamed_events) + len(self.tags) + len(self.albums)

    @property
    def acceptable(self) -> int:
        """How many an accept of all can apply: everything but the events with no name yet."""
        return len(self.events) + len(self.tags) + len(self.albums)

    @property
    def ids(self) -> tuple[int, ...]:
        """All of them, newest first: what a decline of all answers."""
        return tuple(sorted((*self.events, *self.unnamed_events, *self.tags, *self.albums), reverse=True))

    @property
    def acceptable_ids(self) -> tuple[int, ...]:
        """The ones an accept of all can apply, newest first."""
        return tuple(sorted((*self.events, *self.tags, *self.albums), reverse=True))

    def kinds(self, *, acceptable: bool = False) -> tuple[tuple[str, int], ...]:
        """`(kind, how many)` for each kind there is any of, events first."""
        events = len(self.events) + (0 if acceptable else len(self.unnamed_events))
        pairs = ((SUGGESTION_KIND_EVENT, events), (SUGGESTION_KIND_TAG, len(self.tags)), (SUGGESTION_KIND_ALBUM, len(self.albums)))
        return tuple((kind, count) for kind, count in pairs if count)


@dataclass(frozen=True)
class Suggestions:
    """What one read gave the page: the rows asked for, newest first, and the counts of everything."""

    rows: tuple[AiSuggestionRow, ...]
    counts: AiSuggestionCounts
    enabled: bool
    #: The `suggest` task's profile as `name (model)`, or the reason there is none.
    profile: str = ""
    #: What was asked: the filters `rows` were read under, and where they start.
    query: SuggestQuery = field(default_factory=SuggestQuery)
    #: How many suggestions the filters keep in all, of which `rows` is the newest part. None: `rows` is all of them.
    matching: int | None = None
    #: The waiting ones among them, as ids. None on a read of further rows, which leaves the page's own as it was.
    waiting: Waiting | None = None

    def by_kind(self, kind: str) -> tuple[AiSuggestionRow, ...]:
        return tuple(row for row in self.rows if row.kind == kind)

    @property
    def total(self) -> int:
        return len(self.rows) if self.matching is None else self.matching


def build_suggestions(config, catalog: Catalog, query: SuggestQuery | None = None) -> Suggestions:
    """The read behind `SUGGEST_LIST`: one screenful and the counts, from the catalog alone, no provider contacted."""
    from photoflow.providers import choose_profile

    query = query or SuggestQuery()
    ai = getattr(config, "ai", None) or AiConfig()
    choice = choose_profile("suggest", ai=ai, catalog=catalog)
    profile = f"{choice.profile.name} ({choice.profile.model}, {choice.locality})" if choice.profile is not None else choice.reason
    rows = tuple(catalog.ai_suggestions(kind=query.kind, state=query.state, limit=query.limit, before_id=query.before_id))
    waiting = None
    if query.before_id is None:
        waiting = _waiting(catalog, query)
    return Suggestions(
        rows=rows,
        counts=catalog.ai_suggestion_counts(),
        enabled=bool(ai.enabled),
        profile=profile,
        query=query,
        matching=catalog.ai_suggestion_total(kind=query.kind, state=query.state),
        waiting=waiting,
    )


def _waiting(catalog: Catalog, query: SuggestQuery) -> Waiting:
    if query.state not in (None, SUGGESTION_SUGGESTED):
        return Waiting()
    by_kind: dict[str, list[int]] = {SUGGESTION_KIND_EVENT: [], "unnamed": [], SUGGESTION_KIND_TAG: [], SUGGESTION_KIND_ALBUM: []}
    for suggestion_id, kind, named in catalog.ai_suggestion_refs(kind=query.kind, state=SUGGESTION_SUGGESTED):
        by_kind.setdefault("unnamed" if kind == SUGGESTION_KIND_EVENT and not named else kind, []).append(suggestion_id)
    return Waiting(
        events=tuple(by_kind[SUGGESTION_KIND_EVENT]),
        unnamed_events=tuple(by_kind["unnamed"]),
        tags=tuple(by_kind[SUGGESTION_KIND_TAG]),
        albums=tuple(by_kind[SUGGESTION_KIND_ALBUM]),
    )


def row_cells(row: AiSuggestionRow) -> tuple[str, ...]:
    """One table row's cells, in `COLUMNS` order."""
    confidence = f"{row.confidence:.2f}" if row.confidence is not None else ""
    when = row.decided_at or row.created_at
    return (str(row.id), row.kind, describe(row), str(row.count), row.made_by, confidence, row.state, when[:16].replace("T", " "))


def kinds_words(kinds: tuple[tuple[str, int], ...]) -> str:
    """`3,075 events and 46,086 tags`: what a number of suggestions is made of, for a button's question."""
    parts = [f"{count:,} {kind}{'s' if count != 1 else ''}" for kind, count in kinds]
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def shown_line(shown: int, total: int) -> str:
    """The line beside the filters: how many rows are in the list, and out of how many when that is not all of them."""
    if shown >= total:
        return f"{shown:,} shown"
    return f"showing the first {shown:,} of {total:,}; scroll down for more"


def summary_line(suggestions: Suggestions) -> str:
    c = suggestions.counts
    head = (
        f"{c.open:,} suggestion(s) waiting: {c.events:,} event(s), {c.tags:,} tag(s), {c.albums:,} album(s)."
        if c.open
        else "No suggestions waiting."
    )
    if not suggestions.enabled:
        return head + " AI is off: Run cuts event candidates from time and place; accept one with a name you type."
    return head + f" Suggest task: {suggestions.profile}. Nothing is applied until you accept it."
