"""Period resolution, boundary arithmetic, and placement."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from photoflow.period import (
    DateOrderMonitor,
    PeriodSpecError,
    Placement,
    place,
    resolve_period,
)

NY = "America/New_York"


def test_single_month_resolves_half_open_in_the_configured_zone() -> None:
    period = resolve_period("2025-04", timezone=NY)
    assert period.start_local.isoformat() == "2025-04-01T00:00:00-04:00"
    assert period.end_local.isoformat() == "2025-05-01T00:00:00-04:00"
    assert period.start_utc == datetime(2025, 4, 1, 4, tzinfo=UTC)
    assert period.end_utc == datetime(2025, 5, 1, 4, tzinfo=UTC)


def test_december_rolls_into_the_next_year() -> None:
    period = resolve_period("2025-12", timezone=NY)
    assert period.end_local.date() == date(2026, 1, 1)


def test_month_range_is_inclusive_of_both_named_months() -> None:
    period = resolve_period("2025-04..2025-06", timezone=NY)
    assert period.start_local.date() == date(2025, 4, 1)
    assert period.end_local.date() == date(2025, 7, 1)


def test_book_year_uses_the_configured_start() -> None:
    period = resolve_period("book-year:2025", timezone=NY, book_year_start=(4, 1))
    assert period.start_local.date() == date(2025, 4, 1)
    assert period.end_local.date() == date(2026, 4, 1)


def test_relative_periods_resolve_against_the_run_clock() -> None:
    last = resolve_period("last-month", timezone=NY, today=date(2026, 1, 17))
    assert (last.start_local.date(), last.end_local.date()) == (date(2025, 12, 1), date(2026, 1, 1))
    this = resolve_period("this-month", timezone=NY, today=date(2026, 1, 17))
    assert (this.start_local.date(), this.end_local.date()) == (date(2026, 1, 1), date(2026, 2, 1))


def test_consecutive_months_tile_exactly() -> None:
    april = resolve_period("2025-04", timezone=NY)
    may = resolve_period("2025-05", timezone=NY)
    # Half-open means no gap and no overlap: April's exclusive end is May's
    # inclusive start, so no asset is in two periods and none falls between.
    assert april.end_utc == may.start_utc


def test_boundary_straddling_asset_lands_in_exactly_one_period() -> None:
    # 11:40pm on March 31 in New York, the case that motivated a configured
    # timezone in the first place. It is March locally and April in UTC.
    moment = datetime(2025, 4, 1, 3, 40, tzinfo=UTC)
    march = resolve_period("2025-03", timezone=NY)
    april = resolve_period("2025-04", timezone=NY)
    assert place(moment, march) is Placement.IN_PERIOD
    assert place(moment, april) is Placement.BEFORE_PERIOD

    # Resolved in UTC instead, the same instant would have fallen in April.
    utc_april = resolve_period("2025-04", timezone="UTC")
    assert place(moment, utc_april) is Placement.IN_PERIOD


def test_february_of_a_leap_year() -> None:
    period = resolve_period("2024-02", timezone=NY)
    assert period.end_local.date() == date(2024, 3, 1)
    leap_day = datetime(2024, 2, 29, 18, tzinfo=UTC)
    assert place(leap_day, period) is Placement.IN_PERIOD


def test_dst_gap_at_local_midnight_is_moved_forward_and_flagged() -> None:
    # Egypt resumed DST at midnight on 2014-08-01, so local midnight on the
    # first of that month does not exist. The boundary must resolve to a real
    # instant and say it was moved, rather than silently producing a local
    # time that never happened.
    period = resolve_period("2014-08", timezone="Africa/Cairo")
    assert period.boundary_adjusted is True
    assert period.start_local.hour == 1
    assert period.start_utc < period.end_utc
    # And the resolved instant is real: it round-trips back to itself.
    assert period.start_utc.astimezone(period.start_local.tzinfo) == period.start_local


def test_dst_gap_case_only_fires_when_there_is_a_gap() -> None:
    assert resolve_period("2025-04", timezone=NY).boundary_adjusted is False


@pytest.mark.parametrize(
    "spec",
    ["", "2025", "2025-13", "april", "book-year:xx", "2025-06..2025-04", "everything"],
)
def test_unusable_specs_are_rejected_rather_than_guessed(spec: str) -> None:
    with pytest.raises(PeriodSpecError):
        resolve_period(spec, timezone=NY)


def test_unknown_timezone_is_a_period_spec_error() -> None:
    with pytest.raises(PeriodSpecError):
        resolve_period("2025-04", timezone="Mars/Olympus_Mons")


def test_describe_and_audit_fields_carry_both_forms() -> None:
    period = resolve_period("2025-04", timezone=NY)
    described = period.describe()
    assert "America/New_York" in described and "UTC" in described
    fields = period.audit_fields()
    assert fields["start_local"] == "2025-04-01T00:00:00-04:00"
    assert fields["start_utc"] == "2025-04-01T04:00:00+00:00"


def test_period_identity_is_the_resolved_utc_interval() -> None:
    # Q-D narrowed the empty-period guard to an identical resolved UTC
    # interval, so two spellings of the same interval must have one identity
    # and two different intervals must not.
    assert resolve_period("2025-04", timezone=NY).identity == (
        resolve_period("2025-04..2025-04", timezone=NY).identity
    )
    assert (
        resolve_period("2025-04", timezone=NY).identity
        != resolve_period("2025-04", timezone="UTC").identity
    )


class TestPlacement:
    def test_edges_are_half_open(self) -> None:
        period = resolve_period("2025-04", timezone=NY)
        assert place(period.start_utc, period) is Placement.IN_PERIOD
        assert place(period.end_utc, period) is Placement.AFTER_PERIOD
        assert place(period.end_utc - timedelta(microseconds=1), period) is Placement.IN_PERIOD
        assert place(period.start_utc - timedelta(microseconds=1), period) is Placement.BEFORE_PERIOD

    def test_missing_date_is_undated_not_an_error(self) -> None:
        assert place(None, resolve_period("2025-04", timezone=NY)) is Placement.UNDATED

    def test_naive_datetime_is_undated_and_never_raises(self) -> None:
        # This is the pinned accessor's epoch fallback arriving here
        # (services/photos.py:866 returns a naive datetime.fromtimestamp(0)).
        # Comparing it against an aware boundary would raise TypeError, and
        # assuming UTC for it would file a dateless photo under 1970.
        period = resolve_period("2025-04", timezone=NY)
        assert place(datetime.fromtimestamp(0), period) is Placement.UNDATED
        assert place(datetime(2025, 4, 15, 12), period) is Placement.UNDATED

    def test_non_utc_aware_dates_are_converted_not_rejected(self) -> None:
        period = resolve_period("2025-04", timezone=NY)
        tokyo = datetime(2025, 4, 15, 12, tzinfo=timezone(timedelta(hours=9)))
        assert place(tokyo, period) is Placement.IN_PERIOD


class TestDateOrderMonitor:
    def test_ascending_run_is_nondecreasing(self) -> None:
        monitor = DateOrderMonitor()
        base = datetime(2025, 4, 1, tzinfo=UTC)
        for day in range(5):
            moment = base + timedelta(days=day)
            monitor.observe(moment, moment)
        result = monitor.result()
        assert result.asset_date_nondecreasing is True
        assert result.asset_date_monotonic is True
        assert result.observed == 5

    def test_the_hypothesis_the_synthesis_adopted_is_detectable(self) -> None:
        # Traversal newest-first on addedDate while assetDate is scattered:
        # an old photo imported yesterday. added_date stays monotonic and
        # asset_date does not, which is exactly the evidence the future
        # sort-key spike wants out of a real run.
        monitor = DateOrderMonitor()
        added = datetime(2026, 1, 5, tzinfo=UTC)
        for index, asset_date in enumerate(
            [
                datetime(2025, 12, 30, tzinfo=UTC),
                datetime(2019, 6, 1, tzinfo=UTC),
                datetime(2025, 12, 20, tzinfo=UTC),
            ]
        ):
            monitor.observe(asset_date, added - timedelta(hours=index))
        result = monitor.result()
        assert result.added_date_nonincreasing is True
        assert result.asset_date_monotonic is False

    def test_undated_and_naive_values_are_counted_not_compared(self) -> None:
        monitor = DateOrderMonitor()
        monitor.observe(datetime(2025, 4, 2, tzinfo=UTC), None)
        monitor.observe(None, None)
        monitor.observe(datetime.fromtimestamp(0), None)
        monitor.observe(datetime(2025, 4, 3, tzinfo=UTC), None)
        result = monitor.result()
        assert result.observed == 4
        assert result.undated_seen == 2
        # The naive epoch did not break the ordering: it was skipped, not
        # treated as 1970 and counted as a violation.
        assert result.asset_date_nondecreasing is True


def test_since_last_sync_covers_from_the_month_before_the_last_sync_through_this_month() -> None:
    last = datetime(2026, 9, 28, 7, 15, tzinfo=UTC)
    period = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 14), since=last)
    assert (period.start_local.date(), period.end_local.date()) == (date(2026, 8, 1), date(2026, 12, 1))
    assert period.spec == "since-last-sync"
    # A sync earlier the same month still reopens the month before it and runs through this month.
    same = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 14), since=date(2026, 11, 2))
    assert (same.start_local.date(), same.end_local.date()) == (date(2026, 10, 1), date(2026, 12, 1))


def test_since_last_sync_with_no_sync_yet_is_last_month_and_this_month() -> None:
    # The first scheduled run: no anchor. Last month through today's month, never a decade.
    none = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 14))
    assert (none.start_local.date(), none.end_local.date()) == (date(2026, 10, 1), date(2026, 12, 1))
    january = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2027, 1, 3))
    assert (january.start_local.date(), january.end_local.date()) == (date(2026, 12, 1), date(2027, 2, 1))


def test_since_last_sync_reaches_today_across_a_month_boundary() -> None:
    # The last sync began on Oct 31 at 11:50 PM Chicago; the next one runs on Nov 1 at 2 AM.
    began = datetime(2026, 11, 1, 4, 50, tzinfo=UTC)  # 23:50 CDT, Oct 31
    period = resolve_period(
        "since-last-sync", timezone="America/Chicago", today=date(2026, 11, 1), since=began.astimezone(ZoneInfo("America/Chicago"))
    )
    assert (period.start_local.date(), period.end_local.date()) == (date(2026, 9, 1), date(2026, 12, 1))
    # Today's photos are inside it: the end is the first of next month, not the end of last.
    assert place(datetime(2026, 11, 1, 3, 0, tzinfo=UTC), period) is Placement.IN_PERIOD
    assert place(datetime(2026, 11, 26, 12, 0, tzinfo=UTC), period) is Placement.IN_PERIOD


def test_since_last_sync_reads_the_anchor_in_the_period_zone_not_utc() -> None:
    # 03:30 UTC on Nov 1 is still Oct 31 evening in Chicago: the anchor month is October, so the window opens in September.
    anchor_utc = datetime(2026, 11, 1, 3, 30, tzinfo=UTC)
    period = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 2), since=anchor_utc)
    assert period.start_local.date() == date(2026, 9, 1)


def test_since_last_sync_across_dst_keeps_local_midnight_edges() -> None:
    # US DST ends Nov 1 2026: the window straddles the change and still opens and closes on local midnights.
    period = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 1), since=date(2026, 10, 31))
    assert period.start_local.isoformat() == "2026-09-01T00:00:00-05:00"
    assert period.end_local.isoformat() == "2026-12-01T00:00:00-06:00"
    assert period.start_utc.isoformat() == "2026-09-01T05:00:00+00:00"
    assert period.end_utc.isoformat() == "2026-12-01T06:00:00+00:00"
    # Spring: the window opens on a boundary before the change and ends after it.
    spring = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2027, 3, 14), since=date(2027, 3, 13))
    assert spring.start_local.isoformat() == "2027-02-01T00:00:00-06:00"
    assert spring.end_local.isoformat() == "2027-04-01T00:00:00-05:00"


def test_a_clock_that_ran_ahead_cannot_push_the_window_past_today() -> None:
    period = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 14), since=date(2027, 3, 1))
    assert (period.start_local.date(), period.end_local.date()) == (date(2026, 10, 1), date(2026, 12, 1))


# -- custom day ranges and "all" -------------------------------------------------

CHI = "America/Chicago"
TODAY = date(2026, 11, 26)


def test_a_day_range_includes_both_named_days() -> None:
    from photoflow.period import plain_span

    period = resolve_period("range:2025-01-01..2026-12-31", timezone=CHI, today=TODAY)
    assert period.start_local.isoformat() == "2025-01-01T00:00:00-06:00"
    assert period.end_local.isoformat() == "2027-01-01T00:00:00-06:00"
    assert plain_span(period) == "Jan 1, 2025 to Dec 31, 2026"
    assert period.describe().startswith("period range:2025-01-01..2026-12-31: [2025-01-01T00:00:00-06:00, 2027-01-01T00:00:00-06:00)")


def test_the_end_day_is_inclusive_across_a_spring_forward_day() -> None:
    # 2026-03-08 is 23 hours long in Chicago: the last instant of the 8th is in, midnight of the 9th is out.
    period = resolve_period("range:2026-03-07..2026-03-08", timezone=CHI, today=TODAY)
    assert period.end_utc == datetime(2026, 3, 9, 5, tzinfo=UTC)
    assert place(datetime(2026, 3, 9, 4, 59, 59, tzinfo=UTC), period) is Placement.IN_PERIOD
    assert place(datetime(2026, 3, 9, 5, 0, tzinfo=UTC), period) is Placement.AFTER_PERIOD
    assert place(datetime(2026, 3, 7, 5, 59, 59, tzinfo=UTC), period) is Placement.BEFORE_PERIOD
    assert place(datetime(2026, 3, 7, 6, 0, tzinfo=UTC), period) is Placement.IN_PERIOD


def test_the_end_day_is_inclusive_across_a_fall_back_day() -> None:
    # 2025-11-02 is 25 hours long in Chicago.
    period = resolve_period("range:2025-11-02..2025-11-02", timezone=CHI, today=TODAY)
    assert period.start_utc == datetime(2025, 11, 2, 5, tzinfo=UTC)
    assert period.end_utc == datetime(2025, 11, 3, 6, tzinfo=UTC)
    assert period.end_utc - period.start_utc == timedelta(hours=25)
    assert place(datetime(2025, 11, 3, 5, 59, 59, tzinfo=UTC), period) is Placement.IN_PERIOD
    assert place(datetime(2025, 11, 3, 6, 0, tzinfo=UTC), period) is Placement.AFTER_PERIOD


def test_a_range_spanning_both_dst_changes_still_ends_at_local_midnight() -> None:
    period = resolve_period("range:2025-11-01..2026-04-01", timezone=NY, today=TODAY)
    assert period.end_local.isoformat() == "2026-04-02T00:00:00-04:00"
    assert period.end_utc == datetime(2026, 4, 2, 4, tzinfo=UTC)


def test_adjacent_day_ranges_tile_exactly() -> None:
    first = resolve_period("range:2026-03-01..2026-03-08", timezone=CHI, today=TODAY)
    second = resolve_period("range:2026-03-09..2026-03-31", timezone=CHI, today=TODAY)
    assert first.end_utc == second.start_utc


def test_a_range_may_end_after_today_but_not_start_after_it() -> None:
    assert resolve_period("range:2026-11-01..2026-12-31", timezone=CHI, today=TODAY).end_local.date() == date(2027, 1, 1)
    with pytest.raises(PeriodSpecError, match="starts in the future"):
        resolve_period("range:2026-11-27..2026-12-31", timezone=CHI, today=TODAY)
    assert resolve_period("range:2026-11-26..2026-11-26", timezone=CHI, today=TODAY).start_local.date() == TODAY


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("range:2025-05-01..2025-04-30", "ends before it starts"),
        ("range:2025-02-30..2025-03-01", "does not exist"),
        ("range:2025-04..2025-05", "unrecognized period"),
        ("range:2025-04-01", "unrecognized period"),
    ],
)
def test_bad_day_ranges_are_refused_in_words(spec: str, message: str) -> None:
    with pytest.raises(PeriodSpecError, match=message):
        resolve_period(spec, timezone=CHI, today=TODAY)


def test_all_has_no_boundary_so_no_dated_asset_is_before_or_after_it() -> None:
    from photoflow.period import plain_span

    period = resolve_period("all", timezone=CHI, today=TODAY)
    assert period.unbounded
    assert (period.start_local, period.end_local, period.start_utc, period.end_utc) == (None, None, None, None)
    assert plain_span(period) == "Everything"
    for moment in (
        datetime(1850, 6, 1, tzinfo=UTC),  # a scan older than any floor we might have picked
        datetime(1, 1, 2, tzinfo=UTC),
        datetime(1999, 1, 1, tzinfo=UTC),
        datetime(2026, 11, 26, 23, 59, tzinfo=CHI_ZONE),
        datetime(2999, 1, 1, tzinfo=UTC),  # metadata dated in the future
        datetime(9999, 12, 30, tzinfo=UTC),
    ):
        assert place(moment, period) is Placement.IN_PERIOD, moment
    assert place(None, period) is Placement.UNDATED, "undated still goes to the caller's explicit handling"
    assert place(datetime(2025, 1, 1), period) is Placement.UNDATED, "a naive datetime is still never guessed"


def test_an_unbounded_period_logs_and_records_sensibly() -> None:
    period = resolve_period("all", timezone=CHI, today=TODAY)
    assert period.describe() == "period all: every date, no start or end boundary (America/Chicago)"
    fields = period.audit_fields()
    assert fields["period_spec"] == "all" and fields["unbounded"] is True
    assert [fields[k] for k in ("start_local", "end_local", "start_utc", "end_utc")] == [None] * 4
    assert period.identity == ("unbounded", "unbounded"), "stable across days, so the empty-period guard can key on it"
    assert resolve_period("all", timezone=CHI, today=date(2027, 5, 1)).identity == period.identity
    bounded = resolve_period("2025-04", timezone=CHI, today=TODAY)
    assert bounded.audit_fields()["unbounded"] is False and not bounded.unbounded


def test_the_error_for_an_unknown_form_lists_the_new_ones() -> None:
    with pytest.raises(PeriodSpecError, match=r"range:YYYY-MM-DD\.\.YYYY-MM-DD, all"):
        resolve_period("whenever", timezone=CHI, today=TODAY)


from zoneinfo import ZoneInfo  # noqa: E402

CHI_ZONE = ZoneInfo(CHI)
