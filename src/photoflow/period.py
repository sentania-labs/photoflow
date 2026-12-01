'Period selection: the module that decides what gets downloaded.'

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "Period",
    "PeriodSpecError",
    "Placement",
    "DateOrderMonitor",
    "OrderObservation",
    "resolve_period",
    "place",
    "plain_span",
    "range_spec",
    "ALL_SPEC",
    "SCHEDULED_DEFAULT",
]

#: What a scheduled sync covers when nothing else is chosen: everything since
#: the last successful scheduled sync, through the current month. Also the
#: first run's standing choice, and what an older config's ``last-month``
#: becomes when it is read (`photoflow.cli.load_config`).
SCHEDULED_DEFAULT = "since-last-sync"


class PeriodSpecError(ValueError):
    """The period specification or the timezone could not be resolved."""


class Placement(StrEnum):
    """Where an asset sits relative to the selected period."""

    IN_PERIOD = "in_period"
    BEFORE_PERIOD = "before_period"
    AFTER_PERIOD = "after_period"

    #: No usable date at all: the field was missing, unparsable, or arrived as
    #: a naive datetime that cannot be compared against an aware boundary.
    UNDATED = "undated"


@dataclass(frozen=True)
class Period:
    """A resolved, half-open download period.

    `start_utc` is inclusive, `end_utc` is exclusive. An edge that is `None` is
    not a boundary at all: the ``all`` period has neither, so no dated asset
    is ever before or after it (a scan from 1850 and a photo whose metadata
    says 2999 are both in it). The local forms are kept
    alongside because the UTC instants alone do not explain themselves: a run
    that downloaded `[2025-04-01T04:00Z, 2025-05-01T04:00Z)` is only auditable
    if the record also says that was April in America/New_York.
    """

    spec: str
    timezone: str
    start_local: datetime | None
    end_local: datetime | None
    start_utc: datetime | None
    end_utc: datetime | None

    #: True when a nominal local boundary did not exist (a DST spring-forward
    #: gap) and was moved forward to the first instant that does. Recorded
    #: rather than hidden, because it shifts a period edge.
    boundary_adjusted: bool = False

    def describe(self) -> str:
        """One line naming both forms, for the run log and for stderr."""
        adjusted = " (boundary adjusted across a DST gap)" if self.boundary_adjusted else ""
        if self.unbounded:
            return f"period {self.spec}: every date, no start or end boundary ({self.timezone})"
        return (
            f"period {self.spec}: "
            f"[{self.start_local.isoformat()}, {self.end_local.isoformat()}) {self.timezone} "
            f"= [{self.start_utc.isoformat()}, {self.end_utc.isoformat()}) UTC"
            f"{adjusted}"
        )

    def audit_fields(self) -> dict[str, object]:
        """The period as it appears in the audit trail. Both forms, always."""
        return {
            "period_spec": self.spec,
            "timezone": self.timezone,
            "start_local": _iso(self.start_local),
            "end_local": _iso(self.end_local),
            "start_utc": _iso(self.start_utc),
            "end_utc": _iso(self.end_utc),
            "boundary_adjusted": self.boundary_adjusted,
            "unbounded": self.unbounded,
        }

    @property
    def unbounded(self) -> bool:
        """True when the period has no date boundary at all (``all``)."""
        return self.start_utc is None and self.end_utc is None

    @property
    def identity(self) -> tuple[str, str]:
        """The resolved UTC interval, which is what the empty-period guard keys on.

        the documented contract narrowed that guard to an *identical resolved UTC
        interval* for the same account, so the identity of a period is its
        instants, not the spec string a human typed.
        """
        return (_iso(self.start_utc) or "unbounded", _iso(self.end_utc) or "unbounded")


_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_RANGE_RE = re.compile(r"^(\d{4})-(\d{2})\.\.(\d{4})-(\d{2})$")
_BOOK_YEAR_RE = re.compile(r"^book-year:(\d{4})$")
_DAY_RANGE_RE = re.compile(r"^range:(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$")

#: The period form that means every date. Manual only: see `resolve_period`.
ALL_SPEC = "all"



def range_spec(first: date, last: date) -> str:
    """The spec for the days `first` through `last`, both included."""
    return f"range:{first.isoformat()}..{last.isoformat()}"


def plain_span(period: "Period") -> str:
    """The days a period covers in plain words, e.g. 'Apr 1, 2025 to Mar 31, 2026'.

    The end shown is the last day included, not the exclusive boundary, so
    what a person reads is what they get. The period for ``all`` reads as
    'Everything'.
    """
    if period.unbounded:
        return "Everything"
    first = period.start_local.date()
    last = period.end_local.date() - timedelta(days=1)
    return f"{_plain_day(first)} to {_plain_day(last)}"


def _plain_day(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def resolve_period(
    spec: str,
    *,
    timezone: str,
    book_year_start: tuple[int, int] = (4, 1),
    today: date | None = None,
    since: datetime | date | None = None,
) -> Period:
    """Resolve a period specification to a half-open interval.

    Accepted forms:

      ``2025-04``              a single calendar month
      ``2025-04..2025-06``     a month span, inclusive of both named months
      ``book-year:2025``       the book year starting in 2025
      ``last-month``           the calendar month before `today`
      ``this-month``           the calendar month containing `today`
      ``this-book-year``       the book year containing `today`
      ``range:YYYY-MM-DD..YYYY-MM-DD``
                               a custom span of days, inclusive of both
                               named days, in the configured zone
      ``all``                  every date, with no start or end boundary
                               (nothing is classed before or after it)
      ``since-last-sync``      from the month before the last scheduled
                               sync began (`since`; manual imports never
                               move it) through the month of `today`. With
                               no scheduled sync yet, `since` is today, so
                               it is last month through this month.

    ``all`` and ``range:`` exist for a person's manual import (Home, the
    first-run step, ``photoflow sync --period``). A scheduled task still has
    to name what it downloads, or use ``since-last-sync``, which is bounded
    (the last sync to the end of this month) and deterministic given the run
    clock: an unnamed default is how a scheduled task quietly
    starts pulling a decade, and review's rate-limit risk (restored as
    live by the documented contract is exactly the cost of that. ``load_config``
    therefore refuses ``all`` as ``period.default``.

    A ``range:`` that starts after `today` is refused: nothing in it can
    exist yet. One that merely ends after `today` is fine; the end day is
    simply not reached yet.
    """
    try:
        tz = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise PeriodSpecError(f"unknown timezone {timezone!r}") from exc

    spec = spec.strip()
    today = today or datetime.now(tz).date()

    if match := _MONTH_RE.match(spec):
        year, month = int(match[1]), int(match[2])
        _check_month(month, spec)
        start = date(year, month, 1)
        end = _add_month(start)
    elif match := _RANGE_RE.match(spec):
        y1, m1, y2, m2 = (int(g) for g in match.groups())
        _check_month(m1, spec)
        _check_month(m2, spec)
        start = date(y1, m1, 1)
        end = _add_month(date(y2, m2, 1))
        if end <= start:
            raise PeriodSpecError(f"period {spec!r} ends before it starts")
    elif match := _BOOK_YEAR_RE.match(spec):
        start_month, start_day = book_year_start
        start = date(int(match[1]), start_month, start_day)
        end = date(int(match[1]) + 1, start_month, start_day)
    elif match := _DAY_RANGE_RE.match(spec):
        try:
            first, last = date.fromisoformat(match[1]), date.fromisoformat(match[2])
        except ValueError as exc:
            raise PeriodSpecError(f"period {spec!r} names a day that does not exist") from exc
        if last < first:
            raise PeriodSpecError(f"period {spec!r} ends before it starts")
        if first > today:
            raise PeriodSpecError(f"period {spec!r} starts in the future")
        start = first
        end = last + timedelta(days=1)
    elif spec == ALL_SPEC:
        return Period(
            spec=spec, timezone=timezone,
            start_local=None, end_local=None, start_utc=None, end_utc=None,
        )
    elif spec == "this-month":
        start = today.replace(day=1)
        end = _add_month(start)
    elif spec == "this-book-year":
        start_month, start_day = book_year_start
        start_year = today.year if (today.month, today.day) >= (start_month, start_day) else today.year - 1
        start = date(start_year, start_month, start_day)
        end = date(start_year + 1, start_month, start_day)
    elif spec == "last-month":
        end = today.replace(day=1)
        start = _subtract_month(end)
    elif spec == "since-last-sync":
        # Months, not instants, and always one month of overlap. The walk
        # filters on the date a photo was taken, and a photo taken on the 31st
        # can reach iCloud days later, after the sync that ran on the 1st. So
        # the window opens on the month before the one `since` falls in, and
        # runs through the end of the current month, so "up to date" includes
        # today. The download skips what the catalog already holds, so the
        # overlap costs a walk and no copies. `since` is the moment the last
        # sync *began* (see `photoflow.cli.last_sync_moment`), so a sync that
        # straddled midnight on the last day of a month still reopens that month.
        if since is None:
            anchor = today
        elif isinstance(since, datetime):
            anchor = (since.astimezone(tz) if since.tzinfo is not None else since).date()
        else:
            anchor = since
        start = _subtract_month(min(anchor, today).replace(day=1))
        end = _add_month(today.replace(day=1))
    else:
        raise PeriodSpecError(
            f"unrecognized period {spec!r}. Expected YYYY-MM, YYYY-MM..YYYY-MM, "
            f"book-year:YYYY, range:YYYY-MM-DD..YYYY-MM-DD, all, this-book-year, this-month, "
            f"last-month, or since-last-sync"
        )

    start_local, start_adjusted = _midnight(start, tz)
    end_local, end_adjusted = _midnight(end, tz)
    return Period(
        spec=spec,
        timezone=timezone,
        start_local=start_local,
        end_local=end_local,
        start_utc=start_local.astimezone(UTC),
        end_utc=end_local.astimezone(UTC),
        boundary_adjusted=start_adjusted or end_adjusted,
    )


def place(moment: datetime | None, period: Period) -> Placement:
    """Classify one asset date against the period. Never raises.

    A naive datetime is UNDATED, not an error and not an assumption about
    which zone it meant. That is the pinned accessor's epoch fallback
    (upstream `PhotoAsset.asset_date`) arriving here, and guessing UTC for it
    would file a dateless photo under January 1970 rather than surfacing it.
    """
    if moment is None:
        return Placement.UNDATED
    if moment.tzinfo is None or moment.utcoffset() is None:
        return Placement.UNDATED
    if period.unbounded:
        return Placement.IN_PERIOD
    moment = moment.astimezone(UTC)
    if period.start_utc is not None and moment < period.start_utc:
        return Placement.BEFORE_PERIOD
    if period.end_utc is not None and moment >= period.end_utc:
        return Placement.AFTER_PERIOD
    return Placement.IN_PERIOD


@dataclass(frozen=True)
class OrderObservation:
    """What the enumeration order looked like over one run."""

    observed: int
    asset_date_nondecreasing: bool
    asset_date_nonincreasing: bool
    added_date_nondecreasing: bool
    added_date_nonincreasing: bool
    undated_seen: int

    def audit_fields(self) -> dict[str, object]:
        return {
            "order_observed": self.observed,
            "order_undated_seen": self.undated_seen,
            "order_asset_date_nondecreasing": self.asset_date_nondecreasing,
            "order_asset_date_nonincreasing": self.asset_date_nonincreasing,
            "order_added_date_nondecreasing": self.added_date_nondecreasing,
            "order_added_date_nonincreasing": self.added_date_nonincreasing,
        }

    @property
    def asset_date_monotonic(self) -> bool:
        return self.asset_date_nondecreasing or self.asset_date_nonincreasing

    @property
    def added_date_monotonic(self) -> bool:
        return self.added_date_nondecreasing or self.added_date_nonincreasing


class DateOrderMonitor:
    'Observe, per run, whether traversal is monotonic in either date key.'

    def __init__(self) -> None:
        self._observed = 0
        self._undated = 0
        self._prev_asset: datetime | None = None
        self._prev_added: datetime | None = None
        self._asset_nondecreasing = True
        self._asset_nonincreasing = True
        self._added_nondecreasing = True
        self._added_nonincreasing = True

    def observe(self, asset_date: datetime | None, added_date: datetime | None) -> None:
        """Record one asset's dates. Naive or missing values are skipped, not guessed."""
        self._observed += 1
        asset_date = _aware_or_none(asset_date)
        added_date = _aware_or_none(added_date)
        if asset_date is None:
            self._undated += 1
        if asset_date is not None:
            if self._prev_asset is not None:
                if asset_date < self._prev_asset:
                    self._asset_nondecreasing = False
                if asset_date > self._prev_asset:
                    self._asset_nonincreasing = False
            self._prev_asset = asset_date
        if added_date is not None:
            if self._prev_added is not None:
                if added_date < self._prev_added:
                    self._added_nondecreasing = False
                if added_date > self._prev_added:
                    self._added_nonincreasing = False
            self._prev_added = added_date

    def result(self) -> OrderObservation:
        return OrderObservation(
            observed=self._observed,
            asset_date_nondecreasing=self._asset_nondecreasing,
            asset_date_nonincreasing=self._asset_nonincreasing,
            added_date_nondecreasing=self._added_nondecreasing,
            added_date_nonincreasing=self._added_nonincreasing,
            undated_seen=self._undated,
        )


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _aware_or_none(moment: datetime | None) -> datetime | None:
    if moment is None or moment.tzinfo is None or moment.utcoffset() is None:
        return None
    return moment.astimezone(UTC)


def _check_month(month: int, spec: str) -> None:
    if not 1 <= month <= 12:
        raise PeriodSpecError(f"period {spec!r} names month {month}, which does not exist")


def _add_month(day: date) -> date:
    if day.month == 12:
        return day.replace(year=day.year + 1, month=1)
    return day.replace(month=day.month + 1)


def _subtract_month(day: date) -> date:
    if day.month == 1:
        return day.replace(year=day.year - 1, month=12)
    return day.replace(month=day.month - 1)


def _midnight(day: date, tz: ZoneInfo) -> tuple[datetime, bool]:
    """Local midnight on `day`, moved forward if that instant does not exist.

    Two DST cases, and they need opposite treatment:

    * **Spring forward across midnight** (Asia/Beirut, America/Santiago and
      friends do this on real dates): local midnight simply does not exist.
      Round-tripping through UTC does not return what we asked for. We advance
      in minutes to the first instant that does exist and flag the period, so
      the shifted edge is in the record rather than a mystery.
    * **Fall back across midnight**: local midnight happens twice. `fold=0`
      picks the earlier one. Taking the earlier occurrence at both ends is
      what keeps adjacent periods tiling with neither a gap nor an overlap.
    """
    nominal = datetime(day.year, day.month, day.day, tzinfo=tz)
    if nominal.astimezone(UTC).astimezone(tz) == nominal:
        return nominal, False
    for minutes in range(1, 24 * 60 + 1):
        candidate = nominal + timedelta(minutes=minutes)
        if candidate.astimezone(UTC).astimezone(tz) == candidate:
            return candidate, True
    raise PeriodSpecError(  # pragma: no cover - no real zone has a 24h gap
        f"could not resolve local midnight on {day.isoformat()} in {tz.key}"
    )
