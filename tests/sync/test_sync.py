"""`photoflow sync`: the whole chain on fakes, its log, its exit code, its row, and `status`.

Every test builds a config under tmp with one or two fake iCloud accounts
and a local folder, drives `run_sync` (or `main`) with the offline
`FakeSource` through `open_source`, and asserts the order the steps ran
in, where a failing source's chain stopped, the exit code, the dated log's
header, footer and last line, the thirty-log rotation, the sync run row,
the toast on a two-factor challenge, the dry run touching nothing, and the
`status` lines.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_INCOMPLETE,
    RUN_KIND_SYNC,
    RUN_NEEDS_SIGN_IN,
    SYNC_ACCOUNT,
    Catalog,
)
from photoflow.cli import load_config, main, run_status, run_sync_command
from photoflow.coverage import CoverageRecord
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.adapter import MFARequired
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.sync import (
    KEEP_LOGS,
    LOG_PREFIX,
    OUTCOME_CRASHED,
    OUTCOME_FAILED,
    OUTCOME_NEEDS_SIGN_IN,
    OUTCOME_OK,
    OUTCOME_SKIPPED,
    STEP_DATES,
    STEP_DOWNLOAD,
    STEP_IMPORT_LOCAL,
    STEP_PLACE,
    STEPS,
    SyncReport,
    log_file_name,
    open_log,
    rotate_logs,
    run_sync,
    sign_in_toast,
)
from synthetic_media import jpeg_bytes, tiff_bytes

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"
book_year_start_month = 4
book_year_start_day = 1
default = "2025-04"

[[accounts]]
name = "primary"
apple_id = "someone@example.invalid"
session_dir = "{root}/sessions/primary"

[[accounts]]
name = "secondary"
apple_id = "someone.else@example.invalid"
session_dir = "{root}/sessions/secondary"

[[local_sources]]
name = "exports"
path = "{root}/source"
"""

ASSET_DATE = datetime(2025, 4, 12, 12, tzinfo=UTC)
EXIF = "2025:04:12 07:00:00"


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


def write_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return path


@pytest.fixture
def config(tmp_path: Path):
    return load_config(write_config(tmp_path))


def photo(seed: bytes) -> bytes:
    return jpeg_bytes(tiff_bytes(datetime_original=EXIF, offset_original="-05:00")) + seed


def records(prefix: str, count: int) -> tuple[list, dict[str, bytes]]:
    recs, payloads = [], {}
    for n in range(count):
        asset = f"{prefix}{n}"
        url = f"https://example.invalid/{asset}"
        data = photo(asset.encode())
        recs.append(
            make_record_pair(
                asset, asset_date=ASSET_DATE, filename=f"IMG_{asset}.JPG", url=url, byte_size=len(data)
            )
        )
        payloads[url] = data
    return recs, payloads


APPLE_IDS = {"someone@example.invalid": "primary", "someone.else@example.invalid": "secondary"}


class Opener:
    """`open_source` that answers per account: a FakeSource, or an auth failure.

    The adapter calls it with the Apple ID, the session folder and the two
    providers; the account name is looked up from the Apple ID. A code
    prompt reaching here would be a prompt `sync` promised never to offer.
    """

    def __init__(self, sources: dict[str, object]) -> None:
        self.sources = sources
        self.calls: list[str] = []

    def __call__(self, **kwargs):
        assert kwargs.get("code_prompt") is None, "sync must never offer a code prompt"
        name = APPLE_IDS[kwargs["apple_id"]]
        self.calls.append(name)
        source = self.sources[name]
        if isinstance(source, BaseException):
            raise source
        return source


def mfa_challenge() -> Exception:
    return MFARequired("code wanted")


def build_source(tmp_path: Path, files: dict[str, bytes]) -> None:
    for relative, data in files.items():
        path = tmp_path / "source" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def sync(config, opener, *, dry_run=False, notify=None, now=None, keep_logs=KEEP_LOGS, stream=None, manual=False):
    sink = RecordingSink()
    stream = stream if stream is not None else io.StringIO()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")
    toasts: list[tuple[str, str]] = []

    def record_toast(title: str, body: str) -> bool:
        toasts.append((title, body))
        return notify if notify is not None else True

    with Catalog(config.catalog_path) as catalog:
        report = run_sync(
            config,
            dry_run=dry_run,
            sink=sink,
            catalog=catalog,
            coverage=coverage,
            stream=stream,
            open_source=opener,
            password_provider=lambda: "unused",
            notify=record_toast,
            now=now,
            keep_logs=keep_logs,
            manual=manual,
        )
    return report, sink, stream.getvalue(), toasts


def steps_of(report: SyncReport) -> list[tuple[str, str, str]]:
    return [(step.step, step.source, step.outcome) for step in report.steps]


def logs_in(config) -> list[Path]:
    return sorted(config.audit_log_dir.glob(f"{LOG_PREFIX}*.log"))


# ----------------------------------------------------------------------
# Ordering, stop per source, exit codes
# ----------------------------------------------------------------------


def test_a_clean_sync_runs_every_step_in_order_and_exits_zero(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    recs_b, pay_b = records("B", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource(recs_b, payloads=pay_b)})

    report, sink, text, toasts = sync(config, opener)

    assert steps_of(report) == [
        (STEP_DOWNLOAD, "primary", OUTCOME_OK),
        (STEP_DOWNLOAD, "secondary", OUTCOME_OK),
        (STEP_IMPORT_LOCAL, "exports", OUTCOME_OK),
        (STEP_DATES, "primary", OUTCOME_OK),
        (STEP_DATES, "secondary", OUTCOME_OK),
        (STEP_DATES, "exports", OUTCOME_OK),
        (STEP_PLACE, "primary", OUTCOME_OK),
        (STEP_PLACE, "secondary", OUTCOME_OK),
        (STEP_PLACE, "exports", OUTCOME_OK),
    ]
    assert report.exit_code is ExitCode.OK
    assert report.status == RUN_COMPLETE
    assert toasts == []
    assert text.rstrip().splitlines()[-1] == "sync complete: 9 step(s) finished"
    # Every step left its own run row, and the library holds the four files.
    with Catalog(config.catalog_path) as catalog:
        assert catalog.last_successful_run("primary").counts["downloaded"] == 2
        assert catalog.last_successful_run("exports", "local").counts["staged"] == 1
        assert catalog.placement_totals("primary").placed == 2
        assert catalog.placement_totals("exports").placed == 1
        # the documented contract: a check gets photos and files them, and that is all. None of the
        # passes that used to follow `place` ran, so none left a run row, an album or a
        # thumbnail: the window's background preparation does those, not the check.
        for kind in ("verify", "thumbnails", "classify", "variants", "faces", "index"):
            assert catalog.last_run("primary", kind) is None, kind
        assert catalog.last_run("library", "albums") is None and catalog.albums("book_year") == []
    assert not (config.catalog_path.parent / "Thumbnails").exists()
    library = sorted(p for p in config.library_root.rglob("*") if p.is_file())
    assert len(library) == 4
    assert [e for e, _ in sink.events if e.startswith("sync.")][0] == "sync.started"
    assert [e for e, _ in sink.events if e.startswith("sync.")][-1] == "sync.finished"
    assert len(sink.of("sync.step")) == 9
    assert sink.of("sync.started")[0]["total_steps"] == 9
    assert {e["step"] for e in sink.of("sync.step")} == set(STEPS), "download, import, dates and place, nothing after"
    assert [e["step"] for e in sink.of("sync.step")][-3:] == [STEP_PLACE] * 3, "filing is the last step"
    for event in ("thumbnails.item", "classify.item", "variants.item", "index.item", "verify.item", "ai.authorize"):
        assert sink.of(event) == [], event
    with Catalog(config.catalog_path) as catalog:
        # Slice 15: a sync never consolidates. No consolidation row, nothing
        # set aside, no consolidate step and no such audit event.
        assert catalog.consolidations() == [] and catalog.set_aside_totals().files == 0
    assert not (config.library_root / "set-aside").exists()
    assert not any(e.startswith("consolidate") for e, _ in sink.events)
    assert "consolidate" not in {s.step for s in report.steps}


def test_a_rerun_changes_nothing_and_still_exits_zero(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    zone = ZoneInfo("America/Chicago")
    first, *_ = sync(config, opener, now=lambda: datetime(2026, 10, 24, 2, 0, 0, tzinfo=zone))
    assert first.exit_code is ExitCode.OK
    second, _, text, _ = sync(config, opener, now=lambda: datetime(2026, 10, 25, 2, 0, 0, tzinfo=zone))
    assert second.exit_code is ExitCode.OK
    download = next(s for s in second.steps if s.step == STEP_DOWNLOAD and s.source == "primary")
    assert (download.counts["downloaded"], download.counts["skipped"]) == (0, 2), "already recorded, not fetched"
    place = next(s for s in second.steps if s.step == STEP_PLACE and s.source == "primary")
    assert place.counts["placed"] == 0
    assert len(sorted(p for p in config.library_root.rglob("*") if p.is_file())) == 3
    assert len(logs_in(config)) == 2


def test_a_failing_download_still_organizes_what_it_staged_and_the_other_sources_go_on(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    recs_b, pay_b = records("B", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    # The primary walk stops after one record: an incomplete run, exit 3.
    opener = Opener(
        {
            "primary": FakeSource(recs_a, payloads=pay_a, fail_after=1),
            "secondary": FakeSource(recs_b, payloads=pay_b),
        }
    )

    report, _, text, toasts = sync(config, opener)

    by = {(s.step, s.source): s for s in report.steps}
    # The download is still reported failed, with its own exit code ...
    assert by[(STEP_DOWNLOAD, "primary")].outcome == OUTCOME_FAILED
    assert by[(STEP_DOWNLOAD, "primary")].exit_code == 3
    # ... and the photo it did bring in goes on through every later step, like every other source's.
    for source in ("primary", "secondary", "exports"):
        for step in (STEP_DATES, STEP_PLACE):
            assert by[(step, source)].outcome == OUTCOME_OK
    assert report.skipped_steps == 0
    assert "not run" not in text
    assert report.exit_code is ExitCode.INCOMPLETE
    assert report.status == RUN_INCOMPLETE
    assert text.rstrip().splitlines()[-1] == (
        "sync did not finish (exit 3): 8 step(s) finished, 0 skipped; failing steps: download primary (failed)"
    )
    # The whole-sync toast says what happened in the owner's words: photos came in, one person's did not all.
    assert len(toasts) == 1
    title, body = toasts[0]
    assert title == "PhotoFlow added your new photos"
    assert body.startswith("3 new photos are in your library.")
    assert "download primary" not in body and "failed" not in body and "exit" not in body
    assert report.plain_line() == body
    with Catalog(config.catalog_path) as catalog:
        assert catalog.placement_totals("primary").placed == 1, "the one photo that arrived is in a folder"
        assert catalog.placement_totals("secondary").placed == 1
        assert catalog.placement_totals("exports").placed == 1
        assert catalog.last_run("primary", "dates") is not None
        assert catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC).status == RUN_INCOMPLETE
    assert len([p for p in config.library_root.rglob("*") if p.is_file()]) == 3


def test_an_incomplete_walk_marks_nothing_gone_and_records_no_period_as_covered(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    complete = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    first, *_ = sync(config, complete)
    assert first.exit_code is ExitCode.OK
    coverage_path = config.audit_log_dir / "coverage.json"
    covered_before = json.loads(coverage_path.read_text(encoding="utf-8"))
    assert covered_before, "the complete walk recorded the period"

    # Next night the walk shows one asset and iCloud stops answering: asset 1 is not gone, only not reached.
    cut_short = Opener({"primary": FakeSource(recs_a, payloads=pay_a, fail_after=1), "secondary": FakeSource([])})
    second, *_ = sync(config, cut_short)

    by = {(s.step, s.source): s for s in second.steps}
    assert by[(STEP_DOWNLOAD, "primary")].outcome == OUTCOME_FAILED
    assert by[(STEP_PLACE, "primary")].outcome == OUTCOME_OK, "organizing still ran"
    assert second.exit_code is ExitCode.INCOMPLETE
    with Catalog(config.catalog_path) as catalog:
        download = catalog.last_run("primary")
        assert download.status == RUN_INCOMPLETE
        assert download.counts["inventory_gone"] == 0 and download.counts["walk_complete"] is False
        assert all(row["gone_at"] is None for row in catalog.inventory_for("primary"))
    covered_after = json.loads(coverage_path.read_text(encoding="utf-8"))
    primary = lambda records_: {key: value for key, value in records_.items() if key.startswith("primary|")}  # noqa: E731
    assert primary(covered_after) == primary(covered_before), "no period was recorded from primary's cut-short walk"


def test_an_incomplete_first_walk_records_no_coverage_at_all(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a, fail_after=1), "secondary": FakeSource([])})
    config.local_sources[0].path.mkdir(parents=True, exist_ok=True)
    report, *_ = sync(config, opener)
    assert report.exit_code is ExitCode.INCOMPLETE
    coverage_path = config.audit_log_dir / "coverage.json"
    covered = json.loads(coverage_path.read_text(encoding="utf-8")) if coverage_path.exists() else {}
    assert not any(key.startswith("primary|") for key in covered)


def test_a_step_that_raises_is_recorded_crashed_and_the_sync_goes_on(config, tmp_path: Path, monkeypatch) -> None:
    from photoflow import sync as sync_module

    recs_a, pay_a = records("A", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    real = sync_module.run_dates

    def explode(config, *, account_name, **kwargs):
        if account_name == "exports":
            raise OSError("disk went away")
        return real(config, account_name=account_name, **kwargs)

    monkeypatch.setattr(sync_module, "run_dates", explode)
    report, _, text, _ = sync(config, opener)
    by = {(s.step, s.source): s for s in report.steps}
    assert by[(STEP_DATES, "exports")].outcome == OUTCOME_CRASHED
    assert by[(STEP_DATES, "exports")].message == "OSError; see the audit log"
    assert "disk went away" not in text
    assert by[(STEP_PLACE, "exports")].outcome == OUTCOME_SKIPPED
    assert by[(STEP_PLACE, "primary")].outcome == OUTCOME_OK
    assert report.exit_code is ExitCode.CONFIG_ERROR
    assert "dates exports (crashed)" in text.rstrip().splitlines()[-1]


def test_an_interrupt_closes_the_sync_row_as_failed_and_escapes(config, tmp_path: Path, monkeypatch) -> None:
    from photoflow import sync as sync_module

    recs_a, pay_a = records("A", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(sync_module, "run_place", interrupt)
    with pytest.raises(KeyboardInterrupt):
        sync(config, opener)
    with Catalog(config.catalog_path) as catalog:
        row = catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC)
        assert row.finished and row.status == "failed" and row.counts["crashed"] is True
        assert len(row.counts["steps"]) == 6  # two downloads, import-local, three dates
    log = logs_in(config)[-1].read_text(encoding="utf-8")
    assert log.rstrip().endswith("sync interrupted after 6 step(s)")


# ----------------------------------------------------------------------
# Unattended: two-factor challenge
# ----------------------------------------------------------------------


def test_an_account_that_needs_a_code_is_recorded_needs_sign_in_toasted_and_skipped(config, tmp_path: Path) -> None:
    recs_b, pay_b = records("B", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": mfa_challenge(), "secondary": FakeSource(recs_b, payloads=pay_b)})

    report, sink, text, toasts = sync(config, opener)

    by = {(s.step, s.source): s for s in report.steps}
    assert by[(STEP_DOWNLOAD, "primary")].outcome == OUTCOME_NEEDS_SIGN_IN
    assert by[(STEP_DOWNLOAD, "primary")].exit_code == 2
    # Nothing came down for primary, but the later steps still ran for whatever was already waiting.
    assert by[(STEP_DATES, "primary")].outcome == OUTCOME_OK
    assert by[(STEP_PLACE, "primary")].outcome == OUTCOME_OK
    assert by[(STEP_DOWNLOAD, "secondary")].outcome == OUTCOME_OK
    assert by[(STEP_PLACE, "exports")].outcome == OUTCOME_OK
    assert report.exit_code is ExitCode.AUTH_REQUIRED
    assert report.status == RUN_NEEDS_SIGN_IN
    assert toasts == [sign_in_toast("primary")]
    assert "photoflow auth --account primary" in toasts[0][1]
    assert "download primary (needs_sign_in)" in text.rstrip().splitlines()[-1]
    with Catalog(config.catalog_path) as catalog:
        download_row = catalog.last_run("primary")
        assert (download_row.status, download_row.counts["run_status"]) == (RUN_NEEDS_SIGN_IN, "auth_required")
        assert catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC).status == RUN_NEEDS_SIGN_IN
    # No prompt of any kind reached the fake: the opener was asked once per account and that was all.
    assert opener.calls == ["primary", "secondary"]


def test_when_the_toast_cannot_be_shown_the_log_carries_the_words(config, tmp_path: Path) -> None:
    opener = Opener({"primary": mfa_challenge(), "secondary": FakeSource([])})
    report, _, text, toasts = sync(config, opener, notify=False)
    title, body = sign_in_toast("primary")
    assert f"toast not shown here: {title}: {body}" in text
    assert f"toast not shown here: {title}" in logs_in(config)[-1].read_text(encoding="utf-8")


def test_sync_never_prompts_even_at_a_terminal(config, monkeypatch) -> None:
    import builtins
    import getpass

    monkeypatch.setattr(builtins, "input", lambda *a, **k: pytest.fail("sync must never read a code"))
    monkeypatch.setattr(getpass, "getpass", lambda *a, **k: pytest.fail("sync must never ask a password"))
    monkeypatch.delenv("PHOTOFLOW_PASSWORD_PRIMARY", raising=False)
    monkeypatch.delenv("PHOTOFLOW_PASSWORD_SECONDARY", raising=False)
    opener = Opener({"primary": mfa_challenge(), "secondary": mfa_challenge()})
    sink = RecordingSink()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    config.local_sources[0].path.mkdir(parents=True, exist_ok=True)
    with Catalog(config.catalog_path) as catalog:
        report = run_sync(
            config,
            dry_run=False,
            sink=sink,
            catalog=catalog,
            coverage=CoverageRecord(config.audit_log_dir / "coverage.json"),
            stream=io.StringIO(),
            open_source=opener,
            notify=lambda *_: True,
        )
    assert report.exit_code is ExitCode.AUTH_REQUIRED
    assert [s.outcome for s in report.steps if s.step == STEP_DOWNLOAD] == [OUTCOME_NEEDS_SIGN_IN] * 2


# ----------------------------------------------------------------------
# The log
# ----------------------------------------------------------------------


def test_the_log_has_a_header_the_step_lines_a_footer_and_the_last_line(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    moment = datetime(2026, 10, 24, 2, 0, 5, tzinfo=ZoneInfo("America/Chicago"))

    report, _, text, _ = sync(config, opener, now=lambda: moment)

    assert report.log_path == config.audit_log_dir / "sync-20261024-020005.log"
    log = report.log_path.read_text(encoding="utf-8")
    assert log == text, "the console and the log file carry the same lines"
    lines = log.splitlines()
    assert lines[0].startswith(f"photoflow sync {__version__} started 2026-10-24 02:00:05 CDT")
    assert lines[1] == "accounts: primary, secondary"
    assert lines[2] == "local sources: exports"
    assert lines[3] == "period: 2025-04 (America/Chicago)"
    assert lines[5] == f"audit log: {config.audit_log_dir / 'photoflow.jsonl'}"
    assert "== download primary" in lines
    assert "== import-local exports" in lines
    assert any(line.startswith("primary: ok (observed 2, in period 2, downloaded 2") for line in lines)
    assert "counts per step:" in lines
    footer = lines[lines.index("counts per step:") + 1 :]
    assert footer[0].startswith("  download primary: ok (observed 2, in period 2, downloaded 2, skipped 0")
    assert footer[2].startswith("  import-local exports: ok (seen 1, hashed 1, staged 1")
    assert footer[-1] == "sync complete: 9 step(s) finished"
    with Catalog(config.catalog_path) as catalog:
        row = catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC)
        assert row.status == RUN_COMPLETE and row.counts["log"] == str(report.log_path)
        assert row.counts["finished"] == 9 and row.counts["failed_steps"] == []
        assert row.counts["steps"][0]["step"] == STEP_DOWNLOAD


def test_two_syncs_in_the_same_second_write_two_logs(config, tmp_path: Path) -> None:
    opener = Opener({"primary": FakeSource([]), "secondary": FakeSource([])})
    moment = datetime(2026, 11, 1, 1, 30, 0, tzinfo=ZoneInfo("America/Chicago"))
    first, *_ = sync(config, opener, now=lambda: moment)
    second, *_ = sync(config, opener, now=lambda: moment)
    third, *_ = sync(config, opener, now=lambda: moment)
    assert first.log_path.name == "sync-20261101-013000.log"
    assert second.log_path.name == "sync-20261101-013000_1.log"
    assert third.log_path.name == "sync-20261101-013000_2.log"
    assert logs_in(config) == [first.log_path, second.log_path, third.log_path], "name order is run order"
    for path in (first.log_path, second.log_path, third.log_path):
        assert path.read_text(encoding="utf-8").count(f"photoflow sync {__version__} started") == 1
    with Catalog(config.catalog_path) as catalog:
        row = catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC)
        assert row.counts["log"] == str(third.log_path)
    assert rotate_logs(config.audit_log_dir, keep=1) == [first.log_path, second.log_path]


def test_open_log_never_reuses_a_name(tmp_path: Path) -> None:
    moment = datetime(2026, 1, 1, 0, 0, 0)
    (tmp_path / log_file_name(moment)).write_text("taken", encoding="utf-8")
    (tmp_path / log_file_name(moment, 1)).write_text("also taken", encoding="utf-8")
    path, handle = open_log(tmp_path, moment)
    with handle:
        handle.write("mine")
    assert path.name == "sync-20260101-000000_2.log"
    assert (tmp_path / log_file_name(moment)).read_text(encoding="utf-8") == "taken"


def test_only_the_newest_thirty_logs_are_kept(config, tmp_path: Path) -> None:
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    for n in range(35):
        (config.audit_log_dir / log_file_name(datetime(2026, 1, 1, 0, 0, n))).write_text("old", encoding="utf-8")
    (config.audit_log_dir / "photoflow.jsonl").write_text("", encoding="utf-8")
    opener = Opener({"primary": FakeSource([]), "secondary": FakeSource([])})
    moment = datetime(2026, 10, 24, 2, 0, 0, tzinfo=ZoneInfo("America/Chicago"))
    report, *_ = sync(config, opener, now=lambda: moment)
    kept = logs_in(config)
    assert len(kept) == KEEP_LOGS
    assert kept[-1] == report.log_path
    assert kept[0].name == log_file_name(datetime(2026, 1, 1, 0, 0, 6))
    assert (config.audit_log_dir / "photoflow.jsonl").exists(), "only sync logs are rotated"


def test_rotate_logs_deletes_by_name_order_and_tolerates_a_stubborn_file(tmp_path: Path, monkeypatch) -> None:
    for n in range(5):
        (tmp_path / log_file_name(datetime(2026, 1, 1, 0, n))).write_text("x", encoding="utf-8")
    (tmp_path / "sync-notes.txt").write_text("not a log", encoding="utf-8")
    deleted = rotate_logs(tmp_path, keep=2)
    assert [p.name for p in deleted] == [log_file_name(datetime(2026, 1, 1, 0, n)) for n in range(3)]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        log_file_name(datetime(2026, 1, 1, 0, 3)),
        log_file_name(datetime(2026, 1, 1, 0, 4)),
        "sync-notes.txt",
    ]
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self.name.endswith("000300.log"):
            raise PermissionError("busy")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    deleted = rotate_logs(tmp_path, keep=0)
    assert [p.name for p in deleted] == [log_file_name(datetime(2026, 1, 1, 0, 4))]


# ----------------------------------------------------------------------
# Dry run
# ----------------------------------------------------------------------


def test_a_dry_run_reports_each_step_and_touches_nothing(config, tmp_path: Path) -> None:
    recs_a, pay_a = records("A", 2)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    # On an empty catalog the dry run says so.
    fresh, _, fresh_text, _ = sync(config, opener, dry_run=True)
    assert fresh.exit_code is ExitCode.OK
    assert fresh_text.splitlines()[1].endswith("; no successful import yet")
    assert "dates primary: would decide 0 staged file(s) not yet dated" in fresh_text
    # One real sync, so the catalog has something to describe; then a new
    # file appears in the folder that the dry run must not stage.
    sync(config, opener)
    build_source(tmp_path, {"later.jpg": photo(b"later")})
    before = sorted(p.as_posix() for p in tmp_path.rglob("*") if p.is_file())

    report, sink, text, toasts = sync(config, opener, dry_run=True)

    after = sorted(p.as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert after == before, "a dry run writes no log, no file and stages nothing"
    assert opener.calls == ["primary", "secondary"], "neither dry run contacted an account"
    assert report.exit_code is ExitCode.OK and report.log_path is None
    assert toasts == [] and sink.events == []
    lines = text.splitlines()
    assert lines[0].startswith(f"photoflow sync {__version__} dry run")
    assert lines[1].startswith("download primary: would download period 2025-04: [2025-04-01T00:00:00-05:00, ")
    assert "; last successful import 20" in lines[1]
    assert lines[2].startswith("download secondary: would download period 2025-04: ")
    assert "; last successful import 20" in lines[2], "an empty period is a complete import"
    assert lines[3] == f"import-local exports: would walk {tmp_path / 'source'} into staging"
    assert "dates primary: would decide 0 staged file(s) not yet dated" in lines
    assert "place exports: would look at 0 pending file(s); 0 held for review would stay held until answered" in lines
    # the documented contract: the dry run names the four steps of a check and says, once, that the
    # rest is the window's background work. No line promises a pass the check will not run.
    assert {step.step for step in report.steps} == set(STEPS) and len(report.steps) == 9
    for gone in ("verify", "thumbnails", "classify", "variants", "faces", "index", "book-years"):
        assert not any(line.startswith(f"{gone} ") or line.startswith(f"{gone}:") for line in lines), gone
    assert lines[-2].startswith("after the check: thumbnails, kinds, look-alikes, faces, the search index, the book years")
    assert lines[-1].startswith("log would be written under ")
    with Catalog(config.catalog_path) as catalog:
        assert len(catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)) == 1, "the dry run recorded no row"


def test_a_manual_backfill_leaves_the_standing_sync_anchor_alone(config, tmp_path: Path) -> None:
    from photoflow.catalog import RUN_TRIGGER_MANUAL, RUN_TRIGGER_SCHEDULED
    from photoflow.cli import last_sync_moment

    recs_a, pay_a = records("A", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    tz = config.period.timezone

    # The issue's sequence: the first run is a manual backfill of an old month.
    manual_config = replace(config, period=replace(config.period, default="2024-03"))
    sync(manual_config, opener, manual=True)
    with Catalog(config.catalog_path) as catalog:
        assert [r.trigger for r in catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)] == [RUN_TRIGGER_MANUAL]
        assert last_sync_moment(catalog, tz) is None, "the backfill is history, not the anchor"
    # So the standing sync's dry run still resolves from the default, with the gap in view.
    _, _, text, _ = sync(replace(config, period=replace(config.period, default="since-last-sync")), opener, dry_run=True)
    assert "would download" in text and "2024-03" not in text

    # The scheduled run (the default) records its trigger and becomes the anchor.
    sync(config, opener)
    with Catalog(config.catalog_path) as catalog:
        assert catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)[0].trigger == RUN_TRIGGER_SCHEDULED
        anchor = last_sync_moment(catalog, tz)
        assert anchor is not None
    # A later manual run, even one reaching today, does not move it.
    sync(replace(config, period=replace(config.period, default="this-book-year")), opener, manual=True)
    with Catalog(config.catalog_path) as catalog:
        assert last_sync_moment(catalog, tz) == anchor
        assert len(catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)) == 3, "manual runs stay in history"


def test_sync_period_is_a_manual_import_that_repeats_safely(config, tmp_path: Path) -> None:
    from photoflow.catalog import RUN_TRIGGER_MANUAL
    from photoflow.cli import last_sync_moment

    recs_a, pay_a = records("A", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)

    def run(spec):
        with Catalog(config.catalog_path) as catalog:
            stream = io.StringIO()
            report = run_sync_command(
                config, dry_run=False, sink=RecordingSink(), index=catalog,
                coverage=CoverageRecord(config.audit_log_dir / "coverage.json"), stream=stream,
                open_source=opener, password_provider=lambda: "unused", notify=lambda *a: True, period=spec,
            )
        return report, stream.getvalue()

    for spec in ("range:2024-01-01..2024-12-31", "all", "book-year:2024"):
        _, text = run(spec)
        # A bounded period logs its interval; Everything logs that it has none.
        expected = "every date, no start or end boundary" if spec == "all" else "["
        assert f"period {spec}: {expected}" in text
    with Catalog(config.catalog_path) as catalog:
        runs = catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)
        assert [r.trigger for r in runs] == [RUN_TRIGGER_MANUAL] * 3
        assert last_sync_moment(catalog, config.period.timezone) is None
        count = len(catalog.copies_for_account("primary"))
    run("all")
    with Catalog(config.catalog_path) as catalog:
        assert count > 0 and len(catalog.copies_for_account("primary")) == count, "repeating a period downloads nothing twice"


def test_sync_period_refuses_a_bad_spec_before_any_step(config) -> None:
    from photoflow.period import PeriodSpecError

    with Catalog(config.catalog_path) as catalog:
        for spec in ("range:2025-05-01..2025-04-01", "range:2999-01-01..2999-02-01", "nonsense"):
            with pytest.raises(PeriodSpecError):
                run_sync_command(
                    config, dry_run=True, sink=RecordingSink(), index=catalog, coverage=None,
                    stream=io.StringIO(), period=spec,
                )
        assert catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC) == []


def test_sync_period_dry_run_through_main_names_the_period(config, tmp_path: Path) -> None:
    stream = io.StringIO()
    code = main(
        ["--config", str(tmp_path / "config.toml"), "sync", "--dry-run", "--period", "range:2025-01-01..2025-01-31"],
        stream=stream,
    )
    assert code == 0 and "would download period range:2025-01-01..2025-01-31: [2025-01-01T00:00:00" in stream.getvalue()
    stream = io.StringIO()
    assert main(["--config", str(tmp_path / "config.toml"), "sync", "--dry-run", "--period", "range:2025-02-01..2025-01-01"], stream=stream) != 0


def test_all_is_never_a_standing_default(config, tmp_path: Path) -> None:
    from photoflow.cli import ConfigError

    path = tmp_path / "config.toml"
    path.write_text(path.read_text(encoding="utf-8").replace('default = "2025-04"', 'default = "all"'), encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot be 'all'"):
        load_config(path)


def test_the_windows_organize_pass_lands_one_accounts_waiting_files_and_ignores_the_rest(config, tmp_path: Path) -> None:
    """`organize_staged` is what a Download job runs after its download: dates and place for that account only, no sync row."""
    from photoflow import cli
    from photoflow.gui.engine import organize_staged

    recs_a, pay_a = records("A", 2)
    recs_b, pay_b = records("B", 1)
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a, fail_after=1), "secondary": FakeSource(recs_b, payloads=pay_b)})
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    coverage = CoverageRecord(config.audit_log_dir / "coverage.json")
    with Catalog(config.catalog_path) as catalog:
        for name in ("primary", "secondary"):
            cli.run_download(
                config, account_name=name, period_spec="2025-04", limit=None, full_inventory=False,
                sink=RecordingSink(), index=catalog, coverage=coverage, open_source=opener,
                password_provider=lambda: "unused", stream=io.StringIO(),
            )
        report = organize_staged(
            config, account_name="primary", sink=RecordingSink(), catalog=catalog, coverage=coverage, stream=io.StringIO()
        )
        assert report is not None and report.exit_code is ExitCode.OK and report.failed_steps == ()
        assert catalog.placement_totals("primary").placed == 1
        assert catalog.placement_totals("secondary").placed == 0, "another person's waiting files are left for their own pass"
        assert list(catalog.runs_for(SYNC_ACCOUNT, RUN_KIND_SYNC)) == [], "no sync row, so the status and dashboard are untouched"
        assert not list(config.audit_log_dir.glob(f"{LOG_PREFIX}*")), "no sync log is written or rotated"
        assert organize_staged(
            config, account_name="nobody", sink=RecordingSink(), catalog=catalog, coverage=coverage, stream=io.StringIO()
        ) is None


def _window(text: str, step: str = "download primary") -> str:
    line = next(line for line in text.splitlines() if line.startswith(f"{step}: would download"))
    return line.split("would download ")[1].split(";")[0]


def _expected_window(config, *, anchor: datetime | None) -> str:
    """`period since-last-sync: [first of the month before the anchor's month, first of next month)` in the period zone."""
    zone = ZoneInfo(config.period.timezone)
    today = datetime.now(zone).date()
    base = (anchor.astimezone(zone).date() if anchor is not None else today).replace(day=1)
    start = (base - timedelta(days=1)).replace(day=1)
    end = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    return f"period since-last-sync: [{start.isoformat()}T00:00:00"


def test_the_first_scheduled_run_with_no_anchor_covers_last_month_and_this_month(config, tmp_path: Path) -> None:
    standing = replace(config, period=replace(config.period, default="since-last-sync"))
    _, _, text, _ = sync(standing, Opener({}), dry_run=True)
    assert _window(text).startswith(_expected_window(standing, anchor=None))
    zone = ZoneInfo(standing.period.timezone)
    today = datetime.now(zone).date()
    end = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    assert f", {end.isoformat()}T00:00:00" in _window(text), "the window runs through this month, not just last month"


def test_a_scheduled_run_reaches_back_to_the_last_complete_one_and_failed_nights_do_not_move_it(config, tmp_path: Path) -> None:
    standing = replace(config, period=replace(config.period, default="since-last-sync"))
    recs_a, pay_a = records("A", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    good = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])})
    bad = Opener({"primary": mfa_challenge(), "secondary": FakeSource([])})
    zone = ZoneInfo(standing.period.timezone)

    sync(standing, good)  # a scheduled run that completes
    with Catalog(standing.catalog_path) as catalog:
        done = catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC)
        assert done.status == RUN_COMPLETE
        # Pretend it ran five months ago, then three nights of trouble followed.
        long_ago = datetime.now(UTC) - timedelta(days=150)
        catalog.conn.execute("UPDATE runs SET started_at = ?, finished_at = ? WHERE id = ?", (long_ago.isoformat(), long_ago.isoformat(), done.id))
    for _ in range(3):
        report, *_ = sync(standing, bad)
        assert report.status == RUN_NEEDS_SIGN_IN
    _, _, text, _ = sync(standing, good, dry_run=True)
    # The anchor is still the old complete run: the three failed nights left no gap behind them.
    assert _window(text).startswith(_expected_window(standing, anchor=long_ago))
    assert datetime.fromisoformat(_window(text).split("[")[1].split(",")[0]).date() < datetime.now(zone).date() - timedelta(days=150)


def test_nightly_checks_that_never_succeed_keep_reaching_back_to_the_first_attempt(config, tmp_path: Path) -> None:
    standing = replace(config, period=replace(config.period, default="since-last-sync"))
    bad = Opener({"primary": mfa_challenge(), "secondary": FakeSource([])})
    config.local_sources[0].path.mkdir(parents=True, exist_ok=True)
    sync(standing, bad)
    first_attempt = datetime.now(UTC) - timedelta(days=75)
    with Catalog(standing.catalog_path) as catalog:
        row = catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC)
        assert row.status == RUN_NEEDS_SIGN_IN
        catalog.conn.execute("UPDATE runs SET started_at = ? WHERE id = ?", (first_attempt.isoformat(), row.id))
    for _ in range(2):
        sync(standing, bad)  # later failures do not become the anchor
    _, _, text, _ = sync(standing, bad, dry_run=True)
    assert _window(text).startswith(_expected_window(standing, anchor=first_attempt))


def test_a_list_that_proves_itself_complete_ends_a_run_of_partial_syncs_and_the_window_reaches_back_over_them(config, tmp_path: Path) -> None:
    """The owner's account: iCloud's readiness check fails every night, so every sync said "partial" and the window never moved."""
    from photoflow.cli import last_sync_moment
    from photoflow.outcome import is_partial, plain_line

    standing = replace(config, period=replace(config.period, default="since-last-sync"))
    recs_a, pay_a = records("A", 2)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    zone = ZoneInfo(standing.period.timezone)

    def opener(server_count):
        return Opener({
            "primary": FakeSource(recs_a, payloads=pay_a, partial_listing=True, server_count=server_count),
            "secondary": FakeSource([]),
        })

    # A sync that completed five months ago, then three nights of a short list: incomplete, so the anchor stays put.
    sync(standing, Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource([])}))
    long_ago = datetime.now(UTC) - timedelta(days=150)
    with Catalog(standing.catalog_path) as catalog:
        done = catalog.last_run(SYNC_ACCOUNT, RUN_KIND_SYNC)
        catalog.conn.execute("UPDATE runs SET started_at = ?, finished_at = ? WHERE id = ?", (long_ago.isoformat(), long_ago.isoformat(), done.id))
    for _ in range(3):
        report, *_ = sync(standing, opener(5))
        assert report.status == RUN_INCOMPLETE
        assert any(is_partial(step.message) for step in report.steps)
    with Catalog(standing.catalog_path) as catalog:
        assert last_sync_moment(catalog, standing.period.timezone) == long_ago.astimezone(zone)

    # The first sync whose list proves itself complete picks the window up where the last good sync left off.
    _, _, text, _ = sync(standing, opener(2), dry_run=True)
    assert _window(text).startswith(_expected_window(standing, anchor=long_ago))
    report, *_ = sync(standing, opener(2))
    assert report.status == RUN_COMPLETE and not report.failed_steps
    assert not any(is_partial(step.message) for step in report.steps)
    steps = [step.as_dict() for step in report.steps]
    assert plain_line(steps) == "Your photos are up to date."
    with Catalog(standing.catalog_path) as catalog:
        moved = last_sync_moment(catalog, standing.period.timezone)
        assert moved is not None and moved > long_ago.astimezone(zone) + timedelta(days=100)
    # And the one after it counts from that sync, as for any completed check.
    _, _, text, _ = sync(standing, opener(2), dry_run=True)
    assert _window(text).startswith(_expected_window(standing, anchor=moved))


# ----------------------------------------------------------------------
# Through main, and status
# ----------------------------------------------------------------------


def test_sync_and_status_through_main(config, tmp_path: Path, monkeypatch) -> None:
    from photoflow import cli as cli_module
    from photoflow.icloud.adapter import ICloudAdapter

    recs_a, pay_a = records("A", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})
    opener = Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": mfa_challenge()})
    real_authenticate = ICloudAdapter.authenticate

    def fake_authenticate(self, **kwargs):
        kwargs["open_source"] = opener
        return real_authenticate(self, **kwargs)

    monkeypatch.setattr(ICloudAdapter, "authenticate", fake_authenticate)
    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr(cli_module, "run_sync", lambda *a, **k: _with_toasts(cli_module, toasts, *a, **k))
    monkeypatch.setattr(cli_module, "next_run_time", lambda: "10/25/2026 2:00:00 AM")

    stream = io.StringIO()
    code = main(["--config", str(tmp_path / "config.toml"), "sync"], stream=stream)
    assert code == 2, stream.getvalue()
    assert toasts == [sign_in_toast("secondary")]
    records_ = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in records_ if r["event"].startswith("sync.")][0] == "sync.started"
    assert [r for r in records_ if r["event"] == "sync.finished"][-1]["failed_steps"] == ["download secondary"]
    assert any(r["event"] == "sync.step" and r["outcome"] == OUTCOME_NEEDS_SIGN_IN for r in records_)

    stream = io.StringIO()
    assert main(["--config", str(tmp_path / "config.toml"), "status"], stream=stream) == 0
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("primary: last successful run ")
    assert any(line.startswith("secondary: last run ") and line.endswith(": needs_sign_in") for line in lines)
    assert any(line.startswith("exports: last successful import ") for line in lines)
    sync_line = next(line for line in lines if line.startswith("sync: last sync "))
    assert ": needs_sign_in (8 step(s) finished); failing steps: download secondary; log " in sync_line
    assert sync_line.endswith(".log")
    assert "CDT" in sync_line or "CST" in sync_line
    assert lines[-1] == "sync: next scheduled run 10/25/2026 2:00:00 AM"

    # With --account the output is the one source, as before, and no sync lines.
    stream = io.StringIO()
    assert main(["--config", str(tmp_path / "config.toml"), "status", "--account", "exports"], stream=stream) == 0
    assert all(line.startswith("exports:") for line in stream.getvalue().splitlines())

    # A dry run through main exits 0 and names the steps.
    stream = io.StringIO()
    assert main(["--config", str(tmp_path / "config.toml"), "sync", "--dry-run"], stream=stream) == 0
    assert "download secondary: would download period 2025-04: " in stream.getvalue()


def _with_toasts(cli_module, toasts, *args, **kwargs):
    from photoflow import sync as sync_module

    def record(title, body):
        toasts.append((title, body))
        return True

    kwargs["notify"] = record
    return sync_module.run_sync(*args, **kwargs)


def test_status_before_any_sync_says_so(config) -> None:
    stream = io.StringIO()
    with Catalog(config.catalog_path) as catalog:
        run_status(config, account_name=None, index=catalog, stream=stream, next_run=lambda: None)
    lines = stream.getvalue().splitlines()
    assert lines[0] == "primary: no successful run recorded"
    assert "secondary: no successful run recorded" in lines
    assert "exports: no successful import recorded" in lines
    assert lines[-2] == "sync: never run"
    assert lines[-1] == "sync: no scheduled task found here (photoflow schedule install)"


def test_status_shows_a_sync_that_never_finished(config) -> None:
    with Catalog(config.catalog_path) as catalog:
        catalog.start_run(account=SYNC_ACCOUNT, period="2025-04", kind=RUN_KIND_SYNC)
        stream = io.StringIO()
        run_status(config, account_name=None, index=catalog, stream=stream, next_run=lambda: None)
    assert any(
        line.startswith("sync: last sync ") and line.endswith("did not finish (interrupted, or still running)")
        for line in stream.getvalue().splitlines()
    )


def test_run_sync_command_refuses_a_non_catalog_index(config) -> None:
    from photoflow.cli import ConfigError

    with pytest.raises(ConfigError):
        run_sync_command(
            config, dry_run=True, sink=RecordingSink(), index=object(), coverage=None, stream=io.StringIO()
        )


# ----------------------------------------------------------------------
# The windowed exe's output copy
# ----------------------------------------------------------------------


def test_output_writes_a_copy_of_everything_the_command_printed(config, tmp_path: Path) -> None:
    copy = tmp_path / "out" / "status.txt"
    stream = io.StringIO()
    code = main(["--output", str(copy), "--config", str(tmp_path / "config.toml"), "status"], stream=stream)
    assert code == 0
    assert copy.read_text(encoding="utf-8") == stream.getvalue()
    assert "sync: never run" in copy.read_text(encoding="utf-8")
    # Replaced on the next run, not appended to.
    stream = io.StringIO()
    main(["--output", str(copy), "--config", str(tmp_path / "config.toml"), "sync", "--dry-run"], stream=stream)
    text = copy.read_text(encoding="utf-8")
    assert text == stream.getvalue() and "sync: never run" not in text and "dry run" in text


def test_the_frozen_build_writes_the_copy_into_the_log_folder(config, tmp_path: Path, monkeypatch) -> None:
    from photoflow import cli as cli_module

    monkeypatch.setattr(cli_module, "is_frozen", lambda: True)
    stream = io.StringIO()
    assert main(["--config", str(tmp_path / "config.toml"), "schedule", "show"], stream=stream) == 0
    copy = config.audit_log_dir / cli_module.OUTPUT_FILE_NAME
    assert copy.read_text(encoding="utf-8") == stream.getvalue()
    assert "task would be 'PhotoFlow sync'" in copy.read_text(encoding="utf-8")
    # An explicit --output wins over the default.
    explicit = tmp_path / "explicit.txt"
    stream = io.StringIO()
    assert main(["--output", str(explicit), "--config", str(tmp_path / "config.toml"), "status"], stream=stream) == 0
    assert explicit.read_text(encoding="utf-8") == stream.getvalue()


def test_an_unfrozen_run_writes_no_copy_unless_asked(config, tmp_path: Path) -> None:
    from photoflow import cli as cli_module

    main(["--config", str(tmp_path / "config.toml"), "status"], stream=io.StringIO())
    assert not (config.audit_log_dir / cli_module.OUTPUT_FILE_NAME).exists()


def test_an_output_copy_that_cannot_be_opened_is_reported_and_the_command_still_runs(config, tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, not a folder", encoding="utf-8")
    stream = io.StringIO()
    code = main(["--output", str(blocked / "x.txt"), "--config", str(tmp_path / "config.toml"), "status"], stream=stream)
    assert code == 0
    assert "could not write the output copy" in stream.getvalue()
    assert "sync: never run" in stream.getvalue()


def test_an_expired_session_with_no_password_is_needs_sign_in_too(config, tmp_path: Path) -> None:
    no_password = type("NoStoredPasswordAvailable", (Exception,), {})("stale token, no password")
    opener = Opener({"primary": no_password, "secondary": FakeSource([])})
    config.local_sources[0].path.mkdir(parents=True, exist_ok=True)
    report, _, _, toasts = sync(config, opener)
    by = {(s.step, s.source): s for s in report.steps}
    assert by[(STEP_DOWNLOAD, "primary")].outcome == OUTCOME_NEEDS_SIGN_IN
    assert toasts == [sign_in_toast("primary")]
    with Catalog(config.catalog_path) as catalog:
        assert catalog.last_run("primary").status == RUN_NEEDS_SIGN_IN


def test_a_rejected_password_is_needs_sign_in_with_the_sign_in_toast(config, tmp_path: Path) -> None:
    rejected = type("PyiCloudFailedLoginException", (Exception,), {})("nope")
    opener = Opener({"primary": rejected, "secondary": FakeSource([])})
    config.local_sources[0].path.mkdir(parents=True, exist_ok=True)
    report, _, _, toasts = sync(config, opener)
    by = {(s.step, s.source): s for s in report.steps}
    assert by[(STEP_DOWNLOAD, "primary")].outcome == OUTCOME_NEEDS_SIGN_IN
    assert by[(STEP_DOWNLOAD, "primary")].exit_code == 2
    assert toasts == [sign_in_toast("primary")]
    with Catalog(config.catalog_path) as catalog:
        assert catalog.last_run("primary").status == RUN_NEEDS_SIGN_IN


def test_the_frozen_build_writes_the_copy_through_the_delegate_too(config, tmp_path: Path, monkeypatch) -> None:
    """The reviewer's scenario: the windowed exe routes every command through the delegate,
    which redirects stdout to a discarding stream before `cli.main` runs. The copy must
    still be written, so the owner can read `status` from the only build he gets."""
    from photoflow import cli as cli_module
    from photoflow.gui import delegate

    monkeypatch.setattr(cli_module, "is_frozen", lambda: True)
    monkeypatch.chdir(tmp_path)
    notices: list[str] = []
    code = delegate.run(["--config", str(tmp_path / "config.toml"), "status"], notify=lambda t, b: notices.append(t) or True)
    assert code == 0 and notices == []
    copy = (config.audit_log_dir / cli_module.OUTPUT_FILE_NAME).read_text(encoding="utf-8")
    assert "sync: never run" in copy and "primary: no successful run recorded" in copy
    code = delegate.run(["--config", str(tmp_path / "config.toml"), "sync", "--dry-run"], notify=lambda t, b: True)
    assert code == 0
    assert (config.audit_log_dir / cli_module.OUTPUT_FILE_NAME).read_text(encoding="utf-8").startswith(f"photoflow sync {__version__} dry run")


# ----------------------------------------------------------------------
# Slice 18: the faces steps, only with AI on and a faces provider chosen
# ----------------------------------------------------------------------


def test_a_check_has_no_ai_step_even_with_ai_on_and_a_faces_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """the documented contract: faces and the search index left the check with the other passes. AI on changes nothing in it."""
    from photoflow import faces, semantic
    from photoflow.faces import ensure_local_profile

    recs_a, pay_a = records("A", 1)
    recs_b, pay_b = records("B", 1)
    build_source(tmp_path, {"mine.jpg": photo(b"mine")})

    def never(*_a, **_k):
        raise AssertionError("a check must not start a face or index pass")

    monkeypatch.setattr(faces, "run_faces", never)
    monkeypatch.setattr(semantic, "run_index", never)
    monkeypatch.setattr(semantic, "index_batch", never)

    path = write_config(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + "\n[ai]\nenabled = true\n", encoding="utf-8")
    config = load_config(path)
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
    report, sink, text, _ = sync(config, Opener({"primary": FakeSource(recs_a, payloads=pay_a), "secondary": FakeSource(recs_b, payloads=pay_b)}))

    assert len(report.steps) == 9 and report.exit_code is ExitCode.OK
    assert {s.step for s in report.steps} == set(STEPS)
    assert "sync complete: 9 step(s) finished" in text
    assert sink.of("ai.authorize") == [] and sink.of("faces.item") == [] and sink.of("index.item") == []
    report, _, text, _ = sync(config, Opener({}), dry_run=True)
    assert {s.step for s in report.steps} == set(STEPS) and "faces primary" not in text and "index primary" not in text


def test_stop_download_closes_sync_and_download_without_claiming_coverage(config, tmp_path):
    from dataclasses import replace
    # Pin the legacy stop boundary. Parallel mid-transfer cancellation has
    # separate conservation and response-closure coverage.
    config = replace(config, download_workers=1)
    from threading import Event
    from photoflow.stop import stopping_with
    flag = Event()
    recs, payloads = records("A", 3)
    class CountedSource(FakeSource):
        traversed = 0
        def iter_records(self):
            for record in super().iter_records():
                self.traversed += 1
                yield record
    source = CountedSource(recs, payloads=payloads)
    opener = Opener({"primary": source, "secondary": FakeSource([])})
    class StopSink(RecordingSink):
        def emit(self, event, fields):
            super().emit(event, fields)
            if event == "asset.downloaded":
                flag.set()
    sink = StopSink()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    with Catalog(config.catalog_path) as catalog, stopping_with(flag):
        report = run_sync(config, dry_run=False, sink=sink, catalog=catalog,
                          coverage=CoverageRecord(config.audit_log_dir / "coverage.json"),
                          stream=io.StringIO(), open_source=opener, notify=lambda *_: True)
        assert report.stopped
        assert source.traversed == 1
        assert report.status == "stopped"
        assert catalog.run(report.run_id).status == "stopped"
        assert catalog.last_run("primary").status == "stopped"
        copies = catalog.copies_for_account("primary")
        assert len(copies) == 1
        from photoflow.catalog import calculate_hash
        assert calculate_hash(Path(copies[0].path)) == copies[0].sha256
        assert sink.of("sync.finished")[0]["status"] == "stopped"
        assert all(step.outcome == "skipped" for step in report.steps[1:])
        assert not catalog.last_run("primary").counts["walk_complete"]


def test_a_stop_inside_a_later_step_ends_that_step_and_skips_the_rest_of_the_check(config):
    """A stop asked for while photos are being dated ends that step at its next file and skips what follows."""
    from threading import Event

    from photoflow.stop import stopping_with

    flag = Event()
    recs, payloads = records("A", 3)
    opener = Opener({"primary": FakeSource(recs, payloads=payloads), "secondary": FakeSource([])})

    class StopSink(RecordingSink):
        def emit(self, event, fields):
            super().emit(event, fields)
            if event == "dates.started":
                flag.set()

    sink = StopSink()
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    for local in config.local_sources:
        local.path.mkdir(parents=True, exist_ok=True)
    with Catalog(config.catalog_path) as catalog, stopping_with(flag):
        report = run_sync(config, dry_run=False, sink=sink, catalog=catalog,
                          coverage=CoverageRecord(config.audit_log_dir / "coverage.json"),
                          stream=io.StringIO(), open_source=opener, notify=lambda *_: True)
        assert report.stopped and report.status == "stopped", [(s.step, s.source, s.outcome, s.message) for s in report.steps]
        by_step = [(step.step, step.source, step.outcome) for step in report.steps]
        assert ("dates", "primary", "stopped") in by_step
        assert all(outcome == "skipped" for step, _source, outcome in by_step[by_step.index(("dates", "primary", "stopped")) + 1 :])
        assert catalog.last_run("primary", "dates").status == "stopped"
        assert len(catalog.copies_for_account("primary")) == 3, "what was downloaded is whole and waits for the next check"


def test_a_stop_never_hides_a_failed_step_and_never_stamps_a_finished_sync():
    from photoflow.exit_codes import ExitCode
    from photoflow.sync import OUTCOME_FAILED, SyncReport, StepResult

    failed = SyncReport(stopped=True)
    failed.steps = [
        StepResult("primary", "download", OUTCOME_FAILED, exit_code=2),
        StepResult("primary", "place", OUTCOME_SKIPPED, message="Stopped by request"),
    ]
    assert failed.status == "incomplete"
    assert int(failed.exit_code) == 2

    stopped_only = SyncReport(stopped=True)
    stopped_only.steps = [StepResult("primary", "download", "stopped", exit_code=3)]
    assert stopped_only.status == "stopped"
    assert stopped_only.exit_code == ExitCode.INCOMPLETE

    finished = SyncReport()
    finished.steps = [StepResult("primary", "download", OUTCOME_OK)]
    assert finished.status == "complete"
