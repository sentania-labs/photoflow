'`ts` and `run_id` attach in `AuditLog.emit`, and cannot be forgotten.'

from __future__ import annotations

import json
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from photoflow.audit import AuditLog, new_run_id, process_run_id, utc_timestamp

#: `2026-07-25T14:42:17.123Z`, and nothing else.
ISO_UTC_MILLIS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
HEX32 = re.compile(r"^[0-9a-f]{32}$")


def read(log_file: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]


def test_every_record_carries_ts_and_run_id(tmp_path: Path) -> None:
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file)

    audit.emit("run.started", {"account": "primary"})
    audit.emit("asset.failed", {"account": "primary", "reason": "download_failed"})
    audit.emit("run.finished", {})
    audit.close()

    records = read(log_file)
    assert len(records) == 3
    for record in records:
        assert ISO_UTC_MILLIS.match(str(record["ts"]))
        assert HEX32.match(str(record["run_id"]))


def test_a_caller_that_passes_no_fields_at_all_still_gets_both(tmp_path: Path) -> None:
    # The forgetful-caller case, stated on its own because it is the one the
    # placement exists for.
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file)
    audit.emit("anything", {})
    audit.close()

    record = read(log_file)[0]
    assert set(record) == {"event", "ts", "run_id"}


def test_a_caller_cannot_shadow_ts_or_run_id(tmp_path: Path) -> None:
    # Not a hypothetical: these are the two fields whose whole value is that
    # their provenance is known. A caller-supplied value would be a timestamp
    # from somewhere this module cannot vouch for.
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file)
    audit.emit(
        "asset.failed",
        {"ts": "1970-01-01T00:00:00.000Z", "run_id": "forged", "account": "primary"},
    )
    audit.close()

    record = read(log_file)[0]
    assert record["ts"] != "1970-01-01T00:00:00.000Z"
    assert record["run_id"] != "forged"
    assert record["account"] == "primary"


def test_key_order_is_stable_with_event_ts_and_run_id_first(tmp_path: Path) -> None:
    # A 1.2 MB log is read by eye before it is read by a parser. The three
    # fields that say which run and when come first on every line.
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file)
    audit.emit("asset.failed", {"account": "primary", "reason": "download_failed"})
    audit.close()

    assert list(read(log_file)[0]) == ["event", "ts", "run_id", "account", "reason"]


def test_one_run_id_spans_every_record_of_one_run(tmp_path: Path) -> None:
    # This is the field that separates invocations in an append-only file.
    # Issue #5's leading `auth.failed` belonged to an earlier process and read
    # as that run's first event because nothing said otherwise.
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file)
    audit.emit("run.started", {})
    audit.emit("run.finished", {})
    audit.close()

    first, second = read(log_file)
    assert first["run_id"] == second["run_id"] == process_run_id()


def test_two_sinks_appending_to_one_file_are_told_apart_by_run_id(tmp_path: Path) -> None:
    log_file = tmp_path / "audit.jsonl"

    earlier = AuditLog(log_file, run_id=new_run_id())
    earlier.emit("auth.failed", {"account": "primary"})
    earlier.close()

    later = AuditLog(log_file, run_id=new_run_id())
    later.emit("run.started", {"account": "primary"})
    later.close()

    first, second = read(log_file)
    assert first["run_id"] != second["run_id"]


def test_a_dropped_asset_seen_record_is_still_dropped(tmp_path: Path) -> None:
    # The stamping must not have turned the full-inventory gate into a
    # write-everything path.
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file, full_inventory=False)
    audit.emit("asset.seen", {"account": "primary"})
    audit.close()

    assert read(log_file) == []


def test_utc_timestamp_is_utc_and_parses(tmp_path: Path) -> None:
    stamp = utc_timestamp()
    assert ISO_UTC_MILLIS.match(stamp)
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == UTC.utcoffset(None)
    # Sanity, not a clock test: the stamp is near now rather than epoch.
    assert abs((datetime.now(UTC) - parsed).total_seconds()) < 60


class _SlowFile:
    """A file whose write lands in two halves with a pause between: the shape of a write that a second thread can split."""

    def __init__(self, inner) -> None:
        self.inner = inner

    def write(self, data) -> int:
        half = len(data) // 2
        self.inner.write(data[:half])
        time.sleep(0.0005)
        self.inner.write(data[half:])
        return len(data)

    def fileno(self) -> int:
        return self.inner.fileno()

    def close(self) -> None:
        self.inner.close()


def test_two_threads_emitting_together_never_split_or_mix_a_line(tmp_path: Path) -> None:
    """A background pass and the window's worker both emit; every record stays one whole line."""
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file)
    audit._shared.handle = _SlowFile(audit._shared.handle)
    per_thread = 40

    def emit(name: str) -> None:
        for n in range(per_thread):
            audit.emit("test.event", {"thread": name, "n": n, "padding": name * 200})

    threads = [threading.Thread(target=emit, args=(name,)) for name in ("a", "b", "c", "d")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    audit.close()

    records = read(log_file)  # every line parses on its own
    assert len(records) == 4 * per_thread
    assert all(record["padding"] == record["thread"] * 200 for record in records)
    for name in ("a", "b", "c", "d"):
        assert [r["n"] for r in records if r["thread"] == name] == list(range(per_thread)), "each thread's records stay in order"
