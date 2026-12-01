"""CLI: config loading, the run wiring, staging names, and exit codes."""

from __future__ import annotations

import io
from dataclasses import replace
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photoflow.cli import (
    ConfigError,
    build_coverage,
    build_parser,
    load_config,
    run_auth,
    run_download,
    staging_name,
)
from photoflow.coverage import CoverageRecord
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.adapter import MFARequired
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.icloud.records import project_asset

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/New_York"
book_year_start_month = 4
book_year_start_day = 1
default = "last-month"

[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"

[[accounts]]
name = "secondary"
apple_id = "someone.else@example.invalid"
session_dir = "{root}/sessions/secondary"
"""


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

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
def config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return load_config(path)


def in_april(day: int = 12) -> datetime:
    return datetime(2025, 4, day, 12, tzinfo=UTC)


def run(config, source: FakeSource, sink: RecordingSink, index: MemoryIndex, **kwargs):
    stream = io.StringIO()
    coverage = kwargs.pop("coverage", None)
    if not coverage:
        config.audit_log_dir.mkdir(parents=True, exist_ok=True)
        coverage = CoverageRecord(config.audit_log_dir / "coverage.json")

    report = run_download(
        config,
        account_name=kwargs.pop("account_name", "primary"),
        period_spec=kwargs.pop("period_spec", "2025-04"),
        limit=kwargs.pop("limit", None),
        full_inventory=kwargs.pop("full_inventory", False),
        sink=sink,
        index=index,
        coverage=coverage,
        open_source=kwargs.pop("open_source", lambda **_: source),
        password_provider=lambda: "unused",
        stream=stream,
        **kwargs,
    )
    return report, stream.getvalue()


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------


def test_config_round_trips(config, tmp_path: Path) -> None:
    assert [account.name for account in config.accounts] == ["primary", "secondary"]
    assert config.period.timezone == "America/New_York"
    assert config.staging_root == tmp_path / "staging"


def test_the_shipped_example_config_parses_and_is_synthetic() -> None:
    example = Path(__file__).resolve().parents[2] / "config" / "config.example.toml"
    parsed = load_config(example)
    assert len(parsed.accounts) == 2
    for account in parsed.accounts:
        # Synthetic by construction: example.invalid cannot resolve, and no
        # path points anywhere real.
        assert account.apple_id.endswith("@example.invalid")
    text = example.read_text(encoding="utf-8")
    for forbidden in ("password =", "password=", "2fa_code", "session_token"):
        assert forbidden not in text


def test_windows_paths_load_on_a_posix_host() -> None:
    # Windows is the target runtime and development runs on Linux, so a
    # config written for the target machine must not be mangled here.
    example = Path(__file__).resolve().parents[2] / "config" / "config.example.toml"
    parsed = load_config(example)
    assert parsed.staging_root.as_posix() == "C:/Example/you/AppData/Local/PhotoFlow/staging"
    # Working files sit in app data; the owner's library and export sit in Pictures.
    assert parsed.catalog_path.as_posix() == "C:/Example/you/AppData/Local/PhotoFlow/photoflow.sqlite"
    assert parsed.library_root.as_posix() == "C:/Example/you/Pictures/PhotoFlow"
    assert parsed.export_root is not None and parsed.export_root.as_posix() == "C:/Example/you/Pictures/PhotoFlow photo books"


@pytest.mark.parametrize(
    "mutation",
    ["[paths]\n", "[period]\ntimezone = 'UTC'\n", "[paths]\nstaging_root = 'x'\n"],
)
def test_incomplete_configs_are_rejected(tmp_path: Path, mutation: str) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(mutation, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_a_config_may_name_no_accounts(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()).split("[[accounts]]")[0], encoding="utf-8")
    assert load_config(path).accounts == ()


def test_a_config_with_a_table_the_loader_does_not_read_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    body = CONFIG_TEMPLATE.format(root=tmp_path.as_posix()) + '\n[notifications]\nenabled = true\n'
    path.write_text(body, encoding="utf-8")
    assert load_config(path).accounts


@pytest.mark.parametrize("name", [".", ".."])
def test_a_source_named_only_with_dots_is_refused(tmp_path: Path, name: str) -> None:
    path = tmp_path / "config.toml"
    base = CONFIG_TEMPLATE.format(root=tmp_path.as_posix())
    path.write_text(base.replace('name = "primary"', f'name = "{name}"'), encoding="utf-8")
    with pytest.raises(ConfigError, match="only dots"):
        load_config(path)
    local = base + f'\n[[local_sources]]\nname = "{name}"\npath = "{tmp_path.as_posix()}/cards"\n'
    path.write_text(local, encoding="utf-8")
    with pytest.raises(ConfigError, match="may only use"):
        load_config(path)


def test_a_missing_config_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.toml")


def test_an_unknown_account_names_the_ones_that_exist(config) -> None:
    with pytest.raises(ConfigError, match="primary"):
        config.account("nobody")


# ----------------------------------------------------------------------
# Staging names
# ----------------------------------------------------------------------


def test_staging_names_carry_the_asset_id_fragment() -> None:
    master, asset = make_record_pair("ABCDEFGHIJ", filename="IMG_4821.HEIC", asset_date=in_april())
    assert staging_name(project_asset(master, asset)) == "IMG_4821-ABCDEFG.HEIC"


def test_two_assets_apple_named_alike_do_not_collide() -> None:
    # the documented contract Q3 pinned the name-id7 policy, and it survives the boundary
    # change. Without it, the second IMG_0001.HEIC would land on the first's
    # path and be quarantined as a collision forever.
    first, asset1 = make_record_pair("AAAAAAA1", filename="IMG_0001.HEIC", asset_date=in_april())
    second, asset2 = make_record_pair("BBBBBBB2", filename="IMG_0001.HEIC", asset_date=in_april())
    assert staging_name(project_asset(first, asset1)) != staging_name(
        project_asset(second, asset2)
    )


def test_a_nameless_asset_still_gets_a_usable_path() -> None:
    master, asset = make_record_pair("ASSET99", filename=None, asset_date=in_april())
    assert staging_name(project_asset(master, asset)) == "ASSET99.bin"


def test_hostile_filenames_are_sanitized() -> None:
    master, asset = make_record_pair(
        "ASSET99", filename="../../etc/passwd", asset_date=in_april(), filename_encoding="STRING"
    )
    name = staging_name(project_asset(master, asset))
    assert "/" not in name and ".." not in name


# ----------------------------------------------------------------------
# The run
# ----------------------------------------------------------------------


def test_a_successful_run_downloads_the_period_and_exits_zero(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=5)
    source = FakeSource([(master, asset)], payloads={url: b"12345"})

    report, output = run(config, source, sink, index)
    assert report.status is RunStatus.OK
    assert report.exit_code is ExitCode.OK
    assert report.downloaded == 1
    assert (config.staging_root / "primary").is_dir()
    # Both period forms reach the operator, not just the log.
    assert "America/New_York" in output and "UTC" in output


def test_downloads_happen_at_selection_time_not_after_the_whole_walk(
    config, monkeypatch
) -> None:
    """Regression for issue #5.

    `enumerate_period` mints each URL and, before this fix, `run_download`
    only started fetching once the *entire* walk had returned. On a 54,600
    record library that walk took ~28 minutes, so every URL was ~28 minutes
    old by the time it was used and Apple answered 410. The fix downloads
    from inside the `on_selected` callback the walk already fires the moment
    a URL is minted, so the gap between minting and use is moments, not the
    length of the walk, regardless of how many records come after.

    This asserts on that mechanism (`url_age_ms`, the gap between mint and
    fetch), not on download success: the old post-walk ordering would still
    succeed against this offline fake, so a success-only assertion would not
    catch the regression it exists to catch.
    """
    # The original serial mechanism stays available with workers=1. Parallel
    # backpressure and overlap are tested with real synchronization primitives.
    config = replace(config, download_workers=1)
    ticks = {"value": 0}

    def fake_monotonic_ns() -> int:
        return ticks["value"]

    monkeypatch.setattr("photoflow.icloud.adapter.time.monotonic_ns", fake_monotonic_ns)

    # Ten seconds of simulated walk time between records. A real walk over
    # 54,600 records took ~28 minutes; this fake only needs enough per-record
    # cost that "downloaded after the whole walk" and "downloaded at
    # selection time" are trivially distinguishable by url_age_ms.
    per_record_walk_ns = 10_000_000_000

    class SlowWalkSource(FakeSource):
        def iter_records(self):
            for pair in super().iter_records():
                ticks["value"] += per_record_walk_ns
                yield pair

    records = [
        make_record_pair(
            f"asset-{i}",
            asset_date=in_april(),
            url=f"https://example.invalid/{i}",
            byte_size=None,
        )
        for i in range(3)
    ]
    payloads = {f"https://example.invalid/{i}": f"payload-{i}".encode() for i in range(3)}
    source = SlowWalkSource(records, payloads=payloads)
    sink, index = RecordingSink(), MemoryIndex()

    report, _ = run(config, source, sink, index)

    assert report.downloaded == 3
    downloaded = sink.of("asset.downloaded")
    assert len(downloaded) == 3
    for record in downloaded:
        # Downloaded at selection time: the URL is used within a fraction of
        # one simulated walk tick of being minted, not after the whole walk
        # (which would put the first asset's age near 2 * per_record_walk_ns
        # and the last near 0, or, under the old ordering, every asset's age
        # at or above per_record_walk_ns since every download waited for the
        # full walk to finish first).
        assert record["url_age_ms"] < (per_record_walk_ns // 1_000_000) // 2


def test_link_refresh_retries_are_counted_in_the_run_summary(config) -> None:
    # the documented contract, acceptance criterion 4: the retry count has to reach the
    # user, not just live in adapter internals.
    sink, index = RecordingSink(), MemoryIndex()
    asset_id = "A"
    stale_url = "https://example.invalid/stale"
    fresh_url = "https://example.invalid/fresh"
    master, asset = make_record_pair(
        asset_id, asset_date=in_april(), url=stale_url, byte_size=None
    )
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

    report, output = run(config, source, sink, index)

    assert report.downloaded == 1
    assert report.link_refreshes == 1
    assert sink.of("run.finished")[0]["link_refreshes"] == 1
    assert "link refreshes 1" in output


def test_an_empty_period_is_a_visible_but_successful_result(config) -> None:
    # Q-D, narrowed 4-0. A first empty period is not a failure, and a false
    # alarm here would train the user to ignore the channel that carries the
    # real ones.
    sink, index = RecordingSink(), MemoryIndex()
    source = FakeSource([make_record_pair("A", asset_date=datetime(2019, 1, 1, tzinfo=UTC))])
    report, output = run(config, source, sink, index)
    assert report.status is RunStatus.EMPTY_PERIOD
    assert report.exit_code is ExitCode.OK
    # Visible: "nothing to do" never reads the same as "found and downloaded".
    assert "empty_period" in output
    assert sink.of("run.finished")[0]["status"] == "empty_period"


def test_an_incomplete_enumeration_exits_three(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    throttle = type("PyiCloudServiceUnavailableException", (Exception,), {})
    source = FakeSource(
        [make_record_pair(f"A{i}", asset_date=in_april()) for i in range(4)],
        fail_after=1,
        failure=throttle("refusing"),
    )
    report, output = run(config, source, sink, index)
    assert report.status is RunStatus.INCOMPLETE
    assert report.exit_code is ExitCode.INCOMPLETE
    assert "throttled" in output


def test_an_order_violation_exits_three_with_its_reason(config) -> None:
    # the documented contract's monotonicity assertion, end to end: a violated assertion
    # makes the run incomplete, and the exit code a scheduled task sees is 3,
    # with the auditable reason on the run record and on the console.
    sink, index = RecordingSink(), MemoryIndex()
    source = FakeSource(
        [
            make_record_pair("A", asset_date=in_april(day=2)),
            make_record_pair("B", asset_date=in_april(day=20)),
            make_record_pair("C", asset_date=in_april(day=9)),
        ]
    )
    report, output = run(config, source, sink, index)
    assert report.status is RunStatus.INCOMPLETE
    assert report.exit_code is ExitCode.INCOMPLETE
    assert "out of asset-date order" in output
    finished = sink.of("run.finished")[0]
    assert finished["exit_code"] == 3
    assert sink.of("enumeration.order_violation")[0]["reason"] == "order_violation"


def test_a_download_failure_makes_the_run_incomplete(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    master, asset = make_record_pair("A", asset_date=in_april(), url="https://example.invalid/A")
    source = FakeSource([(master, asset)], fetch_failure=ConnectionError("reset"))
    report, _ = run(config, source, sink, index)
    assert report.failed == 1
    assert report.exit_code is ExitCode.INCOMPLETE


def test_a_collision_makes_the_run_incomplete_rather_than_ok(config) -> None:
    # Something is at the destination that photoflow cannot vouch for, so the
    # period was not fully staged. Reporting ok would be the path-grade claim
    # the documented contract rejected.
    sink, index = RecordingSink(), MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=5)
    observation = project_asset(master, asset)
    squatter = config.staging_root / "primary" / staging_name(observation)
    squatter.parent.mkdir(parents=True)
    squatter.write_bytes(b"already here")

    report, _ = run(config, FakeSource([(master, asset)], payloads={url: b"12345"}), sink, index)
    assert report.collisions == 1
    assert report.exit_code is ExitCode.INCOMPLETE
    assert squatter.read_bytes() == b"already here"


def test_a_period_with_unavailable_originals_is_incomplete_and_not_marked_completed(config) -> None:
    # A period whose in-period assets have no original download URL must not exit 0.
    sink, index = RecordingSink(), MemoryIndex()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")

    master, asset = make_record_pair("A", asset_date=in_april(), url=None)
    source = FakeSource([(master, asset)])

    report, _ = run(config, source, sink, index, coverage=coverage)

    assert report.unavailable == 1
    assert report.status is RunStatus.INCOMPLETE
    assert report.exit_code is ExitCode.INCOMPLETE
    assert sink.of("run.finished")[0]["exit_code"] == 3
    # Check that it did not record coverage for this period
    assert not (config.audit_log_dir / "coverage.json").exists()


def test_a_second_identical_run_downloads_nothing(config) -> None:
    # Idempotency, the load-bearing property: a run is safe to repeat and
    # produces no duplicate file and no duplicate row.
    sink, index = RecordingSink(), MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=5)
    records = [(master, asset)]

    first, _ = run(config, FakeSource(records, payloads={url: b"12345"}), sink, index)
    second, _ = run(config, FakeSource(records, payloads={url: b"12345"}), sink, index)
    assert (first.downloaded, first.skipped) == (1, 0)
    assert (second.downloaded, second.skipped) == (0, 1)
    assert second.exit_code is ExitCode.OK
    assert len(list((config.staging_root / "primary").iterdir())) == 1


def test_identical_bytes_in_both_accounts_are_both_staged(config) -> None:
    # Steering spec 3.3: the same photo in two accounts is two preserved
    # copies, one per account, both counted and the second flagged.
    sink, index = RecordingSink(), MemoryIndex()
    url = "https://example.invalid/SHARED"
    master, asset = make_record_pair("SHARED", asset_date=in_april(), url=url, byte_size=5)
    records = [(master, asset)]

    first, _ = run(config, FakeSource(records, payloads={url: b"12345"}), sink, index)
    second, text = run(
        config,
        FakeSource(records, payloads={url: b"12345"}),
        sink,
        index,
        account_name="secondary",
    )
    assert (first.downloaded, first.duplicates) == (1, 0)
    assert (second.downloaded, second.duplicates, second.skipped) == (1, 1, 0)
    assert second.exit_code is ExitCode.OK
    assert (config.staging_root / "primary" / "IMG_0001-SHARED.HEIC").read_bytes() == b"12345"
    assert (config.staging_root / "secondary" / "IMG_0001-SHARED.HEIC").read_bytes() == b"12345"
    assert "duplicates 1" in text
    finished = sink.of("run.finished")[-1]
    assert (finished["downloaded"], finished["duplicates"]) == (1, 1)
    # A third run of either account stages nothing new.
    third, _ = run(config, FakeSource(records, payloads={url: b"12345"}), sink, index)
    assert (third.downloaded, third.skipped, third.duplicates) == (0, 1, 0)


def test_two_assets_whose_names_collide_are_both_staged_with_the_real_catalog(config) -> None:
    # Two different assets, both IMG_0001.HEIC, whose ids share the seven
    # characters `staging_name` puts in the name. Before this guard the
    # second one matched the first's recorded path, was skipped as "already
    # recorded", and was never fetched: a silent omission, status ok.
    from photoflow.catalog import Catalog

    sink = RecordingSink()
    url_a, url_b = "https://example.invalid/A", "https://example.invalid/B"
    first_master, first_asset = make_record_pair("1234567-A", asset_date=in_april(), url=url_a, byte_size=3)
    second_master, second_asset = make_record_pair("1234567-B", asset_date=in_april(), url=url_b, byte_size=3)
    assert staging_name(project_asset(first_master, first_asset)) == staging_name(
        project_asset(second_master, second_asset)
    )
    records = [(first_master, first_asset), (second_master, second_asset)]
    payloads = {url_a: b"aaa", url_b: b"bbb"}

    with Catalog(config.audit_log_dir / "catalog.sqlite") as index:
        report, _ = run(config, FakeSource(records, payloads=payloads), sink, index)
        assert report.status is RunStatus.OK
        assert (report.downloaded, report.skipped, report.collisions, report.failed) == (2, 0, 0, 0)
        staged = sorted(p.read_bytes() for p in (config.staging_root / "primary").iterdir())
        assert staged == [b"aaa", b"bbb"]
        assert len(index.copies_for_source("primary", "1234567-A")) == 1
        assert len(index.copies_for_source("primary", "1234567-B")) == 1

        # A rerun recognises both files as their own assets' copies.
        again, _ = run(config, FakeSource(records, payloads=payloads), sink, index)
        assert (again.downloaded, again.skipped, again.collisions) == (0, 2, 0)
        assert len(list((config.staging_root / "primary").iterdir())) == 2


def test_two_assets_with_colliding_names_and_identical_bytes_are_both_preserved(config) -> None:
    # Same shape, same bytes: spec 3.3 still wants two files, one per source
    # asset, with the second flagged as an exact duplicate of the first.
    from photoflow.catalog import Catalog

    sink = RecordingSink()
    url_a, url_b = "https://example.invalid/A", "https://example.invalid/B"
    first = make_record_pair("1234567-A", asset_date=in_april(), url=url_a, byte_size=3)
    second = make_record_pair("1234567-B", asset_date=in_april(), url=url_b, byte_size=3)
    payloads = {url_a: b"aaa", url_b: b"aaa"}

    with Catalog(config.audit_log_dir / "catalog.sqlite") as index:
        report, _ = run(config, FakeSource([first, second], payloads=payloads), sink, index)
        assert (report.downloaded, report.duplicates, report.skipped, report.collisions) == (2, 1, 0, 0)
        assert [p.read_bytes() for p in (config.staging_root / "primary").iterdir()] == [b"aaa", b"aaa"]
        assert len(index.duplicate_groups()) == 1
        again, _ = run(config, FakeSource([first, second], payloads=payloads), sink, index)
        assert (again.downloaded, again.skipped) == (0, 2)


def test_a_staged_file_deleted_from_disk_is_restored_and_counted(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=5)
    records = [(master, asset)]

    first, _ = run(config, FakeSource(records, payloads={url: b"12345"}), sink, index)
    staged = config.staging_root / "primary" / "IMG_0001-A.HEIC"
    staged.unlink()
    second, text = run(config, FakeSource(records, payloads={url: b"12345"}), sink, index)
    assert (second.downloaded, second.restored, second.skipped) == (1, 1, 0)
    assert second.exit_code is ExitCode.OK
    assert staged.read_bytes() == b"12345"
    assert "restored 1" in text
    assert len(list(staged.parent.iterdir())) == 1


def test_auth_failure_exits_two_before_anything_is_enumerated(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()

    def opener(**_: object):
        raise type("PyiCloudFailedLoginException", (Exception,), {})("nope")

    stream = io.StringIO()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")
    report = run_download(
        config,
        account_name="primary",
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=sink,
        index=index,
        coverage=coverage,
        open_source=opener,
        password_provider=lambda: None,
        stream=stream,
    )
    assert report.exit_code is ExitCode.AUTH_REQUIRED
    assert sink.of("enumeration.coverage") == []


@pytest.mark.parametrize("status_only", [False, True])
def test_injected_password_cancellation_keeps_the_existing_auth_required_status(
    config, status_only: bool
) -> None:
    sink = RecordingSink()
    calls: list[str] = []

    def password_provider() -> str | None:
        calls.append("password")
        return None

    def opener(**kwargs: object):
        provider = kwargs["password_provider"]
        assert callable(provider)
        assert provider() is None
        raise type("PyiCloudFailedLoginException", (Exception,), {})("cancelled")

    stream = io.StringIO()
    status = run_auth(
        config,
        account_name="primary",
        status_only=status_only,
        sink=sink,
        open_source=opener,
        password_provider=password_provider,
        code_prompt=lambda: pytest.fail("a password cancellation must not prompt for a code"),
        stream=stream,
        interactive=False,
    )

    assert status is RunStatus.AUTH_REQUIRED
    assert exit_code_for(status) is ExitCode.AUTH_REQUIRED
    assert calls == ["password"]
    assert "needs a person" not in stream.getvalue()


def test_console_auth_keeps_the_existing_prompts_and_exit_code(
    config, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    prompts: list[str] = []

    def fake_getpass(prompt: str) -> str:
        prompts.append(prompt)
        return ""

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return ""

    def opener(**kwargs: object):
        password_provider = kwargs["password_provider"]
        code_prompt = kwargs["code_prompt"]
        assert callable(password_provider) and callable(code_prompt)
        password_provider()
        code_prompt()
        raise type("PyiCloudFailedLoginException", (Exception,), {})("rejected")

    monkeypatch.setattr("photoflow.cli.getpass.getpass", fake_getpass)
    monkeypatch.setattr("builtins.input", fake_input)
    stream = io.StringIO()

    status = run_auth(
        config,
        account_name="primary",
        status_only=False,
        sink=sink,
        open_source=opener,
        stream=stream,
        interactive=True,
    )

    assert exit_code_for(status) is ExitCode.AUTH_REQUIRED
    assert prompts == [
        "iCloud password for someone@example.invalid: ",
        "Two-factor code from your Apple device: ",
    ]


def test_console_auth_without_a_terminal_uses_a_valid_saved_session(config) -> None:
    stream = io.StringIO()
    calls: list[dict[str, object]] = []

    def opener(**kwargs: object) -> FakeSource:
        calls.append(kwargs)
        return FakeSource([])

    status = run_auth(
        config,
        account_name="primary",
        status_only=False,
        sink=RecordingSink(),
        open_source=opener,
        stream=stream,
        interactive=False,
    )

    assert exit_code_for(status) is ExitCode.OK
    assert stream.getvalue() == "primary: Session is valid.\n"
    assert len(calls) == 1
    assert calls[0]["code_prompt"] is None
    assert callable(calls[0]["password_provider"])


def test_console_auth_without_a_terminal_reports_only_an_observed_mfa_challenge(
    config,
) -> None:
    stream = io.StringIO()

    status = run_auth(
        config,
        account_name="primary",
        status_only=False,
        sink=RecordingSink(),
        open_source=lambda **_: (_ for _ in ()).throw(MFARequired()),
        stream=stream,
        interactive=False,
    )

    text = stream.getvalue()
    assert status is RunStatus.AUTH_REQUIRED
    assert "requires a two-factor code" in text
    assert "Session is valid" not in text


def test_download_defaults_keep_the_non_prompting_console_path(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    seen: dict[str, object] = {}

    def opener(**kwargs: object):
        seen.update(kwargs)
        return FakeSource([])

    report, _ = run(config, FakeSource([]), sink, index, open_source=opener)

    assert report.exit_code is ExitCode.OK
    assert callable(seen["password_provider"])
    assert seen["code_prompt"] is None


def test_the_run_record_names_the_period_in_both_forms(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    run(config, FakeSource([]), sink, index)
    started = sink.of("run.started")[0]
    assert started["start_local"] == "2025-04-01T00:00:00-04:00"
    assert started["start_utc"] == "2025-04-01T04:00:00+00:00"
    assert sink.of("run.finished")[0]["exit_code"] == 0


def test_the_configured_default_period_is_used_when_none_is_given(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    stream = io.StringIO()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")

    run_download(
        config,
        account_name="primary",
        period_spec=config.period.default,
        limit=None,
        full_inventory=False,
        sink=sink,
        index=index,
        coverage=coverage,
        open_source=lambda **_: FakeSource([]),
        password_provider=lambda: None,
        stream=stream,
    )
    assert sink.of("run.started")[0]["period_spec"] == "since-last-sync"


def test_empty_period_guard_fires_on_regression(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")

    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=5)
    source1 = FakeSource([(master, asset)], payloads={url: b"12345"})

    report1, _ = run(config, source1, sink, index, coverage=coverage)
    assert report1.status is RunStatus.OK

    source2 = FakeSource([])
    report2, output = run(config, source2, sink, index, coverage=coverage)

    assert report2.status is RunStatus.INCOMPLETE
    assert report2.exit_code is ExitCode.INCOMPLETE
    assert "Empty period guard fired" in output


# ----------------------------------------------------------------------
# Surface
# ----------------------------------------------------------------------


def test_the_diagnostic_flag_is_off_by_default() -> None:
    args = build_parser().parse_args(["download", "--account", "primary", "--period", "2025-04"])
    assert args.full_inventory is False
    assert args.limit is None


def test_there_is_no_way_to_ask_for_everything() -> None:
    # An unnamed "download it all" default is how a scheduled task quietly
    # starts pulling a decade.
    help_text = build_parser().format_help()
    assert "--all" not in help_text


def test_exit_codes_distinguish_the_three_cases_a_scheduled_task_lands_in() -> None:
    assert exit_code_for(RunStatus.OK) == 0
    assert exit_code_for(RunStatus.EMPTY_PERIOD) == 0
    assert exit_code_for(RunStatus.CONFIG_ERROR) == 1
    assert exit_code_for(RunStatus.AUTH_REQUIRED) == 2
    assert exit_code_for(RunStatus.INCOMPLETE) == 3


# ----------------------------------------------------------------------
# The run.finished histogram the documented contract, D3)
# ----------------------------------------------------------------------


def test_run_finished_carries_the_shape_of_a_uniform_failure(config) -> None:
    # This is the line that would have told the user the shape of issue #5
    # without reading 1989 records: every download failed, all at the same
    # stage, all in the same exception family, all under one reason.
    sink, index = RecordingSink(), MemoryIndex()
    records = [
        make_record_pair("A", asset_date=in_april(), url="https://example.invalid/A"),
        make_record_pair("B", asset_date=in_april(13), url="https://example.invalid/B"),
    ]
    source = FakeSource(records, fetch_failure=ConnectionError("reset"))

    report, _ = run(config, source, sink, index)

    assert report.failed == 2
    finished = sink.of("run.finished")[0]
    assert finished["reason_counts"]["provider_connection_error"] == 2
    assert finished["failure_stage_counts"] == {"provider_request": 2}
    assert finished["exception_family_counts"] == {"ConnectionError": 2}


def test_run_finished_counts_successes_too(config) -> None:
    sink, index = RecordingSink(), MemoryIndex()
    url = "https://example.invalid/A"
    master, asset = make_record_pair("A", asset_date=in_april(), url=url, byte_size=5)
    source = FakeSource([(master, asset)], payloads={url: b"12345"})

    run(config, source, sink, index)

    finished = sink.of("run.finished")[0]
    assert finished["reason_counts"]["selected"] >= 1
    # Nothing failed, so there is no stage bucket at all rather than a row of
    # zeroes: an absent key reads as "this did not happen".
    assert "failure_stage_counts" not in finished


def test_a_run_that_never_authenticated_still_reports_a_histogram_key_set(config) -> None:
    # The auth-failure path returns early. It must not skip `run.finished`, and
    # the histogram it carries is whatever was counted before the stop.
    sink, index = RecordingSink(), MemoryIndex()

    def refuse(**_: object) -> object:
        raise RuntimeError("no session")

    report = run_download(
        config,
        account_name="primary",
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=sink,
        index=index,
        coverage=build_coverage(config),
        open_source=refuse,
        password_provider=lambda: "x",
        stream=io.StringIO(),
    )

    assert report.status is RunStatus.AUTH_REQUIRED
    finished = sink.of("run.finished")[0]
    assert finished["reason_counts"]["provider_unexpected_error"] == 1
    assert finished["exception_family_counts"] == {"RuntimeError": 1}


# ----------------------------------------------------------------------
# Slice 2: the run row and the iCloud inventory (steering spec 3.1, 3.2, 3.4, 8)
# ----------------------------------------------------------------------


def _catalog(config):
    from photoflow.catalog import Catalog

    return Catalog(config.catalog_path)


def _records(*asset_ids: str, day: int = 12):
    return [
        make_record_pair(a, asset_date=in_april(day), url=f"https://example.invalid/{a}", byte_size=5)
        for a in asset_ids
    ]


def _payloads(*asset_ids: str):
    return {f"https://example.invalid/{a}": b"12345" for a in asset_ids}


def test_a_rerun_writes_a_second_run_row_and_no_new_inventory_rows(config) -> None:
    sink = RecordingSink()
    with _catalog(config) as catalog:
        records, payloads = _records("A", "B"), _payloads("A", "B")
        first, _ = run(config, FakeSource(records, payloads=payloads), sink, catalog)
        second, _ = run(config, FakeSource(records, payloads=payloads), sink, catalog)
        assert first.status is RunStatus.OK and second.status is RunStatus.OK

        runs = catalog.runs_for("primary")
        assert [r.status for r in runs] == ["complete", "complete"]
        assert all(r.finished for r in runs)
        assert runs[0].counts["downloaded"] == 0 and runs[1].counts["downloaded"] == 2
        assert runs[0].period.startswith("2025-04 (2025-04-01..2025-05-01)")

        inventory = catalog.inventory_for("primary")
        assert [row["asset_id"] for row in inventory] == ["A", "B"]
        assert all(row["first_seen_run"] == runs[1].id for row in inventory)
        assert all(row["last_seen_run"] == runs[0].id for row in inventory)
        assert all(row["gone_at"] is None for row in inventory)
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.imported, totals.not_imported) == (2, 2, 0)
        # The audit trail names the row the catalog opened.
        assert [f["run_row"] for f in sink.of("run.started")] == [runs[1].id, runs[0].id]


def test_an_asset_absent_from_a_complete_walk_is_marked_gone(config) -> None:
    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        report, _ = run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, catalog)
        assert report.status is RunStatus.OK
        assert report.inventory_gone == 1
        rows = {row["asset_id"]: row for row in catalog.inventory_for("primary")}
        assert rows["A"]["gone_at"] is None
        assert rows["B"]["gone_at"] is not None
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.gone) == (1, 1)
        assert catalog.last_run("primary").counts["inventory_gone"] == 1


def test_an_interrupted_walk_is_an_incomplete_run_and_marks_nothing_gone(config) -> None:
    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        # The walk shows A and then iCloud stops answering. B was not reached,
        # which is not the same as B being gone.
        report, _ = run(
            config,
            FakeSource(_records("A", "B"), payloads=_payloads("A", "B"), fail_after=1),
            sink,
            catalog,
        )
        assert report.status is RunStatus.INCOMPLETE
        last = catalog.last_run("primary")
        assert (last.status, last.finished) == ("incomplete", True)
        assert catalog.last_successful_run("primary").id != last.id
        assert all(row["gone_at"] is None for row in catalog.inventory_for("primary"))
        assert report.inventory_gone == 0


def test_a_failed_auth_writes_a_failed_run_row(config) -> None:
    sink = RecordingSink()

    def refuse(**_: object) -> object:
        raise RuntimeError("no session")

    with _catalog(config) as catalog:
        report, _ = run(
            config, FakeSource([]), sink, catalog, open_source=refuse
        )
        assert report.status is RunStatus.AUTH_REQUIRED
        last = catalog.last_run("primary")
        assert (last.status, last.finished) == ("failed", True)
        assert last.counts["run_status"] == "auth_required"
        assert catalog.inventory_for("primary") == []
        assert catalog.last_successful_run("primary") is None


def test_a_run_that_raises_is_closed_as_failed_before_the_error_escapes(config, monkeypatch) -> None:
    sink = RecordingSink()
    from photoflow import cli as cli_module

    def explode(self, *a, **k):
        raise OSError("staging disk vanished")

    monkeypatch.setattr(cli_module.ICloudAdapter, "enumerate_period", explode)
    with _catalog(config) as catalog:
        with pytest.raises(OSError):
            run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, catalog)
        last = catalog.last_run("primary")
        assert (last.status, last.finished, last.counts) == ("failed", True, {"crashed": True})


def test_a_download_failure_leaves_the_run_incomplete_but_the_inventory_complete(config) -> None:
    # The walk finished; only the fetch failed. "Gone" is a walk property, so
    # the inventory may still be reconciled, while the run must not say
    # complete (spec 3.4).
    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        # The walk now shows A (already staged, skipped) and a new C whose
        # fetch fails; B is nowhere in it.
        report, _ = run(
            config,
            FakeSource(_records("A", "C"), fetch_failure=ConnectionError("reset")),
            sink,
            catalog,
        )
        assert report.status is RunStatus.INCOMPLETE
        assert report.failed == 1
        assert catalog.last_run("primary").status == "incomplete"
        rows = {row["asset_id"]: row for row in catalog.inventory_for("primary")}
        assert rows["B"]["gone_at"] is not None
        assert rows["C"]["gone_at"] is None
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.imported, totals.not_imported, totals.gone) == (2, 1, 1, 1)


def test_inventory_rows_match_the_audit_logs_observed_count(config) -> None:
    # Observed means every record the walk read, in period or not, dated or
    # not. The run record's `observed` and the inventory must agree.
    sink = RecordingSink()
    records = _records("A", "B") + [
        make_record_pair("OLD", asset_date=datetime(2024, 1, 1, tzinfo=UTC), url="https://example.invalid/OLD"),
        make_record_pair("LATER", asset_date=datetime(2025, 9, 1, tzinfo=UTC), url="https://example.invalid/LATER"),
        make_record_pair("UNDATED", asset_date=None, url="https://example.invalid/UNDATED"),
    ]
    with _catalog(config) as catalog:
        report, _ = run(config, FakeSource(records, payloads=_payloads("A", "B")), sink, catalog)
        finished = sink.of("run.finished")[0]
        assert finished["observed"] == report.observed == 5
        assert len(catalog.inventory_for("primary")) == 5
        assert sink.of("enumeration.coverage")[0]["observed"] == 5
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.imported, totals.not_imported) == (5, 2, 3)


def test_inventory_writes_are_batched_and_the_tail_is_flushed(config, monkeypatch) -> None:
    from photoflow import cli as cli_module

    monkeypatch.setattr(cli_module, "INVENTORY_BATCH", 2)
    sink = RecordingSink()
    with _catalog(config) as catalog:
        ids = tuple(f"A{i}" for i in range(5))
        run(config, FakeSource(_records(*ids), payloads=_payloads(*ids)), sink, catalog)
        assert len(catalog.inventory_for("primary")) == 5


def test_an_in_memory_index_without_a_ledger_records_no_run(config) -> None:
    # The documented escape hatch for tests: no catalog, no run row, and
    # nothing raises. Production always passes the real catalog.
    sink, index = RecordingSink(), MemoryIndex()
    report, _ = run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, index)
    assert report.status is RunStatus.OK
    assert sink.of("run.started")[0]["run_row"] is None


def test_build_index_returns_the_catalog_the_ledger_needs(config) -> None:
    from photoflow.catalog import Catalog
    from photoflow.cli import build_index

    index = build_index(config)
    try:
        assert isinstance(index, Catalog)
    finally:
        index.close()


# ----------------------------------------------------------------------
# photoflow status
# ----------------------------------------------------------------------


def test_status_prints_the_last_successful_run_and_inventory_totals(config) -> None:
    from photoflow.cli import run_status

    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        run(config, FakeSource(_records("A", "B", "C"), payloads=_payloads("A", "B"), fail_after=2), sink, catalog)
        stream = io.StringIO()
        status = run_status(config, account_name="primary", index=catalog, stream=stream)
        assert status is RunStatus.OK
        lines = stream.getvalue().splitlines()
    assert lines[0].startswith("primary: last successful run ")
    assert "(2025-04 (2025-04-01..2025-05-01))" in lines[0]
    assert "observed 2, in period 2, downloaded 2" in lines[0]
    # The later, interrupted run is reported as what it was, not hidden.
    assert lines[1].startswith("primary: last run ") and lines[1].endswith(": incomplete")
    assert lines[-4] == (
        "primary: iCloud inventory: observed 2, imported 2, not yet imported 0, no longer present 0"
    )
    assert lines[-3] == "primary: no verify run recorded"
    assert lines[-2] == "primary: dates: high 0, medium 0, low 0, conflict 0, not yet decided 2"
    assert lines[-1] == "primary: library: placed 0, held for review 0, pending 2"
    # Times are shown in the configured zone, not UTC.
    assert "EDT" in lines[0] or "EST" in lines[0]
    assert "+00:00" not in lines[0]


def test_status_on_an_account_with_no_runs_says_so(config) -> None:
    from photoflow.cli import run_status

    with _catalog(config) as catalog:
        stream = io.StringIO()
        run_status(config, account_name="secondary", index=catalog, stream=stream)
    assert stream.getvalue().splitlines() == [
        "secondary: no successful run recorded",
        "secondary: iCloud inventory: observed 0, imported 0, not yet imported 0, no longer present 0",
        "secondary: no verify run recorded",
        "secondary: dates: high 0, medium 0, low 0, conflict 0, not yet decided 0",
        "secondary: library: placed 0, held for review 0, pending 0",
    ]


def test_status_reports_a_run_that_never_finished(config) -> None:
    from photoflow.cli import run_status

    with _catalog(config) as catalog:
        catalog.start_run(account="primary", period="2025-04 (2025-04-01..2025-05-01)")
        stream = io.StringIO()
        run_status(config, account_name="primary", index=catalog, stream=stream)
    lines = stream.getvalue().splitlines()
    assert lines[1].endswith(": did not finish")
    assert lines[2] == "primary: 1 run(s) never finished (interrupted, or still running)"


def test_status_refuses_an_index_that_is_not_the_catalog(config) -> None:
    from photoflow.cli import run_status

    with pytest.raises(ConfigError):
        run_status(config, account_name="primary", index=MemoryIndex(), stream=io.StringIO())


def test_the_status_subcommand_is_wired_through_main(config, tmp_path: Path) -> None:
    from photoflow.cli import main

    stream = io.StringIO()
    code = main(["--config", str(tmp_path / "config.toml"), "status", "--account", "primary"], stream)
    assert code == 0
    assert "primary: no successful run recorded" in stream.getvalue()
    assert (tmp_path / "catalog.sqlite").exists()


# ----------------------------------------------------------------------
# Review findings on the run row: limit, inventory write failure, interruption
# ----------------------------------------------------------------------


def test_a_limited_run_exits_zero_but_is_not_recorded_as_complete(config) -> None:
    # Spec 3.4: the operator asked for the truncation, so the exit code stays
    # 0, but nine in-period assets were deliberately left behind and the
    # catalog must not name this as the last successful import.
    sink = RecordingSink()
    ids = tuple(f"A{i}" for i in range(10))
    with _catalog(config) as catalog:
        report, _ = run(config, FakeSource(_records(*ids), payloads=_payloads(*ids)), sink, catalog, limit=1)
        assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
        assert report.limit_skipped == 9
        last = catalog.last_run("primary")
        assert last.status == "incomplete"
        assert last.counts["limit_skipped"] == 9
        assert catalog.last_successful_run("primary") is None
        # The walk itself was complete, so the inventory is whole.
        assert len(catalog.inventory_for("primary")) == 10


def test_an_inventory_write_failure_after_the_walk_is_an_incomplete_run_not_a_crash(
    config, monkeypatch
) -> None:
    import sqlite3

    from photoflow.catalog import Catalog

    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)

        def locked(self, *a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(Catalog, "observe_inventory", locked)
        report, output = run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, catalog)
        assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
        assert report.inventory_write_failed and "inventory" in report.message
        assert catalog.last_run("primary").status == "incomplete"
        # No gone marking off a walk whose inventory the catalog does not hold.
        assert all(row["gone_at"] is None for row in catalog.inventory_for("primary"))
        # `sqlite3.OperationalError` is outside the allowlisted class names,
        # so the family is the literal `other`, never the class name unchecked.
        assert sink.of("inventory.incomplete") == [{"account": "primary", "exception_family": "other"}]


def test_an_inventory_write_failure_inside_the_walk_does_not_retry_the_same_rows(
    config, monkeypatch
) -> None:
    from photoflow import cli as cli_module
    from photoflow.catalog import Catalog

    monkeypatch.setattr(cli_module, "INVENTORY_BATCH", 1)
    calls: list[int] = []
    real = Catalog.observe_inventory

    def flaky(self, run_id, account, rows):
        rows = list(rows)
        calls.append(len(rows))
        if len(calls) == 1:
            raise RuntimeError("catalog hiccup")
        return real(self, run_id, account, rows)

    monkeypatch.setattr(Catalog, "observe_inventory", flaky)
    sink = RecordingSink()
    with _catalog(config) as catalog:
        report, _ = run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        # The walk stopped at the first failure (INTERNAL_ERROR), the failed
        # batch was dropped rather than replayed, and nothing crashed.
        assert report.status is RunStatus.INCOMPLETE
        assert calls == [1]
        assert catalog.last_run("primary").status == "incomplete"


def test_a_keyboard_interrupt_records_an_interrupted_run_as_incomplete(config, monkeypatch) -> None:
    from photoflow import cli as cli_module

    def interrupt(self, *a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_module.ICloudAdapter, "enumerate_period", interrupt)
    sink = RecordingSink()
    with _catalog(config) as catalog:
        with pytest.raises(KeyboardInterrupt):
            run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, catalog)
        last = catalog.last_run("primary")
        assert (last.status, last.finished, last.counts) == ("incomplete", True, {"interrupted": True})


def test_a_keyboard_interrupt_mid_walk_keeps_the_assets_already_observed(config) -> None:
    # Review finding: the walk shows A, A downloads, then Ctrl-C lands before
    # B. The run row closes as interrupted, and A is in the inventory because
    # the walk did see it; the catalog's coverage must match the audit trail.
    # B was never reached, so nothing is marked gone.
    sink = RecordingSink()
    with _catalog(config) as catalog:
        run(config, FakeSource(_records("A", "B"), payloads=_payloads("A", "B")), sink, catalog)
        with pytest.raises(KeyboardInterrupt):
            run(
                config,
                FakeSource(
                    _records("A", "B"),
                    payloads=_payloads("A", "B"),
                    fail_after=1,
                    failure=KeyboardInterrupt(),
                ),
                sink,
                catalog,
            )
        runs = catalog.runs_for("primary")
        last = runs[0]
        assert (last.status, last.finished, last.counts) == ("incomplete", True, {"interrupted": True})
        rows = {row["asset_id"]: row for row in catalog.inventory_for("primary")}
        assert rows["A"]["last_seen_run"] == last.id
        assert rows["B"]["last_seen_run"] == runs[1].id
        assert all(row["gone_at"] is None for row in rows.values())
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.imported, totals.gone) == (2, 2, 0)


def test_a_first_run_interrupted_mid_walk_still_records_what_it_saw(config) -> None:
    # One-worker mode preserves the synchronous callback interruption boundary.
    config = replace(config, download_workers=1)
    # The same interruption on an empty catalog: one file, one incomplete
    # run, and one inventory row, so status does not report observed 0 next
    # to an audit trail that holds a successful download.
    sink = RecordingSink()
    with _catalog(config) as catalog:
        with pytest.raises(KeyboardInterrupt):
            run(
                config,
                FakeSource(
                    _records("A", "B"),
                    payloads=_payloads("A", "B"),
                    fail_after=1,
                    failure=KeyboardInterrupt(),
                ),
                sink,
                catalog,
            )
        # The audit trail holds the successful download of A; the catalog
        # must hold the matching inventory row, not observed 0.
        downloaded = [f["asset_id"] for f in sink.of("asset.downloaded")]
        assert downloaded == ["A"]
        assert [row["asset_id"] for row in catalog.inventory_for("primary")] == downloaded
        totals = catalog.inventory_totals("primary")
        assert (totals.observed, totals.imported, totals.not_imported) == (1, 1, 0)
        assert catalog.last_run("primary").status == "incomplete"


def test_a_sink_failure_after_the_row_is_closed_keeps_the_real_counts(config) -> None:
    class FailingAfterFinish(RecordingSink):
        def emit(self, event, fields):
            super().emit(event, fields)
            if event == "run.finished":
                raise OSError("audit disk full")

    sink = FailingAfterFinish()
    with _catalog(config) as catalog:
        with pytest.raises(OSError):
            run(config, FakeSource(_records("A"), payloads=_payloads("A")), sink, catalog)
        last = catalog.last_run("primary")
        assert last.status == "complete"
        assert last.counts["downloaded"] == 1


def test_last_sync_moment_is_when_the_last_complete_scheduled_sync_began(tmp_path) -> None:
    from datetime import date

    from photoflow.catalog import RUN_KIND_SYNC, RUN_TRIGGER_SCHEDULED, SYNC_ACCOUNT, Catalog
    from photoflow.cli import last_sync_moment
    from photoflow.period import resolve_period

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        assert last_sync_moment(catalog, "America/Chicago") is None
        done = catalog.start_run(account=SYNC_ACCOUNT, period="since-last-sync", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(done, status="complete", counts={})
        record = catalog.run(done)
        moment = last_sync_moment(catalog, "America/Chicago")
        assert moment is not None and moment.tzinfo is not None
        # It began, not finished: the walk reads iCloud in between.
        assert moment.astimezone(UTC).isoformat(timespec="seconds") == record.started_at
        # A later sync that stopped or failed is not the anchor.
        stopped = catalog.start_run(account=SYNC_ACCOUNT, period="since-last-sync", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(stopped, status="stopped", counts={})
        failed = catalog.start_run(account=SYNC_ACCOUNT, period="since-last-sync", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(failed, status="incomplete", counts={})
        assert last_sync_moment(catalog, "America/Chicago") == moment
        # A download run finishing later never stands in for the sync.
        download = catalog.start_run(account="primary", period="2026-10")
        catalog.finish_run(download, status="complete", counts={})
        assert last_sync_moment(catalog, "America/Chicago") == moment
        period = resolve_period("since-last-sync", timezone="America/Chicago", today=date.today(), since=moment)
        assert period.start_local.date() == _month_before(moment.date())


def _month_before(day):
    first = day.replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


def test_last_sync_moment_with_no_finished_sync_counts_from_the_first_one_tried(tmp_path) -> None:
    """Nightly checks that keep failing never leave a gap: the window reaches back to the first attempt."""
    from photoflow.catalog import RUN_KIND_SYNC, RUN_TRIGGER_MANUAL, RUN_TRIGGER_SCHEDULED, SYNC_ACCOUNT, Catalog
    from photoflow.cli import last_sync_moment

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        assert last_sync_moment(catalog, "America/Chicago") is None
        # A manual run is never an anchor, not even a first attempt.
        manual = catalog.start_run(account=SYNC_ACCOUNT, period="2026-10", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_MANUAL)
        catalog.finish_run(manual, status="complete", counts={})
        assert last_sync_moment(catalog, "America/Chicago") is None
        catalog.conn.execute("UPDATE runs SET started_at = ? WHERE id = ?", ("2026-11-02T07:00:00+00:00", manual))
        first = catalog.start_run(account=SYNC_ACCOUNT, period="since-last-sync", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(first, status="needs_sign_in", counts={})
        second = catalog.start_run(account=SYNC_ACCOUNT, period="since-last-sync", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(second, status="incomplete", counts={})
        catalog.conn.execute("UPDATE runs SET started_at = ? WHERE id = ?", ("2026-11-03T07:00:00+00:00", first))
        catalog.conn.execute("UPDATE runs SET started_at = ? WHERE id = ?", ("2026-12-20T07:00:00+00:00", second))
        moment = last_sync_moment(catalog, "America/Chicago")
        assert moment is not None and moment.isoformat() == "2026-11-03T01:00:00-06:00"


def test_a_sync_that_straddled_midnight_reopens_the_month_it_began_in(tmp_path) -> None:
    """Began 11:50 PM on Oct 31, finished after midnight: the next window must still cover October."""
    from datetime import date

    from photoflow.catalog import RUN_KIND_SYNC, RUN_TRIGGER_SCHEDULED, SYNC_ACCOUNT, Catalog
    from photoflow.cli import last_sync_moment
    from photoflow.period import resolve_period

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        row = catalog.start_run(account=SYNC_ACCOUNT, period="since-last-sync", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(row, status="complete", counts={})
        catalog.conn.execute(
            "UPDATE runs SET started_at = ?, finished_at = ? WHERE id = ?",
            ("2026-11-01T04:50:00+00:00", "2026-11-01T05:20:00+00:00", row),
        )
        moment = last_sync_moment(catalog, "America/Chicago")
        assert moment.date() == date(2026, 10, 31)
        period = resolve_period("since-last-sync", timezone="America/Chicago", today=date(2026, 11, 1), since=moment)
        assert period.start_local.date() == date(2026, 9, 1)
        assert period.end_local.date() == date(2026, 12, 1)


def test_an_older_config_that_says_last_month_reads_as_since_the_last_sync(tmp_path) -> None:
    from photoflow.cli import load_config

    text = CONFIG_TEMPLATE.format(root=tmp_path.as_posix())
    assert 'default = "last-month"' in text
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    assert load_config(path).period.default == "since-last-sync"
    # The file is not rewritten by reading it.
    assert 'default = "last-month"' in path.read_text(encoding="utf-8")


def test_the_last_month_migration_is_noted_once_per_process_at_debug_level(tmp_path, monkeypatch, caplog) -> None:
    import logging

    from photoflow import cli as cli_module

    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    monkeypatch.setattr(cli_module, "_LAST_MONTH_MIGRATION_LOGGED", False)
    with caplog.at_level(logging.DEBUG, logger="photoflow.config"):
        for _ in range(3):
            assert cli_module.load_config(path).period.default == "since-last-sync"
    notes = [r for r in caplog.records if "now reads as" in r.getMessage()]
    assert len(notes) == 1 and notes[0].levelno == logging.DEBUG


def test_a_config_with_no_default_gets_the_new_default_and_other_periods_are_kept(tmp_path) -> None:
    from photoflow.cli import load_config

    base = CONFIG_TEMPLATE.format(root=tmp_path.as_posix())
    path = tmp_path / "config.toml"
    path.write_text(base.replace('default = "last-month"\n', ""), encoding="utf-8")
    assert load_config(path).period.default == "since-last-sync"
    for chosen in ("this-book-year", "2025-04", "book-year:2025", "since-last-sync"):
        path.write_text(base.replace('default = "last-month"', f'default = "{chosen}"'), encoding="utf-8")
        assert load_config(path).period.default == chosen, "an explicit choice is respected"


def test_a_manual_sync_never_moves_the_since_last_sync_anchor(tmp_path) -> None:
    from photoflow.catalog import (
        RUN_KIND_SYNC,
        RUN_TRIGGER_MANUAL,
        RUN_TRIGGER_SCHEDULED,
        SYNC_ACCOUNT,
        Catalog,
    )
    from photoflow.cli import last_sync_moment

    with Catalog(tmp_path / "catalog.sqlite") as catalog:
        # A manual backfill (or one whose range reaches today) is no anchor on its own.
        manual = catalog.start_run(account=SYNC_ACCOUNT, period="2024-03", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_MANUAL)
        catalog.finish_run(manual, status="complete", counts={})
        assert last_sync_moment(catalog, "America/Chicago") is None
        # A legacy row (no recorded trigger) is unknown, so it is no anchor either.
        legacy = catalog.start_run(account=SYNC_ACCOUNT, period="last-month", kind=RUN_KIND_SYNC)
        catalog.finish_run(legacy, status="complete", counts={})
        assert last_sync_moment(catalog, "America/Chicago") is None
        # A scheduled run moves it.
        scheduled = catalog.start_run(account=SYNC_ACCOUNT, period="last-month", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_SCHEDULED)
        catalog.finish_run(scheduled, status="complete", counts={})
        anchor = last_sync_moment(catalog, "America/Chicago")
        assert anchor is not None
        # A later manual run reaching today leaves it where the scheduled run put it, and stays in history.
        later = catalog.start_run(account=SYNC_ACCOUNT, period="this-book-year", kind=RUN_KIND_SYNC, trigger=RUN_TRIGGER_MANUAL)
        catalog.finish_run(later, status="complete", counts={})
        assert last_sync_moment(catalog, "America/Chicago") == anchor
        assert [run.trigger for run in catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)] == [
            RUN_TRIGGER_MANUAL, RUN_TRIGGER_SCHEDULED, None, RUN_TRIGGER_MANUAL,
        ]
        with pytest.raises(ValueError):
            catalog.start_run(account=SYNC_ACCOUNT, period="x", kind=RUN_KIND_SYNC, trigger="bogus")


def test_a_v21_catalog_gains_the_run_trigger_column_with_unknown_history(tmp_path) -> None:
    import sqlite3

    from photoflow.catalog import SCHEMA_VERSION, Catalog

    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 27
        old = catalog.start_run(account="primary", period="2026-10")
        catalog.finish_run(old, status="complete", counts={})
    raw = sqlite3.connect(db)
    raw.execute("ALTER TABLE runs DROP COLUMN trigger")
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (21)")
    raw.commit()
    raw.close()
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION
        assert [run.trigger for run in catalog.runs_for("primary")] == [None]
    assert (tmp_path / "catalog.sqlite.bak-v21").exists()


def test_update_check_config(tmp_path):
    path = tmp_path / "config.toml"
    base = CONFIG_TEMPLATE.format(root=tmp_path.as_posix())
    path.write_text(base, encoding="utf-8")
    assert load_config(path).check_for_updates is True
    path.write_text(base + "\n[app]\ncheck_for_updates = false\n", encoding="utf-8")
    assert load_config(path).check_for_updates is False
    path.write_text(base + '\n[app]\ncheck_for_updates = "false"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="check_for_updates"):
        load_config(path)


@pytest.mark.parametrize('workers', [1, 2, 3, 4])
def test_download_worker_setting_roundtrips_through_gui_writer(tmp_path, workers):
    from photoflow.gui.config_writer import write_config_file
    path = tmp_path / 'config.toml'
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()))
    config = load_config(path)
    assert config.download_workers == 2
    updated = replace(config, download_workers=workers)
    assert write_config_file(path, updated).download_workers == workers
    assert load_config(path).download_workers == workers


@pytest.mark.parametrize('value', ['0', '5', '-1', 'true', '2.5', '"4"'])
def test_invalid_download_worker_setting_is_rejected(tmp_path, value):
    path = tmp_path / 'config.toml'
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()) + '\n[download]\nworkers = ' + value)
    with pytest.raises(ConfigError, match='integer from 1 to 4'):
        load_config(path)


def test_stop_with_transfers_in_flight_closes_the_run_stopped_not_failed(config) -> None:
    import threading

    from photoflow.stop import stopping_with

    flag = threading.Event()

    class StoppingSource(FakeSource):
        def fetch(self, url):
            for chunk in super().fetch(url):
                flag.set()
                yield chunk

    records = [
        make_record_pair(
            f"asset-{i}", asset_date=in_april(), url=f"https://example.invalid/{i}", byte_size=None,
        )
        for i in range(3)
    ]
    payloads = {f"https://example.invalid/{i}": f"payload-{i}".encode() * 4096 for i in range(3)}
    source = StoppingSource(records, payloads=payloads)
    sink, index = RecordingSink(), MemoryIndex()
    with stopping_with(flag):
        report, _ = run(replace(config, download_workers=2), source, sink, index)
    assert report.status is RunStatus.STOPPED
    assert report.failed == 0
    assert "cancelled" in report.message and "next run" in report.message
    assert not sink.of("asset.failed")
