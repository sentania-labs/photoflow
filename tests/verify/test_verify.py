"""`photoflow verify`: synthetic tampering against a real staging tree in tmp.

Every test stages files for real through `run_download` with the offline
fake and the SQLite catalog, then damages the tree the way a sync client, a
disk, or a person would: delete a file, flip a byte, truncate, drop a stray
file in, replace a file with a folder. The verify is then run against that
tree, with and without `--repair`, and the audit lines, the counts, the run
row and the bytes on disk are all asserted.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from photoflow.catalog import Catalog, calculate_hash
from photoflow.cli import load_config, run_download, run_status, run_verify_command
from photoflow.coverage import CoverageRecord
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.fake import FakeSource, make_record_pair
from photoflow.verify import QUARANTINE_DIR, VERIFY_SCOPE, run_verify

CONFIG_TEMPLATE = """
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/logs"

[period]
timezone = "America/Chicago"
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

    def items(self, verify_class: str) -> list[dict[str, object]]:
        return [f for f in self.of("verify.item") if f["class"] == verify_class]


@pytest.fixture
def config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(root=tmp_path.as_posix()), encoding="utf-8")
    return load_config(path)


@pytest.fixture
def catalog(config):
    with Catalog(config.catalog_path) as catalog:
        yield catalog


def in_april(day: int = 12) -> datetime:
    return datetime(2025, 4, day, 12, tzinfo=UTC)


def records(*asset_ids: str, live: bool = False):
    return [
        make_record_pair(
            a,
            asset_date=in_april(),
            url=f"https://example.invalid/{a}",
            byte_size=len(a) + 6,
            with_video_complement=live,
            complement_url=f"https://example.invalid/{a}.mov",
            complement_size=4,
        )
        for a in asset_ids
    ]


def payloads(*asset_ids: str, live: bool = False) -> dict[str, bytes]:
    out = {f"https://example.invalid/{a}": f"bytes-{a}".encode() for a in asset_ids}
    if live:
        out.update({f"https://example.invalid/{a}.mov": b"mov!" for a in asset_ids})
    return out


def stage(config, catalog, sink, *asset_ids: str, account: str = "primary", live: bool = False):
    """Import the assets for real: files on disk, rows and inventory in the catalog."""
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    report = run_download(
        config,
        account_name=account,
        period_spec="2025-04",
        limit=None,
        full_inventory=False,
        sink=sink,
        index=catalog,
        coverage=CoverageRecord(config.audit_log_dir / f"coverage-{account}.json"),
        open_source=lambda **_: FakeSource(
            records(*asset_ids, live=live), payloads=payloads(*asset_ids, live=live)
        ),
        password_provider=lambda: "unused",
        stream=io.StringIO(),
    )
    assert report.status is RunStatus.OK, report
    return config.staging_root / account


def verify(config, catalog, sink, *, repair: bool = False, account: str = "primary", source=None, opener=None):
    stream = io.StringIO()
    report = run_verify(
        config,
        account_name=account,
        repair=repair,
        sink=sink,
        catalog=catalog,
        open_source=opener if opener is not None else (lambda **_: source),
        password_provider=lambda: "unused",
        stream=stream,
    )
    return report, stream.getvalue()


def staged(staging_dir: Path, asset_id: str) -> Path:
    return staging_dir / f"IMG_0001-{asset_id}.HEIC"


# ----------------------------------------------------------------------
# Classification without --repair: nothing on disk changes
# ----------------------------------------------------------------------


def test_a_clean_tree_verifies_ok_and_records_a_complete_verify_run(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B", "C")
    before = sorted((p.name, p.read_bytes()) for p in staging_dir.iterdir())

    report, text = verify(config, catalog, sink)

    assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
    assert (report.checked, report.ok, report.missing, report.modified, report.unrecorded) == (3, 3, 0, 0, 0)
    items = sink.of("verify.item")
    assert len(items) == 3
    assert all(f["class"] == "ok" and f["reason"] == "hash_match" for f in items)
    assert all(f["actual_sha256"] == f["recorded_sha256"] for f in items)
    assert {f["asset_id"] for f in items} == {"A", "B", "C"}
    assert sorted((p.name, p.read_bytes()) for p in staging_dir.iterdir()) == before
    assert "primary: verify ok (checked 3, ok 3, missing 0, modified 0, unrecorded 0" in text

    run = catalog.last_run("primary", "verify")
    assert run is not None
    assert (run.kind, run.status, run.finished, run.period) == ("verify", "complete", True, VERIFY_SCOPE)
    assert run.counts["ok"] == 3 and run.counts["repair"] is False
    # The import stays the last successful import; the verify does not replace it.
    assert catalog.last_successful_run("primary").kind == "download"
    finished = sink.of("verify.finished")[0]
    assert (finished["status"], finished["exit_code"], finished["checked"]) == ("ok", 0, 3)


def test_stopping_mid_walk_returns_after_the_current_file_records_nothing_and_a_rerun_checks_everything_once(config, catalog) -> None:
    from stop_helpers import StopAfter

    from photoflow.catalog import RUN_STOPPED, run_was_interrupted

    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B", "C", "D", "E")
    before = sorted((p.name, p.read_bytes()) for p in staging_dir.iterdir())

    stopper = StopAfter(RecordingSink(), "verify.item", 2)
    with stopper.running():
        report = run_verify(
            config, account_name="primary", repair=False, sink=stopper, catalog=catalog,
            open_source=lambda **_: None, password_provider=lambda: "unused", stream=io.StringIO(),
        )
    assert report.status is RunStatus.STOPPED and report.checked == 2
    assert len(stopper.of("verify.item")) == 2, "it returned after the file it was on"
    run = catalog.last_run("primary", "verify")
    assert run.finished and run.status == RUN_STOPPED
    assert run_was_interrupted(run.counts), "a verify cut short is not a result: the Dashboard reads the last finished one"
    assert catalog.last_finished_run("primary", "verify") is None
    assert catalog.verify_result_for(catalog.copies_for_source("primary", "A")[0].id) is None, "a walk cut short records nothing"
    assert sorted((p.name, p.read_bytes()) for p in staging_dir.iterdir()) == before, "read-only: nothing on disk changed"

    again, _ = verify(config, catalog, sink)
    assert again.status is RunStatus.OK and (again.checked, again.ok) == (5, 5)
    assert catalog.last_run("primary", "verify").status == "complete"
    assert catalog.verify_result_for(catalog.copies_for_source("primary", "A")[0].id).verify_class == "ok"
    assert catalog.last_finished_run("primary", "verify").status == "complete"


def test_a_deleted_file_is_missing_and_nothing_is_changed_without_repair(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    staged(staging_dir, "A").unlink()
    sign_ins = len(sink.of("auth.ok"))

    report, text = verify(config, catalog, sink)

    assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
    assert (report.ok, report.missing, report.modified, report.repaired) == (1, 1, 0, 0)
    [missing] = sink.items("missing")
    assert missing["reason"] == "file_missing" and missing["asset_id"] == "A"
    assert "actual_sha256" not in missing
    assert not staged(staging_dir, "A").exists()
    assert staged(staging_dir, "B").read_bytes() == b"bytes-B"
    assert "photoflow verify --account primary --repair" in text
    assert catalog.last_run("primary", "verify").status == "incomplete"
    assert len(sink.of("auth.ok")) == sign_ins  # talked to nobody
    # Slice 10: the walk's word per row is in the catalog, made from the row's bytes.
    [gone] = catalog.copies_for_source("primary", "A")
    [kept] = catalog.copies_for_source("primary", "B")
    assert (catalog.verify_result_for(gone.id).verify_class, catalog.verify_result_for(gone.id).reason) == ("missing", "file_missing")
    assert catalog.verify_result_for(kept.id).verify_class == "ok"
    assert catalog.verify_result_for(gone.id).sha256 == gone.sha256
    assert [row.verify_class for row in catalog.browser_rows() if row.file_id == gone.id] == ["missing"]


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda p: p.write_bytes(bytes([p.read_bytes()[0] ^ 0xFF]) + p.read_bytes()[1:]), id="flip-a-byte"),
        pytest.param(lambda p: p.write_bytes(p.read_bytes()[:-2]), id="truncate"),
        pytest.param(lambda p: p.write_bytes(p.read_bytes() + b"\x00"), id="append"),
    ],
)
def test_changed_bytes_are_modified_with_hash_mismatch_and_left_in_place(config, catalog, tamper) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    target = staged(staging_dir, "A")
    tamper(target)
    tampered = target.read_bytes()
    assert tampered != b"bytes-A"

    report, _ = verify(config, catalog, sink)

    assert report.status is RunStatus.INCOMPLETE
    assert (report.ok, report.missing, report.modified) == (1, 0, 1)
    [modified] = sink.items("modified")
    assert modified["reason"] == "hash_mismatch"
    assert modified["actual_sha256"] == calculate_hash(target) != modified["recorded_sha256"]
    assert target.read_bytes() == tampered
    assert not (config.staging_root / QUARANTINE_DIR).exists()


def test_a_folder_where_a_file_should_be_is_modified_and_unreadable(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    target = staged(staging_dir, "A")
    target.unlink()
    target.mkdir()

    report, _ = verify(config, catalog, sink)

    assert report.modified == 1
    [modified] = sink.items("modified")
    assert modified["reason"] == "file_unreadable"
    assert target.is_dir()


def test_a_stray_file_is_unrecorded_reported_only_and_does_not_fail_the_verify(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    stray = staging_dir / "IMG_9999.JPG"
    stray.write_bytes(b"who put this here")
    partial = staging_dir / "IMG_0002-X.HEIC.partial"
    partial.write_bytes(b"half")

    report, _ = verify(config, catalog, sink)

    assert report.status is RunStatus.OK
    assert (report.ok, report.unrecorded) == (1, 2)
    unrecorded = sink.items("unrecorded")
    assert {f["path"] for f in unrecorded} == {stray.as_posix(), partial.as_posix()}
    assert all(f["reason"] == "no_catalog_row" for f in unrecorded)
    assert stray.read_bytes() == b"who put this here" and partial.exists()
    # Reported only, with repair too.
    report, _ = verify(config, catalog, sink, repair=True, source=FakeSource([]))
    assert report.unrecorded == 2 and stray.exists() and partial.exists()
    assert catalog.last_run("primary", "verify").counts["unrecorded"] == 2


def test_a_file_recorded_for_another_account_is_not_called_unrecorded(config, catalog) -> None:
    # The unrecorded scan is against every row the catalog holds, not only
    # this account's: a path another account's row vouches for is recorded.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    moved = staging_dir / "from-secondary.HEIC"
    moved.write_bytes(b"theirs")
    catalog.record(
        sha256=calculate_hash(moved), path=moved.as_posix(), account="secondary", asset_id="S", byte_size=6
    )
    report, _ = verify(config, catalog, sink)
    assert (report.checked, report.unrecorded) == (1, 0)


# ----------------------------------------------------------------------
# --repair
# ----------------------------------------------------------------------


def test_repair_restores_a_missing_file_through_the_download_path(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    staged(staging_dir, "A").unlink()
    row_before = catalog.copies_for_source("primary", "A")[0]
    source = FakeSource(records("A", "B"), payloads=payloads("A", "B"))

    report, text = verify(config, catalog, sink, repair=True, source=source)

    assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
    assert (report.missing, report.repaired, report.quarantined, report.outstanding) == (1, 1, 0, 0)
    assert staged(staging_dir, "A").read_bytes() == b"bytes-A"
    # Same row, same identity, same hash: the download path restored it.
    [row_after] = catalog.copies_for_source("primary", "A")
    assert (row_after.path, row_after.sha256) == (row_before.path, row_before.sha256)
    assert sink.of("asset.downloaded")[-1]["restored"] is True
    [repaired] = sink.of("verify.repaired")
    assert (repaired["asset_id"], repaired["reason"], repaired["sha256"]) == ("A", "repaired", row_before.sha256)
    # Only the damaged asset was fetched; B was already recorded and skipped.
    assert source.fetched == ["https://example.invalid/A"]
    assert "repaired 1" in text
    run = catalog.last_run("primary", "verify")
    assert run.status == "complete" and run.counts["repair"] is True and run.counts["repaired"] == 1
    # Slice 10: the catalog's last word on each row follows the repair.
    result = catalog.verify_result_for(row_after.id)
    assert (result.verify_class, result.reason, result.run_id) == ("ok", "repaired", run.id)
    [other] = catalog.copies_for_source("primary", "B")
    assert catalog.verify_result_for(other.id).verify_class == "ok"


def test_repair_quarantines_a_modified_copy_under_its_own_name_before_restaging(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    target = staged(staging_dir, "A")
    target.write_bytes(b"bytes-A but wrong")
    source = FakeSource(records("A", "B"), payloads=payloads("A", "B"))

    report, _ = verify(config, catalog, sink, repair=True, source=source)

    assert report.status is RunStatus.OK
    assert (report.modified, report.quarantined, report.repaired) == (1, 1, 1)
    quarantined = config.staging_root / QUARANTINE_DIR / "primary" / target.name
    assert quarantined.read_bytes() == b"bytes-A but wrong"
    assert target.read_bytes() == b"bytes-A"
    [event] = sink.of("verify.quarantined")
    assert (event["path"], event["quarantine_path"], event["reason"]) == (
        target.as_posix(),
        quarantined.as_posix(),
        "quarantined",
    )
    # The quarantine folder is inside the staging root and outside the
    # account folder, so it is not reported as unrecorded.
    assert quarantined.is_relative_to(config.staging_root)
    assert report.unrecorded == 0
    # A second verify, no repair: everything ok, quarantine untouched.
    again, _ = verify(config, catalog, sink)
    assert (again.ok, again.modified, again.unrecorded) == (2, 0, 0)
    assert quarantined.read_bytes() == b"bytes-A but wrong"


def test_a_second_quarantine_of_the_same_name_never_overwrites_the_first(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    target = staged(staging_dir, "A")
    for damage in (b"first damage", b"second damage"):
        target.write_bytes(damage)
        report, _ = verify(
            config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A"))
        )
        assert report.repaired == 1 and target.read_bytes() == b"bytes-A"
    folder = config.staging_root / QUARANTINE_DIR / "primary"
    assert sorted(p.read_bytes() for p in folder.iterdir()) == [b"first damage", b"second damage"]
    assert {p.name for p in folder.iterdir()} == {target.name, f"{target.stem}-2{target.suffix}"}


def test_repair_updates_the_row_when_icloud_now_serves_different_bytes(config, catalog) -> None:
    # The local copy was tampered with, and the source has also changed since
    # it was staged. The tampered copy goes to quarantine, the fresh bytes
    # are staged, and the row's hash follows the file it now describes.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    target = staged(staging_dir, "A")
    target.write_bytes(b"tampered")
    old_sha = catalog.copies_for_source("primary", "A")[0].sha256
    fresh = {"https://example.invalid/A": b"bytes-A"[:-1] + b"Z"}
    rec = make_record_pair("A", asset_date=in_april(), url="https://example.invalid/A", byte_size=7)

    report, _ = verify(config, catalog, sink, repair=True, source=FakeSource([rec], payloads=fresh))

    assert report.repaired == 1 and report.outstanding == 0
    [row] = catalog.copies_for_source("primary", "A")
    assert row.sha256 == calculate_hash(target) != old_sha
    assert target.read_bytes() == b"bytes-Z"
    assert (config.staging_root / QUARANTINE_DIR / "primary" / target.name).read_bytes() == b"tampered"


def test_repair_restores_a_missing_live_photo_video_half_beside_its_still(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "L", live=True)
    mov = staging_dir / "IMG_0001-L.MOV"
    assert mov.read_bytes() == b"mov!"
    mov.unlink()
    source = FakeSource(records("L", live=True), payloads=payloads("L", live=True))

    report, _ = verify(config, catalog, sink, repair=True, source=source)

    assert (report.checked, report.missing, report.repaired, report.outstanding) == (2, 1, 1, 0)
    assert mov.read_bytes() == b"mov!"
    [repaired] = sink.of("verify.repaired")
    assert (repaired["role"], repaired["path"]) == ("complement", mov.as_posix())
    # The still was present and intact: skipped by the download path, not re-fetched.
    assert source.fetched == ["https://example.invalid/L.mov"]


def test_a_damaged_row_whose_asset_is_not_in_the_inventory_is_reported_without_a_sign_in(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    # A row from an older version of the tool, for an asset no walk has seen.
    ghost = staging_dir / "IMG_0007-GHOST.HEIC"
    catalog.record(sha256="0" * 64, path=ghost.as_posix(), account="primary", asset_id="GHOST", byte_size=1)
    calls: list[object] = []

    def opener(**kwargs):
        calls.append(kwargs)
        return FakeSource([])

    report, text = verify(config, catalog, sink, repair=True, opener=opener)

    assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
    assert (report.missing, report.unrepairable, report.repaired, report.outstanding) == (1, 1, 0, 1)
    [skipped] = sink.of("verify.repair_skipped")
    assert (skipped["asset_id"], skipped["reason"]) == ("GHOST", "source_not_in_inventory")
    assert calls == []  # nothing repairable, so iCloud was never contacted
    assert "1 with no source to re-stage from" in text
    assert catalog.last_run("primary", "verify").status == "incomplete"


def test_an_asset_the_repair_walk_never_shows_is_not_observed(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    staged(staging_dir, "A").unlink()
    # The inventory lists A, but today's walk shows only B.
    report, _ = verify(
        config, catalog, sink, repair=True, source=FakeSource(records("B"), payloads=payloads("B"))
    )
    assert (report.missing, report.unrepairable, report.outstanding) == (1, 1, 1)
    [skipped] = sink.of("verify.repair_skipped")
    assert (skipped["asset_id"], skipped["reason"]) == ("A", "source_not_observed")
    assert not staged(staging_dir, "A").exists()


def test_an_asset_gone_from_a_complete_walk_is_not_repairable(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    # A later complete import no longer shows A, so A is marked gone.
    stage(config, catalog, sink, "B")
    staged(staging_dir, "A").unlink()
    report, _ = verify(config, catalog, sink, repair=True, opener=lambda **_: pytest.fail("no sign-in"))
    assert (report.missing, report.unrepairable) == (1, 1)
    assert sink.of("verify.repair_skipped")[0]["reason"] == "source_not_in_inventory"


def test_a_repair_that_cannot_sign_in_changes_nothing_and_exits_two(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    target = staged(staging_dir, "A")
    target.write_bytes(b"tampered")
    staged(staging_dir, "B").unlink()

    def refuse(**_: object):
        raise type("PyiCloudFailedLoginException", (Exception,), {})("nope")

    report, text = verify(config, catalog, sink, repair=True, opener=refuse)

    assert report.status is RunStatus.AUTH_REQUIRED and report.exit_code is ExitCode.AUTH_REQUIRED
    assert (report.modified, report.missing, report.repaired, report.quarantined) == (1, 1, 0, 0)
    # The modified copy was not moved aside: quarantine happens at repair time.
    assert target.read_bytes() == b"tampered"
    assert not (config.staging_root / QUARANTINE_DIR).exists()
    assert catalog.last_run("primary", "verify").status == "failed"
    assert "rejected the sign-in" in text


def test_a_provider_failure_mid_repair_keeps_what_landed_and_reports_incomplete(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    staged(staging_dir, "A").unlink()
    staged(staging_dir, "B").unlink()
    throttle = type("PyiCloudServiceUnavailableException", (Exception,), {})
    source = FakeSource(records("A", "B"), payloads=payloads("A", "B"), fail_after=1, failure=throttle("503"))

    report, text = verify(config, catalog, sink, repair=True, source=source)

    assert report.status is RunStatus.INCOMPLETE
    assert (report.missing, report.repaired, report.outstanding) == (2, 1, 1)
    assert staged(staging_dir, "A").read_bytes() == b"bytes-A"
    assert not staged(staging_dir, "B").exists()
    [incomplete] = sink.of("verify.repair_incomplete")
    assert (incomplete["reason"], incomplete["not_reached"]) == ("provider_throttled", 1)
    assert "throttled" in text
    # No per-row "not observed" claim: the walk did not finish, so it cannot say.
    assert sink.of("verify.repair_skipped") == []


def test_a_download_failure_during_repair_is_a_failed_repair_not_a_crash(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    staged(staging_dir, "A").unlink()
    source = FakeSource(records("A"), fetch_failure=ConnectionError("reset"))
    report, _ = verify(config, catalog, sink, repair=True, source=source)
    assert (report.missing, report.repaired, report.repair_failed, report.outstanding) == (1, 0, 1, 1)
    [failed] = sink.of("verify.repair_failed")
    assert (failed["asset_id"], failed["reason"]) == ("A", "provider_connection_error")
    assert report.status is RunStatus.INCOMPLETE


# ----------------------------------------------------------------------
# Interruption and rerun
# ----------------------------------------------------------------------


def test_an_interrupt_mid_walk_leaves_an_interrupted_run_and_a_rerun_starts_over(
    config, catalog, monkeypatch
) -> None:
    import photoflow.verify as verify_module

    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B", "C")
    staged(staging_dir, "C").unlink()
    real = verify_module.calculate_hash
    hashed: list[Path] = []

    def interrupt_on_second(path):
        hashed.append(Path(path))
        if len(hashed) == 2:
            raise KeyboardInterrupt
        return real(path)

    monkeypatch.setattr(verify_module, "calculate_hash", interrupt_on_second)
    with pytest.raises(KeyboardInterrupt):
        verify(config, catalog, sink)
    interrupted = catalog.last_run("primary", "verify")
    assert (interrupted.status, interrupted.finished, interrupted.counts) == (
        "incomplete",
        True,
        {"interrupted": True},
    )
    assert len(sink.of("verify.item")) == 1
    assert sink.of("verify.finished") == []

    monkeypatch.setattr(verify_module, "calculate_hash", real)
    report, _ = verify(config, catalog, sink)
    assert (report.checked, report.ok, report.missing) == (3, 2, 1)
    assert catalog.last_run("primary", "verify").id != interrupted.id
    assert [r.status for r in catalog.runs_for("primary", "verify")] == ["incomplete", "incomplete"]


def test_an_interrupt_mid_repair_does_not_repeat_the_repairs_already_made(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    staged(staging_dir, "A").unlink()
    staged(staging_dir, "B").write_bytes(b"tampered B")
    # The walk shows A (repaired), then Ctrl-C lands before B.
    source = FakeSource(records("A", "B"), payloads=payloads("A", "B"), fail_after=1, failure=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        verify(config, catalog, sink, repair=True, source=source)
    assert staged(staging_dir, "A").read_bytes() == b"bytes-A"
    assert staged(staging_dir, "B").read_bytes() == b"tampered B"
    assert catalog.last_run("primary", "verify").counts == {"interrupted": True}

    report, _ = verify(
        config, catalog, sink, repair=True, source=FakeSource(records("A", "B"), payloads=payloads("A", "B"))
    )
    # A verifies ok and is not touched again; only B is quarantined and re-staged.
    assert (report.ok, report.modified, report.missing, report.repaired, report.quarantined) == (1, 1, 0, 1, 1)
    assert [f["asset_id"] for f in sink.of("verify.repaired")] == ["A", "B"]
    assert len(list((config.staging_root / QUARANTINE_DIR / "primary").iterdir())) == 1
    clean, _ = verify(config, catalog, sink)
    assert (clean.ok, clean.outstanding) == (2, 0)


def test_a_crash_between_the_row_and_the_install_is_repaired_on_the_rerun(config, catalog, monkeypatch) -> None:
    # The download path writes the row before it installs the file. A crash
    # between the two leaves a row whose file is missing: exactly what the
    # next verify classifies as missing and repairs under the same identity.
    from photoflow.icloud import adapter as adapter_module

    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    staged(staging_dir, "A").unlink()
    real_replace = Path.replace

    def crash(self, target):
        raise KeyboardInterrupt

    monkeypatch.setattr(adapter_module.Path, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))
    monkeypatch.setattr(adapter_module.Path, "replace", real_replace)
    assert len(catalog.copies_for_source("primary", "A")) == 1
    report, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))
    assert (report.missing, report.repaired) == (1, 1)
    assert staged(staging_dir, "A").read_bytes() == b"bytes-A"
    assert len(catalog.copies_for_source("primary", "A")) == 1
    # The `.partial` the dead run left is not photoflow's to destroy, even
    # though photoflow wrote it: the rerun streamed through a free sibling
    # name, left it as found, and reported it as unrecorded for a person.
    stray = staged(staging_dir, "A").with_name("IMG_0001-A.HEIC.partial")
    assert sorted(staging_dir.iterdir()) == sorted([staged(staging_dir, "A"), stray])
    assert report.unrecorded == 1 and [f["path"] for f in sink.items("unrecorded")][-1] == stray.as_posix()


# ----------------------------------------------------------------------
# The command: every account, the exit code, the audit log, and status
# ----------------------------------------------------------------------


def test_verify_with_no_account_walks_every_account_and_returns_the_worst_code(config, catalog) -> None:
    sink = RecordingSink()
    stage(config, catalog, sink, "A")
    secondary = stage(config, catalog, sink, "S", account="secondary")
    staged(secondary, "S").unlink()
    stream = io.StringIO()
    from photoflow.cli import worst_exit_code

    reports = run_verify_command(
        config, account_name=None, repair=False, sink=sink, index=catalog, stream=stream
    )
    assert [r.status for r in reports] == [RunStatus.OK, RunStatus.INCOMPLETE]
    assert worst_exit_code(reports) is ExitCode.INCOMPLETE
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("primary: verify ok") and lines[1].startswith("secondary: verify incomplete")
    assert catalog.last_run("primary", "verify").status == "complete"
    assert catalog.last_run("secondary", "verify").status == "incomplete"


def test_the_verify_subcommand_writes_audit_lines_and_counts_through_main(config, tmp_path: Path) -> None:
    from photoflow.cli import main

    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        staging_dir = stage(config, catalog, sink, "A", "B", "C")
    staged(staging_dir, "B").unlink()
    staged(staging_dir, "C").write_bytes(b"not C")
    (staging_dir / "stray.bin").write_bytes(b"stray")
    stream = io.StringIO()

    code = main(["--log-level", "detailed", "--config", str(tmp_path / "config.toml"), "verify", "--account", "primary"], stream)

    assert code == 3
    text = stream.getvalue()
    assert "primary: verify incomplete (checked 3, ok 1, missing 1, modified 1, unrecorded 1" in text
    assert "photoflow verify --account primary --repair" in text
    log = [json.loads(line) for line in (config.audit_log_dir / "photoflow.jsonl").read_text().splitlines()]
    items = [r for r in log if r["event"] == "verify.item"]
    by_class = {r["class"]: r for r in items}
    assert set(by_class) == {"ok", "missing", "modified", "unrecorded"}
    assert by_class["ok"]["reason"] == "hash_match" and by_class["ok"]["asset_id"] == "A"
    assert by_class["missing"]["reason"] == "file_missing" and by_class["missing"]["asset_id"] == "B"
    assert by_class["modified"]["reason"] == "hash_mismatch" and by_class["modified"]["asset_id"] == "C"
    assert by_class["unrecorded"]["reason"] == "no_catalog_row"
    assert by_class["unrecorded"]["path"].endswith("/stray.bin")
    assert all("ts" in r and "run_id" in r for r in items)
    [finished] = [r for r in log if r["event"] == "verify.finished"]
    assert (finished["checked"], finished["ok"], finished["missing"], finished["modified"], finished["unrecorded"]) == (3, 1, 1, 1, 1)
    assert finished["exit_code"] == 3 and finished["repair"] is False
    # Nothing on disk changed.
    assert not staged(staging_dir, "B").exists()
    assert staged(staging_dir, "C").read_bytes() == b"not C"
    assert (staging_dir / "stray.bin").exists()

    # And the clean account exits 0 by the same route.
    with Catalog(config.catalog_path) as catalog:
        stage(config, catalog, sink, "S", account="secondary")
    assert main(["--config", str(tmp_path / "config.toml"), "verify", "--account", "secondary"], io.StringIO()) == 0


def test_status_shows_the_last_verify_beside_the_last_import(config, catalog) -> None:
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    staged(staging_dir, "A").unlink()
    verify(config, catalog, sink)
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream)
    lines = stream.getvalue().splitlines()
    assert lines[0].startswith("primary: last successful run ")
    # The verify line sits above the dates line slice 4 added and the
    # library line slice 5 added.
    assert lines[-3].startswith("primary: last verify ")
    assert lines[-3].endswith(": incomplete: checked 2, ok 1, missing 1, modified 0, unrecorded 0, repaired 0, quarantined 0, unscanned 0")
    assert "CDT" in lines[-3] or "CST" in lines[-3]

    verify(config, catalog, sink, repair=True, source=FakeSource(records("A", "B"), payloads=payloads("A", "B")))
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream)
    last = stream.getvalue().splitlines()[-3]
    assert " with repair: complete: checked 2, ok 1, missing 1, modified 0, unrecorded 0, repaired 1, quarantined 0, unscanned 0" in last
    # The import line did not become the verify.
    assert catalog.last_successful_run("primary").kind == "download"


def test_the_parser_defaults_verify_to_every_account_and_no_repair() -> None:
    from photoflow.cli import build_parser

    args = build_parser().parse_args(["verify"])
    assert args.account is None and args.repair is False
    args = build_parser().parse_args(["verify", "--account", "primary", "--repair"])
    assert args.account == "primary" and args.repair is True


# ----------------------------------------------------------------------
# Review findings: several rows of one role, and a quarantine whose delete fails
# ----------------------------------------------------------------------


def test_every_damaged_row_of_one_asset_is_repaired_not_only_the_first(config, catalog) -> None:
    # Two versions of this tool staged asset A under two names: two `original`
    # rows, same bytes, two paths. One file is gone. The intact one must not
    # be counted as the repair of the missing one, and must not stop it: the
    # missing row gets its own download, pointed at its own path.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A", "B")
    older = staging_dir / "IMG_0001.HEIC"
    older.write_bytes(b"bytes-A")
    catalog.conn.execute(
        "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size) VALUES (?, ?, ?, ?, ?, ?)",
        (calculate_hash(older), "primary", "A", "original", older.as_posix(), 7),
    )
    older.unlink()
    [newer_row, older_row] = catalog.copies_for_source("primary", "A")

    report, _ = verify(
        config, catalog, sink, repair=True, source=FakeSource(records("A", "B"), payloads=payloads("A", "B"))
    )

    assert report.status is RunStatus.OK and report.exit_code is ExitCode.OK
    assert (report.checked, report.missing, report.repaired, report.repair_failed, report.outstanding) == (3, 1, 1, 0, 0)
    [repaired] = sink.of("verify.repaired")
    assert (repaired["path"], repaired["reason"]) == (older.as_posix(), "repaired")
    assert older.read_bytes() == b"bytes-A"
    assert staged(staging_dir, "A").read_bytes() == b"bytes-A"
    # Both rows stand, same ids, same paths, and the catalog is consistent
    # with the disk: a second verify finds nothing to do.
    after = catalog.copies_for_source("primary", "A")
    assert [(c.id, c.path, c.sha256) for c in after] == [
        (newer_row.id, newer_row.path, newer_row.sha256),
        (older_row.id, older_row.path, older_row.sha256),
    ]
    again, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A", "B"), payloads=payloads("A", "B")))
    assert (again.checked, again.ok, again.repaired) == (3, 3, 0)


def test_a_second_row_with_historical_bytes_is_restored_to_what_icloud_serves_now(config, catalog) -> None:
    # The review's reproduction: the second row recorded *different* bytes
    # (an earlier edit of the asset) and its file is gone. iCloud serves the
    # current bytes, which the first row already holds intact. The damaged
    # row is still repaired: the fresh copy lands at its path and the row's
    # hash is updated to what is there now, with its id and path kept.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    older = staging_dir / "IMG_0001.HEIC"
    older.write_bytes(b"an earlier edit of A")
    catalog.record(
        sha256=calculate_hash(older), path=older.as_posix(), account="primary", asset_id="A",
        byte_size=older.stat().st_size, role="original",
    )
    older.unlink()
    [newer_row, older_row] = catalog.copies_for_source("primary", "A")
    assert older_row.sha256 != newer_row.sha256

    report, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))

    assert report.status is RunStatus.OK
    assert (report.checked, report.missing, report.repaired, report.repair_failed) == (2, 1, 1, 0)
    assert older.read_bytes() == b"bytes-A"
    [repaired] = sink.of("verify.repaired")
    assert repaired["path"] == older.as_posix() and repaired["sha256"] == calculate_hash(older)
    after = {c.id: c for c in catalog.copies_for_source("primary", "A")}
    assert after[older_row.id].path == older.as_posix()
    assert after[older_row.id].sha256 == calculate_hash(older) == newer_row.sha256
    assert after[newer_row.id].path == newer_row.path
    # The rerun has nothing left to repair and downloads nothing.
    again, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))
    assert (again.checked, again.ok, again.repaired) == (2, 2, 0)
    assert len(sink.of("asset.downloaded")) == 2  # the import and the one repair


def test_an_unrecorded_file_at_the_partial_name_survives_a_repair(config, catalog) -> None:
    # The repair streams through the adapter's `.partial` sibling. Something
    # already there (a person's file, a leftover of a dead run) is
    # unrecorded, so it is reported and never opened for writing: the fresh
    # bytes take a free sibling name and the stray keeps every byte.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    staged(staging_dir, "A").unlink()
    stray = staging_dir / "IMG_0001-A.HEIC.partial"
    stray.write_bytes(b"unrelated bytes a person left here")

    report, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))

    assert (report.missing, report.repaired, report.unrecorded) == (1, 1, 1)
    [unrecorded] = sink.items("unrecorded")
    assert unrecorded["path"] == stray.as_posix()
    assert stray.read_bytes() == b"unrelated bytes a person left here"
    assert staged(staging_dir, "A").read_bytes() == b"bytes-A"
    assert sorted(staging_dir.iterdir()) == sorted([staged(staging_dir, "A"), stray])


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a permission wall")
def test_a_folder_that_cannot_be_listed_is_audited_and_the_run_is_incomplete(config, catalog) -> None:
    # A subtree the scan cannot enter is not silently absent from the
    # unrecorded scan: it is audited by path and the run says incomplete,
    # so a clean verify never certifies a tree that was only partly seen.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    walled = staging_dir / "unreadable"
    walled.mkdir()
    (walled / "stray.jpg").write_bytes(b"not inspected")
    walled.chmod(0)
    try:
        with pytest.raises(PermissionError):
            list(walled.iterdir())
        report, text = verify(config, catalog, sink)
    finally:
        walled.chmod(0o755)

    assert report.status is RunStatus.INCOMPLETE and report.exit_code is ExitCode.INCOMPLETE
    assert (report.checked, report.ok, report.unrecorded, report.unscanned) == (1, 1, 0, 1)
    [failed] = sink.of("verify.scan_failed")
    assert (failed["path"], failed["reason"], failed["exception_family"]) == (
        walled.as_posix(), "folder_unreadable", "PermissionError",
    )
    assert "1 folder(s) in the staging tree could not be listed" in text
    run = catalog.last_run("primary", "verify")
    assert run.status == "incomplete" and run.counts["unscanned"] == 1
    assert sink.of("verify.finished")[-1]["status"] == "incomplete"

    # Once the wall is down the same tree verifies clean, with the stray reported.
    again, _ = verify(config, catalog, sink)
    assert (again.status, again.unrecorded, again.unscanned) == (RunStatus.OK, 1, 0)


def test_a_quarantine_whose_delete_fails_is_reported_and_finished_on_the_rerun(config, catalog, monkeypatch) -> None:
    # The Windows shape: a sync client or scanner holds the modified file
    # open, so the copy into quarantine lands but the delete of the original
    # fails. Nothing is staged over the still-present modified copy, the
    # failure names the quarantine step, and the rerun reuses the copy
    # already in quarantine instead of making a second one.
    sink = RecordingSink()
    staging_dir = stage(config, catalog, sink, "A")
    target = staged(staging_dir, "A")
    target.write_bytes(b"tampered")
    real_unlink = Path.unlink

    def refuse_to_delete(self, missing_ok=False):
        if self == target:
            raise PermissionError("in use by another process")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse_to_delete)
    report, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))
    monkeypatch.setattr(Path, "unlink", real_unlink)

    assert (report.modified, report.quarantined, report.repaired, report.repair_failed) == (1, 0, 0, 1)
    [failed] = sink.of("verify.repair_failed")
    assert (failed["reason"], failed["exception_family"]) == ("quarantine_failed", "PermissionError")
    assert target.read_bytes() == b"tampered"
    quarantine = config.staging_root / QUARANTINE_DIR / "primary"
    assert [p.read_bytes() for p in quarantine.iterdir()] == [b"tampered"]
    assert sink.of("verify.quarantined") == []

    again, _ = verify(config, catalog, sink, repair=True, source=FakeSource(records("A"), payloads=payloads("A")))
    assert (again.modified, again.quarantined, again.repaired, again.outstanding) == (1, 1, 1, 0)
    assert target.read_bytes() == b"bytes-A"
    assert [p.name for p in quarantine.iterdir()] == [target.name]
    [quarantined] = sink.of("verify.quarantined")
    assert quarantined["quarantine_path"] == (quarantine / target.name).as_posix()


def test_status_counts_only_import_runs_as_never_finished(config, catalog) -> None:
    catalog.start_run(account="primary", period=VERIFY_SCOPE, kind="verify")
    stream = io.StringIO()
    run_status(config, account_name="primary", index=catalog, stream=stream)
    lines = stream.getvalue().splitlines()
    assert not any("never finished" in line for line in lines)
    assert lines[-3].endswith(": did not finish")
    assert catalog.unfinished_runs("primary", None) == 1 and catalog.unfinished_runs("primary") == 0
