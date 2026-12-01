"""The audit log is rotated by size, safely, and every reader follows it across the boundary.

Lines here are synthetic. Nothing is read from a real log.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from photoflow import audit as audit_module
from photoflow.audit import (
    LEVEL_DETAILED,
    LEVEL_NORMAL,
    AuditLog,
    is_quiet,
    log_files,
    rotated_files,
)
from photoflow.cli import AccountRef, Config, PeriodConfig
from photoflow.help_report import (
    LOG_LINES,
    _tail,
    build_report,
    last_check_problems,
    listing_summaries,
    log_detail_lines,
)
from photoflow.inspector import read_audit_lines

LOG_NAME = "photoflow.jsonl"
NOW = datetime(2026, 11, 26, 9, 30)


def lines_of(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def every_record(path: Path) -> list[dict]:
    """Every record of the log, rotated files first, each line parsed on its own."""
    records: list[dict] = []
    for file in log_files(path):
        records += lines_of(file)
    return records


def write(path: Path, count: int, *, pad: int = 100, **audit_args) -> None:
    log = AuditLog(path, **audit_args)
    for n in range(count):
        log.emit("test.event", {"n": n, "pad": "x" * pad})
    log.close()


def small(path: Path, *, max_bytes: int = 4000, keep: int = 3, **more) -> AuditLog:
    return AuditLog(path, max_bytes=max_bytes, keep=keep, **more)


# -- rotation at the bound ------------------------------------------------------


def test_the_log_rotates_when_it_passes_the_bound_and_loses_no_line(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = small(path, keep=50)
    for n in range(100):
        log.emit("test.event", {"n": n, "pad": "x" * 100})
    log.close()

    older = rotated_files(path)
    assert older, "the file passed its bound, so it rotated"
    assert path.stat().st_size < 4000 + 512, "the active file starts over after a rotation"
    numbers = [r["n"] for r in every_record(path) if r["event"] == "test.event"]
    assert numbers == list(range(100)), "every line, in order, none torn, none twice"
    for file in older:
        assert file.stat().st_size < 4000 + 512 + 256, "a rotated file is about the bound, not many times it"


def test_a_rotation_leaves_a_marker_and_the_rotated_name_is_the_time_it_was_made(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = small(path, keep=50)
    for n in range(60):
        log.emit("test.event", {"n": n, "pad": "x" * 100})
    log.close()

    markers = [r for r in every_record(path) if r["event"] == "audit.rotated"]
    assert markers and all(set(r) == {"event", "ts", "run_id", "previous"} for r in markers)
    assert {m["previous"] for m in markers} <= {f.name for f in rotated_files(path)}
    assert all(f.name.startswith("photoflow.") and f.name.endswith(".jsonl") for f in rotated_files(path))


def test_a_log_already_over_the_bound_rotates_when_the_next_writer_opens_it(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    path.write_text(json.dumps({"event": "old", "pad": "x" * 6000}) + "\n", encoding="utf-8")
    log = small(path)
    log.emit("test.event", {"n": 1})
    log.close()

    assert len(rotated_files(path)) == 1
    assert [r["event"] for r in lines_of(rotated_files(path)[0])] == ["old"]
    assert [r["event"] for r in lines_of(path)][-1] == "test.event"


def test_a_file_under_the_bound_is_never_rotated(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    write(path, 50, max_bytes=10 * 1024 * 1024, keep=3)
    assert rotated_files(path) == []
    assert len(lines_of(path)) == 50


def test_files_that_only_look_like_rotated_logs_are_not_taken_for_them(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    for name in ("diagnose.jsonl", "photoflow.notes.jsonl", "photoflow.20261101.jsonl", "photoflow.jsonl.rotating"):
        (tmp_path / name).write_text("{}\n", encoding="utf-8")
    assert rotated_files(path) == []


# -- retention ---------------------------------------------------------------------


def test_only_the_configured_number_of_older_files_is_kept(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = small(path, keep=2)
    for n in range(400):
        log.emit("test.event", {"n": n, "pad": "x" * 100})
    log.close()

    older = rotated_files(path)
    assert len(older) == 2
    numbers = [r["n"] for r in every_record(path) if r["event"] == "test.event"]
    assert numbers == list(range(numbers[0], 400)), "what is kept is the newest, with no hole in it"
    assert numbers[0] > 0, "the oldest lines were deleted"


def test_a_file_holding_lines_of_the_newest_check_is_kept_past_the_count(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = small(path, keep=1)
    log.emit("sync.started", {})
    for n in range(300):  # the same check goes on for many files
        log.emit("asset.failed", {"n": n, "pad": "x" * 100})
    log.close()

    assert len(rotated_files(path)) > 1, "more than `keep` files, because they all hold the one unfinished check"
    failed = [r["n"] for r in every_record(path) if r["event"] == "asset.failed"]
    assert failed == list(range(300))
    assert next(r["event"] for r in every_record(path)) == "sync.started"


def test_once_a_newer_check_has_started_the_older_ones_are_deleted(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = small(path, keep=1)
    log.emit("sync.started", {})
    for n in range(100):
        log.emit("asset.failed", {"n": n, "pad": "x" * 100})
    log.emit("sync.finished", {})
    log.emit("sync.started", {})
    for n in range(30):
        log.emit("asset.failed", {"n": 1000 + n, "pad": "x" * 100})
    log.close()

    records = every_record(path)
    failed = [r["n"] for r in records if r["event"] == "asset.failed"]
    assert 0 not in failed, "the first check's oldest lines were let go"
    assert failed[-30:] == list(range(1000, 1030)), "the newest check is whole"
    assert [r for r in records if r["event"] == "sync.started"], "the newest check's start is still there"
    assert len(rotated_files(path)) <= 3


def test_a_lone_download_run_after_a_sync_is_what_retention_protects(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = small(path, keep=1)
    log.emit("sync.started", {})
    log.emit("sync.finished", {})
    log.emit("run.started", {"account": "Nora"})
    for n in range(300):
        log.emit("asset.failed", {"n": n, "pad": "x" * 100})
    log.close()

    records = every_record(path)
    assert [r["event"] for r in records if r["event"] in ("run.started", "sync.started")][-1] == "run.started"
    assert [r["n"] for r in records if r["event"] == "asset.failed"] == list(range(300))


# -- the Windows locked-file case --------------------------------------------------


def test_a_rename_that_fails_because_the_file_is_open_elsewhere_loses_nothing_and_does_not_raise(tmp_path: Path, monkeypatch) -> None:
    """Windows refuses to rename a file another process has open; the writer keeps appending and tries later."""
    attempts: list[Path] = []

    def locked(source: Path, target: Path) -> None:
        attempts.append(source)
        raise PermissionError(32, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(audit_module, "_rename", locked)
    path = tmp_path / LOG_NAME
    log = small(path, keep=3)
    for n in range(100):
        log.emit("test.event", {"n": n, "pad": "x" * 100})  # never raises

    assert attempts, "it did try"
    assert len(attempts) < 5, "and did not try again on every line"
    assert rotated_files(path) == []
    assert [r["n"] for r in lines_of(path)] == list(range(100)), "every line is in the one file, in order"

    # The other process lets go: the next check past the retry delay rotates.
    monkeypatch.undo()
    monkeypatch.setattr(audit_module, "_RETRY_SECONDS", 0.0)
    log._shared._not_before = 0.0
    for n in range(100, 140):
        log.emit("test.event", {"n": n, "pad": "x" * 100})
    log.close()
    assert rotated_files(path)
    numbers = [r["n"] for r in every_record(path) if r["event"] == "test.event"]
    assert numbers == list(range(140))


def test_a_log_that_will_not_rotate_is_still_written_after_the_failed_rename_reopened_it(tmp_path: Path, monkeypatch) -> None:
    def locked(source: Path, target: Path) -> None:
        raise PermissionError(32, "in use")

    monkeypatch.setattr(audit_module, "_rename", locked)
    path = tmp_path / LOG_NAME
    path.write_text(json.dumps({"event": "old", "pad": "x" * 6000}) + "\n", encoding="utf-8")
    log = small(path)  # opening tries to rotate, fails, and carries on
    log.emit("test.event", {"n": 1})
    log.close()
    assert [r["event"] for r in lines_of(path)] == ["old", "test.event"]


def test_a_rotation_another_process_is_making_is_left_to_it(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    (tmp_path / "photoflow.jsonl.rotating").write_text("", encoding="utf-8")  # a live lock
    log = small(path)
    for n in range(100):
        log.emit("test.event", {"n": n, "pad": "x" * 100})
    log.close()
    assert rotated_files(path) == []
    assert [r["n"] for r in lines_of(path)] == list(range(100))


def test_a_lock_left_by_a_dead_process_is_taken_over(tmp_path: Path) -> None:
    import os

    path = tmp_path / LOG_NAME
    lock = tmp_path / "photoflow.jsonl.rotating"
    lock.write_text("", encoding="utf-8")
    old = time.time() - 3600
    os.utime(lock, (old, old))
    log = small(path)
    for n in range(100):
        log.emit("test.event", {"n": n, "pad": "x" * 100})
    log.close()
    assert rotated_files(path)
    assert not lock.exists()


# -- several writers ----------------------------------------------------------------


def test_several_writers_in_one_process_share_one_file_and_one_rotation(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    logs = [small(path, keep=50) for _ in range(4)]
    per = 150

    def go(index: int) -> None:
        for n in range(per):
            logs[index].emit("test.event", {"w": index, "n": n, "pad": "x" * 150})

    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for log in logs:
        log.close()

    assert rotated_files(path)
    records = [r for r in every_record(path) if r["event"] == "test.event"]
    assert len(records) == 4 * per
    for index in range(4):
        assert [r["n"] for r in records if r["w"] == index] == list(range(per))


def test_closing_one_writer_does_not_close_the_file_for_another(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    first, second = small(path), small(path)
    first.close()
    second.emit("test.event", {"n": 1})
    second.close()
    assert [r["event"] for r in lines_of(path)] == ["test.event"]
    with pytest.raises(ValueError):
        first.emit("test.event", {"n": 2})


_WRITER = """
import sys
from photoflow.audit import AuditLog
path, who, count = sys.argv[1], sys.argv[2], int(sys.argv[3])
log = AuditLog(path, max_bytes=20000, keep=100)
for n in range(count):
    log.emit("test.event", {"w": who, "n": n, "pad": "x" * 150})
log.close()
"""


def test_several_processes_writing_and_rotating_together_lose_and_tear_no_line(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    src = str(Path(audit_module.__file__).resolve().parent.parent)
    count = 400
    procs = [
        subprocess.Popen([sys.executable, "-c", _WRITER, str(path), name, str(count)], env={"PYTHONPATH": src})
        for name in ("a", "b", "c")
    ]
    for proc in procs:
        assert proc.wait(timeout=120) == 0

    assert rotated_files(path), "the three of them passed the bound"
    records = [r for r in every_record(path) if r["event"] == "test.event"]  # every line parses
    assert len(records) == 3 * count
    for name in ("a", "b", "c"):
        assert sorted(r["n"] for r in records if r["w"] == name) == list(range(count))


# -- the level -----------------------------------------------------------------------


QUIET = [
    ("classify.item", {"outcome": "present"}),
    ("classify.item", {"outcome": "skipped", "reason": "video"}),
    ("variants.item", {"outcome": "present"}),
    ("variants.item", {"outcome": "skipped", "reason": "unsupported"}),
    ("faces.item", {"outcome": "present"}),
    ("index.item", {"outcome": "skipped", "reason": "video"}),
    ("thumbnails.item", {"outcome": "present"}),
    ("local.item", {"outcome": "unchanged"}),
    ("local.item", {"outcome": "already_recorded"}),
    ("local.item", {"outcome": "skipped", "reason": "not_media"}),
    ("verify.item", {"class": "ok"}),
    ("export.file", {"outcome": "present"}),
]
LOUD = [
    ("classify.item", {"outcome": "judged"}),
    ("classify.item", {"outcome": "skipped", "reason": "read_failed"}),
    ("variants.item", {"outcome": "hashed"}),
    ("variants.item", {"outcome": "skipped", "reason": "unreadable"}),
    ("faces.item", {"outcome": "scanned"}),
    ("index.item", {"outcome": "failed"}),
    ("index.item", {"outcome": "skipped", "reason": "no_profile"}),
    ("thumbnails.item", {"outcome": "generated"}),
    ("thumbnails.item", {"outcome": "missing"}),
    ("local.item", {"outcome": "staged"}),
    ("local.item", {"outcome": "failed"}),
    ("local.item", {"outcome": "unreadable"}),
    ("local.item", {"outcome": "collision"}),
    ("local.item", {"outcome": "skipped", "reason": "partial"}),
    ("verify.item", {"class": "missing"}),
    ("verify.item", {"class": "modified"}),
    ("export.file", {"outcome": "written"}),
    ("dates.item", {"confidence": "high"}),
    ("place.item", {"outcome": "placed"}),
    ("place.item", {"outcome": "held"}),
    ("asset.failed", {"reason": "download_failed"}),
    ("asset.undated", {}),
    ("enumeration.listing_summary", {"read": 5}),
    ("enumeration.position_comparison", {}),
    ("classify.finished", {"present": 9000}),
    ("some.event.from.the.future", {"outcome": "present"}),
]


@pytest.mark.parametrize(("event", "fields"), QUIET)
def test_a_line_that_only_says_nothing_happened_is_left_out_at_the_normal_level(tmp_path: Path, event: str, fields: dict) -> None:
    assert is_quiet(event, fields)
    path = tmp_path / LOG_NAME
    log = AuditLog(path)
    log.emit(event, fields)
    log.close()
    assert path.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(("event", "fields"), LOUD)
def test_everything_acted_on_failed_or_unknown_is_written_at_the_normal_level(tmp_path: Path, event: str, fields: dict) -> None:
    assert not is_quiet(event, fields)
    path = tmp_path / LOG_NAME
    log = AuditLog(path)
    log.emit(event, fields)
    log.close()
    assert [r["event"] for r in lines_of(path)] == [event]


@pytest.mark.parametrize(("event", "fields"), [*QUIET, *LOUD])
def test_the_detailed_level_writes_every_line(tmp_path: Path, event: str, fields: dict) -> None:
    path = tmp_path / LOG_NAME
    log = AuditLog(path, level=LEVEL_DETAILED)
    log.emit(event, fields)
    log.close()
    assert [r["event"] for r in lines_of(path)] == [event]


def test_the_quiet_table_names_the_words_the_passes_really_write() -> None:
    """A word renamed in a pass would silently stop being left out; this ties the table to the passes."""
    from photoflow import classify, export, faces, local, semantic, thumbnails, variants

    assert classify.OUTCOME_PRESENT == "present" and classify.SKIP_VIDEO == "video" and classify.OUTCOME_SKIPPED == "skipped"
    assert variants.OUTCOME_PRESENT == "present" and variants.SKIP_UNSUPPORTED == "unsupported" and variants.SKIP_VIDEO == "video"
    assert faces.OUTCOME_PRESENT == "present" and faces.SKIP_UNSUPPORTED == "unsupported" and faces.SKIP_VIDEO == "video"
    assert semantic.OUTCOME_PRESENT == "present" and semantic.SKIP_VIDEO == "video"
    assert thumbnails.OUTCOME_PRESENT == "present"
    assert (local.OUTCOME_UNCHANGED, local.OUTCOME_ALREADY_RECORDED) == ("unchanged", "already_recorded")
    assert (local.SKIP_HIDDEN, local.SKIP_SYMLINK, local.SKIP_NOT_MEDIA) == ("hidden", "symlink", "not_media")
    assert export.OUTCOME_PRESENT == "present"


def test_the_record_that_opens_a_check_says_the_level_it_was_written_at(tmp_path: Path) -> None:
    for level in (LEVEL_NORMAL, LEVEL_DETAILED):
        path = tmp_path / f"{level}.jsonl"
        log = AuditLog(path, level=level)
        log.emit("sync.started", {})
        log.emit("run.started", {"log_level": "forged"})
        log.emit("run.finished", {})
        log.close()
        records = lines_of(path)
        assert [r.get("log_level") for r in records] == [level, level, None]


def test_a_level_nobody_knows_is_the_normal_one(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = AuditLog(path, level="verbose")
    log.emit("classify.item", {"outcome": "present"})
    log.close()
    assert path.read_text(encoding="utf-8") == ""


# -- readers cross the boundary -------------------------------------------------------


def _config(tmp_path: Path) -> Config:
    return Config(
        accounts=(AccountRef("Nora", "nora.smith@example.invalid", tmp_path / "sessions" / "Nora"),),
        period=PeriodConfig("America/Chicago", 4, 1, "last-month"),
        staging_root=tmp_path / "waiting",
        catalog_path=tmp_path / "records.sqlite",
        audit_log_dir=tmp_path / "logs",
        library_root=tmp_path / "photos",
    )


def _put(config: Config, older: list[list[dict]], newest: list[dict]) -> None:
    """A log as rotation leaves it: some rotated files (oldest first) and the active one."""
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    for index, events in enumerate(older):
        name = f"photoflow.20261101-0000{index:02d}.jsonl"
        (config.audit_log_dir / name).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    (config.audit_log_dir / LOG_NAME).write_text("".join(json.dumps(e) + "\n" for e in newest), encoding="utf-8")


def _failed(name: str) -> dict:
    return {"event": "asset.failed", "account": "Nora", "asset_id": f"id-{name}", "filename": name, "reason": "download_failed", "failure_stage": "fetch"}


def _listing() -> list[dict]:
    return [
        {"event": "provider.indexing_answer", "account": "Nora", "attempt": 1, "state": "running"},
        {"event": "provider.library_count", "account": "Nora", "ok": True, "server_count": 5000},
        {"event": "enumeration.listing_summary", "account": "Nora", "read": 4990, "skipped_same_master": 5,
         "skipped_master_missing": 5, "server_count": 5000, "ended": "reached_end", "pages": 50},
    ]


def test_a_check_that_spans_a_rotated_file_and_the_current_one_is_read_whole(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(
        config,
        older=[
            [{"event": "sync.started"}, {"event": "run.started", "account": "Nora"}, *_listing(), _failed("EARLY.HEIC")],
        ],
        newest=[_failed("LATE.HEIC"), {"event": "sync.finished"}],
    )
    text = "\n".join(last_check_problems(config))
    assert "EARLY.HEIC" in text and "LATE.HEIC" in text
    assert "2 photo(s) could not be downloaded" in text
    assert "at least" not in text and "may be missing" not in "\n".join(listing_summaries(config))
    said = "\n".join(listing_summaries(config))
    assert "iCloud's own total: 5,000 photos and videos" in said and "it reached the end, after 50 page(s)" in said


def test_the_position_recordings_in_a_rotated_file_are_still_found(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(
        config,
        older=[[{"event": "sync.started"}, *_listing(), {"event": "enumeration.position_comparison", "account": "Nora"}]],
        newest=[{"event": "classify.finished", "present": 1}, {"event": "sync.finished"}],
    )
    from photoflow.help_report import _LISTING_EVENTS, _events_of_last_check

    events, truncated = _events_of_last_check(config.audit_log_dir / LOG_NAME, keep=tuple(_LISTING_EVENTS))
    assert "enumeration.position_comparison" in [e["event"] for e in events]
    assert "enumeration.listing_summary" in [e["event"] for e in events]
    assert truncated is False


def test_an_older_check_in_a_rotated_file_is_not_mistaken_for_the_newest(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(
        config,
        older=[
            [{"event": "sync.started"}, _failed("OLD.HEIC"), {"event": "sync.finished"}],
            [{"event": "sync.started"}, _failed("MID.HEIC"), {"event": "sync.finished"}],
        ],
        newest=[{"event": "sync.started"}, _failed("NEW.HEIC")],
    )
    text = "\n".join(last_check_problems(config))
    assert "NEW.HEIC" in text and "MID.HEIC" not in text and "OLD.HEIC" not in text


def test_a_rotated_file_that_has_gone_missing_under_the_reader_does_not_end_the_report(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(config, older=[[{"event": "sync.started"}, _failed("EARLY.HEIC")]], newest=[_failed("LATE.HEIC")])
    (config.audit_log_dir / "photoflow.20261101-000000.jsonl").unlink()
    text = "\n".join(last_check_problems(config))
    assert "LATE.HEIC" in text


def test_the_tail_of_the_log_reaches_back_into_the_rotated_file_when_the_current_one_is_short(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(
        config,
        older=[[{"event": "old", "n": n} for n in range(500)]],
        newest=[{"event": "new", "n": n} for n in range(30)],
    )
    tail = _tail(config.audit_log_dir / LOG_NAME, 100)
    assert len(tail) == 100
    parsed = [json.loads(line) for line in tail]
    assert [r["event"] for r in parsed[-30:]] == ["new"] * 30
    assert [r["n"] for r in parsed[:70]] == list(range(430, 500))
    report = build_report(config, version="1.2.3", now=NOW)
    assert '"n": 430' in report and '"n": 29' in report
    assert LOG_LINES == 400


def test_the_inspector_finds_a_files_lines_in_every_file_newest_first_and_stops_at_its_limit(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(
        config,
        older=[
            [{"event": "dates.item", "file_id": 7, "ts": "t1"}, {"event": "dates.item", "file_id": 8, "ts": "t1"}],
            [{"event": "place.item", "file_id": 7, "ts": "t2"}],
        ],
        newest=[{"event": "verify.item", "file_id": 7, "ts": "t3"}],
    )
    path = config.audit_log_dir / LOG_NAME
    assert [line.event for line in read_audit_lines(path, 7)] == ["verify.item", "place.item", "dates.item"]
    assert [line.event for line in read_audit_lines(path, 7, limit=2)] == ["verify.item", "place.item"]
    assert read_audit_lines(tmp_path / "nowhere" / LOG_NAME, 7) == ()


def test_the_report_says_how_much_the_log_says_and_how_many_files_it_is_spread_over(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(
        config,
        older=[[{"event": "sync.started", "log_level": "detailed"}, {"event": "sync.finished"}]],
        newest=[{"event": "sync.started", "log_level": "normal"}, _failed("A.HEIC")],
    )
    text = "\n".join(log_detail_lines(config))
    assert "Set to: normal" in text
    assert "The last check was written at: normal" in text
    assert "Log files: 2 (the current one and 1 older)" in text
    assert "rotated at 25 MB and 5 older ones are kept" in text
    assert "What the log holds" in build_report(config, version="1.2.3", now=NOW)


def test_the_report_says_when_the_last_check_predates_the_level_or_there_was_none(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _put(config, older=[], newest=[{"event": "sync.started"}, _failed("A.HEIC")])
    assert "not recorded" in "\n".join(log_detail_lines(config))
    _put(config, older=[], newest=[{"event": "classify.finished"}])
    assert "no check found" in "\n".join(log_detail_lines(config))


def test_a_log_written_by_the_audit_log_is_read_back_by_the_report_across_a_rotation(tmp_path: Path) -> None:
    """End to end: the writer rotates in the middle of a check and the report still has all of it."""
    config = _config(tmp_path)
    log = AuditLog(config.audit_log_dir / LOG_NAME, max_bytes=3000, keep=10, level=LEVEL_DETAILED)
    log.emit("sync.started", {})
    log.emit("run.started", {"account": "Nora"})
    for event in _listing():
        log.emit(event["event"], {k: v for k, v in event.items() if k != "event"})
    for n in range(40):
        log.emit("asset.failed", {"account": "Nora", "asset_id": f"id-{n}", "filename": f"F{n}.HEIC",
                                   "reason": "download_failed", "failure_stage": "fetch"})
    log.close()

    assert rotated_files(config.audit_log_dir / LOG_NAME)
    problems = "\n".join(last_check_problems(config))
    assert "40 photo(s) could not be downloaded" in problems
    assert "F0.HEIC" in problems and "F39.HEIC" in problems
    assert "iCloud's own total: 5,000 photos and videos" in "\n".join(listing_summaries(config))
    assert "The last check was written at: detailed" in "\n".join(log_detail_lines(config))


# -- an idle writer follows another process's rotation, and does not hold the file open ------------


_ROTATOR = """
import sys
from photoflow.audit import AuditLog
log = AuditLog(sys.argv[1], max_bytes=2000, keep=1)
for n in range(100):
    log.emit("test.event", {"n": n, "pad": "x" * 100})
log.close()
"""


def test_an_idle_writer_whose_file_another_process_rotated_and_pruned_still_has_its_next_record_kept(tmp_path: Path) -> None:
    """The reported loss: after the other process rotated twice with keep=1, the idle writer's file was gone from disk."""
    path = tmp_path / LOG_NAME
    src = str(Path(audit_module.__file__).resolve().parent.parent)
    idle = AuditLog(path, max_bytes=2000, keep=1)
    idle.emit("test.event", {"n": -1})
    subprocess.run([sys.executable, "-c", _ROTATOR, str(path)], env={"PYTHONPATH": src}, check=True, timeout=120)
    assert len(rotated_files(path)) == 1, "the other process rotated more than once and pruned down to one"

    idle.emit("run.started", {"account": "Nora"})
    idle.close()

    assert [r["event"] for r in every_record(path) if r["event"] == "run.started"] == ["run.started"]


def test_a_record_is_written_to_the_file_the_path_names_now_even_when_the_path_was_renamed_under_the_handle(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = AuditLog(path)
    log.emit("test.event", {"n": 1})
    path.rename(tmp_path / "photoflow.20260101-000000.jsonl")  # what another process's rotation does
    log.emit("test.event", {"n": 2})
    log.close()
    assert [r["n"] for r in lines_of(path)] == [2]
    assert [r["n"] for r in lines_of(tmp_path / "photoflow.20260101-000000.jsonl")] == [1]


def test_a_removed_log_file_is_started_again_not_written_into_the_void(tmp_path: Path) -> None:
    path = tmp_path / LOG_NAME
    log = AuditLog(path)
    log.emit("test.event", {"n": 1})
    path.unlink()
    log.emit("test.event", {"n": 2})
    log.close()
    assert [r["n"] for r in lines_of(path)] == [2]


def _wait_until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_an_idle_writer_lets_go_of_the_file_so_another_process_can_rename_it_and_picks_it_up_again(tmp_path: Path, monkeypatch) -> None:
    """On Windows an open handle blocks another process's rename; a window left open must not hold the log while idle."""
    monkeypatch.setattr(audit_module, "_IDLE_SECONDS", 0.05)
    path = tmp_path / LOG_NAME
    log = AuditLog(path)
    log.emit("test.event", {"n": 1})
    shared = log._shared
    assert _wait_until(lambda: shared.handle is None), "the handle was closed after the idle time"
    assert shared._timer is None, "and no timer is left running"

    path.rename(tmp_path / "photoflow.20260101-000000.jsonl")  # a scheduled run rotates it meanwhile
    log.emit("test.event", {"n": 2})  # the next record reopens the path, which is a new file
    log.close()
    assert [r["n"] for r in lines_of(path)] == [2]
    assert [r["n"] for r in lines_of(tmp_path / "photoflow.20260101-000000.jsonl")] == [1]


def test_a_writer_that_keeps_writing_keeps_its_handle(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit_module, "_IDLE_SECONDS", 0.2)
    path = tmp_path / LOG_NAME
    log = AuditLog(path)
    shared = log._shared
    opened = []
    for n in range(10):
        log.emit("test.event", {"n": n})
        opened.append(shared.handle is not None)
        time.sleep(0.05)
    log.close()
    assert all(opened)
    assert [r["n"] for r in lines_of(path)] == list(range(10))


def test_closing_the_last_writer_stops_the_idle_timer(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / LOG_NAME)
    shared = log._shared
    assert shared._timer is not None
    log.close()
    assert shared._timer is None and shared.handle is None
