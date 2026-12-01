"""Adapter behaviour: auth, enumeration, download, and honest degradation.

Offline throughout. The provider is `photoflow.icloud.fake.FakeSource` and
every record is hand-built. No live iCloud call happens in this suite.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photoflow.icloud.adapter import AccountRef, ICloudAdapter, MFARequired
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.reasons import Reason, exception_family
from photoflow.icloud.records import project_asset
from photoflow.period import resolve_period

NY = "America/New_York"
APRIL = resolve_period("2025-04", timezone=NY)


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def names(self) -> list[str]:
        return [event for event, _ in self.events]

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


class MemoryCopy:
    def __init__(self, account: str, asset_id: str, role: str, path: str, sha256: str) -> None:
        self.account, self.asset_id, self.role, self.path, self.sha256 = (
            account, asset_id, role, path, sha256,
        )


class MemoryIndex:
    """A stand-in for the catalog: one record per physical file, by source."""

    def __init__(self) -> None:
        self.copies: list[MemoryCopy] = []

    @property
    def by_hash(self) -> dict[str, str]:
        """Hash to the *first* recorded path, oldest wins."""
        seen: dict[str, str] = {}
        for copy in self.copies:
            seen.setdefault(copy.sha256, copy.path)
        return seen

    @property
    def by_path(self) -> dict[str, str]:
        return {copy.path: copy.sha256 for copy in self.copies}

    def has_hash(self, sha256: str) -> bool:
        return any(copy.sha256 == sha256 for copy in self.copies)

    def hash_for_path(self, path: str) -> str | None:
        return self.by_path.get(path)

    def copy_for_path(self, path: str) -> MemoryCopy | None:
        return next((copy for copy in self.copies if copy.path == path), None)

    def copies_of(self, sha256: str) -> list[MemoryCopy]:
        return [copy for copy in self.copies if copy.sha256 == sha256]

    def forget_path(self, path: str) -> None:
        self.copies = [copy for copy in self.copies if copy.path != path]

    def record(
        self,
        *,
        sha256: str,
        path: str,
        account: str,
        asset_id: str,
        byte_size: int,
        role: str = "original",
        version: str | None = None,
    ) -> None:
        existing = next(
            (c for c in self.copies if (c.account, c.asset_id, c.sha256) == (account, asset_id, sha256)),
            None,
        )
        owner = next((c for c in self.copies if c.path == path), None)
        if existing is not None:
            if owner is not None and owner is not existing:
                raise RuntimeError(f"another recorded file already owns {path}")
            existing.path, existing.role = path, role
        elif owner is not None:
            if (owner.account, owner.asset_id, owner.role) != (account, asset_id, role):
                raise RuntimeError(f"another recorded file already owns {path}")
            owner.sha256 = sha256
        else:
            self.copies.append(MemoryCopy(account, asset_id, role, path, sha256))


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
def adapter(sink: RecordingSink, tmp_path: Path) -> ICloudAdapter:
    account = AccountRef(
        name="primary",
        apple_id="someone@example.invalid",
        session_dir=tmp_path / "sessions" / "primary",
    )
    return ICloudAdapter(account, sink)


def in_april(day: int = 12, hour: int = 12) -> datetime:
    return datetime(2025, 4, day, hour, tzinfo=UTC)


# ----------------------------------------------------------------------
# Authentication
# ----------------------------------------------------------------------


def test_authenticate_creates_the_session_directory_outside_the_repo(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    adapter.authenticate(
        password_provider=lambda: "irrelevant",
        open_source=lambda **_: FakeSource([]),
    )
    assert (tmp_path / "sessions" / "primary").is_dir()


def test_a_two_factor_challenge_without_a_human_is_auth_required(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # An unattended run must stop and say so, not block forever on a prompt
    # nobody will ever see.
    def opener(**_: object) -> object:
        raise MFARequired

    result = adapter.authenticate(password_provider=lambda: None, open_source=opener)
    assert result.ok is False
    assert result.reason is Reason.AUTH_MFA_REQUIRED
    assert "photoflow auth" in result.message


def test_provider_exceptions_map_to_reason_codes_and_never_echo_their_text(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    class PyiCloudFailedLoginException(Exception):
        pass

    secret = "Invalid password: hunter2 for token abc123"

    def opener(**_: object) -> object:
        raise PyiCloudFailedLoginException(secret)

    result = adapter.authenticate(password_provider=lambda: "x", open_source=opener)
    assert result.reason is Reason.AUTH_FAILED
    assert "hunter2" not in repr(sink.events)
    assert "abc123" not in repr(sink.events)


# ----------------------------------------------------------------------
# Enumeration
# ----------------------------------------------------------------------


def test_in_period_assets_are_selected_and_others_are_only_counted(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # Ascending asset dates, so this test measures placement and nothing else.
    # Out-of-order traversal is its own case (it makes the run incomplete) and
    # it is covered by test_an_order_violation_makes_the_run_incomplete.
    source = FakeSource(
        [
            make_record_pair("B", asset_date=datetime(2025, 3, 31, 12, tzinfo=UTC)),
            make_record_pair("A", asset_date=in_april()),
            make_record_pair("C", asset_date=datetime(2025, 6, 1, 12, tzinfo=UTC)),
        ]
    )
    result = adapter.enumerate_period(source, APRIL)
    assert result.complete is True
    assert [o.asset_id for o in result.selected] == ["A"]
    assert (result.in_period, result.before_period, result.after_period) == (1, 1, 1)
    # Compact by default: no per-asset record for the out-of-period ones.
    assert sink.of("asset.observed") == []
    assert sink.of("enumeration.coverage")[0]["observed"] == 3


def test_the_diagnostic_flag_turns_on_the_whole_library_inventory(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # Off by default, per Q-C. It exists because Phase 1b's findings document
    # needs a whole-library inventory.
    source = FakeSource(
        [
            make_record_pair("A", asset_date=in_april()),
            make_record_pair("B", asset_date=datetime(2019, 1, 1, tzinfo=UTC)),
        ]
    )
    adapter.enumerate_period(source, APRIL, full_inventory=True)
    observed = sink.of("asset.observed")
    assert [record["asset_id"] for record in observed] == ["B"]
    assert observed[0]["reason"] == str(Reason.OUT_OF_PERIOD)


def test_undated_assets_are_always_recorded_and_never_silently_dropped(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    source = FakeSource([make_record_pair("A", asset_date=None)])
    result = adapter.enumerate_period(source, APRIL)
    assert result.undated == 1
    assert result.selected == []
    # Emitted with the compact default, not only under the diagnostic flag:
    # an undated asset is an exception, not a routine skip.
    undated = sink.of("asset.undated")
    assert len(undated) == 1
    assert undated[0]["reason"] == str(Reason.UNDATED)
    assert undated[0]["asset_date_source"] == "missing"


def test_an_asset_with_a_naive_epoch_date_is_undated_not_1970(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    master, asset = make_record_pair("A", asset_date=in_april())
    asset["fields"]["assetDate"] = {"value": None, "type": "TIMESTAMP"}
    result = adapter.enumerate_period(FakeSource([(master, asset)]), APRIL)
    assert result.undated == 1


def test_a_throttled_walk_is_incomplete_and_never_reports_success(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # review's restored risk 3: reaching a past book year means walking
    # from the present, so throttling mid-walk is the expected failure. A
    # truncated enumeration reported as complete would make the coverage
    # record lie about a period that was never fully seen.
    class PyiCloudServiceUnavailableException(Exception):
        pass

    source = FakeSource(
        [make_record_pair(f"A{i}", asset_date=in_april()) for i in range(5)],
        fail_after=2,
        failure=PyiCloudServiceUnavailableException("Apple is refusing to serve"),
    )
    result = adapter.enumerate_period(source, APRIL)
    assert result.complete is False
    assert result.reason is Reason.PROVIDER_THROTTLED
    assert result.observed == 2
    assert sink.of("enumeration.coverage")[0]["complete"] is False
    assert "enumeration.incomplete" in sink.names()


def test_a_failing_selection_callback_is_photoflows_error_not_the_providers(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # Issue #5 moved the download into `on_selected`, so a local disk, path,
    # or catalog fault now raises inside the walk. Reporting that as an
    # unmodelled provider error would misattribute photoflow's own failure to
    # Apple, which is the exact class of confusion the diagnostics work
    # exists to remove.
    records = [make_record_pair(f"A{i}", asset_date=in_april()) for i in range(5)]

    def explode(_observation: object) -> None:
        raise OSError(28, "No space left on device")

    result = adapter.enumerate_period(FakeSource(records), APRIL, on_selected=explode)
    assert result.complete is False
    assert result.reason is Reason.INTERNAL_ERROR
    assert result.observed == 1
    incomplete = sink.of("enumeration.incomplete")[0]
    assert incomplete["reason"] == str(Reason.INTERNAL_ERROR)
    assert incomplete["exception_family"] == exception_family(OSError())


def test_enumeration_never_stops_early_on_a_date(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # The correctness ruling in Q-B. Traversal may be newest-first on
    # addedDate while the filter is on assetDate, so an old photo added
    # recently sits arbitrarily deep in the walk. Anything that stopped when
    # it first saw an out-of-period date would strand it forever.
    added = datetime(2026, 1, 5, tzinfo=UTC)
    records = [
        make_record_pair("RECENT", asset_date=datetime(2025, 12, 30, tzinfo=UTC), added_date=added),
        make_record_pair("OLDER", asset_date=datetime(2025, 11, 1, tzinfo=UTC), added_date=added),
        # An import of an old photo, added yesterday. It is in period and it
        # is the last thing the iterator yields.
        make_record_pair("IMPORT", asset_date=in_april(), added_date=added - timedelta(days=400)),
    ]
    result = adapter.enumerate_period(FakeSource(records), APRIL)
    assert [o.asset_id for o in result.selected] == ["IMPORT"]
    assert result.observed == 3


def test_an_order_violation_makes_the_run_incomplete(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # the documented contract's runtime monotonicity assertion: a violated assertion
    # makes the run incomplete rather than falling back silently. Coverage of
    # the period would otherwise be claimed on the strength of an order that
    # did not hold.
    # Up then down, so it is monotonic in neither direction.
    records = [
        make_record_pair("A", asset_date=in_april(day=2)),
        make_record_pair("B", asset_date=in_april(day=20)),
        make_record_pair("C", asset_date=in_april(day=9)),
    ]
    result = adapter.enumerate_period(FakeSource(records), APRIL)
    assert result.complete is False
    assert result.reason is Reason.ORDER_VIOLATION
    assert result.order is not None and result.order.asset_date_monotonic is False
    violation = sink.of("enumeration.order_violation")[0]
    assert violation["reason"] == str(Reason.ORDER_VIOLATION)
    # The auditable reason reaches the coverage record too, so the run summary
    # says why it is incomplete and not merely that it is.
    coverage = sink.of("enumeration.coverage")[0]
    assert coverage["complete"] is False
    assert coverage["reason"] == str(Reason.ORDER_VIOLATION)


def test_a_monotonic_walk_stays_complete(adapter: ICloudAdapter) -> None:
    # The other side of the assertion: ordered traversal is not penalized.
    records = [
        make_record_pair("A", asset_date=in_april(day=2)),
        make_record_pair("B", asset_date=in_april(day=9)),
        make_record_pair("C", asset_date=in_april(day=20)),
    ]
    result = adapter.enumerate_period(FakeSource(records), APRIL)
    assert result.complete is True
    assert result.reason is Reason.SELECTED


def test_limit_bounds_downloads_but_not_the_walk(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    records = [make_record_pair(f"A{i}", asset_date=in_april()) for i in range(5)]
    result = adapter.enumerate_period(FakeSource(records), APRIL, limit=2)
    assert len(result.selected) == 2
    # The coverage record still describes the whole period: truncating the
    # walk to honor a download limit would make it lie.
    assert result.observed == 5
    assert result.in_period == 5
    assert len(sink.of("asset.skipped")) == 3


def test_an_in_period_asset_with_no_original_is_reported_not_dropped(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    source = FakeSource([make_record_pair("A", asset_date=in_april(), url=None, byte_size=None)])
    result = adapter.enumerate_period(source, APRIL)
    assert result.selected == []
    assert result.in_period == 1
    assert sink.of("asset.unavailable")[0]["reason"] == str(Reason.NO_ORIGINAL_VERSION)


def test_the_coverage_record_carries_both_period_forms(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    adapter.enumerate_period(FakeSource([]), APRIL)
    coverage = sink.of("enumeration.coverage")[0]
    assert coverage["start_local"] == "2025-04-01T00:00:00-04:00"
    assert coverage["start_utc"] == "2025-04-01T04:00:00+00:00"
    assert coverage["timezone"] == NY
    assert coverage["complete"] is True


# ----------------------------------------------------------------------
# Download
# ----------------------------------------------------------------------


def download_one(
    adapter: ICloudAdapter,
    tmp_path: Path,
    index: MemoryIndex,
    *,
    payload: bytes = b"synthetic-bytes",
    asset_id: str = "A",
    byte_size: int | None = None,
) -> tuple[object, Path]:
    url = f"https://example.invalid/{asset_id}"
    master, asset = make_record_pair(
        asset_id,
        asset_date=in_april(),
        url=url,
        byte_size=len(payload) if byte_size is None else byte_size,
    )
    observation = project_asset(master, asset)
    source = FakeSource([(master, asset)], payloads={url: payload})
    destination = tmp_path / "staging" / f"{asset_id}.HEIC"
    return adapter.download(source, observation, destination, index), destination


def test_a_download_lands_verified_and_is_recorded_by_hash(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    index = MemoryIndex()
    payload = b"a synthetic original, chunked on the way in"
    outcome, destination = download_one(adapter, tmp_path, index, payload=payload)
    assert outcome.ok is True
    assert destination.read_bytes() == payload
    assert outcome.sha256 == hashlib.sha256(payload).hexdigest()
    assert index.hash_for_path(destination.as_posix()) == outcome.sha256
    # No .partial survives a successful download.
    assert list(destination.parent.glob("*.partial")) == []
    assert sink.of("asset.downloaded")[0]["sha256"] == outcome.sha256


def test_a_size_mismatch_is_a_failure_and_leaves_nothing_behind(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    outcome, destination = download_one(adapter, tmp_path, index, payload=b"short", byte_size=9999)
    assert outcome.reason is Reason.SIZE_MISMATCH
    assert destination.exists() is False
    assert list(destination.parent.glob("*.partial")) == []
    assert index.by_hash == {}


def test_a_failed_fetch_leaves_no_partial_and_records_nothing(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url)
    observation = project_asset(master, asset)
    source = FakeSource([(master, asset)], fetch_failure=ConnectionError("reset"))
    destination = tmp_path / "staging" / "A.HEIC"
    outcome = adapter.download(source, observation, destination, index)
    assert outcome.reason is Reason.PROVIDER_CONNECTION_ERROR
    assert list(destination.parent.iterdir()) == []


def test_a_410_is_reported_as_an_expired_link_not_an_unreadable_response(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # Regression: failures must be classified and reported without private data.
    # shape (PyiCloudAPIResponseException, http_status 410, url_age_ms
    # ~1.7M), and it was bucketed as PROVIDER_RESPONSE_INVALID, which reads
    # to an operator as "iCloud sent something photoflow couldn't parse".
    # That misled the investigation toward parsing and auth. A 410 is
    # perfectly readable: the signed URL expired.
    index = MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url)
    observation = project_asset(master, asset)
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        fetch_failure=exc_type("Gone"),
        fetch_failure_http_status=410,
    )
    destination = tmp_path / "staging" / "A.HEIC"
    outcome = adapter.download(source, observation, destination, index)
    assert outcome.reason is Reason.PROVIDER_LINK_EXPIRED


def test_a_non_410_api_response_error_still_reads_as_unparseable(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # The 410 reclassification must not swallow every PyiCloudAPIResponseException.
    index = MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url)
    observation = project_asset(master, asset)
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        fetch_failure=exc_type("Bad Gateway"),
        fetch_failure_http_status=502,
    )
    destination = tmp_path / "staging" / "A.HEIC"
    outcome = adapter.download(source, observation, destination, index)
    assert outcome.reason is Reason.PROVIDER_RESPONSE_INVALID


def test_url_age_reflects_true_page_arrival_not_selection_order(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for the documented contract (the external review's P1 on PR #9).

    Apple mints every signed URL in a CloudKit page at once, when that page's
    response arrives, not one at a time as the walk selects each asset out of
    it (`third_party/pyicloud_ipd/services/photos.py:524-556`, page size 100).
    `on_selected` downloads synchronously and blocks the walk the documented contract,
    so if `url_age_ms` were stamped per selection, every asset after the
    first in a page would look freshly minted regardless of how long the page
    had actually been sitting on already-downloaded links.

    This feeds a full page (100 records, production's page size) through in
    one batch and proves later assets in that page report a truthful,
    increasing `url_age_ms` as the synthetic clock advances during each
    download. It fails against the pre-decision-013 per-selection stamp
    (every asset reads ~0 regardless of position) and passes with the
    page-arrival stamp.
    """
    ticks = {"value": 0}

    def fake_monotonic_ns() -> int:
        return ticks["value"]

    monkeypatch.setattr("time.monotonic_ns", fake_monotonic_ns)

    PAGE_SIZE = 100
    DOWNLOAD_STEP_MS = 1_000_000  # simulated per-download wall-clock cost, in ns
    records = [
        make_record_pair(
            f"asset-{i}",
            asset_date=in_april(),
            url=f"https://example.invalid/{i}",
            byte_size=None,
        )
        for i in range(PAGE_SIZE)
    ]
    payloads = {
        f"https://example.invalid/{i}": f"payload-{i}".encode() for i in range(PAGE_SIZE)
    }
    source = FakeSource(records, payloads=payloads, page_size=PAGE_SIZE)
    index = MemoryIndex()

    ages: list[int] = []

    def on_selected(observation: object) -> None:
        adapter.download(
            source,  # type: ignore[arg-type]
            observation,  # type: ignore[arg-type]
            tmp_path / "staging" / f"{observation.asset_id}.HEIC",  # type: ignore[attr-defined]
            index,
        )
        ages.append(int(sink.of("asset.downloaded")[-1]["url_age_ms"]))
        ticks["value"] += DOWNLOAD_STEP_MS

    adapter.enumerate_period(source, APRIL, on_selected=on_selected)

    assert len(ages) == PAGE_SIZE
    assert ages[0] == 0
    # Strictly increasing: every asset after the first was minted at the same
    # moment (page arrival) but used later, after the assets ahead of it in
    # the page finished downloading.
    assert all(earlier < later for earlier, later in zip(ages, ages[1:]))
    assert ages[-1] >= (PAGE_SIZE - 1) * (DOWNLOAD_STEP_MS // 1_000_000)


def test_a_second_page_gets_its_own_fresh_mint_time(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The page-arrival clock must reset per page, not just stamp once ever:
    # otherwise a long walk would make every later page look as stale as the
    # first one's assets, which is just as wrong as the bug this corrects.
    ticks = {"value": 0}

    def fake_monotonic_ns() -> int:
        return ticks["value"]

    monkeypatch.setattr("time.monotonic_ns", fake_monotonic_ns)

    PAGE_SIZE = 2
    records = [
        make_record_pair(
            f"asset-{i}", asset_date=in_april(), url=f"https://example.invalid/{i}", byte_size=None
        )
        for i in range(PAGE_SIZE * 2)
    ]
    payloads = {
        f"https://example.invalid/{i}": f"payload-{i}".encode() for i in range(PAGE_SIZE * 2)
    }
    source = FakeSource(records, payloads=payloads, page_size=PAGE_SIZE)
    index = MemoryIndex()
    ages: list[int] = []

    def on_selected(observation: object) -> None:
        ticks["value"] += 5_000_000  # walk/select cost between records
        adapter.download(
            source,  # type: ignore[arg-type]
            observation,  # type: ignore[arg-type]
            tmp_path / "staging" / f"{observation.asset_id}.HEIC",  # type: ignore[attr-defined]
            index,
        )
        ages.append(int(sink.of("asset.downloaded")[-1]["url_age_ms"]))

    adapter.enumerate_period(source, APRIL, on_selected=on_selected)

    # First asset of page 2 (index PAGE_SIZE) is freshly minted at the moment
    # page 2 arrives, so its age is small again, not the accumulated age a
    # single walk-start mint would have given it.
    assert ages[PAGE_SIZE] < ages[PAGE_SIZE - 1]


def test_an_expired_link_is_refreshed_and_retried_once(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    asset_id = "A"
    stale_url = "https://example.invalid/stale"
    fresh_url = "https://example.invalid/fresh"
    master, asset = make_record_pair(asset_id, asset_date=in_april(), url=stale_url, byte_size=None)
    observation = project_asset(master, asset)
    fresh_master, fresh_asset = make_record_pair(
        asset_id, asset_date=in_april(), url=fresh_url, byte_size=None
    )
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        fetch_failure=exc_type("Gone"),
        fetch_failure_http_status=410,
        fetch_failure_urls={stale_url},
        payloads={fresh_url: b"fresh-bytes"},
        refresh_records={asset_id: (fresh_master, fresh_asset)},
    )
    destination = tmp_path / "staging" / "A.HEIC"

    outcome = adapter.download(source, observation, destination, index)

    assert outcome.reason is Reason.SELECTED
    assert outcome.link_refreshed is True
    assert destination.read_bytes() == b"fresh-bytes"
    assert source.refresh_calls == [asset_id]
    assert adapter.link_refresh_retries == 1


def test_a_second_expired_link_after_retry_reports_expired_and_does_not_loop(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    asset_id = "A"
    stale_url = "https://example.invalid/stale"
    fresh_url = "https://example.invalid/also-expired"
    master, asset = make_record_pair(asset_id, asset_date=in_april(), url=stale_url, byte_size=None)
    observation = project_asset(master, asset)
    fresh_master, fresh_asset = make_record_pair(
        asset_id, asset_date=in_april(), url=fresh_url, byte_size=None
    )
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        # No `fetch_failure_urls`: every URL from this source fails, so the
        # retry's fresh URL also 410s.
        fetch_failure=exc_type("Gone"),
        fetch_failure_http_status=410,
        refresh_records={asset_id: (fresh_master, fresh_asset)},
    )
    destination = tmp_path / "staging" / "A.HEIC"

    outcome = adapter.download(source, observation, destination, index)

    assert outcome.reason is Reason.PROVIDER_LINK_EXPIRED
    assert outcome.link_refreshed is True
    assert source.refresh_calls == [asset_id]
    assert adapter.link_refresh_retries == 1
    assert destination.exists() is False


def test_a_source_without_refresh_support_reports_expired_as_it_always_did(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # Duck-typed like `last_fetch_diagnostics`: a source with no
    # `refresh_record` at all (an older double, any future source) must not
    # be treated as an error, just as "no retry available".
    index = MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=None)
    observation = project_asset(master, asset)
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})

    class NoRefreshSource:
        def __init__(self) -> None:
            self._diag = None

        def iter_records(self):  # pragma: no cover - unused here
            return iter(())

        def fetch(self, fetch_url: str):
            from photoflow.icloud.diagnostics import FetchDiagnostics

            self._diag = FetchDiagnostics(stale_rscd_401_cleared=False, http_status=410)
            raise exc_type("Gone")

        def last_fetch_diagnostics(self):
            return self._diag

    source = NoRefreshSource()
    destination = tmp_path / "staging" / "A.HEIC"
    outcome = adapter.download(source, observation, destination, index)  # type: ignore[arg-type]

    assert outcome.reason is Reason.PROVIDER_LINK_EXPIRED
    assert outcome.link_refreshed is False
    assert adapter.link_refresh_retries == 0


def test_a_refresh_does_not_reset_the_page_clock_for_the_rest_of_the_page(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A 410 on one asset triggers a single-record re-fetch. The other assets
    # in that page were still minted when the page arrived, so their
    # `url_age_ms` must keep measuring from page arrival, not from the
    # refresh: understating age exactly when links are already expiring is
    # the failure this diagnostic exists to catch.
    ticks = {"value": 0}
    monkeypatch.setattr("time.monotonic_ns", lambda: ticks["value"])

    STEP_NS = 10_000_000
    stale_url = "https://example.invalid/0"
    fresh_url = "https://example.invalid/0-fresh"
    records = [
        make_record_pair(
            f"asset-{i}", asset_date=in_april(), url=f"https://example.invalid/{i}", byte_size=None
        )
        for i in range(3)
    ]
    fresh_master, fresh_asset = make_record_pair(
        "asset-0", asset_date=in_april(), url=fresh_url, byte_size=None
    )
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    payloads = {f"https://example.invalid/{i}": f"payload-{i}".encode() for i in (1, 2)}
    payloads[fresh_url] = b"fresh-bytes"
    source = FakeSource(
        records,
        payloads=payloads,
        page_size=3,
        fetch_failure=exc_type("Gone"),
        fetch_failure_http_status=410,
        fetch_failure_urls={stale_url},
        refresh_records={"asset-0": (fresh_master, fresh_asset)},
    )
    index = MemoryIndex()
    ages: list[int] = []

    def on_selected(observation: object) -> None:
        ticks["value"] += STEP_NS
        adapter.download(
            source,  # type: ignore[arg-type]
            observation,  # type: ignore[arg-type]
            tmp_path / "staging" / f"{observation.asset_id}.HEIC",  # type: ignore[attr-defined]
            index,
        )
        ages.append(int(sink.of("asset.downloaded")[-1]["url_age_ms"]))

    adapter.enumerate_period(source, APRIL, on_selected=on_selected)

    assert adapter.link_refresh_retries == 1
    # The refreshed asset's own mint time is the refresh moment, honestly.
    assert ages[0] == 0
    # Its page-mates still measure from the page's real arrival at t=0.
    assert ages[1] == 20
    assert ages[2] == 30


def test_a_refresh_that_finds_nothing_is_counted_and_recorded(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    # A run where every re-fetch misses must not look like a run with no
    # expiries at all.
    index = MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=None)
    observation = project_asset(master, asset)
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        fetch_failure=exc_type("Gone"),
        fetch_failure_http_status=410,
    )

    outcome = adapter.download(source, observation, tmp_path / "staging" / "A.HEIC", index)

    assert outcome.reason is Reason.PROVIDER_LINK_EXPIRED
    assert adapter.link_refresh_retries == 0
    assert adapter.link_refresh_failures == 1
    failed = sink.of("asset.link_refresh_failed")
    assert [record["cause"] for record in failed] == ["refused"]
    assert failed[0]["asset_id"] == "A"


def test_a_source_without_refresh_support_records_an_unsupported_miss(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    index = MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=None)
    observation = project_asset(master, asset)
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})

    class NoRefreshSource:
        def iter_records(self):  # pragma: no cover - unused here
            return iter(())

        def fetch(self, fetch_url: str):
            raise exc_type("Gone")

        def last_fetch_diagnostics(self):
            from photoflow.icloud.diagnostics import FetchDiagnostics

            return FetchDiagnostics(stale_rscd_401_cleared=False, http_status=410)

    adapter.download(NoRefreshSource(), observation, tmp_path / "staging" / "A.HEIC", index)  # type: ignore[arg-type]

    assert adapter.link_refresh_failures == 1
    assert [record["cause"] for record in sink.of("asset.link_refresh_failed")] == ["unsupported"]


def test_a_refreshed_record_with_no_url_is_a_miss_not_a_counted_retry(
    adapter: ICloudAdapter, sink: RecordingSink, tmp_path: Path
) -> None:
    # `link_refreshes` claims a refresh-and-retry attempt happened. A record
    # that comes back carrying no URL retries nothing, so counting it there
    # would report a fetch the run never made.
    index = MemoryIndex()
    asset_id = "A"
    stale_url = "https://example.invalid/stale"
    master, asset = make_record_pair(asset_id, asset_date=in_april(), url=stale_url, byte_size=None)
    observation = project_asset(master, asset)
    urlless_master, urlless_asset = make_record_pair(
        asset_id, asset_date=in_april(), url=None, byte_size=None
    )
    exc_type = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        fetch_failure=exc_type("Gone"),
        fetch_failure_http_status=410,
        fetch_failure_urls={stale_url},
        refresh_records={asset_id: (urlless_master, urlless_asset)},
    )

    outcome = adapter.download(source, observation, tmp_path / "staging" / "A.HEIC", index)

    assert outcome.reason is Reason.PROVIDER_LINK_EXPIRED
    assert outcome.link_refreshed is False
    assert adapter.link_refresh_retries == 0
    assert adapter.link_refresh_failures == 1
    assert [record["cause"] for record in sink.of("asset.link_refresh_failed")] == ["no_fresh_url"]


def test_a_source_whose_page_clock_never_runs_says_so_once(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # A vendored bump that renames or slots `photos_request` skips the wrap,
    # and `url_age_ms` silently reverts to the per-selection stamp decision
    # 013 removed. The fallback is legitimate; being silent about it is not.
    records = [
        make_record_pair(f"asset-{i}", asset_date=in_april(), url=f"https://example.invalid/{i}")
        for i in range(3)
    ]

    class BrokenPageClockSource(FakeSource):
        tracks_page_arrival = True
        page_clock_unavailable_cause = "no_photos_request"

        def last_page_arrival_ns(self) -> int | None:
            return None

    source = BrokenPageClockSource(records)
    source.tracks_page_arrival = True

    adapter.enumerate_period(source, APRIL)

    reported = sink.of("enumeration.page_clock_unavailable")
    assert len(reported) == 1
    assert reported[0]["cause"] == "no_photos_request"


def test_a_source_that_never_tracked_pages_stays_silent(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # The offline fake with no simulated paging is the ordinary
    # optional-capability case, not a degradation, so it gets no record.
    records = [
        make_record_pair("asset-0", asset_date=in_april(), url="https://example.invalid/0")
    ]

    adapter.enumerate_period(FakeSource(records), APRIL)

    assert sink.of("enumeration.page_clock_unavailable") == []


def test_a_hash_verified_destination_is_a_skip(adapter: ICloudAdapter, tmp_path: Path) -> None:
    index = MemoryIndex()
    first, destination = download_one(adapter, tmp_path, index)
    second, _ = download_one(adapter, tmp_path, index)
    assert second.reason is Reason.ALREADY_RECORDED
    assert second.sha256 == first.sha256
    # Idempotency: re-running produced no second file and no second row.
    assert len(list(destination.parent.iterdir())) == 1


def test_an_unverified_destination_is_a_collision_not_a_skip(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # Hash-grade, not path-grade the documented contract. A file photoflow never
    # verified is not evidence that the asset was downloaded, and it is
    # neither overwritten nor deleted.
    index = MemoryIndex()
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    squatter = staging / "A.HEIC"
    squatter.write_bytes(b"something that was already here")

    outcome, _ = download_one(adapter, tmp_path, index)
    assert outcome.reason is Reason.DESTINATION_COLLISION
    assert squatter.read_bytes() == b"something that was already here"
    assert index.by_hash == {}
    assert sink.of("asset.collision")[0]["reason"] == str(Reason.DESTINATION_COLLISION)


def test_identical_bytes_from_a_second_source_asset_are_preserved_as_a_duplicate(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # Steering spec 3.3: every distinct source asset keeps its own physical
    # copy, even when the bytes are identical. The second copy is installed,
    # recorded under its own source identity, and flagged as an exact
    # duplicate of the first rather than discarded.
    index = MemoryIndex()
    payload = b"identical bytes"
    _, first_path = download_one(adapter, tmp_path, index, payload=payload, asset_id="A")
    outcome, second_path = download_one(adapter, tmp_path, index, payload=payload, asset_id="B")

    assert outcome.reason is Reason.SELECTED
    assert outcome.duplicate_hash is True
    assert outcome.duplicate_of == first_path.as_posix()
    assert outcome.path == second_path
    assert first_path.read_bytes() == payload
    assert second_path.read_bytes() == payload
    assert sorted(index.by_path) == sorted([first_path.as_posix(), second_path.as_posix()])
    assert [(c.asset_id, c.role) for c in index.copies_of(outcome.sha256)] == [
        ("A", "original"),
        ("B", "original"),
    ]
    downloaded = sink.of("asset.downloaded")[-1]
    assert downloaded["duplicate_hash"] is True
    assert downloaded["duplicate_of"] == first_path.as_posix()
    assert "restored" not in downloaded


def test_a_destination_owned_by_another_asset_is_stepped_around_not_skipped(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # The caller asked for a name another source asset already owns. The
    # adapter must not treat that asset's file as this asset's download.
    index = MemoryIndex()
    first, destination = download_one(adapter, tmp_path, index, payload=b"aaa", asset_id="A")
    assert first.reason is Reason.SELECTED

    master, asset = make_record_pair("B", asset_date=in_april(), url="https://example.invalid/B", byte_size=3)
    observation = project_asset(master, asset)
    source = FakeSource([(master, asset)], payloads={"https://example.invalid/B": b"bbb"})
    second = adapter.download(source, observation, destination, index)
    assert second.reason is Reason.SELECTED
    assert second.path != destination
    assert second.path.parent == destination.parent
    assert second.path.suffix == destination.suffix
    assert second.path.read_bytes() == b"bbb"
    assert destination.read_bytes() == b"aaa"
    assert [(c.asset_id, c.path) for c in index.copies] == [
        ("A", destination.as_posix()),
        ("B", second.path.as_posix()),
    ]

    # Rerun with the same requested name: B's own alternate is found and
    # verified, nothing is fetched or written again.
    repeat = adapter.download(source, observation, destination, index)
    assert repeat.reason is Reason.ALREADY_RECORDED
    assert repeat.path == second.path
    assert len(index.copies) == 2


def test_a_name_recorded_to_another_asset_whose_file_is_gone_is_still_stepped_around(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # A's row still owns the name although A's file was deleted. B must not
    # take the name (the catalog would refuse it after the fetch) and A must
    # still get its restore at its own path.
    index = MemoryIndex()
    _, destination = download_one(adapter, tmp_path, index, payload=b"aaa", asset_id="A")
    destination.unlink()
    master, asset = make_record_pair("B", asset_date=in_april(), url="https://example.invalid/B", byte_size=3)
    observation = project_asset(master, asset)
    source = FakeSource([(master, asset)], payloads={"https://example.invalid/B": b"bbb"})

    second = adapter.download(source, observation, destination, index)
    assert second.reason is Reason.SELECTED
    assert second.path != destination
    assert destination.exists() is False

    restored, _ = download_one(adapter, tmp_path, index, payload=b"aaa", asset_id="A")
    assert (restored.reason, restored.restored) == (Reason.SELECTED, True)
    assert destination.read_bytes() == b"aaa"
    assert sorted(c.asset_id for c in index.copies) == ["A", "B"]


def test_a_live_photo_stepped_around_keeps_its_video_half_beside_its_own_still(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    _, destination = download_one(adapter, tmp_path, index, payload=b"aaa", asset_id="A")
    still_url, movie_url = "https://example.invalid/B", "https://example.invalid/B-mov"
    master, asset = make_record_pair(
        "B",
        asset_date=in_april(),
        url=still_url,
        byte_size=3,
        with_video_complement=True,
        complement_url=movie_url,
        complement_size=4,
    )
    observation = project_asset(master, asset)
    source = FakeSource([(master, asset)], payloads={still_url: b"bbb", movie_url: b"mov!"})

    outcome = adapter.download(source, observation, destination, index)
    assert outcome.reason is Reason.SELECTED
    assert outcome.complement is not None and outcome.complement.reason is Reason.SELECTED
    assert outcome.path != destination
    assert outcome.complement.path.stem == outcome.path.stem
    assert destination.with_suffix(".MOV").exists() is False
    assert outcome.complement.path.read_bytes() == b"mov!"

    again = adapter.download(source, observation, destination, index)
    assert (again.reason, again.complement.reason) == (Reason.ALREADY_RECORDED, Reason.ALREADY_RECORDED)
    assert len(index.copies) == 3


def test_an_alternate_destination_squatted_by_an_unrecorded_file_is_a_collision(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    _, destination = download_one(adapter, tmp_path, index, payload=b"aaa", asset_id="A")
    master, asset = make_record_pair("B", asset_date=in_april(), url="https://example.invalid/B", byte_size=3)
    observation = project_asset(master, asset)
    source = FakeSource([(master, asset)], payloads={"https://example.invalid/B": b"bbb"})
    probe = adapter.download(source, observation, destination, index)
    alternate = probe.path
    alternate.unlink()
    index.forget_path(alternate.as_posix())
    alternate.write_bytes(b"not photoflow's")

    outcome = adapter.download(source, observation, destination, index)
    assert outcome.reason is Reason.DESTINATION_COLLISION
    assert outcome.path == alternate
    assert alternate.read_bytes() == b"not photoflow's"
    assert destination.read_bytes() == b"aaa"
    assert len(index.copies) == 1


def test_identical_bytes_in_two_accounts_are_two_preserved_copies(
    sink: RecordingSink, tmp_path: Path
) -> None:
    # The household case: the same photo in both accounts. Two source
    # assets, two files, two rows, one duplicate group.
    index = MemoryIndex()
    payload = b"the same picture, sent between phones"
    outcomes = []
    for name in ("primary", "secondary"):
        account = AccountRef(
            name=name,
            apple_id=f"{name}@example.invalid",
            session_dir=tmp_path / "sessions" / name,
        )
        adapter = ICloudAdapter(account, sink)
        outcome, _ = download_one(
            adapter, tmp_path / name, index, payload=payload, asset_id="SHARED"
        )
        outcomes.append(outcome)
    assert [o.reason for o in outcomes] == [Reason.SELECTED, Reason.SELECTED]
    assert [o.duplicate_hash for o in outcomes] == [False, True]
    assert outcomes[1].duplicate_of == outcomes[0].path.as_posix()
    assert all(o.path.read_bytes() == payload for o in outcomes)
    assert [c.account for c in index.copies_of(outcomes[0].sha256)] == ["primary", "secondary"]


def test_a_repeat_of_the_same_source_asset_at_a_new_path_is_a_skip(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # Import idempotency (spec 3.2), as distinct from duplicate handling: the
    # same source asset fetched again, to a destination that differs from
    # the recorded one (a renamed staging root, say), is not a second copy.
    # The copy already on disk stands and the new partial is discarded.
    index = MemoryIndex()
    payload = b"bytes staged once"
    first, first_path = download_one(adapter, tmp_path / "old", index, payload=payload)
    second, second_path = download_one(adapter, tmp_path / "new", index, payload=payload)

    assert second.reason is Reason.ALREADY_RECORDED
    assert second.path == first_path
    assert second_path.exists() is False
    assert second_path.with_name(second_path.name + ".partial").exists() is False
    assert index.by_path == {first_path.as_posix(): first.sha256}
    skipped = sink.of("asset.skipped")[-1]
    assert skipped["path"] == first_path.as_posix()
    assert "duplicate_hash" not in skipped


def test_a_missing_managed_file_is_restored_under_the_same_identity(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # Spec 3.2 names "missing managed files" as a state an incremental import
    # must recognise. The repair is a re-stage: same source identity, same
    # row (moved, not duplicated), and a visible record that it happened.
    index = MemoryIndex()
    payload = b"bytes that went missing"
    first, path = download_one(adapter, tmp_path, index, payload=payload)
    path.unlink()

    second, _ = download_one(adapter, tmp_path, index, payload=payload)
    assert second.reason is Reason.SELECTED
    assert second.restored is True
    assert second.duplicate_hash is False
    assert path.read_bytes() == payload
    assert index.by_path == {path.as_posix(): first.sha256}
    assert len(index.copies_of(first.sha256)) == 1
    assert sink.of("asset.downloaded")[-1]["restored"] is True


def test_a_crash_between_record_and_install_is_repaired_by_the_next_run(
    adapter: ICloudAdapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The row is written before the rename on purpose. A process that dies
    # between the two leaves a row with no file, and the next run re-stages
    # it. The reverse order would leave a file with no row, which is a
    # collision no later run can clear without a person deleting the file.
    index = MemoryIndex()
    payload = b"bytes interrupted mid-install"
    real_replace = Path.replace
    armed = {"on": True}

    def dying_replace(self: Path, target: Path) -> Path:
        if armed["on"]:
            armed["on"] = False
            raise KeyboardInterrupt("simulated process death")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", dying_replace)
    with pytest.raises(KeyboardInterrupt):
        download_one(adapter, tmp_path, index, payload=payload)
    destination = tmp_path / "staging" / "A.HEIC"
    assert destination.exists() is False
    assert index.hash_for_path(destination.as_posix()) is not None
    assert destination.with_name("A.HEIC.partial").exists()

    outcome, _ = download_one(adapter, tmp_path, index, payload=payload)
    assert outcome.reason is Reason.SELECTED
    assert outcome.restored is True
    assert destination.read_bytes() == payload
    # The partial the dead run left is not photoflow's to destroy: it is
    # left where it was (verify reports it as unrecorded) and the fresh
    # bytes streamed through a sibling name that was free.
    assert destination.with_name("A.HEIC.partial").exists()
    assert destination.with_name("A.HEIC.2.partial").exists() is False
    assert len(index.copies) == 1


def test_a_stale_partial_from_an_interrupted_run_is_left_alone_not_trusted(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # Whatever sits at `<name>.partial` was not written by this run, so it is
    # neither renamed into place nor opened for writing (which would
    # truncate it). The stream takes the next free sibling name instead.
    index = MemoryIndex()
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    stale = staging / "A.HEIC.partial"
    stale.write_bytes(b"half of something from last time")
    payload = b"the whole thing"
    outcome, destination = download_one(adapter, tmp_path, index, payload=payload)
    assert outcome.reason is Reason.SELECTED
    assert destination.read_bytes() == payload
    assert stale.read_bytes() == b"half of something from last time"
    assert sorted(staging.iterdir()) == sorted([destination, stale])


def test_a_catalog_that_refuses_the_path_installs_nothing(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # Verified bytes the catalog will not own are not installed: a file on
    # disk with no row to vouch for it is the state the record-first order
    # exists to prevent. The partial goes, the failure names its stage. The
    # ownership check steps around a name another asset owns before the
    # fetch, so the refusal here is one the adapter could not foresee.
    class RefusingIndex(MemoryIndex):
        def record(self, **kwargs) -> None:
            raise RuntimeError("catalog refused the row")

    index = RefusingIndex()
    outcome, destination = download_one(adapter, tmp_path, index)
    assert outcome.reason is Reason.INTERNAL_ERROR
    assert destination.exists() is False
    assert destination.with_name("A.HEIC.partial").exists() is False
    failed = sink.of("asset.failed")[-1]
    assert failed["failure_stage"] == "catalog_record"
    assert len(index.copies) == 0


# ----------------------------------------------------------------------
# Unavailable originals (external review finding 4)
# ----------------------------------------------------------------------


def test_in_period_assets_with_no_original_are_counted_not_just_logged(
    adapter: ICloudAdapter, sink: RecordingSink
) -> None:
    # An in-period asset iCloud offers no original for never reaches
    # `selected`, so the download loop never sees it and it cannot appear in
    # any tally derived from download outcomes. Counted here, it is the one
    # place a caller can learn the period was not fully staged.
    records = [
        make_record_pair("A", asset_date=in_april(1)),
        make_record_pair("B", asset_date=in_april(2), url=None, byte_size=None),
        make_record_pair("C", asset_date=in_april(3), url=None, byte_size=None),
    ]
    result = adapter.enumerate_period(FakeSource(records), APRIL)

    assert result.in_period == 3
    assert len(result.selected) == 1
    assert result.unavailable == 2
    assert result.coverage_fields()["unavailable"] == 2


def test_a_period_with_every_original_available_reports_none_unavailable(
    adapter: ICloudAdapter,
) -> None:
    records = [make_record_pair("A", asset_date=in_april(1))]
    result = adapter.enumerate_period(FakeSource(records), APRIL)
    assert result.unavailable == 0


# ----------------------------------------------------------------------
# Triggering 2FA code delivery (external review finding 2)
# ----------------------------------------------------------------------


class FakeService:
    """A stand-in for the vendored `PyiCloudService`, 2FA surface only.

    Offline by construction. No live Apple authentication happens in this
    suite, this run included: the point under test is the *order* of calls
    photoflow makes, which is a property of photoflow, not of Apple.
    """

    def __init__(self, *, requires_2fa: bool = True, trigger_result: bool = True) -> None:
        self.requires_2fa = requires_2fa
        self.requires_2sa = False
        self.calls: list[str] = []
        self._trigger_result = trigger_result
        self.session = None
        self.photos = None

    def trigger_push_notification(self) -> bool:
        self.calls.append("trigger")
        return self._trigger_result

    def validate_2fa_code(self, code: str) -> bool:
        self.calls.append(f"validate:{code}")
        return True

    def trust_session(self) -> bool:
        self.calls.append("trust")
        return True


def open_with(
    monkeypatch: pytest.MonkeyPatch,
    service: FakeService,
    tmp_path: Path,
    code_prompt: object,
) -> object:
    from photoflow.icloud import adapter as adapter_module

    class FakeUpstream:
        @staticmethod
        def PyiCloudService(*args: object, **kwargs: object) -> FakeService:
            return service

    monkeypatch.setattr(adapter_module, "_import_upstream", lambda: FakeUpstream)
    return adapter_module.open_upstream_source(
        apple_id="someone@example.invalid",
        session_dir=tmp_path,
        password_provider=lambda: "irrelevant",
        code_prompt=code_prompt,
    )


def test_apple_is_asked_to_send_a_code_before_a_human_is_asked_to_type_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Apple's 2026 flow does not necessarily push a code on sign-in alone; it
    # wants a PUT to /verify/trusteddevice/securitycode first, which is what
    # the vendored flow does before prompting (authentication.py:152-163).
    # Without it the prompt asks for a code that was never sent, and first-run
    # authentication cannot be completed.
    service = FakeService()
    prompted: list[str] = []

    def code_prompt() -> str:
        prompted.append("asked")
        # The human is asked only after Apple was asked to deliver.
        assert service.calls == ["trigger"]
        return "123456"

    open_with(monkeypatch, service, tmp_path, code_prompt)
    assert prompted == ["asked"]
    assert service.calls == ["trigger", "validate:123456", "trust"]


def test_the_code_still_comes_only_from_the_human(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The constitution's hard line: requesting delivery is not automating 2FA.
    # The only value ever validated is the one the prompt returned, and there
    # is no path by which photoflow obtains, derives, or stores a code.
    service = FakeService()
    open_with(monkeypatch, service, tmp_path, lambda: "  654321  ")
    assert service.calls == ["trigger", "validate:654321", "trust"]


def test_an_unattended_run_never_triggers_a_code_it_cannot_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # No human means no code can be entered, so pushing a notification to
    # the user's devices would be noise about a run that is about to stop anyway.
    service = FakeService()
    with pytest.raises(MFARequired):
        open_with(monkeypatch, service, tmp_path, None)
    assert service.calls == []


def test_a_prompt_that_cannot_hear_rejection_gets_one_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = FakeService()
    service.validate_2fa_code = lambda code: service.calls.append(f"validate:{code}") or False  # type: ignore[method-assign]
    asked: list[str] = []

    def code_prompt() -> str:
        asked.append("asked")
        return "111111"

    with pytest.raises(MFARequired):
        open_with(monkeypatch, service, tmp_path, code_prompt)

    assert asked == ["asked"]


def test_a_prompt_that_hears_rejection_is_asked_again_then_gives_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from photoflow.icloud.adapter import MFARejected

    service = FakeService()
    service.validate_2fa_code = lambda code: service.calls.append(f"validate:{code}") or False  # type: ignore[method-assign]
    asked: list[bool] = []

    def code_prompt(*, rejected: bool = False) -> str:
        asked.append(rejected)
        return "111111"

    with pytest.raises(MFARejected):
        open_with(monkeypatch, service, tmp_path, code_prompt)

    assert asked == [False, True, True]
    assert "trust" not in service.calls


def test_a_prompt_that_hears_rejection_can_recover_on_the_second_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = FakeService()
    codes = iter(["111111", "222222"])
    service.validate_2fa_code = lambda code: service.calls.append(f"validate:{code}") or code == "222222"  # type: ignore[method-assign]

    open_with(monkeypatch, service, tmp_path, lambda *, rejected=False: next(codes))

    assert service.calls == ["trigger", "validate:111111", "validate:222222", "trust"]


def test_a_wrong_password_is_not_retried_by_the_adapter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from photoflow.icloud import adapter as adapter_module

    constructed: list[int] = []

    class PyiCloudFailedLoginException(Exception):
        pass

    class FakeUpstream:
        @staticmethod
        def PyiCloudService(*args: object, **kwargs: object) -> FakeService:
            constructed.append(1)
            raise PyiCloudFailedLoginException

    monkeypatch.setattr(adapter_module, "_import_upstream", lambda: FakeUpstream)
    with pytest.raises(PyiCloudFailedLoginException):
        adapter_module.open_upstream_source(
            apple_id="someone@example.invalid",
            session_dir=tmp_path,
            password_provider=lambda: "wrong",
            code_prompt=None,
        )

    assert constructed == [1]


def test_cancelling_the_human_prompt_uses_the_existing_auth_required_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = FakeService()

    with pytest.raises(MFARequired):
        open_with(monkeypatch, service, tmp_path, lambda: None)

    assert service.calls == ["trigger"]


def test_a_failed_trigger_still_prompts_rather_than_failing_the_sign_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A code may still arrive by another path, and refusing to prompt would
    # strand a human who is holding a valid one. Upstream treats it as
    # non-fatal for the same reason.
    service = FakeService(trigger_result=False)
    open_with(monkeypatch, service, tmp_path, lambda: "111111")
    assert service.calls == ["trigger", "validate:111111", "trust"]


def test_a_raising_trigger_is_swallowed_and_never_echoed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class PyiCloudAPIResponseException(Exception):
        pass

    service = FakeService()
    secret = "response body carrying token abc123"

    def boom() -> bool:
        raise PyiCloudAPIResponseException(secret)

    monkeypatch.setattr(service, "trigger_push_notification", boom)
    open_with(monkeypatch, service, tmp_path, lambda: "222222")
    assert service.calls == ["validate:222222", "trust"]


def test_a_provider_without_the_trigger_method_still_authenticates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = FakeService()
    monkeypatch.delattr(FakeService, "trigger_push_notification")
    open_with(monkeypatch, service, tmp_path, lambda: "333333")
    assert service.calls == ["validate:333333", "trust"]


def test_a_session_that_needs_no_code_prompts_for_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = FakeService(requires_2fa=False)

    def never() -> str:
        raise AssertionError("a valid session must not prompt for a code")

    open_with(monkeypatch, service, tmp_path, never)
    assert service.calls == []


# ----------------------------------------------------------------------
# Destination verification (external review finding 3)
# ----------------------------------------------------------------------


def test_a_destination_whose_bytes_no_longer_match_is_not_a_skip(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # The catalog records what was written once. It is not evidence about what
    # is on disk now. A truncated or replaced original that reported
    # ALREADY_RECORDED would exit 0 and never be repaired or surfaced, which
    # is path-grade trust wearing a hash-grade label.
    index = MemoryIndex()
    first, destination = download_one(adapter, tmp_path, index)
    assert first.ok is True
    destination.write_bytes(b"truncated")

    second, _ = download_one(adapter, tmp_path, index)
    assert second.reason is Reason.DESTINATION_MODIFIED
    # Left exactly as found: not overwritten, not deleted, not re-fetched.
    assert destination.read_bytes() == b"truncated"
    assert sink.of("asset.modified")[0]["reason"] == str(Reason.DESTINATION_MODIFIED)


def test_an_unreadable_destination_is_not_taken_on_trust(
    adapter: ICloudAdapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = MemoryIndex()
    download_one(adapter, tmp_path, index)

    def unreadable(self: Path, *args: object, **kwargs: object) -> object:
        raise OSError("device is not responding")

    monkeypatch.setattr(Path, "open", unreadable)
    outcome, _ = download_one(adapter, tmp_path, index)
    assert outcome.reason is Reason.DESTINATION_MODIFIED


def test_an_intact_destination_is_still_a_skip(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # The rehash must not turn every ordinary idempotent re-run into a failure.
    index = MemoryIndex()
    first, destination = download_one(adapter, tmp_path, index)
    second, _ = download_one(adapter, tmp_path, index)
    assert second.reason is Reason.ALREADY_RECORDED
    assert second.sha256 == first.sha256


# ----------------------------------------------------------------------
# Live Photo video complements (external review finding 1)
# ----------------------------------------------------------------------


def download_live_photo(
    adapter: ICloudAdapter,
    tmp_path: Path,
    index: MemoryIndex,
    *,
    still: bytes = b"the still half",
    movie: bytes = b"the video half",
    asset_id: str = "LIVE",
) -> tuple[object, Path, Path]:
    still_url = f"https://example.invalid/{asset_id}"
    movie_url = f"https://example.invalid/{asset_id}-mov"
    master, asset = make_record_pair(
        asset_id,
        asset_date=in_april(),
        url=still_url,
        byte_size=len(still),
        with_video_complement=True,
        complement_url=movie_url,
        complement_size=len(movie),
    )
    observation = project_asset(master, asset)
    source = FakeSource(
        [(master, asset)], payloads={still_url: still, movie_url: movie}
    )
    destination = tmp_path / "staging" / f"{asset_id}.HEIC"
    outcome = adapter.download(source, observation, destination, index)
    return outcome, destination, destination.with_suffix(".MOV")


def test_a_live_photo_stages_its_video_complement_as_a_second_file(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # The corpus Phase 1b analyzes has to contain the sidecars, or the Content
    # Identifier pairing and orphan-rate questions SPEC section 5 asks cannot
    # be answered at all. Upstream fetches this as a second file
    # (icloudpd/base.py:733-738); before this fix photoflow reduced it to a
    # boolean and fetched only the still.
    index = MemoryIndex()
    still, movie = b"the still half", b"the video half"
    outcome, still_path, movie_path = download_live_photo(
        adapter, tmp_path, index, still=still, movie=movie
    )

    assert outcome.ok is True
    assert still_path.read_bytes() == still
    # The sidecar is on disk, beside the still, sharing its stem.
    assert movie_path.read_bytes() == movie
    assert outcome.complement_ok is True
    assert outcome.complement.sha256 == hashlib.sha256(movie).hexdigest()
    # Both halves are hash-recorded, so a re-run skips both.
    assert index.hash_for_path(movie_path.as_posix()) == outcome.complement.sha256
    assert list(still_path.parent.glob("*.partial")) == []
    assert sink.of("complement.downloaded")[0]["sha256"] == outcome.complement.sha256


def test_an_asset_with_no_complement_stages_only_the_still(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # A guard against over-fetching, deliberately stated in terms every
    # revision of the download path has: an ordinary photo leaves exactly one
    # file in staging. Written this way it holds on both sides of the sidecar
    # work, which is the point. Asserting the outcome's `complement` field
    # here instead would make it fail before this commit for the trivial
    # reason that the field did not exist, and a test that fails on the parent
    # for a missing attribute guards nothing.
    index = MemoryIndex()
    _, destination = download_one(adapter, tmp_path, index)
    assert list(destination.parent.iterdir()) == [destination]
    assert destination.with_suffix(".MOV").exists() is False


def test_an_absent_complement_is_distinguishable_from_a_failed_one(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # `complement` is the field that separates "there was no sidecar" from
    # "the sidecar failed". `complement_ok` does not: it is False here, for an
    # ordinary photo that never had a second half, exactly as it would be for
    # a Live Photo whose sidecar failed to stage. Pinned rather than changed,
    # because the CLI tally is review's file and nothing reads either
    # field yet. Whoever wires it up must branch on `complement is None`
    # first, or every ordinary photo in the corpus counts as a half-failure.
    index = MemoryIndex()
    outcome, _ = download_one(adapter, tmp_path, index)
    assert outcome.complement is None
    assert outcome.complement_ok is False


def test_a_still_staged_by_an_earlier_run_still_gets_its_missing_complement(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # The repair path, and the reason the complement is attempted regardless of
    # how the still fared: every corpus downloaded before this fix has the
    # still and no sidecar. If a skipped still meant a skipped complement, the
    # only repair would be deleting the staging tree and starting over.
    index = MemoryIndex()
    outcome, still_path, movie_path = download_live_photo(adapter, tmp_path, index)
    assert movie_path.exists()
    # Simulate the pre-fix corpus faithfully: the sidecar was never fetched, so
    # the catalog has no row for it at all. Dropping only the path row would
    # leave the hash recorded, and the dedupe invariant would then correctly
    # refuse to install it a second time, which is a different scenario.
    movie_path.unlink()
    index.forget_path(movie_path.as_posix())

    second, _, _ = download_live_photo(adapter, tmp_path, index)
    assert second.reason is Reason.ALREADY_RECORDED
    assert second.complement_ok is True
    assert second.complement.restored is False
    assert movie_path.read_bytes() == b"the video half"


def test_a_live_photo_records_both_halves_under_their_own_roles(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    index = MemoryIndex()
    outcome, still_path, movie_path = download_live_photo(adapter, tmp_path, index)
    assert [(c.asset_id, c.role, c.path) for c in index.copies] == [
        ("LIVE", "original", still_path.as_posix()),
        ("LIVE", "complement", movie_path.as_posix()),
    ]
    # A deleted sidecar is restored as the complement, not as a new original.
    movie_path.unlink()
    second, _, _ = download_live_photo(adapter, tmp_path, index)
    assert second.complement.restored is True
    assert [c.role for c in index.copies] == ["original", "complement"]


def test_a_complement_is_held_to_the_same_invariants_as_the_still(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    # A sidecar staged by a looser second code path would be exactly where a
    # missing size check hid. The still lands, the complement does not, and
    # the complement leaves nothing behind.
    index = MemoryIndex()
    still_url = "https://example.invalid/LIVE"
    movie_url = "https://example.invalid/LIVE-mov"
    master, asset = make_record_pair(
        "LIVE",
        asset_date=in_april(),
        url=still_url,
        byte_size=4,
        with_video_complement=True,
        complement_url=movie_url,
        complement_size=9999,
    )
    observation = project_asset(master, asset)
    source = FakeSource(
        [(master, asset)], payloads={still_url: b"good", movie_url: b"truncated"}
    )
    destination = tmp_path / "staging" / "LIVE.HEIC"
    outcome = adapter.download(source, observation, destination, index)

    assert outcome.ok is True
    assert outcome.complement.reason is Reason.SIZE_MISMATCH
    assert destination.with_suffix(".MOV").exists() is False
    assert list(destination.parent.glob("*.partial")) == []


def test_a_complement_url_never_reaches_a_log_line(
    adapter: ICloudAdapter, tmp_path: Path, sink: RecordingSink
) -> None:
    # Same rule as the still's URL: a CloudKit download URL is a fetchable
    # capability for the asset.
    index = MemoryIndex()
    download_live_photo(adapter, tmp_path, index)
    assert "LIVE-mov" not in repr(sink.events)


# ----------------------------------------------------------------------
# The real catalog behind the adapter
# ----------------------------------------------------------------------


def test_a_migrated_pair_with_guessed_roles_still_restores_its_sidecar(
    adapter: ICloudAdapter, tmp_path: Path
) -> None:
    import sqlite3

    from photoflow.catalog import Catalog

    # A v1 catalog where the sidecar was recorded first and under a suffix
    # the migration cannot read a role from, so the guess is wrong. The
    # adapter must still recognise both halves by their bytes.
    still, movie = b"the still half", b"the video half"
    still_path = tmp_path / "staging" / "LIVE.HEIC"
    movie_path = tmp_path / "staging" / "LIVE.MOV"
    db = tmp_path / "photoflow.sqlite"
    raw = sqlite3.connect(db)
    raw.execute(
        "CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL UNIQUE, "
        "account TEXT, dest_path TEXT, asset_id TEXT, byte_size INTEGER)"
    )
    raw.executemany(
        "INSERT INTO files (sha256, account, dest_path, asset_id, byte_size) VALUES (?, ?, ?, ?, ?)",
        [
            (hashlib.sha256(movie).hexdigest(), "primary", movie_path.as_posix(), "LIVE", len(movie)),
            (hashlib.sha256(still).hexdigest(), "primary", still_path.as_posix(), "LIVE", len(still)),
        ],
    )
    raw.commit()
    raw.close()
    still_path.parent.mkdir(parents=True)
    still_path.write_bytes(still)

    with Catalog(db) as index:
        # Force the wrong guess: pretend the suffix rule did not apply.
        index.conn.execute("UPDATE files SET role = 'original' WHERE dest_path = ?", (movie_path.as_posix(),))
        index.conn.execute("UPDATE files SET role = 'complement' WHERE dest_path = ?", (still_path.as_posix(),))
        outcome, _, _ = download_live_photo(adapter, tmp_path, index, still=still, movie=movie)
        assert outcome.reason is Reason.ALREADY_RECORDED
        assert outcome.complement.reason is Reason.SELECTED
        assert outcome.complement.restored is True
        assert movie_path.read_bytes() == movie
        # The restored half got its label corrected by its own bytes. The
        # still was skipped by the path check and never re-recorded, so its
        # guessed label stands until something records it; a label never
        # decides a skip, so that costs nothing.
        assert [(c.role, c.path) for c in index.copies_for_source("primary", "LIVE")] == [
            ("complement", movie_path.as_posix()),
            ("complement", still_path.as_posix()),
        ]
        # And again: nothing fetched twice, nothing duplicated.
        again, _, _ = download_live_photo(adapter, tmp_path, index, still=still, movie=movie)
        assert (again.reason, again.complement.reason) == (Reason.ALREADY_RECORDED, Reason.ALREADY_RECORDED)
        assert len(index.copies_for_source("primary", "LIVE")) == 2
