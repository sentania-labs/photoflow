"""`photoflow.batch`: one answer over many files, each through the single action's own path.

Roadmap slice 14. Every test builds a synthetic catalog (held files with
crafted candidate lists, placed files with real bytes under a tmp
library) and runs `run_batch` the way the engine and the console do,
then asserts the catalog, the per-file `review.batch.item` audit lines,
the `review.batch` summary, the report's counts and exit code, and the
console lines. Interruption kills the batch mid-way and the rerun is
shown to touch only what the first run did not.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.batch import (
    ACTION_ACCEPT,
    ACTION_CORRECT,
    ACTION_KIND,
    ACTION_SET,
    ACTION_UNDO,
    OUTCOME_ALREADY,
    OUTCOME_APPLIED,
    OUTCOME_FAILED,
    OUTCOME_REFUSED,
    BatchError,
    BatchReport,
    BatchRequest,
    check_file,
    file_ids_for_filter,
    parse_filter,
    run_batch,
    validate_request,
)
from photoflow.browser import BrowserFilter
from photoflow.catalog import DATE_SOURCE_OWNER, PLACEMENT_DONE, Catalog, DateRow, ReviewRow
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.icloud.adapter import AccountRef

EXIF = '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]'
EXIF_AND_FS = (
    '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"},'
    ' {"source": "filesystem", "key": "mtime", "value": "2025-05-01T00:00:00"}]'
)
FS_ONLY = '[{"source": "filesystem", "key": "mtime", "value": "2025-05-01T00:00:00"}]'


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields: Mapping[str, object]) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
    )


def _write(path: Path, seed: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = f"bytes of {seed}".encode()
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def held(catalog: Catalog, config: cli.Config, name: str, candidates: str, *, reason: str = "low", account: str = "personal") -> int:
    """A staged file held for review with these candidates. Returns its id."""
    path = config.staging_root / account / name
    sha = _write(path, name)
    catalog.record(sha256=sha, path=str(path), account=account, asset_id=f"asset-{name}", byte_size=path.stat().st_size)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    catalog.hold_for_review(ReviewRow(file_id=copy.id, sha256=sha, reason=reason, confidence=reason, candidates_json=candidates))
    return copy.id


def staged(catalog: Catalog, config: cli.Config, name: str, *, account: str = "personal") -> int:
    """A staged file with no hold and no decision."""
    path = config.staging_root / account / name
    sha = _write(path, name)
    catalog.record(sha256=sha, path=str(path), account=account, asset_id=f"asset-{name}", byte_size=path.stat().st_size)
    copy = catalog.copy_for_path(str(path))
    assert copy is not None and copy.id is not None
    return copy.id


def placed(catalog: Catalog, config: cli.Config, name: str, *, chosen: str = "2025-04-12T14:03:00", account: str = "personal") -> int:
    """A file in the library under 2025/04 with a high exif decision and the real bytes on disk."""
    dest = config.library_root / "2025" / "04" / name
    sha = _write(dest, name)
    staging = config.staging_root / account / name
    catalog.record(sha256=sha, path=str(staging), account=account, asset_id=f"asset-{name}", byte_size=dest.stat().st_size)
    copy = catalog.copy_for_path(str(staging))
    assert copy is not None and copy.id is not None
    placement_id = catalog.start_placement(
        file_id=copy.id, sha256=sha, source_path=str(staging), dest_path=dest.as_posix(), reason="high", chosen=chosen
    )
    catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest.as_posix())
    catalog.set_placement_state(placement_id, PLACEMENT_DONE)
    catalog.record_dates([DateRow(file_id=copy.id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json=EXIF)])
    return copy.id


def run(config: cli.Config, request: BatchRequest, *, actions=None) -> tuple[BatchReport, RecordingSink, str]:
    sink = RecordingSink()
    stream = io.StringIO()
    with Catalog(config.catalog_path) as catalog:
        report = run_batch(config, request, catalog=catalog, sink=sink, stream=stream, actions=actions)
    return report, sink, stream.getvalue()


# ----------------------------------------------------------------------
# A mixed selection
# ----------------------------------------------------------------------


def test_accept_over_a_mixed_selection_applies_refuses_and_fails_per_file_with_one_audit_line_each(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        first = held(catalog, config, "IMG_0001.JPG", EXIF)
        second = held(catalog, config, "IMG_0002.JPG", EXIF_AND_FS, reason="conflict")
        no_exif = held(catalog, config, "scan.jpg", FS_ONLY)
        library = placed(catalog, config, "IMG_0009.JPG")
        unheld = staged(catalog, config, "IMG_0010.JPG")
        doomed = held(catalog, config, "IMG_0011.JPG", EXIF)

    def failing(config, copy, request, catalog, sink, stream):
        if copy.id == doomed:
            raise RuntimeError("disk on fire")
        from photoflow.review import accept_candidate

        return accept_candidate(config, file_id=copy.id, source=str(request.value), catalog=catalog, sink=sink, stream=stream)

    ids = (first, second, no_exif, library, 999, unheld, doomed)
    report, sink, out = run(config, BatchRequest(ACTION_ACCEPT, ids, "exif"), actions={ACTION_ACCEPT: failing})

    assert [item.outcome for item in report.items] == [
        OUTCOME_APPLIED, OUTCOME_APPLIED, OUTCOME_REFUSED, OUTCOME_REFUSED, OUTCOME_REFUSED, OUTCOME_REFUSED, OUTCOME_FAILED,
    ]
    reasons = {item.file_id: item.reason for item in report.items}
    assert reasons[no_exif] == "no exif candidate"
    assert reasons[library] == "already placed, use correct"
    assert reasons[999] == "no file with id 999 in the catalog"
    assert reasons[unheld] == "not held for review"
    assert reasons[doomed] == "RuntimeError: disk on fire"
    assert report.counts() == {"requested": 7, "applied": 2, "already_applied": 0, "refused": 4, "failed": 1}
    assert report.refused_ids == (no_exif, library, 999, unheld, doomed), "refused and failed, in request order"
    assert not report.ok and report.status == RunStatus.INCOMPLETE and report.exit_code == ExitCode.INCOMPLETE

    with Catalog(config.catalog_path) as catalog:
        assert catalog.review_for(first).resolved_how == "accepted:exif:DateTimeOriginal"
        assert catalog.review_for(second).resolved_date == "2025-04-12T14:03:00"
        assert not catalog.review_for(no_exif).resolved, "a refused file is untouched"
        assert not catalog.review_for(doomed).resolved, "a failed file is untouched"
        assert catalog.is_placed(catalog.copy_by_id(library))

    items = sink.of("review.batch.item")
    assert [(i["file_id"], i["outcome"]) for i in items] == list(zip(ids, [i.outcome for i in report.items]))
    assert items[2]["reason"] == "no exif candidate" and items[2]["action"] == "accept" and items[2]["value"] == "exif"
    assert items[0]["account"] == "personal" and items[0]["path"].endswith("IMG_0001.JPG")
    assert len(sink.of("review.accepted")) == 2, "the single action's own audit line, once per applied file"
    summary = sink.of("review.batch")
    assert summary == [{
        "action": "accept", "value": "exif", "requested": 7, "applied": 2, "already_applied": 0, "refused": 4, "failed": 1,
        "refused_file_ids": [no_exif, library, 999, unheld, doomed],
    }]
    lines = out.splitlines()
    assert lines[0] == "batch accept candidate exif over 7 files: applied 2, refused 4, failed 1"
    assert lines[1] == f"  refused {no_exif}: no exif candidate"
    assert lines[-1] == f"  failed {doomed}: RuntimeError: disk on fire"
    assert len(lines) == 6


def test_an_interrupted_batch_leaves_every_file_done_or_untouched_and_the_rerun_takes_the_rest(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        ids = tuple(held(catalog, config, f"IMG_{n:04d}.JPG", EXIF) for n in range(1, 6))
    calls: list[int] = []

    def dying(config, copy, request, catalog, sink, stream):
        from photoflow.review import accept_candidate

        calls.append(copy.id)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return accept_candidate(config, file_id=copy.id, source=str(request.value), catalog=catalog, sink=sink, stream=stream)

    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog, pytest.raises(KeyboardInterrupt):
        run_batch(config, BatchRequest(ACTION_ACCEPT, ids, "exif"), catalog=catalog, sink=sink, stream=io.StringIO(), actions={ACTION_ACCEPT: dying})
    with Catalog(config.catalog_path) as catalog:
        resolved = [catalog.review_for(file_id).resolved for file_id in ids]
    assert resolved == [True, True, False, False, False], "two done, three untouched, nothing half way"
    assert [i["outcome"] for i in sink.of("review.batch.item")] == [OUTCOME_APPLIED, OUTCOME_APPLIED]
    assert sink.of("review.batch") == [], "no summary for a batch that did not end"

    report, sink, out = run(config, BatchRequest(ACTION_ACCEPT, ids, "exif"))
    assert [item.outcome for item in report.items] == [OUTCOME_ALREADY, OUTCOME_ALREADY, OUTCOME_APPLIED, OUTCOME_APPLIED, OUTCOME_APPLIED]
    assert report.items[0].reason == "already answered with exif; run photoflow place"
    assert report.ok and report.exit_code == ExitCode.OK
    assert out.splitlines() == ["batch accept candidate exif over 5 files: applied 3, already applied 2, refused 0, failed 0"]
    assert len(sink.of("review.accepted")) == 3, "the two already answered were not answered again"
    with Catalog(config.catalog_path) as catalog:
        assert all(catalog.review_for(file_id).resolved for file_id in ids)
        assert catalog.held_for_review("personal") == []


def test_set_one_date_for_all_and_what_already_answered_means(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = held(catalog, config, "a.jpg", FS_ONLY, reason="no_evidence")
        b = held(catalog, config, "b.jpg", "[]", reason="no_evidence")
        c = held(catalog, config, "c.jpg", EXIF)
        catalog.resolve_review(c, date="2024-01-01T00:00:00", how="accepted:exif:DateTimeOriginal")
        lib = placed(catalog, config, "lib.jpg")

    report, sink, _ = run(config, validate_request(ACTION_SET, "2019-07-04", (a, b, c, lib)))
    assert [i.outcome for i in report.items] == [OUTCOME_APPLIED, OUTCOME_APPLIED, OUTCOME_REFUSED, OUTCOME_REFUSED]
    assert report.items[2].reason == "already answered (2024-01-01T00:00:00, accepted:exif:DateTimeOriginal); run photoflow place"
    assert report.items[3].reason == "already placed, use correct"
    assert len(sink.of("review.set")) == 2
    with Catalog(config.catalog_path) as catalog:
        assert catalog.review_for(a).resolved_date == "2019-07-04T00:00:00" and catalog.review_for(a).resolved_how == "set"

    again, _, out = run(config, validate_request(ACTION_SET, "2019-07-04", (a, b)))
    assert [i.outcome for i in again.items] == [OUTCOME_ALREADY, OUTCOME_ALREADY] and again.ok
    other, _, _ = run(config, validate_request(ACTION_SET, "2019-07-05", (a,)))
    assert other.items[0].outcome == OUTCOME_REFUSED and other.items[0].reason.startswith("already answered (2019-07-04T00:00:00, set)")


def test_set_kind_for_all_respects_the_owners_earlier_word(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        plain = staged(catalog, config, "IMG_0001.PNG")
        already = staged(catalog, config, "IMG_0002.PNG")
        catalog.set_owner_kind(already, "screenshot")
        other = staged(catalog, config, "IMG_0003.PNG")
        catalog.set_owner_kind(other, "photo")
        library = placed(catalog, config, "IMG_0004.PNG")

    report, sink, out = run(config, validate_request(ACTION_KIND, "Screenshot", (plain, already, other, library, 404)))
    assert [i.outcome for i in report.items] == [OUTCOME_APPLIED, OUTCOME_ALREADY, OUTCOME_REFUSED, OUTCOME_APPLIED, OUTCOME_REFUSED]
    assert report.items[1].reason == "owner kind already screenshot"
    assert report.items[2].reason == f"owner kind already set to photo; withdraw it with classify set {other} auto first"
    assert report.request.value == "screenshot", "the word is normalised before anything runs"
    assert len(sink.of("classify.owner")) == 2
    with Catalog(config.catalog_path) as catalog:
        assert catalog.classification_for(plain).owner_kind == "screenshot"
        assert catalog.classification_for(library).owner_kind == "screenshot", "a placed file takes a kind; nothing moves"
        assert catalog.classification_for(other).owner_kind == "photo"
    assert out.splitlines()[0] == "batch set kind screenshot over 5 files: applied 2, already applied 1, refused 2, failed 0"


def test_correct_and_undo_over_placed_files_move_them_by_the_journal_and_refuse_the_rest(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        one = placed(catalog, config, "IMG_0001.JPG")
        two = placed(catalog, config, "IMG_0002.JPG")
        staged_only = held(catalog, config, "IMG_0003.JPG", EXIF)

    report, sink, out = run(config, validate_request(ACTION_CORRECT, "2023-01-05T10:00", (one, two, staged_only)))
    assert [i.outcome for i in report.items] == [OUTCOME_APPLIED, OUTCOME_APPLIED, OUTCOME_REFUSED]
    assert report.items[2].reason == "not placed, use set"
    assert report.items[0].reason.startswith(f"personal: file {one} corrected to 2023-01-05T10:00:00"), "what the action said is kept"
    assert len(sink.of("review.corrected")) == 2
    moved = sorted(path.name for path in (config.library_root / "2023" / "01").iterdir())
    assert moved == ["IMG_0001.JPG", "IMG_0002.JPG"] and not (config.library_root / "2025" / "04").exists() or not list((config.library_root / "2025" / "04").iterdir())
    with Catalog(config.catalog_path) as catalog:
        assert catalog.current_date_for(catalog.copy_by_id(one)).source == DATE_SOURCE_OWNER
        assert not catalog.review_for(staged_only).resolved

    again, _, _ = run(config, validate_request(ACTION_CORRECT, "2023-01-05T10:00", (one, two)))
    assert [i.outcome for i in again.items] == [OUTCOME_ALREADY, OUTCOME_ALREADY] and again.ok
    assert again.items[0].reason == "already corrected to this date"

    undone, sink, out = run(config, validate_request(ACTION_UNDO, None, (one, two, staged_only)))
    assert [i.outcome for i in undone.items] == [OUTCOME_APPLIED, OUTCOME_APPLIED, OUTCOME_REFUSED]
    assert undone.items[2].reason == "no correction to undo"
    assert len(sink.of("review.undone")) == 2
    back = sorted(path.name for path in (config.library_root / "2025" / "04").iterdir())
    assert [name.split("-")[0] for name in back] == ["IMG_0001", "IMG_0002"], "back under 2025/04 with the library's real <stem>-<h8> names"
    assert not list((config.library_root / "2023" / "01").iterdir())
    assert out.splitlines()[0] == "batch undo corrections 1, 2 over 3 files: applied 2, refused 1, failed 0"
    assert undone.request.value == "1,2", "the report's request names the corrections the batch undid"
    nothing, _, _ = run(config, validate_request(ACTION_UNDO, None, (one,)))
    assert nothing.items[0].outcome == OUTCOME_REFUSED and nothing.items[0].reason == "no correction to undo"


def test_a_resumed_undo_batch_undoes_only_the_corrections_it_named(tmp_path: Path) -> None:
    """Peer review of the second commit: each file corrected twice; the undo batch dies after the first file.
    Rerun as the selection bar reruns it (the same files, no pins in the request), the batch resumes the pins
    its open run row kept: the first file (now carrying its older correction) is already applied and the
    second is restored; nothing undoes an older correction on a file the first run finished."""
    from photoflow.batch import BATCH_RUN_ACCOUNT, open_undo_run, pin_undo
    from photoflow.catalog import RUN_COMPLETE, RUN_INCOMPLETE, RUN_KIND_BATCH

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        one = placed(catalog, config, "IMG_0001.JPG")
        two = placed(catalog, config, "IMG_0002.JPG")
    first, _, _ = run(config, validate_request(ACTION_CORRECT, "2023-01-05T10:00", (one, two)))
    second, _, _ = run(config, validate_request(ACTION_CORRECT, "2022-02-01T09:00", (one, two)))
    assert first.ok and second.ok
    with Catalog(config.catalog_path) as catalog:
        newest = {file_id: catalog.active_correction_for(catalog.copy_by_id(file_id)).id for file_id in (one, two)}
    assert sorted(newest.values()) == [3, 4]

    seen: list[BatchRequest] = []

    def dying(config, copy, request, catalog, sink, stream):
        from photoflow.correct import undo_correction

        seen.append(request)
        if len(seen) == 2:
            raise KeyboardInterrupt
        return undo_correction(config, file_id=copy.id, catalog=catalog, sink=sink, stream=stream)

    unpinned = validate_request(ACTION_UNDO, None, (one, two))
    assert unpinned.value is None and unpinned.correction_ids == ()
    with Catalog(config.catalog_path) as catalog, pytest.raises(KeyboardInterrupt):
        run_batch(config, unpinned, catalog=catalog, sink=RecordingSink(), stream=io.StringIO(), actions={ACTION_UNDO: dying})
    pinned = seen[0]
    assert pinned.value == "3,4" and pinned.correction_ids == (3, 4), "the batch pinned itself to the corrections in effect when it started"
    assert pinned.label == "batch undo corrections 3, 4 over 2 files"
    with Catalog(config.catalog_path) as catalog:
        assert catalog.current_date_for(catalog.copy_by_id(one)).chosen == "2023-01-05T10:00:00", "one restored to its first correction"
        assert catalog.current_date_for(catalog.copy_by_id(two)).chosen == "2022-02-01T09:00:00", "two untouched"
        assert pin_undo(catalog, pinned) is pinned, "a pinned request is left as it is"
        open_run = open_undo_run(catalog, unpinned)
        assert open_run is not None and open_run.finished_at is None and open_run.kind == RUN_KIND_BATCH
        assert json.loads(open_run.period) == {"action": "undo", "file_ids": [one, two], "value": "3,4"}
        assert pin_undo(catalog, unpinned) == pinned, "the rerun's request takes the open run's pins"
        assert open_undo_run(catalog, validate_request(ACTION_UNDO, None, (one,))) is None, "another selection is another batch"
        assert open_undo_run(catalog, validate_request(ACTION_UNDO, "1", (one, two))) is None, "other pins are another batch"

    again, sink, out = run(config, unpinned)
    assert again.request == pinned, "the report carries the pins the batch resumed with"
    assert [i.outcome for i in again.items] == [OUTCOME_ALREADY, OUTCOME_APPLIED] and again.ok
    assert again.items[0].reason == "correction 3 already undone"
    assert out.splitlines()[0] == "batch undo corrections 3, 4 over 2 files: applied 1, already applied 1, refused 0, failed 0"
    assert len(sink.of("review.undone")) == 1, "one's older correction was not undone as well"
    with Catalog(config.catalog_path) as catalog:
        for file_id in (one, two):
            assert catalog.current_date_for(catalog.copy_by_id(file_id)).chosen == "2023-01-05T10:00:00"
        assert {file_id: catalog.active_correction_for(catalog.copy_by_id(file_id)).id for file_id in (one, two)} == {one: 1, two: 2}
        runs = catalog.runs_for(BATCH_RUN_ACCOUNT, RUN_KIND_BATCH)
        assert [run.status for run in runs] == [RUN_COMPLETE] and runs[0].finished_at is not None and runs[0].counts["applied"] == 1
        assert open_undo_run(catalog, unpinned) is None, "the batch ended; the next undo over these files is a new one"
        assert pin_undo(catalog, unpinned).value == "1,2"
    assert sorted(path.name.split("-")[0] for path in (config.library_root / "2023" / "01").iterdir()) == ["IMG_0001", "IMG_0002"]

    # A file carrying a correction the batch did not name is refused, not undone; a refusal closes the run incomplete.
    narrow, _, _ = run(config, validate_request(ACTION_UNDO, "1", (one, two)))
    assert [i.outcome for i in narrow.items] == [OUTCOME_APPLIED, OUTCOME_REFUSED]
    assert narrow.items[1].reason == "carries correction 2, not one this batch undoes"
    with Catalog(config.catalog_path) as catalog:
        assert [run.status for run in catalog.runs_for(BATCH_RUN_ACCOUNT, RUN_KIND_BATCH)] == [RUN_INCOMPLETE, RUN_COMPLETE]
        assert open_undo_run(catalog, validate_request(ACTION_UNDO, None, (one, two))) is None
    with pytest.raises(BatchError, match="not one"):
        validate_request(ACTION_UNDO, "1,abc", (one,))
    assert validate_request(ACTION_UNDO, " 7, 3,3 ", (one,)).value == "3,7"


def test_a_correction_interrupted_after_its_decision_is_finished_by_the_rerun(tmp_path: Path, monkeypatch) -> None:
    """Peer review of the second commit: the decision committed, the move did not start. The rerun finds the
    date already the batch's answer but the file under the old folder, moves it, and only then calls it done."""
    from photoflow import correct
    from photoflow.correct import is_settled

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        one = placed(catalog, config, "IMG_0001.JPG")
        two = placed(catalog, config, "IMG_0002.JPG")
    real_move = correct._move_members
    calls: list[int] = []

    def interrupted(members, **kwargs):
        calls.append(len(members))
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real_move(members, **kwargs)

    monkeypatch.setattr(correct, "_move_members", interrupted)
    request = validate_request(ACTION_CORRECT, "2023-01-05T10:00", (one, two))
    with Catalog(config.catalog_path) as catalog, pytest.raises(KeyboardInterrupt):
        run_batch(config, request, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    monkeypatch.setattr(correct, "_move_members", real_move)
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(config.period.timezone)
    with Catalog(config.catalog_path) as catalog:
        stuck = catalog.copy_by_id(two)
        assert catalog.current_date_for(stuck).chosen == "2023-01-05T10:00:00" and stuck.path.startswith((config.library_root / "2025" / "04").as_posix())
        assert not is_settled(catalog, stuck, zone=zone)
        assert is_settled(catalog, catalog.copy_by_id(one), zone=zone)

    report, sink, out = run(config, request)
    assert [i.outcome for i in report.items] == [OUTCOME_ALREADY, OUTCOME_APPLIED] and report.ok
    assert report.items[0].reason == "already corrected to this date"
    assert report.items[1].reason.startswith(f"personal: file {two} moved to ")
    assert out.splitlines()[0] == "batch correct date 2023-01-05T10:00:00 over 2 files: applied 1, already applied 1, refused 0, failed 0"
    assert sink.of("review.corrected") == [], "no second correction was recorded"
    assert [item["reason"] for item in sink.of("place.item")] == ["corrected"]
    assert sorted(path.name.split("-")[0] for path in (config.library_root / "2023" / "01").iterdir()) == ["IMG_0001", "IMG_0002"]
    assert not list((config.library_root / "2025" / "04").iterdir())
    with Catalog(config.catalog_path) as catalog:
        assert is_settled(catalog, catalog.copy_by_id(two), zone=zone)
    settled, _, _ = run(config, request)
    assert [i.outcome for i in settled.items] == [OUTCOME_ALREADY, OUTCOME_ALREADY]

    # The same for an undo: the restored decision recorded, the file still under the corrected folder.
    monkeypatch.setattr(correct, "_move_members", interrupted)
    calls.clear()
    undo = validate_request(ACTION_UNDO, None, (one, two))
    with Catalog(config.catalog_path) as catalog, pytest.raises(KeyboardInterrupt):
        run_batch(config, undo, catalog=catalog, sink=RecordingSink(), stream=io.StringIO())
    monkeypatch.setattr(correct, "_move_members", real_move)
    with Catalog(config.catalog_path) as catalog:
        stuck = catalog.copy_by_id(two)
        assert catalog.current_date_for(stuck).source == "exif" and stuck.path.startswith((config.library_root / "2023" / "01").as_posix())
        assert not is_settled(catalog, stuck, zone=zone)
    restored, sink, out = run(config, undo)
    assert [i.outcome for i in restored.items] == [OUTCOME_ALREADY, OUTCOME_APPLIED] and restored.ok
    assert restored.items[0].reason == "correction 1 already undone" and restored.items[1].reason.startswith(f"personal: file {two} moved to ")
    assert sink.of("review.undone") == [] and [item["reason"] for item in sink.of("place.item")] == ["correction_undone"]
    assert sorted(path.name.split("-")[0] for path in (config.library_root / "2025" / "04").iterdir()) == ["IMG_0001", "IMG_0002"]
    assert not list((config.library_root / "2023" / "01").iterdir())


def test_a_held_live_photo_pair_answered_by_either_half_counts_the_other_as_already_applied(tmp_path: Path) -> None:
    """Peer review of the first commit: `review._resolve` answers both halves at once, and the video half
    has quicktime candidates, not exif. Whichever order the ids come in, the batch exits 0."""
    quicktime = '[{"source": "quicktime", "key": "creationdate", "value": "2025-04-12T14:03:00"}]'
    for order in ("still first", "video first"):
        config = make_config(tmp_path / order.replace(" ", "-"))
        with Catalog(config.catalog_path) as catalog:
            still = held(catalog, config, "IMG_0001.HEIC", EXIF, reason="conflict")
            video = held(catalog, config, "IMG_0001.MOV", quicktime, reason="conflict")
            catalog.record_dates([
                DateRow(file_id=still, sha256=catalog.copy_by_id(still).sha256, confidence="conflict", chosen=None, source=None, candidates_json=EXIF),
                DateRow(file_id=video, sha256=catalog.copy_by_id(video).sha256, confidence="conflict", chosen=None, source=None, candidates_json=quicktime, paired_with=still),
            ])
        ids = (still, video) if order == "still first" else (video, still)
        report, sink, out = run(config, validate_request(ACTION_ACCEPT, "exif", ids))
        assert report.ok, (order, out)
        if order == "still first":
            assert [i.outcome for i in report.items] == [OUTCOME_APPLIED, OUTCOME_ALREADY]
            assert report.items[1].reason == "already answered with exif; run photoflow place"
        else:
            # The video half has no exif candidate of its own: it is looked
            # at again after the still answered for both. Items stay in
            # request order; the audit lines are in the order acted.
            assert [i.outcome for i in report.items] == [OUTCOME_ALREADY, OUTCOME_APPLIED]
            assert [(i["file_id"], i["outcome"]) for i in sink.of("review.batch.item")] == [(still, OUTCOME_APPLIED), (video, OUTCOME_ALREADY)]
        assert report.counts()["requested"] == 2 and len(sink.of("review.batch.item")) == 2
        with Catalog(config.catalog_path) as catalog:
            assert catalog.review_for(still).resolved and catalog.review_for(video).resolved
            assert catalog.review_for(video).resolved_how.startswith("accepted:exif:DateTimeOriginal")

    # A video half alone in the batch, its still not in it: refused, as the single action would.
    config = make_config(tmp_path / "alone")
    with Catalog(config.catalog_path) as catalog:
        still = held(catalog, config, "IMG_0001.HEIC", EXIF, reason="conflict")
        video = held(catalog, config, "IMG_0001.MOV", quicktime, reason="conflict")
        catalog.record_dates([DateRow(file_id=video, sha256=catalog.copy_by_id(video).sha256, confidence="conflict", chosen=None, source=None, candidates_json=quicktime, paired_with=still)])
    report, _, _ = run(config, validate_request(ACTION_ACCEPT, "exif", (video,)))
    assert [i.outcome for i in report.items] == [OUTCOME_REFUSED] and report.items[0].reason == "no exif candidate"
    with Catalog(config.catalog_path) as catalog:
        assert not catalog.review_for(still).resolved


def test_the_single_actions_own_refusal_is_a_refused_item_not_a_crash(tmp_path: Path) -> None:
    """A Live Photo video half whose still is placed: `check_file` lets it through and `accept_candidate` refuses it."""
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        still = placed(catalog, config, "IMG_0001.HEIC")
        video = held(catalog, config, "IMG_0001.MOV", EXIF, reason="conflict")
        catalog.record_dates([DateRow(file_id=video, sha256=catalog.copy_by_id(video).sha256, confidence="conflict", chosen=None, source=None, candidates_json=EXIF, paired_with=still)])
        assert check_file(catalog, BatchRequest(ACTION_ACCEPT, (video,), "exif"), video) == (None, "")
    report, _, _ = run(config, BatchRequest(ACTION_ACCEPT, (video,), "exif"))
    assert report.items[0].outcome == OUTCOME_REFUSED
    assert "video half of a Live Photo whose still is already in the library" in report.items[0].reason


# ----------------------------------------------------------------------
# The words, the filter, the request
# ----------------------------------------------------------------------


def test_validate_request_refuses_what_cannot_run_before_anything_does() -> None:
    with pytest.raises(BatchError, match="no files selected"):
        validate_request(ACTION_ACCEPT, "exif", ())
    with pytest.raises(BatchError, match="accept needs a candidate source"):
        validate_request(ACTION_ACCEPT, "  ", (1,))
    with pytest.raises(BatchError, match="could not read"):
        validate_request(ACTION_SET, "yesterday", (1,))
    with pytest.raises(BatchError, match="set needs a date"):
        validate_request(ACTION_SET, None, (1,))
    with pytest.raises(BatchError, match="not a kind a batch sets"):
        validate_request(ACTION_KIND, "unknown", (1,))
    with pytest.raises(BatchError, match="not a kind a batch sets"):
        validate_request(ACTION_KIND, "auto", (1,))
    with pytest.raises(BatchError, match="not a batch action"):
        validate_request("delete", None, (1,))
    request = validate_request(ACTION_SET, " 2025-04-12 ", ("3", 4))
    assert request == BatchRequest(ACTION_SET, (3, 4), "2025-04-12T00:00:00")
    assert request.label == "batch set date 2025-04-12T00:00:00 over 2 files"
    assert validate_request(ACTION_UNDO, None, (1,)).value is None
    assert validate_request(ACTION_UNDO, "5,3", (1,)).value == "3,5"
    assert BatchRequest(ACTION_UNDO, (1,), None).label == "batch undo correction over 1 file"
    assert BatchRequest(ACTION_ACCEPT, (1,), "exif").label == "batch accept candidate exif over 1 file"


def test_parse_filter_takes_the_browsers_fields_and_file_ids_for_filter_reads_the_catalog(tmp_path: Path) -> None:
    assert parse_filter("state=needs_review, reason=low") == BrowserFilter(state="needs_review", reason="low")
    assert parse_filter("source=personal,year=2025,name=IMG") == BrowserFilter(source="personal", year="2025", name="IMG")
    with pytest.raises(BatchError, match="no key 'colour'"):
        parse_filter("colour=red")
    with pytest.raises(BatchError, match="has no '='"):
        parse_filter("needs_review")
    with pytest.raises(BatchError, match="is empty"):
        parse_filter(" , ")
    with pytest.raises(BatchError, match="narrows nothing"):
        parse_filter("name=")

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        low = held(catalog, config, "a.jpg", EXIF, reason="low")
        conflict = held(catalog, config, "b.jpg", EXIF, reason="conflict")
        staged(catalog, config, "c.jpg")
        lib = placed(catalog, config, "d.jpg")
        assert set(file_ids_for_filter(config, catalog, BrowserFilter(state="needs_review"))) == {low, conflict}
        assert file_ids_for_filter(config, catalog, BrowserFilter(reason="conflict")) == (conflict,)
        assert file_ids_for_filter(config, catalog, BrowserFilter(state="placed")) == (lib,)
        assert file_ids_for_filter(config, catalog, BrowserFilter(name="zzz")) == ()


def test_file_ids_for_filter_selects_by_an_approved_person_like_the_browser(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        with_alice = placed(catalog, config, "a.jpg")
        placed(catalog, config, "b.jpg")
        conn = catalog.conn
        conn.execute("INSERT INTO people (id, name, state, created_at, updated_at) VALUES (1, 'Alice', 'approved', 'now', 'now')")
        conn.execute(
            "INSERT INTO faces (id, file_id, sha256, provider, model, version, box_json, landmarks_json, score, embedding, "
            "crop_key, description, described_by, detected_at) VALUES (1, ?, 'x', 'p', 'm', '1', '[0,0,1,1]', '[]', 0.9, x'00', 'k', '', '', 'now')",
            (with_alice,),
        )
        conn.execute("INSERT INTO person_faces (face_id, person_id, state, set_at) VALUES (1, 1, 'approved', 'now')")
        assert file_ids_for_filter(config, catalog, BrowserFilter(person="Alice")) == (with_alice,)


# ----------------------------------------------------------------------
# The console
# ----------------------------------------------------------------------


def write_config(tmp_path: Path) -> Path:
    root = tmp_path.as_posix()
    (tmp_path / "config.toml").write_text(
        f"""
[paths]
staging_root = "{root}/staging"
catalog = "{root}/catalog.sqlite"
audit_log_dir = "{root}/audit"
library_root = "{root}/library"

[period]
timezone = "America/Chicago"

[[accounts]]
name = "personal"
apple_id = "p@example.invalid"
session_dir = "{root}/sessions/personal"
""",
        encoding="utf-8",
    )
    return tmp_path / "config.toml"


def test_the_batch_forms_through_main_print_the_summary_and_exit_non_zero_when_anything_was_refused(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    config = cli.load_config(config_path)
    with Catalog(config.catalog_path) as catalog:
        a = held(catalog, config, "a.jpg", EXIF)
        b = held(catalog, config, "b.jpg", EXIF, reason="conflict")
        c = held(catalog, config, "c.jpg", FS_ONLY, reason="no_evidence")
        lib = placed(catalog, config, "lib.jpg")

    stream = io.StringIO()
    code = cli.main(["--config", str(config_path), "review", "accept", "--source", "exif", "--ids", str(a), str(b), str(c)], stream=stream)
    assert code == 3, stream.getvalue()
    assert stream.getvalue().splitlines() == [
        "batch accept candidate exif over 3 files: applied 2, refused 1, failed 0",
        f"  refused {c}: no exif candidate",
    ]

    stream = io.StringIO()
    code = cli.main(["--config", str(config_path), "review", "set", "--filter", "state=needs_review,reason=no_evidence", "--date", "2019-07-04"], stream=stream)
    assert code == 0, stream.getvalue()
    assert stream.getvalue().splitlines() == [
        "filter state=needs_review,reason=no_evidence: 1 file",
        "batch set date 2019-07-04T00:00:00 over 1 file: applied 1, refused 0, failed 0",
    ]

    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "classify", "set", "--kind", "document", "--ids", str(a), str(c), str(lib)], stream=stream) == 0
    assert "batch set kind document over 3 files: applied 3" in stream.getvalue()

    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "review", "set", "--correct", "--date", "2023-01-05", "--ids", str(lib), str(a)], stream=stream) == 3
    assert f"  refused {a}: not placed, use set" in stream.getvalue()
    moved = list((config.library_root / "2023" / "01").iterdir())
    assert len(moved) == 1 and moved[0].name.startswith("lib-") and moved[0].is_file(), "the slice 12 move, under the library's real name"

    # Undo as a batch: pinned to the correction in effect, the resume form printed first, the held file refused.
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "review", "undo", "--ids", str(lib), str(a)], stream=stream) == 3
    assert stream.getvalue().splitlines() == [
        "undoing correction 1; to resume this batch after an interruption, rerun it with --correction 1",
        "batch undo correction 1 over 2 files: applied 1, refused 1, failed 0",
        f"  refused {a}: no correction to undo",
    ]
    back = list((config.library_root / "2025" / "04").iterdir())
    assert len(back) == 1 and back[0].name.startswith("lib-"), "moved back by the journal"
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "review", "undo", "--correction", "1", "--ids", str(lib)], stream=stream) == 0
    assert stream.getvalue().splitlines() == ["batch undo correction 1 over 1 file: applied 0, already applied 1, refused 0, failed 0"]
    # A batch interrupted earlier (its run row open) is resumed with its pins, as the selection bar's rerun is.
    from photoflow.batch import BATCH_RUN_ACCOUNT
    from photoflow.catalog import RUN_KIND_BATCH

    with Catalog(config.catalog_path) as catalog:
        catalog.start_run(account=BATCH_RUN_ACCOUNT, period=json.dumps({"action": "undo", "file_ids": [lib], "value": "1"}), kind=RUN_KIND_BATCH)
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "review", "undo", "--ids", str(lib)], stream=stream) == 0
    assert stream.getvalue().splitlines() == [
        "resuming the batch interrupted earlier: undoing correction 1",
        "batch undo correction 1 over 1 file: applied 0, already applied 1, refused 0, failed 0",
    ]
    with Catalog(config.catalog_path) as catalog:
        assert all(run.finished_at is not None for run in catalog.runs_for(BATCH_RUN_ACCOUNT, RUN_KIND_BATCH))

    # The single forms still work, and a half-given form is refused with exit 1.
    stream = io.StringIO()
    assert cli.main(["--config", str(config_path), "classify", "set", str(a), "photo"], stream=stream) == 0
    for argv, words in (
        (["review", "set", "--ids", str(a)], "set needs a date"),
        (["review", "set", str(a)], "review set needs ID and a date"),
        (["review", "accept", str(a)], "review accept needs ID and a source"),
        (["review", "accept", "--ids", str(a)], "accept needs a candidate source"),
        (["review", "accept", "--source", "exif", "--ids", str(a), "--filter", "state=placed"], "exactly one of --ids and --filter"),
        (["review", "accept", "--source", "exif", "--filter", "name=nothing-here"], "no file matches the filter"),
        (["review", "accept", "--source", "exif", "--filter", "colour=red"], "no key 'colour'"),
        (["classify", "set", "--ids", str(a)], "not a kind a batch sets"),
        (["classify", "set", str(a)], "classify set needs ID KIND"),
        (["classify", "set", str(a), "photo", "--ids", str(c), "--kind", "photo"], "not both"),
        (["review", "accept", str(a), "exif", "--ids", str(c), "--source", "exif"], "not both"),
        (["review", "undo"], "review undo needs ID, or --ids or --filter"),
        (["review", "undo", str(lib), "--ids", str(lib)], "not both"),
        (["review", "undo", "--filter", "state=corrected"], "no file matches the filter"),
    ):
        stream = io.StringIO()
        assert cli.main(["--config", str(config_path), *argv], stream=stream) == 1, argv
        assert words in stream.getvalue(), (argv, stream.getvalue())

    records = [json.loads(line) for line in (config.audit_log_dir / cli.AUDIT_LOG_NAME).read_text(encoding="utf-8").splitlines()]
    assert [r["event"] for r in records if r["event"] == "review.batch"] == ["review.batch"] * 7
    items = [r for r in records if r["event"] == "review.batch.item"]
    assert len(items) == 3 + 1 + 3 + 2 + 2 + 1 + 1
    assert {r["outcome"] for r in items} == {OUTCOME_APPLIED, OUTCOME_REFUSED, OUTCOME_ALREADY}
    assert [r["value"] for r in records if r["event"] == "review.batch"][-3:] == ["1", "1", "1"], "the undo batches' pins are in the audit"


# ----------------------------------------------------------------------
# The engine
# ----------------------------------------------------------------------


def test_the_batch_job_runs_the_real_batch_on_the_workers_catalog_and_returns_the_report(tmp_path: Path) -> None:
    from photoflow.gui.engine import EVERY_SOURCE, EngineCallbacks, Job, JobKind, RunEngine
    from photoflow.gui.prompts import PromptBroker

    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        a = held(catalog, config, "a.jpg", EXIF)
        b = held(catalog, config, "b.jpg", FS_ONLY)
    results: list = []
    engine = RunEngine(
        config, PromptBroker(lambda request: None), EngineCallbacks(on_job_finished=results.append),
        run_auth=lambda *x, **k: RunStatus.OK, run_download=lambda *x, **k: None, next_run=lambda: None,
    )
    try:
        request = BatchRequest(ACTION_ACCEPT, (a, b), "exif")
        job = Job(JobKind.BATCH, EVERY_SOURCE, batch=request)
        assert job.label == "batch accept candidate exif over 2 files"
        assert JobKind.BATCH not in JobKind.QUIET and JobKind.BATCH not in JobKind.BACKGROUND
        engine.submit(job)
        deadline = time.monotonic() + 5
        while len(results) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
    finally:
        engine.close(5)
    assert len(results) == 1
    result = results[0]
    assert isinstance(result.payload, BatchReport)
    assert result.payload.applied == 1 and result.payload.refused == 1 and result.payload.refused_ids == (b,)
    assert not result.ok and result.exit_code == ExitCode.INCOMPLETE and result.status == RunStatus.INCOMPLETE
    assert result.message == "batch accept candidate exif over 2 files: applied 1, refused 1, failed 0"
    with Catalog(config.catalog_path) as catalog:
        assert catalog.review_for(a).resolved and not catalog.review_for(b).resolved
    audit = (config.audit_log_dir / cli.AUDIT_LOG_NAME).read_text(encoding="utf-8")
    assert audit.count('"review.batch.item"') == 2 and '"review.batch"' in audit

    with pytest.raises(ValueError, match="needs a batch request"):
        Job(JobKind.BATCH, EVERY_SOURCE)
    with pytest.raises(ValueError, match="takes no batch request"):
        Job(JobKind.BROWSER, EVERY_SOURCE, batch=BatchRequest(ACTION_UNDO, (1,)))
