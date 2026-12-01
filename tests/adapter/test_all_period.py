"""Choosing Everything must reach every dated asset, however old or oddly dated."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from photoflow.icloud.adapter import AccountRef, ICloudAdapter
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.period import resolve_period


class _Sink:
    def emit(self, event, fields) -> None:  # noqa: D401 - the adapter only needs somewhere to write
        pass


def _adapter(tmp_path: Path) -> ICloudAdapter:
    account = AccountRef(name="primary", apple_id="someone@example.invalid", session_dir=tmp_path / "s")
    return ICloudAdapter(account, _Sink())


def _records():
    dates = {
        "OLD": datetime(1850, 6, 1, tzinfo=UTC),  # a scan from before any plausible floor
        "NORMAL": datetime(2025, 4, 12, tzinfo=UTC),
        "FUTURE": datetime(2999, 1, 1, tzinfo=UTC),  # wrongly future-dated metadata
    }
    return [make_record_pair(key, asset_date=day, byte_size=11, url=f"https://example.invalid/{key}") for key, day in dates.items()]


def test_everything_selects_a_pre_1900_and_a_future_dated_asset(tmp_path: Path) -> None:
    period = resolve_period("all", timezone="America/New_York")
    result = _adapter(tmp_path).enumerate_period(FakeSource(_records()), period)
    assert (result.in_period, result.before_period, result.after_period) == (3, 0, 0)
    assert len(result.selected) == 3


def test_a_bounded_period_still_leaves_those_two_out(tmp_path: Path) -> None:
    # The same library under a bounded period: this is what "Everything" must not behave like.
    period = resolve_period("2025-04", timezone="America/New_York")
    result = _adapter(tmp_path).enumerate_period(FakeSource(_records()), period)
    assert (result.in_period, result.before_period, result.after_period) == (1, 1, 1)
