'Rotation, retention and the normal/detailed level of the audit log the documented contract.'

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

import photoflow.audit as audit_module
from photoflow import classify, export, faces, local, semantic, thumbnails, variants
from photoflow.audit import AuditLog, is_quiet, log_files, rotated_files
from photoflow.icloud.reasons import VerifyClass

MAX_BYTES = 2000


def _read_all(path: Path) -> list[dict]:
    """Every record of every file of the log, oldest first, each line parsed whole."""
    records: list[dict] = []
    for file in log_files(path):
        for line in file.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


def _fill(audit: AuditLog, count: int, *, start: int = 0) -> None:
    for n in range(start, start + count):
        audit.emit("filler.item", {"n": n, "pad": "x" * 60})


def _numbers(path: Path) -> list[int]:
    return [r["n"] for r in _read_all(path) if r["event"] == "filler.item"]


def test_a_file_that_passes_the_bound_is_rotated_at_a_record_boundary_and_no_line_is_lost(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=1000)
    _fill(audit, 200)
    audit.close()

    rotated = rotated_files(path)
    assert len(rotated) >= 3
    assert _numbers(path) == list(range(200)), "every record survives, in order, across the files"
    for file in [*rotated, path]:
        assert file.stat().st_size < 2 * MAX_BYTES
    announced = [r["previous"] for r in _read_all(path) if r["event"] == "audit.rotated"]
    assert announced and all((tmp_path / name).exists() for name in announced)
    assert sorted(announced) == sorted(file.name for file in rotated)


def test_only_the_configured_number_of_older_files_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=2)
    _fill(audit, 300)
    audit.close()

    assert len(rotated_files(path)) == 2
    kept = _numbers(path)
    assert kept == sorted(kept) and kept[-1] == 299, "what is left is the newest part, unbroken at its end"
    assert kept == list(range(kept[0], 300))


def test_files_holding_the_newest_check_outlive_the_keep_count(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=1)
    audit.emit("sync.started", {})
    _fill(audit, 300)
    audit.close()

    assert len(rotated_files(path)) > 1, "the check began in the oldest file, so retention went past keep"
    assert _read_all(path)[0]["event"] == "sync.started"
    assert _numbers(path) == list(range(300))


def test_once_a_newer_check_starts_the_older_check_files_are_released(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=1)
    audit.emit("sync.started", {"which": "old"})
    _fill(audit, 150)
    audit.emit("sync.finished", {})
    audit.emit("sync.started", {"which": "new"})
    _fill(audit, 150, start=150)
    audit.close()

    records = _read_all(path)
    assert [r.get("which") for r in records if r["event"] == "sync.started"] == ["new"], "the old check is gone"
    kept = _numbers(path)
    assert kept[0] <= 150 and kept == list(range(kept[0], 300)), "the whole newest check is kept, unbroken"
    assert kept[0] > 0, "and the old check's own files were deleted"


def test_a_rename_refused_by_the_system_loses_nothing_and_is_tried_again_later(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "photoflow.jsonl"

    def refuse(source: Path, target: Path) -> None:
        raise PermissionError("the file is open in another program")

    monkeypatch.setattr(audit_module, "_rename", refuse)
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=1000)
    _fill(audit, 100)

    assert rotated_files(path) == []
    assert _numbers(path) == list(range(100)), "the writer kept appending to the one file"

    monkeypatch.undo()
    audit_module._shared_for(path)._not_before = 0.0
    _fill(audit, 100, start=100)
    audit.close()

    assert rotated_files(path), "the retry rotated once the file could be renamed"
    assert _numbers(path) == list(range(200))


@pytest.mark.skipif(sys.platform == "win32", reason="renaming a file another handle holds open is what Windows refuses")
def test_a_rotation_made_by_another_process_is_followed(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=100)
    _fill(audit, 5)
    os.rename(path, tmp_path / "photoflow.20260101-000000.jsonl")
    _fill(audit, 100, start=5)
    audit.close()

    assert path.exists(), "the writer reopened a fresh active file"
    assert _numbers(path) == list(range(105))


def test_a_rotation_lock_left_by_a_dead_process_does_not_stop_rotation(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    lock = tmp_path / "photoflow.jsonl.rotating"
    lock.write_text("", encoding="utf-8")
    old = lock.stat().st_mtime - 3600
    os.utime(lock, (old, old))
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=100)
    _fill(audit, 100)
    audit.close()

    assert rotated_files(path)
    assert not lock.exists()


def test_a_fresh_rotation_lock_held_by_another_process_defers_rotation_without_loss(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    (tmp_path / "photoflow.jsonl.rotating").write_text("", encoding="utf-8")
    audit = AuditLog(path, max_bytes=MAX_BYTES, keep=100)
    _fill(audit, 100)
    audit.close()

    assert rotated_files(path) == []
    assert _numbers(path) == list(range(100))


def test_a_replaced_log_is_neither_shared_nor_rotated(tmp_path: Path) -> None:
    path = tmp_path / "once.jsonl"
    audit = AuditLog(path, append=False, max_bytes=MAX_BYTES, keep=1)
    _fill(audit, 100)
    audit.close()

    assert rotated_files(path) == []
    assert len(_numbers(path)) == 100


# -- the level ---------------------------------------------------------------------------


def _events(path: Path) -> list[dict]:
    return _read_all(path)


def test_the_normal_level_leaves_out_lines_that_only_say_nothing_happened(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path)
    audit.emit("variants.item", {"outcome": "present", "file_id": 1})
    audit.emit("variants.item", {"outcome": "hashed", "file_id": 2})
    audit.emit("variants.item", {"outcome": "skipped", "reason": "video", "file_id": 3})
    audit.emit("variants.item", {"outcome": "skipped", "reason": "read_failed", "file_id": 4})
    audit.emit("some.new_event", {"outcome": "present"})
    audit.close()

    assert [(r["event"], r.get("file_id")) for r in _events(path)] == [
        ("variants.item", 2),
        ("variants.item", 4),
        ("some.new_event", None),
    ]


def test_the_detailed_level_writes_every_line(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, level="detailed")
    audit.emit("variants.item", {"outcome": "present", "file_id": 1})
    audit.emit("variants.item", {"outcome": "skipped", "reason": "video", "file_id": 3})
    audit.close()

    assert [r["file_id"] for r in _events(path)] == [1, 3]


def test_an_unknown_level_is_the_normal_level(tmp_path: Path) -> None:
    path = tmp_path / "photoflow.jsonl"
    audit = AuditLog(path, level="verbose")
    audit.emit("export.file", {"outcome": "present"})
    audit.close()

    assert _events(path) == []


def test_the_record_that_opens_a_check_says_what_level_the_check_was_written_at(tmp_path: Path) -> None:
    for level in ("normal", "detailed"):
        path = tmp_path / f"{level}.jsonl"
        audit = AuditLog(path, level=level)
        audit.emit("run.started", {})
        audit.emit("sync.started", {})
        audit.emit("sync.finished", {})
        audit.close()
        said = {r["event"]: r.get("log_level") for r in _events(path)}
        assert said == {"run.started": level, "sync.started": level, "sync.finished": None}


# -- the table against what each pass writes ---------------------------------------------
#
# The expectations here come from the constants each pass writes its lines
# with, not from the table under test: a typo in the table, or a pass that
# renames a value, fails here instead of silently keeping or dropping lines.


def test_every_nothing_changed_outcome_a_pass_writes_is_quiet() -> None:
    quiet = [
        ("classify.item", {"outcome": classify.OUTCOME_PRESENT}),
        ("classify.item", {"outcome": classify.OUTCOME_SKIPPED, "reason": classify.SKIP_VIDEO}),
        ("variants.item", {"outcome": variants.OUTCOME_PRESENT}),
        ("variants.item", {"outcome": variants.OUTCOME_SKIPPED, "reason": variants.SKIP_VIDEO}),
        ("variants.item", {"outcome": variants.OUTCOME_SKIPPED, "reason": variants.SKIP_UNSUPPORTED}),
        ("faces.item", {"outcome": faces.OUTCOME_PRESENT}),
        ("faces.item", {"outcome": faces.OUTCOME_SKIPPED, "reason": faces.SKIP_VIDEO}),
        ("faces.item", {"outcome": faces.OUTCOME_SKIPPED, "reason": faces.SKIP_UNSUPPORTED}),
        ("index.item", {"outcome": semantic.OUTCOME_PRESENT}),
        ("index.item", {"outcome": semantic.OUTCOME_SKIPPED, "reason": semantic.SKIP_VIDEO}),
        ("thumbnails.item", {"outcome": thumbnails.OUTCOME_PRESENT}),
        ("local.item", {"outcome": local.OUTCOME_UNCHANGED}),
        ("local.item", {"outcome": local.OUTCOME_ALREADY_RECORDED}),
        ("local.item", {"outcome": local.OUTCOME_SKIPPED, "reason": local.SKIP_HIDDEN}),
        ("local.item", {"outcome": local.OUTCOME_SKIPPED, "reason": local.SKIP_SYMLINK}),
        ("local.item", {"outcome": local.OUTCOME_SKIPPED, "reason": local.SKIP_NOT_MEDIA}),
        ("verify.item", {"class": str(VerifyClass.OK), "reason": "ok"}),
        ("export.file", {"outcome": export.OUTCOME_PRESENT}),
    ]
    for event, fields in quiet:
        assert is_quiet(event, fields), (event, fields)


def test_every_line_that_records_work_or_a_problem_is_never_quiet() -> None:
    loud = [
        ("classify.item", {"outcome": classify.OUTCOME_JUDGED}),
        ("classify.item", {"outcome": classify.OUTCOME_SKIPPED, "reason": classify.SKIP_NO_THUMBNAIL}),
        ("classify.item", {"outcome": classify.OUTCOME_SKIPPED, "reason": classify.SKIP_READ_FAILED}),
        ("classify.item", {"outcome": classify.OUTCOME_SKIPPED, "reason": classify.SKIP_NO_FACTS}),
        ("variants.item", {"outcome": variants.OUTCOME_HASHED}),
        ("variants.item", {"outcome": variants.OUTCOME_SKIPPED, "reason": variants.SKIP_UNREADABLE}),
        ("variants.item", {"outcome": variants.OUTCOME_SKIPPED, "reason": variants.SKIP_NO_THUMBNAIL}),
        ("variants.item", {"outcome": variants.OUTCOME_SKIPPED, "reason": variants.SKIP_THUMBNAIL_UNREADABLE}),
        ("variants.item", {"outcome": variants.OUTCOME_SKIPPED, "reason": variants.SKIP_READ_FAILED}),
        ("faces.item", {"outcome": faces.OUTCOME_SCANNED}),
        ("faces.item", {"outcome": faces.OUTCOME_SKIPPED, "reason": faces.SKIP_UNREADABLE}),
        ("faces.item", {"outcome": faces.OUTCOME_SKIPPED, "reason": faces.SKIP_NO_THUMBNAIL}),
        ("faces.item", {"outcome": faces.OUTCOME_SKIPPED, "reason": faces.SKIP_DETECT_FAILED}),
        ("index.item", {"outcome": semantic.OUTCOME_CAPTIONED}),
        ("index.item", {"outcome": semantic.OUTCOME_EMBEDDED}),
        ("index.item", {"outcome": semantic.OUTCOME_FAILED}),
        ("index.item", {"outcome": semantic.OUTCOME_SKIPPED, "reason": semantic.SKIP_NO_THUMBNAIL}),
        ("index.item", {"outcome": semantic.OUTCOME_SKIPPED, "reason": semantic.SKIP_PLACEHOLDER}),
        ("index.item", {"outcome": semantic.OUTCOME_SKIPPED, "reason": semantic.SKIP_NO_PROFILE}),
        ("index.item", {"outcome": semantic.OUTCOME_SKIPPED, "reason": semantic.SKIP_NO_ENDPOINT}),
        ("thumbnails.item", {"outcome": thumbnails.OUTCOME_GENERATED}),
        ("thumbnails.item", {"outcome": thumbnails.OUTCOME_PLACEHOLDER}),
        ("thumbnails.item", {"outcome": thumbnails.OUTCOME_MISSING}),
        ("local.item", {"outcome": local.OUTCOME_STAGED}),
        ("local.item", {"outcome": local.OUTCOME_UNREADABLE}),
        ("local.item", {"outcome": local.OUTCOME_COLLISION}),
        ("local.item", {"outcome": local.OUTCOME_FAILED}),
        ("local.item", {"outcome": local.OUTCOME_SKIPPED, "reason": local.SKIP_PARTIAL}),
        ("verify.item", {"class": str(VerifyClass.MISSING)}),
        ("verify.item", {"class": str(VerifyClass.MODIFIED)}),
        ("verify.item", {"class": str(VerifyClass.UNRECORDED)}),
        ("export.file", {"outcome": export.OUTCOME_WRITTEN}),
        ("export.file", {"outcome": export.OUTCOME_FAILED}),
        ("export.file", {"outcome": export.OUTCOME_REMOVED}),
        ("export.file", {"outcome": export.OUTCOME_KEPT}),
        ("asset.failed", {"outcome": "present"}),
        ("local.item", {}),
    ]
    for event, fields in loud:
        assert not is_quiet(event, fields), (event, fields)
