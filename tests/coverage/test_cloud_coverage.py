'iCloud coverage (slices 24 and 25, the documented contract: verified present, verified absent, unknown, unavailable.'

from __future__ import annotations

import hashlib
import io
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photoflow.browser import CLOUD_NOT_VERIFIED, BrowserFilter, build_browser
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_INCOMPLETE,
    RUN_KIND_COVERAGE,
    RUN_NEEDS_SIGN_IN,
    SCHEMA_VERSION,
    Catalog,
)
from photoflow.cli import _inventory_row, load_config, main, run_coverage_command, run_download
from photoflow.cloud_coverage import (
    ABSENT,
    PRESENT,
    UNAVAILABLE,
    UNKNOWN,
    build_cloud_coverage,
    coverage_report,
    format_report,
    run_hash_walk,
)
from photoflow.coverage import CoverageRecord
from photoflow.dashboard import build_dashboard
from photoflow.icloud.adapter import AccountRef, MFARequired
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.records import project_asset

CONFIG = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/New_York"
default = "last-month"

[library]
book_year_start = "04-01"

[[accounts]]
name = "A"
apple_id = "a@example.invalid"
session_dir = "{root}/sessions/A"

[[accounts]]
name = "B"
apple_id = "b@example.invalid"
session_dir = "{root}/sessions/B"
"""


class Sink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pair(asset_id: str, payload: bytes, *, day: int = 12, checksum: str = "ck", filename: str | None = None, **kwargs):
    return make_record_pair(
        asset_id,
        filename=filename or f"{asset_id}.JPG",
        asset_date=datetime(2025, 4, day, 12, tzinfo=UTC),
        byte_size=len(payload),
        url=f"https://example.invalid/{asset_id}",
        checksum=checksum,
        **kwargs,
    )


def source_of(assets: Mapping[str, bytes], **kwargs) -> FakeSource:
    # Newest first, as the traversal order the adapter expects.
    records = [pair(asset_id, payload, day=20 - i) for i, (asset_id, payload) in enumerate(assets.items())]
    payloads = {f"https://example.invalid/{asset_id}": payload for asset_id, payload in assets.items()}
    return FakeSource(records, payloads=payloads, **kwargs)


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(root=tmp_path.as_posix()), encoding="utf-8")
    return load_config(path)


@pytest.fixture
def catalog(tmp_path: Path):
    with Catalog(tmp_path / "catalog.sqlite") as opened:
        yield opened


def hash_account(config, catalog, name: str, source: FakeSource, *, limit: int | None = None, sink: Sink | None = None):
    stream = io.StringIO()
    report = run_hash_walk(
        config.account(name),
        catalog=catalog,
        sink=sink or Sink(),
        timezone=config.period.timezone,
        inventory_row=_inventory_row,
        limit=limit,
        open_source=lambda **_: source,
        password_provider=lambda: "unused",
        stream=stream,
    )
    return report


def local_file(catalog: Catalog, tmp_path: Path, name: str, payload: bytes, source: str = "phone") -> str:
    path = tmp_path / "staging" / source / name
    catalog.record(sha256=sha(payload), path=path.as_posix(), account=source, asset_id=name, byte_size=len(payload))
    return sha(payload)


# ----------------------------------------------------------------------
# The hashing walk
# ----------------------------------------------------------------------


def test_the_walk_keeps_a_hash_and_no_bytes(config, catalog, tmp_path: Path) -> None:
    source = source_of({"a1": b"alpha-bytes", "a2": b"beta-bytes!"})
    report = hash_account(config, catalog, "A", source)

    assert (report.hashed, report.failed, report.walk_complete, report.status) == (2, 0, True, RUN_COMPLETE)
    rows = {row.asset_id: row for row in catalog.icloud_hashes_for("A")}
    assert rows["a1"].sha256 == sha(b"alpha-bytes") and rows["a1"].role == "original"
    assert rows["a1"].version == "ck"
    # Nothing was staged, nothing recorded as a copy, nothing written beside the catalog.
    assert not (tmp_path / "staging").exists()
    assert catalog.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
    run = catalog.last_run("A", RUN_KIND_COVERAGE)
    assert run is not None and run.status == RUN_COMPLETE and run.counts["walk_complete"] is True
    # The walk is an enumeration: the inventory is kept and nothing is gone.
    assert [row["asset_id"] for row in catalog.inventory_for("A")] == ["a1", "a2"]


def test_a_rerun_downloads_nothing_it_already_hashed_and_a_changed_asset_is_hashed_again(config, catalog) -> None:
    hash_account(config, catalog, "A", source_of({"a1": b"one", "a2": b"two"}))

    again = source_of({"a1": b"one", "a2": b"two"})
    report = hash_account(config, catalog, "A", again)
    assert again.fetched == [] and (report.hashed, report.known) == (0, 2)

    # iCloud replaced a2's original: new Apple checksum and size, so a new hash.
    changed = FakeSource(
        [pair("a1", b"one", day=20), pair("a2", b"two-edited", day=19, checksum="ck2")],
        payloads={"https://example.invalid/a1": b"one", "https://example.invalid/a2": b"two-edited"},
    )
    report = hash_account(config, catalog, "A", changed)
    assert changed.fetched == ["https://example.invalid/a2"] and report.hashed == 1
    assert {row.asset_id: row.sha256 for row in catalog.icloud_hashes_for("A")}["a2"] == sha(b"two-edited")


def test_an_asset_a_download_already_staged_is_not_fetched_again(config, catalog, tmp_path: Path) -> None:
    catalog.record(
        sha256=sha(b"one"), path=(tmp_path / "staging" / "A" / "a1.jpg").as_posix(), account="A", asset_id="a1", byte_size=3,
        version="ck",
    )
    source = source_of({"a1": b"one", "a2": b"two"})
    report = hash_account(config, catalog, "A", source)
    assert source.fetched == ["https://example.invalid/a2"] and (report.hashed, report.known) == (1, 1)


def test_a_copy_recorded_without_a_version_is_hashed_again(config, catalog, tmp_path: Path) -> None:
    catalog.record(
        sha256=sha(b"one"), path=(tmp_path / "staging" / "A" / "a1.jpg").as_posix(), account="A", asset_id="a1", byte_size=3
    )
    source = source_of({"a1": b"one"})
    report = hash_account(config, catalog, "A", source)
    assert source.fetched == ["https://example.invalid/a1"] and (report.hashed, report.known) == (1, 0)


def test_a_same_size_replacement_of_a_downloaded_still_is_hashed_again(config, catalog, tmp_path: Path) -> None:
    catalog.record(
        sha256=sha(b"one"), path=(tmp_path / "staging" / "A" / "a1.jpg").as_posix(), account="A", asset_id="a1", byte_size=3,
        version="ck",
    )
    replaced = FakeSource(
        [pair("a1", b"two", checksum="ck2")], payloads={"https://example.invalid/a1": b"two"}
    )
    report = hash_account(config, catalog, "A", replaced)
    assert replaced.fetched == ["https://example.invalid/a1"] and (report.hashed, report.known) == (1, 0)
    assert catalog.icloud_present_hashes("A") == {sha(b"two")}
    assert catalog.hash_outstanding("A") == []


def test_a_same_size_replacement_of_a_hashed_still_is_hashed_again(config, catalog) -> None:
    hash_account(config, catalog, "A", source_of({"a1": b"one"}))
    replaced = FakeSource(
        [pair("a1", b"two", checksum="ck2")], payloads={"https://example.invalid/a1": b"two"}
    )
    report = hash_account(config, catalog, "A", replaced)
    assert replaced.fetched == ["https://example.invalid/a1"] and report.hashed == 1
    assert catalog.icloud_present_hashes("A") == {sha(b"two")}


def test_an_outdated_copy_is_unknown_until_the_asset_is_hashed_again(config, catalog, tmp_path: Path) -> None:
    catalog.record(
        sha256=sha(b"one"), path=(tmp_path / "staging" / "A" / "a1.jpg").as_posix(), account="A", asset_id="a1", byte_size=3,
        version="ck",
    )
    stale = FakeSource(
        [pair("a1", b"two", checksum="ck2")],
        payloads={"https://example.invalid/a1": b"two"},
        fetch_failure=RuntimeError("boom"),
    )
    report = hash_account(config, catalog, "A", stale)
    assert report.failed == 1 and catalog.icloud_present_hashes("A") == set()
    assert catalog.hash_outstanding("A") == [("a1", True, False, False)]
    assert not build_cloud_coverage(catalog, ["A"]).states["A"].current


def test_a_same_size_replacement_of_a_downloaded_video_half_is_hashed_again(config, catalog, tmp_path: Path) -> None:
    staging = tmp_path / "staging" / "A"
    catalog.record(
        sha256=sha(b"one"), path=(staging / "a1.heic").as_posix(), account="A", asset_id="a1", byte_size=3,
        version="ck",
    )
    catalog.record(
        sha256=sha(b"vid1"), path=(staging / "a1.mov").as_posix(), account="A", asset_id="a1", byte_size=4,
        role="complement", version="vk1",
    )
    payloads = {"https://example.invalid/a1": b"one", "https://example.invalid/complement": b"vid2"}
    replaced = FakeSource(
        [pair("a1", b"one", with_video_complement=True, complement_checksum="vk2")], payloads=payloads
    )
    report = hash_account(config, catalog, "A", replaced)
    assert replaced.fetched == ["https://example.invalid/complement"] and (report.hashed, report.known) == (1, 0)
    assert catalog.icloud_present_hashes("A") == {sha(b"one"), sha(b"vid2")}
    assert catalog.hash_outstanding("A") == []


def test_a_same_size_replacement_of_a_hashed_video_half_is_hashed_again(config, catalog) -> None:
    payloads = {"https://example.invalid/a1": b"one", "https://example.invalid/complement": b"vid1"}
    first = FakeSource(
        [pair("a1", b"one", with_video_complement=True, complement_checksum="vk1")], payloads=payloads
    )
    hash_account(config, catalog, "A", first)
    payloads = {**payloads, "https://example.invalid/complement": b"vid2"}
    replaced = FakeSource(
        [pair("a1", b"one", with_video_complement=True, complement_checksum="vk2")], payloads=payloads
    )
    report = hash_account(config, catalog, "A", replaced)
    assert replaced.fetched == ["https://example.invalid/complement"] and report.hashed == 1
    assert catalog.icloud_present_hashes("A") == {sha(b"one"), sha(b"vid2")}


def test_a_still_with_no_checksum_is_hashed_once_and_again_only_when_its_size_or_date_moves(config, catalog) -> None:
    def source(payload: bytes, day: int) -> FakeSource:
        return FakeSource(
            [pair("a1", payload, day=day, checksum=None)], payloads={"https://example.invalid/a1": payload}
        )

    first = source(b"one", 12)
    report = hash_account(config, catalog, "A", first)
    assert first.fetched == ["https://example.invalid/a1"] and report.hashed == 1
    assert catalog.icloud_present_hashes("A") == {sha(b"one")} and catalog.hash_outstanding("A") == []

    unchanged = source(b"one", 12)
    report = hash_account(config, catalog, "A", unchanged)
    assert unchanged.fetched == [] and (report.hashed, report.known) == (0, 1)
    assert build_cloud_coverage(catalog, ["A"]).states["A"].current

    resized = source(b"three", 12)
    hash_account(config, catalog, "A", resized)
    assert resized.fetched == ["https://example.invalid/a1"]
    assert catalog.icloud_present_hashes("A") == {sha(b"three")}

    redated = source(b"three", 13)
    hash_account(config, catalog, "A", redated)
    assert redated.fetched == ["https://example.invalid/a1"]


def test_a_video_half_with_no_checksum_is_hashed_once_and_again_only_when_its_size_or_date_moves(
    config, catalog
) -> None:
    def source(half: bytes, day: int) -> FakeSource:
        return FakeSource(
            [
                pair(
                    "a1", b"one", day=day, with_video_complement=True, complement_checksum=None,
                    complement_size=len(half),
                )
            ],
            payloads={"https://example.invalid/a1": b"one", "https://example.invalid/complement": half},
        )

    first = source(b"vid1", 12)
    report = hash_account(config, catalog, "A", first)
    assert report.hashed == 2
    assert catalog.icloud_present_hashes("A") == {sha(b"one"), sha(b"vid1")}

    unchanged = source(b"vid1", 12)
    report = hash_account(config, catalog, "A", unchanged)
    assert unchanged.fetched == [] and (report.hashed, report.known) == (0, 1)
    assert catalog.hash_outstanding("A") == []

    resized = source(b"video-two", 12)
    hash_account(config, catalog, "A", resized)
    assert resized.fetched == ["https://example.invalid/complement"]
    assert catalog.icloud_present_hashes("A") == {sha(b"one"), sha(b"video-two")}

    redated = source(b"video-two", 13)
    hash_account(config, catalog, "A", redated)
    assert redated.fetched == ["https://example.invalid/complement"]


def test_a_missing_checksum_is_listed_in_the_defects_of_the_record() -> None:
    master, asset = pair("a1", b"one", with_video_complement=True, checksum=None, complement_checksum=None)
    observation = project_asset(master, asset)
    assert "master.resOriginalRes.fileChecksum" in observation.defects
    assert "master.resOriginalVidComplRes.fileChecksum" in observation.defects
    master, asset = pair("a1", b"one", with_video_complement=True)
    assert project_asset(master, asset).defects == ()


def test_a_limited_pass_resumes_where_it_left_off(config, catalog) -> None:
    assets = {"a1": b"one", "a2": b"two", "a3": b"three"}
    first = hash_account(config, catalog, "A", source_of(assets), limit=1)
    assert (first.hashed, first.limit_skipped, first.status) == (1, 2, RUN_INCOMPLETE)
    assert first.walk_complete is True  # the walk saw everything; only the hashing was held back
    second_source = source_of(assets)
    second = hash_account(config, catalog, "A", second_source)
    assert (second.hashed, second.known, second.status) == (2, 1, RUN_COMPLETE)
    assert len(second_source.fetched) == 2


def test_a_failed_fetch_keeps_no_hash_and_leaves_the_account_unverified(config, catalog) -> None:
    source = source_of({"a1": b"one", "a2": b"two"}, fetch_failure=RuntimeError("boom"), fetch_failure_urls=["https://example.invalid/a2"])
    sink = Sink()
    report = hash_account(config, catalog, "A", source, sink=sink)
    assert (report.hashed, report.failed, report.status) == (1, 1, RUN_INCOMPLETE)
    assert [row.asset_id for row in catalog.icloud_hashes_for("A")] == ["a1"]
    assert sink.of("coverage.hash_failed") and "boom" not in str(sink.events)
    assert catalog.hash_outstanding("A") == [("a2", True, False, False)]


def test_a_short_stream_is_a_failure_and_never_a_hash(config, catalog) -> None:
    source = FakeSource([pair("a1", b"0123456789")], payloads={"https://example.invalid/a1": b"0123"})
    report = hash_account(config, catalog, "A", source)
    assert (report.hashed, report.failed) == (0, 1) and catalog.icloud_hashes_for("A") == []


def test_an_asset_with_no_original_offered_is_counted_and_never_hashed(config, catalog) -> None:
    source = FakeSource([make_record_pair("a1", asset_date=datetime(2025, 4, 12, tzinfo=UTC), url=None)])
    report = hash_account(config, catalog, "A", source)
    assert (report.hashed, report.unavailable) == (0, 1) and report.status == RUN_INCOMPLETE
    assert catalog.hash_outstanding("A")  # an account with such an asset is never fully hashed


def test_a_rejected_password_is_a_sign_in_to_both_import_and_coverage_hash(config, catalog) -> None:
    def opener(**_):
        raise type("PyiCloudFailedLoginException", (Exception,), {})("nope")

    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    download = run_download(
        config,
        account_name="A",
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=Sink(),
        index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / "coverage.json"),
        ledger=catalog,
        open_source=opener,
        password_provider=lambda: "x",
        stream=io.StringIO(),
    )
    hashed = run_hash_walk(
        config.account("B"),
        catalog=catalog,
        sink=Sink(),
        timezone=config.period.timezone,
        inventory_row=_inventory_row,
        open_source=opener,
        password_provider=lambda: "x",
        stream=io.StringIO(),
    )
    assert download.needs_sign_in and hashed.needs_sign_in
    assert catalog.last_run("A").status == RUN_NEEDS_SIGN_IN
    assert catalog.last_run("B", RUN_KIND_COVERAGE).status == RUN_NEEDS_SIGN_IN


def test_a_session_that_needs_a_code_ends_needing_sign_in_and_never_prompts(config, catalog) -> None:
    def opener(**_):
        raise MFARequired("code needed")

    report = run_hash_walk(
        config.account("A"),
        catalog=catalog,
        sink=Sink(),
        timezone=config.period.timezone,
        inventory_row=_inventory_row,
        open_source=opener,
        password_provider=lambda: "unused",
        code_prompt=None,
        stream=io.StringIO(),
    )
    assert report.needs_sign_in and report.status == RUN_NEEDS_SIGN_IN
    assert catalog.icloud_hashes_for("A") == [] and catalog.last_run("A", RUN_KIND_COVERAGE).status == RUN_NEEDS_SIGN_IN


def test_a_live_photo_video_half_is_hashed_too(config, catalog, tmp_path: Path) -> None:
    still, video = b"still-bytes", b"video"
    records = [
        make_record_pair(
            "lp",
            asset_date=datetime(2025, 4, 12, tzinfo=UTC),
            byte_size=len(still),
            url="https://example.invalid/lp",
            with_video_complement=True,
            complement_url="https://example.invalid/lp-mov",
            complement_size=len(video),
        )
    ]
    source = FakeSource(records, payloads={"https://example.invalid/lp": still, "https://example.invalid/lp-mov": video})
    report = hash_account(config, catalog, "A", source)
    assert report.hashed == 2
    assert {(row.role, row.sha256) for row in catalog.icloud_hashes_for("A")} == {("original", sha(still)), ("complement", sha(video))}
    local_file(catalog, tmp_path, "clip.MOV", video)
    coverage = build_cloud_coverage(catalog, ["A"])
    assert coverage.verdict(sha(video)).accounts == ("A",)


# ----------------------------------------------------------------------
# The four words
# ----------------------------------------------------------------------


def both_walked(config, catalog, a_assets, b_assets):
    hash_account(config, catalog, "A", source_of(a_assets))
    hash_account(config, catalog, "B", source_of(b_assets))


def test_bytes_hashed_in_iclouds_are_verified_present_in_that_account_alone_or_both(config, catalog, tmp_path: Path) -> None:
    both_walked(config, catalog, {"a1": b"only-a", "s1": b"shared"}, {"b1": b"only-b", "s2": b"shared"})
    only_a = local_file(catalog, tmp_path, "1.jpg", b"only-a")
    only_b = local_file(catalog, tmp_path, "2.jpg", b"only-b")
    shared = local_file(catalog, tmp_path, "3.jpg", b"shared")
    coverage = build_cloud_coverage(catalog, ["A", "B"])
    assert coverage.verdict(only_a).accounts == ("A",) and coverage.verdict(only_a).status == PRESENT
    assert coverage.verdict(only_b).accounts == ("B",)
    assert coverage.verdict(shared).accounts == ("A", "B") and coverage.verdict(shared).label == "In iCloud A + B"


def test_verified_absent_needs_a_complete_current_walk_of_every_account(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"nowhere-in-icloud")
    hash_account(config, catalog, "A", source_of({"a1": b"in-a"}))
    # B was never walked: absence is not established, whatever A says.
    one_account = build_cloud_coverage(catalog, ["A", "B"]).verdict(lone)
    assert one_account.status == UNKNOWN and "B: no complete walk" in one_account.reason
    hash_account(config, catalog, "B", source_of({"b1": b"in-b"}))
    assert build_cloud_coverage(catalog, ["A", "B"]).verdict(lone).status == ABSENT


def test_a_stale_walk_cannot_say_absent(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"nowhere")
    both_walked(config, catalog, {"a1": b"x"}, {"b1": b"y"})
    later = datetime.now(UTC) + timedelta(days=45)
    stale = build_cloud_coverage(catalog, ["A", "B"], now=later).verdict(lone)
    assert stale.status == UNKNOWN and "older than the limit" in stale.reason
    assert build_cloud_coverage(catalog, ["A", "B"], now=later, max_age_days=90).verdict(lone).status == ABSENT


def test_an_incomplete_walk_is_not_a_current_enumeration(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"nowhere")
    hash_account(config, catalog, "B", source_of({"b1": b"y"}))
    broken = source_of({"a1": b"x", "a2": b"z"}, fail_after=1)
    report = hash_account(config, catalog, "A", broken)
    assert report.walk_complete is False
    assert build_cloud_coverage(catalog, ["A", "B"]).verdict(lone).status == UNKNOWN


def test_assets_not_yet_hashed_keep_absent_unproven(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"maybe-the-unhashed-one")
    hash_account(config, catalog, "A", source_of({"a1": b"x", "a2": b"y"}), limit=1)
    hash_account(config, catalog, "B", source_of({"b1": b"z"}))
    verdict = build_cloud_coverage(catalog, ["A", "B"]).verdict(lone)
    assert verdict.status == UNKNOWN and "1 assets not hashed yet" in verdict.reason


def test_a_sign_in_that_blocks_a_needed_walk_is_source_unavailable(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"nowhere")
    hash_account(config, catalog, "A", source_of({"a1": b"x"}))

    def opener(**_):
        raise MFARequired("code needed")

    run_hash_walk(
        config.account("B"), catalog=catalog, sink=Sink(), timezone="UTC", inventory_row=_inventory_row,
        open_source=opener, password_provider=lambda: "x", stream=io.StringIO(),
    )
    verdict = build_cloud_coverage(catalog, ["A", "B"]).verdict(lone)
    assert verdict.status == UNAVAILABLE and "sign in needed" in verdict.reason


def test_a_sign_in_does_not_spoil_a_walk_that_is_still_current(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"nowhere")
    both_walked(config, catalog, {"a1": b"x"}, {"b1": b"y"})

    def opener(**_):
        raise MFARequired("code needed")

    run_hash_walk(
        config.account("B"), catalog=catalog, sink=Sink(), timezone="UTC", inventory_row=_inventory_row,
        open_source=opener, password_provider=lambda: "x", stream=io.StringIO(),
    )
    assert build_cloud_coverage(catalog, ["A", "B"]).verdict(lone).status == ABSENT


def test_a_lookalike_name_size_and_date_never_counts(config, catalog, tmp_path: Path) -> None:
    both_walked(config, catalog, {"IMG_1": b"12345678"}, {"b1": b"other"})
    lookalike = local_file(catalog, tmp_path, "IMG_1.jpg", b"87654321")  # same name stem, same size, other bytes
    assert build_cloud_coverage(catalog, ["A", "B"]).verdict(lookalike).status == ABSENT


def test_an_asset_a_complete_walk_no_longer_shows_is_no_longer_present(config, catalog, tmp_path: Path) -> None:
    both_walked(config, catalog, {"a1": b"x", "a2": b"gone-soon"}, {"b1": b"y"})
    kept = local_file(catalog, tmp_path, "g.jpg", b"gone-soon")
    assert build_cloud_coverage(catalog, ["A", "B"]).verdict(kept).status == PRESENT
    hash_account(config, catalog, "A", source_of({"a1": b"x"}))  # a2 deleted from iCloud
    verdict = build_cloud_coverage(catalog, ["A", "B"]).verdict(kept)
    assert verdict.status == ABSENT and verdict.was_in == ("A",)


def test_a_download_the_import_made_counts_without_a_second_fetch(config, catalog, tmp_path: Path) -> None:
    source = source_of({"a1": b"imported-bytes"})
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    run_download(
        config, account_name="A", period_spec="2025-04", limit=None, full_inventory=False, sink=Sink(), index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / "coverage.json"), open_source=lambda **_: source,
        password_provider=lambda: "x", stream=io.StringIO(),
    )
    # The import's own run is a complete walk, so it counts as a current enumeration.
    assert catalog.last_complete_walk("A") is not None
    again = source_of({"a1": b"imported-bytes"})
    report = hash_account(config, catalog, "A", again)
    assert again.fetched == [] and report.known == 1
    assert build_cloud_coverage(catalog, ["A"]).states["A"].current


def test_a_catalog_from_before_the_hashes_must_be_walked_again_to_learn_about_video_halves(tmp_path: Path) -> None:
    db = tmp_path / "old.sqlite"
    with Catalog(db) as fresh:
        fresh.start_run(account="A", period="x")
    raw = sqlite3.connect(db)
    raw.execute("DROP TABLE icloud_hashes")
    raw.execute("ALTER TABLE icloud_inventory DROP COLUMN has_complement")
    raw.execute("ALTER TABLE icloud_inventory DROP COLUMN original_version")
    raw.execute("ALTER TABLE icloud_inventory DROP COLUMN complement_version")
    raw.execute("ALTER TABLE files DROP COLUMN version")
    for table in ("ai_connection_models", "ai_connections", "ai_preferences", "ai_settings"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (19)")
    raw.execute(
        "INSERT INTO icloud_inventory (account, asset_id, apple_checksum, byte_size, first_seen_run, last_seen_run) "
        "VALUES ('A', 'old', 'ck', 3, 1, 1)"
    )
    raw.commit()
    raw.close()
    with Catalog(db) as migrated:
        assert migrated.schema_version == SCHEMA_VERSION >= 20
        assert (tmp_path / "old.sqlite.bak-v19").exists()
        assert migrated.inventory_entry("A", "old").has_complement is None
        assert migrated.hash_outstanding("A") == [("old", True, False, True)]


# ----------------------------------------------------------------------
# Reports, the Browser filter and the Dashboard card
# ----------------------------------------------------------------------


def seeded(config, catalog, tmp_path: Path) -> dict[str, str]:
    both_walked(config, catalog, {"a1": b"in-a", "s1": b"in-both"}, {"b1": b"in-b", "s2": b"in-both"})
    shas = {
        "a": local_file(catalog, tmp_path, "a.jpg", b"in-a"),
        "both": local_file(catalog, tmp_path, "both.jpg", b"in-both"),
        "lone": local_file(catalog, tmp_path, "lone.jpg", b"only-here"),
    }
    return shas


def test_the_report_counts_by_book_year_and_account_and_lists_what_is_not_verified(config, catalog, tmp_path: Path) -> None:
    from photoflow.catalog import DateRow

    shas = seeded(config, catalog, tmp_path)
    ids = {row.sha256: row.file_id for row in catalog.browser_rows()}
    rows = [
        DateRow(file_id=ids[shas["a"]], sha256=shas["a"], confidence="high", chosen="2025-04-10T12:00:00", source="exif", candidates_json="[]", paired_with=None),
        DateRow(file_id=ids[shas["both"]], sha256=shas["both"], confidence="high", chosen="2025-03-31T12:00:00", source="exif", candidates_json="[]", paired_with=None),
        DateRow(file_id=ids[shas["lone"]], sha256=shas["lone"], confidence="high", chosen="2025-05-01T12:00:00", source="exif", candidates_json="[]", paired_with=None),
    ]
    catalog.record_dates(rows)
    report = coverage_report(catalog, accounts=["A", "B"], book_year_start=(4, 1), timezone="America/New_York")
    years = sorted(report.by_year)
    assert len(years) == 2  # March 31 belongs to the book year before the one April 10 starts
    assert report.totals[PRESENT] == 2 and report.totals[ABSENT] == 1
    assert report.totals_account["A"] == 2 and report.totals_account["B"] == 1 and report.in_all == 1
    assert [(item.status, item.source) for item in report.not_verified] == [(ABSENT, "phone")]

    out = io.StringIO()
    format_report(report, out, listing=True)
    text = out.getvalue()
    assert "Not verified in iCloud: 1" in text and "lone.jpg" in text and "complete and current" in text
    assert chr(0x2014) not in text


def test_the_browser_filter_lists_what_is_not_verified_in_icloud(config, catalog, tmp_path: Path) -> None:
    shas = seeded(config, catalog, tmp_path)
    index = build_browser(config, catalog)
    by_sha = {item.sha256: item for item in index.items}
    assert by_sha[shas["a"]].cloud == PRESENT and by_sha[shas["a"]].cloud_accounts == ("A",)
    assert by_sha[shas["lone"]].cloud == ABSENT
    unverified = build_browser(config, catalog, BrowserFilter(cloud=CLOUD_NOT_VERIFIED))
    assert [item.sha256 for item in unverified.items] == [shas["lone"]]
    assert BrowserFilter(cloud=CLOUD_NOT_VERIFIED).chips() == (("cloud", "Not verified in iCloud"),)
    assert BrowserFilter(cloud="absent").without("cloud") == BrowserFilter()
    assert len(build_browser(config, catalog, BrowserFilter(cloud="present")).items) == 2


def test_the_dashboard_card_reads_the_same_words(config, catalog, tmp_path: Path) -> None:
    seeded(config, catalog, tmp_path)
    card = build_dashboard(config, catalog).coverage
    assert card.counts == {PRESENT: 2, ABSENT: 1} and card.by_account == {"A": 2, "B": 1} and card.not_verified == 1
    text = " ".join(card.lines())
    assert "2 of 3 file(s) verified in iCloud" in text and "Nothing is uploaded" in text


def test_the_dashboard_card_is_honest_before_any_walk(config, catalog, tmp_path: Path) -> None:
    local_file(catalog, tmp_path, "x.jpg", b"x")
    card = build_dashboard(config, catalog).coverage
    assert card.counts == {UNKNOWN: 1} and card.not_verified == 1
    assert "1 not yet verified" in " ".join(card.lines())


def test_the_console_report_talks_to_nobody(config, catalog, tmp_path: Path) -> None:
    seeded(config, catalog, tmp_path)
    stream = io.StringIO()
    run_coverage_command(config, action="report", listing=True, sink=Sink(), index=catalog, stream=stream)
    assert "Not verified in iCloud: 1" in stream.getvalue()


def test_the_coverage_command_through_main(config, tmp_path: Path) -> None:
    out = io.StringIO()
    code = main(["--config", str(tmp_path / "config.toml"), "coverage"], out)
    assert code == 0 and "iCloud coverage" in out.getvalue()
    with pytest.raises(SystemExit):  # hash names its account; there is no "every account" form to run unattended
        main(["--config", str(tmp_path / "config.toml"), "coverage", "hash"], io.StringIO())


def test_max_age_is_configurable_and_checked(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(root=tmp_path.as_posix()) + "\n[coverage]\nmax_age_days = 7\n", encoding="utf-8")
    assert load_config(path).coverage_max_age_days == 7
    path.write_text(CONFIG.format(root=tmp_path.as_posix()) + "\n[coverage]\nmax_age_days = 0\n", encoding="utf-8")
    from photoflow.cli import ConfigError

    with pytest.raises(ConfigError):
        load_config(path)


# ----------------------------------------------------------------------
# Codex review of PR 45
# ----------------------------------------------------------------------


def test_a_hash_made_after_a_link_refresh_is_recorded_under_the_version_actually_fetched(config, catalog, tmp_path: Path) -> None:
    stale, fresh = "https://example.invalid/stale", "https://example.invalid/fresh"
    old_bytes, new_bytes = b"old-original", b"new-original"  # same size
    assert len(old_bytes) == len(new_bytes)
    master, asset = make_record_pair(
        "a1", asset_date=datetime(2025, 4, 12, tzinfo=UTC), byte_size=len(old_bytes), url=stale, checksum="old"
    )
    fresh_master, fresh_asset = make_record_pair(
        "a1", asset_date=datetime(2025, 4, 12, tzinfo=UTC), byte_size=len(new_bytes), url=fresh, checksum="new"
    )
    gone = type("PyiCloudAPIResponseException", (Exception,), {})
    source = FakeSource(
        [(master, asset)],
        fetch_failure=gone("Gone"),
        fetch_failure_http_status=410,
        fetch_failure_urls=[stale],
        payloads={fresh: new_bytes},
        refresh_records={"a1": (fresh_master, fresh_asset)},
    )
    hash_account(config, catalog, "A", source)
    kept = {row.asset_id: row for row in catalog.icloud_hashes_for("A")}
    assert kept["a1"].sha256 == sha(new_bytes) and kept["a1"].version == "new"

    # The inventory still shows the version the walk first read, so the new bytes are not
    # evidence for it: the account is not complete and a file holding them is not "absent".
    held = local_file(catalog, tmp_path, "held.jpg", new_bytes)
    assert catalog.hash_outstanding("A")
    assert build_cloud_coverage(catalog, ["A"]).verdict(held).status == UNKNOWN

    # A later walk that shows the old version fetches it again instead of trusting the mismatched hash.
    again = FakeSource([pair("a1", old_bytes, checksum="old")], payloads={"https://example.invalid/a1": old_bytes})
    report = hash_account(config, catalog, "A", again)
    assert again.fetched == ["https://example.invalid/a1"] and report.hashed == 1
    assert {row.asset_id: row.sha256 for row in catalog.icloud_hashes_for("A")}["a1"] == sha(old_bytes)


def test_only_an_explicit_sign_in_makes_coverage_say_sign_in_needed(config, catalog, tmp_path: Path) -> None:
    lone = local_file(catalog, tmp_path, "lone.jpg", b"nowhere")
    hash_account(config, catalog, "A", source_of({"a1": b"x"}))

    def outage(**_):
        raise RuntimeError("provider outage")

    report = run_hash_walk(
        config.account("B"), catalog=catalog, sink=Sink(), timezone="UTC", inventory_row=_inventory_row,
        open_source=outage, password_provider=lambda: "x", stream=io.StringIO(),
    )
    assert not report.needs_sign_in and catalog.last_run("B", RUN_KIND_COVERAGE).status == "failed"
    verdict = build_cloud_coverage(catalog, ["A", "B"]).verdict(lone)
    assert verdict.status == UNKNOWN and "sign in" not in verdict.reason

    # A later run that does need a person is what flips the word.
    def needs_code(**_):
        raise MFARequired("code needed")

    run_hash_walk(
        config.account("B"), catalog=catalog, sink=Sink(), timezone="UTC", inventory_row=_inventory_row,
        open_source=needs_code, password_provider=lambda: "x", stream=io.StringIO(),
    )
    assert build_cloud_coverage(catalog, ["A", "B"]).verdict(lone).status == UNAVAILABLE


def test_a_single_hash_coverage_gives_the_same_verdict_as_the_full_one(config, catalog) -> None:
    hash_account(config, catalog, "A", source_of({"a1": b"one", "a2": b"two"}))
    full = build_cloud_coverage(catalog, ["A"])
    for data in (b"one", b"two", b"never"):
        narrow = build_cloud_coverage(catalog, ["A"], sha256=sha(data))
        assert narrow.verdict(sha(data)) == full.verdict(sha(data))
    assert catalog.icloud_present_hashes("A", sha(b"one")) == {sha(b"one")}
    assert catalog.icloud_present_hashes("A", sha(b"never")) == set()


def test_the_inspector_verdict_follows_the_configured_age_limit(config, catalog, tmp_path: Path) -> None:
    from dataclasses import replace

    from photoflow.inspector import build_inspector

    hash_account(config, catalog, "A", source_of({"a1": b"one"}))
    hash_account(config, catalog, "B", source_of({"b1": b"two"}))
    held = local_file(catalog, tmp_path, "held.jpg", b"one")
    lone = local_file(catalog, tmp_path, "lone.jpg", b"never")
    ids = {row["sha256"]: row["id"] for row in catalog.conn.execute("SELECT id, sha256 FROM files WHERE account = 'phone'")}

    assert build_inspector(config, catalog, ids[lone]).cloud_status == ABSENT
    present = build_inspector(config, catalog, ids[held])
    assert present.cloud_status == PRESENT and present.cloud_accounts == ("A",)
    assert build_inspector(replace(config, coverage_max_age_days=0), catalog, ids[lone]).cloud_status == UNKNOWN


def test_the_inspector_shows_pixel_size_only_for_the_bytes_it_was_read_from(config, catalog, tmp_path: Path) -> None:
    from photoflow.inspector import build_inspector

    current = local_file(catalog, tmp_path, "now.jpg", b"now")
    changed = local_file(catalog, tmp_path, "then.jpg", b"then")
    ids = {row["sha256"]: row["id"] for row in catalog.conn.execute("SELECT id, sha256 FROM files WHERE account = 'phone'")}
    catalog.record_perceptual_hash(file_id=ids[current], sha256=current, phash=1, width=4032, height=3024)
    catalog.record_perceptual_hash(file_id=ids[changed], sha256=sha(b"older bytes"), phash=2, width=800, height=600)

    fresh = build_inspector(config, catalog, ids[current])
    assert (fresh.width, fresh.height) == (4032, 3024)
    stale = build_inspector(config, catalog, ids[changed])
    assert (stale.width, stale.height) == (None, None)


def test_a_held_single_hash_skips_the_work_lists_and_keeps_its_verdict(config, catalog, monkeypatch) -> None:
    hash_account(config, catalog, "A", source_of({"a1": b"one"}))
    asked: list[str] = []
    real = catalog.hash_outstanding
    monkeypatch.setattr(catalog, "hash_outstanding", lambda account: asked.append(account) or real(account))

    held = build_cloud_coverage(catalog, ["A", "B"], sha256=sha(b"one"))
    assert held.verdict(sha(b"one")).status == PRESENT and held.verdict(sha(b"one")).accounts == ("A",)
    assert held.states["A"].walk_at is not None
    assert asked == []

    absent = build_cloud_coverage(catalog, ["A"], sha256=sha(b"never"))
    assert absent.verdict(sha(b"never")).status == ABSENT
    assert asked == ["A"]


def test_the_inspector_reports_a_damaged_copy_and_where_it_can_be_restored_from(config, catalog, tmp_path: Path) -> None:
    from photoflow.catalog import VerifyResultRow
    from photoflow.inspector import build_inspector

    hash_account(config, catalog, "A", source_of({"a1": b"one"}))
    catalog.record(
        sha256=sha(b"one"), path=(tmp_path / "staging" / "A" / "a1.jpg").as_posix(), account="A", asset_id="a1", byte_size=3
    )
    file_id = catalog.conn.execute("SELECT id FROM files WHERE account = 'A' AND asset_id = 'a1'").fetchone()["id"]
    assert not build_inspector(config, catalog, file_id).damaged

    catalog.record_verify_results(
        [VerifyResultRow(file_id=file_id, sha256=sha(b"one"), verify_class="missing", reason="not on disk", run_id=0, checked_at="2026-10-05T10:00:00+00:00")]
    )
    facts = build_inspector(config, catalog, file_id)
    assert facts.damaged and facts.repair_from_icloud

    catalog.record_verify_results(
        [VerifyResultRow(file_id=file_id, sha256=sha(b"other"), verify_class="missing", reason="not on disk", run_id=0, checked_at="2026-10-05T10:00:00+00:00")]
    )
    assert not build_inspector(config, catalog, file_id).damaged
