"""`photoflow.inspector` on synthetic catalogs, and the inspect and filtered browser jobs on the engine. No Qt.

The inspector pane renders `InspectorFacts.lines()`; these tests state
what those lines say for a file in each state the catalog can hold
(staged and undecided, placed, held with candidates, a duplicate kept
out of the library, a Live Photo pair, missing after a verify, a stale
decision), that the audit lines come back newest first by file id, and
that the two actions a held file accepts from the inspector run through
the engine on the worker's catalog exactly as the Dashboard's do.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from photoflow import cli
from photoflow.browser import BrowserFilter, BrowserIndex
from photoflow.catalog import PLACEMENT_DONE, PLACEMENT_INTENT, Catalog, DateRow, ReviewRow, VerifyResultRow
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.engine import EngineCallbacks, Job, JobKind, RunEngine
from photoflow.gui.prompts import PromptBroker
from photoflow.gui.review_model import NeedsReviewModel
from photoflow.icloud.adapter import AccountRef
from photoflow.inspector import AuditLine, InspectorFacts, RelatedCopy, build_inspector, read_audit_lines
from photoflow.local import LocalSourceRef

TIMEOUT = 5.0
CANDIDATES = (
    '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"},'
    ' {"source": "icloud_asset_date", "key": "asset_date", "value": "2025-05-01T00:00:00+00:00"}]'
)


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s1"),),
        period=cli.PeriodConfig(timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        local_sources=(LocalSourceRef(name="exports", path=tmp_path / "source"),),
    )


def record(catalog: Catalog, path: str, sha: str, *, account: str = "personal", asset_id: str | None = None, role: str = "original", size: int = 2048):
    catalog.record(sha256=sha * 64, path=path, account=account, asset_id=asset_id or Path(path).stem, byte_size=size, role=role)
    copy = catalog.copy_for_path(path)
    assert copy is not None
    return copy


def labels(facts: InspectorFacts, label: str) -> list[str]:
    return [value for key, value in facts.lines() if key == label]


def line(facts: InspectorFacts, label: str) -> str:
    [value] = labels(facts, label)
    return value


# ----------------------------------------------------------------------
# facts per state
# ----------------------------------------------------------------------


def test_a_staged_undecided_file_shows_its_catalog_facts_and_nothing_it_does_not_have(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, "/staging/personal/IMG_0001.HEIC", "a", asset_id="A1")
        facts = build_inspector(config, catalog, copy.id)
        assert build_inspector(config, catalog, 999) is None

    assert facts is not None
    assert (facts.name, facts.account, facts.asset_id, facts.role, facts.sha256) == ("IMG_0001.HEIC", "personal", "A1", "original", "a" * 64)
    assert (facts.placed, facts.staging_path, facts.library_path, facts.byte_size) == (False, "/staging/personal/IMG_0001.HEIC", None, 2048)
    assert facts.media == "photo" and facts.confidence is None and not facts.held and facts.pair is None
    assert facts.group == (RelatedCopy(copy.id, "personal", "original", "/staging/personal/IMG_0001.HEIC", False),)
    assert facts.verify_class is None and facts.audit == () and facts.audit_error is None
    assert facts.review_item is None
    assert facts.lines() == [
        ("File", "IMG_0001.HEIC"),
        ("State", "in staging, date not decided"),
        ("Source", "personal, asset A1, original"),
        ("Type", "photo"),
        ("Size", "2.0 KB"),
        ("SHA-256", "a" * 64),
        ("Staging path", "/staging/personal/IMG_0001.HEIC"),
        ("Library path", "not placed"),
        ("Date", "not decided yet (run dates)"),
        ("Kind", "not judged yet (run classify)"),
        ("Verify", "never verified"),
        ("Book year", "none (no date, held, or set aside; rebuilt after place)"),
        ("Albums", "none"),
        ("Events", "none"),
        ("PhotoFlow noticed", "none"),
        ("Faces", "not scanned (the faces pass runs with [ai] enabled and a faces provider)"),
    ]


def test_a_placed_file_names_both_paths_its_decision_and_the_journal(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, "/staging/personal/IMG_0002.JPG", "b")
        catalog.record_dates([
            DateRow(file_id=copy.id, sha256=copy.sha256, confidence="high", chosen="2025-04-12T14:03:00", source="exif",
                    candidates_json=CANDIDATES, note="offset read in America/Chicago", content_identifier="CID-2")
        ])
        placement_id = catalog.start_placement(
            file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path="/library/2025/04/IMG_0002-bbbbbbbb.JPG",
            reason="high", chosen="2025-04-12T14:03:00",
        )
        catalog.record_placed(placement_id, file_id=copy.id, dest_path="/library/2025/04/IMG_0002-bbbbbbbb.JPG")
        catalog.set_placement_state(placement_id, PLACEMENT_DONE)
        catalog.record_verify_results([VerifyResultRow(file_id=copy.id, sha256=copy.sha256, verify_class="ok", reason="hash_match", run_id=3)])
        facts = build_inspector(config, catalog, copy.id)

    assert facts.placed and facts.library_path == "/library/2025/04/IMG_0002-bbbbbbbb.JPG"
    assert facts.staging_path == "/staging/personal/IMG_0002.JPG", "the journal remembers where it came from"
    assert line(facts, "State") == "placed in the library"
    assert line(facts, "Date") == "2025-04-12T14:03:00 (high, from exif)"
    assert line(facts, "Date note") == "offset read in America/Chicago"
    assert labels(facts, "Candidate") == ["exif:DateTimeOriginal 2025-04-12T14:03:00", "icloud_asset_date:asset_date 2025-05-01T00:00:00+00:00"]
    assert line(facts, "Content identifier") == "CID-2"
    assert line(facts, "Placement").startswith("done (high) to /library/2025/04/IMG_0002-bbbbbbbb.JPG, ")
    assert facts.placement_history == 1 and facts.placement_state == "done"
    assert line(facts, "Verify").startswith("ok (hash_match), ")
    assert facts.verify_class == "ok" and not facts.verify_stale


def test_a_held_file_is_the_needs_review_row_with_its_candidates(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, "/staging/personal/IMG_0003.HEIC", "c")
        catalog.record_dates([DateRow(file_id=copy.id, sha256=copy.sha256, confidence="conflict", chosen=None, source=None, candidates_json=CANDIDATES)])
        catalog.hold_for_review(ReviewRow(file_id=copy.id, sha256=copy.sha256, reason="conflict", confidence="conflict", candidates_json=CANDIDATES, note="two sources"))
        held = build_inspector(config, catalog, copy.id)
        catalog.resolve_review(copy.id, date="2025-04-12T14:03:00", how="set")
        answered = build_inspector(config, catalog, copy.id)

    assert held.held and held.review_reason == "conflict" and "disagree" in held.review_message
    assert line(held, "State") == "Needs Review (conflict)"
    assert line(held, "Date") == "none (conflict, from no source)"
    assert line(held, "Review").startswith("held: ") and line(held, "Review note") == "two sources"
    item = held.review_item
    assert item is not None and (item.file_id, item.source, item.reason, item.note) == (copy.id, "personal", "conflict", "two sources")
    assert item.candidate_labels == ("exif:DateTimeOriginal", "icloud_asset_date:asset_date")

    assert not answered.held and answered.review_item is None
    assert line(answered, "Review").startswith("answered: ")
    assert line(answered, "Review answer") == "2025-04-12T14:03:00 (set)"
    assert line(answered, "State") == "in staging, waiting for a place run"


def test_a_duplicate_names_the_library_copy_and_every_member_of_its_group(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        kept = record(catalog, "/staging/personal/IMG_0004.JPG", "d")
        placement_id = catalog.start_placement(file_id=kept.id, sha256=kept.sha256, source_path=kept.path, dest_path="/library/2025/04/IMG_0004-dddddddd.JPG", reason="high", chosen="2025-04-12T14:03:00")
        catalog.record_placed(placement_id, file_id=kept.id, dest_path="/library/2025/04/IMG_0004-dddddddd.JPG")
        catalog.set_placement_state(placement_id, PLACEMENT_DONE)
        dup = record(catalog, "/staging/exports/copy.jpg", "d", account="exports")
        catalog.record_dates([DateRow(file_id=dup.id, sha256=dup.sha256, confidence="high", chosen="2025-04-12T14:03:00", source="exif", candidates_json="[]")])
        catalog.mark_duplicate(dup.id, sha256=dup.sha256, duplicate_of=kept.id, library_path="/library/2025/04/IMG_0004-dddddddd.JPG")
        third = record(catalog, "/staging/exports/again.jpg", "d", account="exports")
        facts = build_inspector(config, catalog, dup.id)
        lead = build_inspector(config, catalog, kept.id)

    assert facts.duplicate_of == kept.id and facts.duplicate_library_path == "/library/2025/04/IMG_0004-dddddddd.JPG"
    assert line(facts, "State") == f"duplicate, kept in staging (the library holds file {kept.id})"
    assert [c.file_id for c in facts.group] == [kept.id, dup.id, third.id]
    assert line(facts, "Duplicate group") == "3 copies of these bytes"
    assert labels(facts, "Copy") == [
        f"file {kept.id}, personal, library: /library/2025/04/IMG_0004-dddddddd.JPG",
        f"file {dup.id}, exports, staging: /staging/exports/copy.jpg (this file)",
        f"file {third.id}, exports, staging: /staging/exports/again.jpg",
    ]
    assert line(facts, "Library copy") == "/library/2025/04/IMG_0004-dddddddd.JPG"
    assert lead.duplicate_of is None and len(lead.group) == 3 and lead.placed


def test_a_live_photo_pair_names_its_other_half_from_either_side(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        still = record(catalog, "/staging/personal/IMG_0005.HEIC", "e", asset_id="A5")
        video = record(catalog, "/staging/personal/IMG_0005.MOV", "f", asset_id="A5", role="complement")
        by_asset_still = build_inspector(config, catalog, still.id)
        by_asset_video = build_inspector(config, catalog, video.id)
        # Then the decision pairs them explicitly, as `photoflow dates` does.
        catalog.record_dates([
            DateRow(file_id=still.id, sha256=still.sha256, confidence="high", chosen="2026-10-05T12:00:00", source="exif", candidates_json="[]", content_identifier="CID-5"),
            DateRow(file_id=video.id, sha256=video.sha256, confidence="high", chosen="2026-10-05T12:00:00", source="still", candidates_json="[]", content_identifier="CID-5", paired_with=still.id),
        ])
        local_still = record(catalog, "/staging/exports/live.jpg", "g", account="exports", asset_id="g" * 64)
        local_video = record(catalog, "/staging/exports/live.mov", "h", account="exports", asset_id="h" * 64)
        catalog.record_dates([
            DateRow(file_id=local_video.id, sha256=local_video.sha256, confidence="high", chosen="2026-10-05T12:00:00", source="still", candidates_json="[]", paired_with=local_still.id),
        ])
        decided_still = build_inspector(config, catalog, still.id)
        decided_video = build_inspector(config, catalog, video.id)
        local_still_facts = build_inspector(config, catalog, local_still.id)
        local_video_facts = build_inspector(config, catalog, local_video.id)

    assert by_asset_still.pair.file_id == video.id and by_asset_still.media == "live"
    assert by_asset_video.pair.file_id == still.id and by_asset_video.media == "live"
    assert line(by_asset_still, "Live Photo") == f"video half is file {video.id}: /staging/personal/IMG_0005.MOV"
    assert line(by_asset_video, "Live Photo") == f"still is file {still.id}: /staging/personal/IMG_0005.HEIC"
    assert decided_still.pair.file_id == video.id and decided_video.pair.file_id == still.id
    assert line(decided_still, "Type") == "Live Photo"
    assert local_video_facts.pair.file_id == local_still.id, "paired by the decision"
    assert local_still_facts.pair.file_id == local_video.id, "and found from the still through the decision that names it"


def test_a_missing_file_a_stale_decision_and_an_open_placement_are_said_plainly(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, "/staging/personal/IMG_0006.JPG", "i")
        catalog.record_dates([DateRow(file_id=copy.id, sha256="9" * 64, confidence="high", chosen="2020-01-01T00:00:00", source="exif", candidates_json="[]")])
        catalog.record_verify_results([VerifyResultRow(file_id=copy.id, sha256=copy.sha256, verify_class="missing", reason="file_missing", run_id=4)])
        catalog.start_placement(file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path="/library/2020/01/IMG_0006-iiiiiiii.JPG", reason="high", chosen="2020-01-01T00:00:00")
        facts = build_inspector(config, catalog, copy.id)
        catalog.record_verify_results([VerifyResultRow(file_id=copy.id, sha256="8" * 64, verify_class="ok", reason="hash_match", run_id=5)])
        stale_verify = build_inspector(config, catalog, copy.id)

    assert facts.date_stale and line(facts, "Date") == "2020-01-01T00:00:00 (high, from exif) (made from other bytes; undecided now)"
    assert facts.verify_class == "missing" and line(facts, "Verify").startswith("missing (file_missing), ")
    assert facts.placement_state == PLACEMENT_INTENT and facts.library_path == "/library/2020/01/IMG_0006-iiiiiiii.JPG"
    assert line(facts, "State") == "placement in progress (intent)"
    assert stale_verify.verify_stale and line(stale_verify, "Verify").endswith("(checked as other bytes)")


# ----------------------------------------------------------------------
# the audit log
# ----------------------------------------------------------------------


def test_audit_lines_come_back_newest_first_by_file_id_and_survive_a_bad_line(tmp_path: Path) -> None:
    log = tmp_path / "photoflow.jsonl"
    records = [
        {"event": "asset.downloaded", "ts": "2026-10-01T10:00:00.000Z", "run_id": "r1", "file_id": 12, "path": "/s/a.jpg", "byte_size": 10},
        {"event": "dates.item", "ts": "2026-10-01T10:00:01.000Z", "run_id": "r1", "file_id": 123, "confidence": "high"},
        {"event": "dates.item", "ts": "2026-10-01T10:00:02.000Z", "run_id": "r1", "file_id": 12, "confidence": "low", "candidates": [{"source": "exif"}]},
        {"event": "place.item", "ts": "2026-10-01T10:00:03.000Z", "run_id": "r2", "account": "personal", "file_id": 12},
        {"event": "verify.item", "ts": "2026-10-01T10:00:04.000Z", "run_id": "r3", "path": "/s/a.jpg"},
    ]
    text = "\n".join(json.dumps(r) for r in records[:3]) + "\n{not json, a crash mid-write\n" + "\n".join(json.dumps(r) for r in records[3:]) + "\n"
    log.write_text(text, encoding="utf-8")

    lines = read_audit_lines(log, 12)
    assert [entry.event for entry in lines] == ["place.item", "dates.item", "asset.downloaded"], "newest first, file 123 is not file 12"
    assert lines[0] == AuditLine(ts="2026-10-01T10:00:03.000Z", event="place.item", fields={"account": "personal"})
    assert lines[1].summary == 'dates.item confidence=low candidates=[{"source": "exif"}]'
    assert lines[2].summary == "asset.downloaded path=/s/a.jpg byte_size=10"
    assert read_audit_lines(log, 12, limit=1) == (lines[0],)
    assert read_audit_lines(log, 999) == () and read_audit_lines(tmp_path / "absent.jsonl", 12) == ()


def test_the_inspector_reads_the_configured_log_and_reports_one_it_cannot_read(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    log = tmp_path / "audit" / cli.AUDIT_LOG_NAME
    log.parent.mkdir()
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, "/staging/personal/IMG_0007.JPG", "j")
        log.write_text(json.dumps({"event": "asset.downloaded", "ts": "t1", "run_id": "r", "file_id": copy.id}) + "\n", encoding="utf-8")
        facts = build_inspector(config, catalog, copy.id, audit_path=log)
        log.unlink()
        log.mkdir()
        broken = build_inspector(config, catalog, copy.id, audit_path=log)
    assert [entry.event for entry in facts.audit] == ["asset.downloaded"] and facts.audit_error is None
    assert facts.audit_folder is None and broken.audit_folder == str(log.parent)
    assert broken.audit == () and broken.audit_error == (
        "Could not read the audit record because its location is occupied or unreadable, "
        "for example a folder is using the same name as the record."
    )


# ----------------------------------------------------------------------
# through the engine
# ----------------------------------------------------------------------


class Finished:
    def __init__(self) -> None:
        self.results: list = []

    def wait(self, count: int) -> list:
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            if len(self.results) >= count:
                return self.results
            time.sleep(0.005)
        raise AssertionError(f"only {len(self.results)} jobs finished, wanted {count}")


def engine_for(config: cli.Config, finished: Finished) -> RunEngine:
    return RunEngine(
        config,
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.results.append),
        run_auth=lambda *a, **k: RunStatus.OK,
        run_download=lambda *a, **k: None,
        next_run=lambda: None,
    )


def held_catalog(config: cli.Config) -> int:
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, str(config.staging_root / "personal" / "IMG_0008.HEIC"), "k")
        catalog.hold_for_review(ReviewRow(file_id=copy.id, sha256=copy.sha256, reason="conflict", confidence="conflict", candidates_json=CANDIDATES))
        return copy.id


def test_the_inspect_job_returns_the_facts_with_the_audit_lines_from_the_real_log(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    file_id = held_catalog(config)
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    (config.audit_log_dir / cli.AUDIT_LOG_NAME).write_text(
        json.dumps({"event": "asset.downloaded", "ts": "t0", "run_id": "r", "file_id": file_id, "restored": False}) + "\n", encoding="utf-8"
    )
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        job = Job(JobKind.INSPECT, "personal", file_id=file_id)
        assert job.label == f"inspect {file_id}" and JobKind.INSPECT in JobKind.QUERIES and JobKind.INSPECT in JobKind.QUIET
        engine.submit(job)
        engine.submit(Job(JobKind.INSPECT, "personal", file_id=4242))
        results = finished.wait(2)
    finally:
        engine.close(TIMEOUT)
    assert results[0].ok and isinstance(results[0].payload, InspectorFacts)
    facts = results[0].payload
    assert facts.file_id == file_id and facts.held and [entry.event for entry in facts.audit] == ["asset.downloaded"]
    assert results[1].ok and results[1].payload is None, "an id the catalog does not have is no facts, not a failure"
    with Catalog(config.catalog_path) as catalog:
        assert catalog.last_run("personal", None) is None, "a read, no run row"


def test_set_and_accept_from_the_inspector_run_the_real_review_on_the_workers_catalog(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    file_id = held_catalog(config)
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        engine.submit(Job(JobKind.INSPECT, "personal", file_id=file_id))
        facts = finished.wait(1)[0].payload
        model = NeedsReviewModel(engine.submit)
        model.replace([facts.review_item])
        model.accept(file_id, "icloud_asset_date:asset_date")
        result = finished.wait(2)[1]
        assert result.ok and result.job.kind == JobKind.REVIEW_ACCEPT
        engine.submit(Job(JobKind.INSPECT, "personal", file_id=file_id))
        after = finished.wait(3)[2].payload
    finally:
        engine.close(TIMEOUT)
    assert after.review_resolved_date == "2025-05-01T00:00:00+00:00" and after.review_resolved_how == "accepted:icloud_asset_date:asset_date"
    assert not after.held and after.review_item is None

    config2 = make_config(tmp_path / "second")
    file_id2 = held_catalog(config2)
    finished2 = Finished()
    engine2 = engine_for(config2, finished2)
    try:
        engine2.submit(Job(JobKind.INSPECT, "personal", file_id=file_id2))
        facts2 = finished2.wait(1)[0].payload
        model2 = NeedsReviewModel(engine2.submit)
        model2.replace([facts2.review_item])
        model2.set_date(file_id2, "2025-04-12T14:03")
        result2 = finished2.wait(2)[1]
    finally:
        engine2.close(TIMEOUT)
    assert result2.ok and result2.job.kind == JobKind.REVIEW_SET
    with Catalog(config2.catalog_path) as catalog:
        assert catalog.review_for(file_id2).resolved_date == "2025-04-12T14:03:00"
    audit = (config2.audit_log_dir / cli.AUDIT_LOG_NAME).read_text(encoding="utf-8")
    assert "review.set" in audit


def test_the_browser_job_carries_the_filter_to_the_real_query(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        record(catalog, "/staging/personal/one.jpg", "a")
        record(catalog, "/staging/exports/two.jpg", "b", account="exports")
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        job = Job(JobKind.BROWSER, "*", filter=BrowserFilter(source="exports"))
        assert job.label == "read browser (filtered)" and Job(JobKind.BROWSER, "*").label == "read browser"
        engine.submit(job)
        engine.submit(Job(JobKind.BROWSER, "*"))
        results = finished.wait(2)
    finally:
        engine.close(TIMEOUT)
    narrowed, whole = results[0].payload, results[1].payload
    assert isinstance(narrowed, BrowserIndex) and [item.name for item in narrowed.items] == ["two.jpg"]
    assert (narrowed.total, narrowed.matched, whole.total, whole.matched) == (2, 1, 2, 2)
    assert narrowed.filter == BrowserFilter(source="exports") and not whole.filter.active


def test_jobs_refuse_a_filter_or_a_missing_id_where_they_make_no_sense() -> None:
    import pytest

    with pytest.raises(ValueError):
        Job(JobKind.INSPECT, "personal")
    with pytest.raises(ValueError):
        Job(JobKind.DASHBOARD, "*", filter=BrowserFilter(name="x"))
    assert Job(JobKind.BROWSER, "*", filter=None) == Job(JobKind.BROWSER, "*")


# ----------------------------------------------------------------------
# slice 12: the correction item, the chain, the undo job
# ----------------------------------------------------------------------


def placed_catalog(config: cli.Config, *, corrected: bool) -> int:
    from photoflow.catalog import DATE_SOURCE_OWNER

    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, str(config.staging_root / "personal" / "IMG_0009.HEIC"), "p")
        dest = (config.library_root / "2025" / "04" / "IMG_0009-pppppppp.heic").as_posix()
        placement_id = catalog.start_placement(file_id=copy.id, sha256=copy.sha256, source_path=copy.path, dest_path=dest, reason="high", chosen="2025-04-12T14:03:00")
        catalog.record_placed(placement_id, file_id=copy.id, dest_path=dest)
        catalog.set_placement_state(placement_id, PLACEMENT_DONE)
        catalog.record_dates([DateRow(file_id=copy.id, sha256=copy.sha256, confidence="high", chosen="2025-04-12T14:03:00", source="exif", candidates_json=CANDIDATES)])
        if corrected:
            old = catalog.date_for(copy.id)
            new = DateRow(file_id=copy.id, sha256=copy.sha256, confidence="high", chosen="2023-01-05T10:00:00", source=DATE_SOURCE_OWNER, candidates_json=CANDIDATES)
            catalog.record_correction(file_id=copy.id, chosen=new.chosen, how="set", replaced=[(old, new)])
        return copy.id


def test_a_placed_file_offers_the_correction_item_and_a_corrected_one_its_chain(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    file_id = placed_catalog(config, corrected=False)
    with Catalog(config.catalog_path) as catalog:
        facts = build_inspector(config, catalog, file_id)
    assert facts.placed and not facts.corrected and facts.history == () and facts.correction_id is None
    item = facts.correction_item
    assert item is not None and item.file_id == file_id and item.source == "personal" and not item.corrected
    assert item.candidate_labels == ("exif:DateTimeOriginal", "icloud_asset_date:asset_date") and item.chosen == "2025-04-12T14:03:00"
    assert facts.review_item is None and labels(facts, "Corrected") == [] and labels(facts, "Previously") == []

    config2 = make_config(tmp_path / "second")
    file_id2 = placed_catalog(config2, corrected=True)
    with Catalog(config2.catalog_path) as catalog:
        facts2 = build_inspector(config2, catalog, file_id2)
        chain = catalog.date_history_for(file_id2)
    assert facts2.corrected and facts2.correction_id == chain[0].correction_id and facts2.correction_item.corrected
    assert line(facts2, "Date") == "2023-01-05T10:00:00 (high, from you)"
    assert line(facts2, "Corrected") == f"by you (correction {chain[0].correction_id}); Undo correction puts the previous date back"
    assert line(facts2, "Previously") == f"2025-04-12T14:03:00 (high, from exif), corrected by you {chain[0].superseded_at}"
    assert [link.correction_id for link in facts2.history] == [chain[0].correction_id]

    # A held file and a staged file offer no correction item.
    config3 = make_config(tmp_path / "third")
    held = held_catalog(config3)
    with Catalog(config3.catalog_path) as catalog:
        assert build_inspector(config3, catalog, held).correction_item is None


def test_correct_and_undo_from_the_inspector_run_the_real_correction_on_the_workers_catalog(tmp_path: Path) -> None:
    from photoflow.gui.correction_model import CorrectionModel

    config = make_config(tmp_path)
    file_id = placed_catalog(config, corrected=False)
    # The library copy exists on disk so the journaled move has bytes to move.
    with Catalog(config.catalog_path) as catalog:
        copy = catalog.copy_by_id(file_id)
    Path(copy.path).parent.mkdir(parents=True)
    Path(copy.path).write_bytes(b"not really a heic")
    import hashlib

    with Catalog(config.catalog_path) as catalog:
        # Point the row at the real bytes so the move verifies.
        real = hashlib.sha256(b"not really a heic").hexdigest()
        catalog.conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (real, file_id))
        catalog.conn.execute("UPDATE dates SET sha256 = ? WHERE file_id = ?", (real, file_id))
        catalog.conn.execute("UPDATE placements SET sha256 = ? WHERE file_id = ?", (real, file_id))
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        engine.submit(Job(JobKind.INSPECT, "personal", file_id=file_id))
        facts = finished.wait(1)[0].payload
        model = CorrectionModel(engine.submit)
        model.replace(facts.correction_item)
        job = model.set_date(file_id, "2023-01-05T10:00")
        assert job == Job(JobKind.REVIEW_SET, "personal", file_id=file_id, value="2023-01-05T10:00:00")
        result = finished.wait(2)[1]
        assert result.ok, result.message
        engine.submit(Job(JobKind.INSPECT, "personal", file_id=file_id))
        after = finished.wait(3)[2].payload
        assert after.corrected and Path(after.library_path).parent == config.library_root / "2023" / "01"
        assert Path(after.library_path).name.startswith("IMG_0009-") and after.library_path.count("IMG_0009-") == 1
        assert Path(after.library_path).read_bytes() == b"not really a heic" and not Path(copy.path).exists()
        assert [entry.event for entry in after.audit][:3] == ["place.item", "review.corrected", "place.item"] or "review.corrected" in [e.event for e in after.audit]
        model.replace(after.correction_item)
        undo = model.undo(file_id)
        assert undo == Job(JobKind.REVIEW_UNDO, "personal", file_id=file_id) and undo.label == f"review undo {file_id}"
        assert JobKind.REVIEW_UNDO in JobKind.REVIEW and JobKind.REVIEW_UNDO not in JobKind.QUIET
        result = finished.wait(4)[3]
        assert result.ok and result.job.kind == JobKind.REVIEW_UNDO
        engine.submit(Job(JobKind.INSPECT, "personal", file_id=file_id))
        back = finished.wait(5)[4].payload
    finally:
        engine.close(TIMEOUT)
    assert not back.corrected and Path(back.library_path).parent == config.library_root / "2025" / "04"
    assert Path(back.library_path).is_file() and Path(back.library_path).read_bytes() == b"not really a heic"
    assert not Path(copy.path).exists(), "the placeholder name this test placed under is gone; the real name is <stem>-<h8>"
    assert back.chosen == "2025-04-12T14:03:00" and len(back.history) == 2
    audit = (config.audit_log_dir / cli.AUDIT_LOG_NAME).read_text(encoding="utf-8")
    assert "review.corrected" in audit and "review.undone" in audit and "correction_undone" in audit
    with Catalog(config.catalog_path) as catalog:
        assert catalog.last_run("personal", None) is None, "a correction opens no run row"


def test_the_undo_job_needs_a_file_id() -> None:
    import pytest

    with pytest.raises(ValueError, match="needs a file id"):
        Job(JobKind.REVIEW_UNDO, "personal")


def test_the_kind_lines_show_the_judgement_its_evidence_and_the_owners_word(tmp_path: Path) -> None:
    """Slice 13: `Kind` and `Kind evidence` lines, the owner's word first, a stale judgement said plainly."""
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        copy = record(catalog, "/staging/personal/IMG_0001.PNG", "a", asset_id="A1")
        video = record(catalog, "/staging/personal/IMG_0002.MOV", "b", asset_id="A2")
        assert build_inspector(config, catalog, video.id).kind is None
        assert not labels(build_inspector(config, catalog, video.id), "Kind"), "a video has no kind line"
        evidence = [
            {"rule": "device_screen", "kind": "screenshot", "points": 3, "detail": "1170x2532 is the screen of iPhone 12, 13, 14"},
            {"rule": "png_without_camera", "kind": "screenshot", "points": 2, "detail": "PNG with no camera model, maker note or GPS"},
        ]
        catalog.record_classifications([(copy.id, copy.sha256, "screenshot", "medium", evidence)])
        facts = build_inspector(config, catalog, copy.id)
        assert (facts.kind, facts.judged_kind, facts.kind_confidence, facts.owner_kind, facts.kind_stale) == ("screenshot", "screenshot", "medium", None, False)
        assert line(facts, "Kind") == "screenshot (medium)"
        assert labels(facts, "Kind evidence") == [
            "1170x2532 is the screen of iPhone 12, 13, 14 (+3 screenshot, rule device_screen)",
            "PNG with no camera model, maker note or GPS (+2 screenshot, rule png_without_camera)",
        ]
        item = facts.kind_item
        assert (item.file_id, item.source, item.kind, item.judged_kind, item.judged_confidence, item.owner_kind) == (copy.id, "personal", "screenshot", "screenshot", "medium", None)

        catalog.set_owner_kind(copy.id, "document")
        owned = build_inspector(config, catalog, copy.id)
        assert owned.kind == "document" and line(owned, "Kind") == "document, your word (the pass says screenshot (medium))"
        assert owned.kind_item.owner_kind == "document" and len(labels(owned, "Kind evidence")) == 2

        # Other bytes: the judgement is stale and said so; the owner's word stands.
        catalog.record(sha256="f" * 64, path=copy.path, account="personal", asset_id="A1", byte_size=2048)
        changed = catalog.copy_for_path(copy.path)
        stale = build_inspector(config, catalog, changed.id)
        assert stale.kind_stale and stale.kind == "document" and labels(stale, "Kind evidence") == []
        assert line(stale, "Kind") == "document, your word (the pass says screenshot (medium) (judged as other bytes; not judged now))"
        catalog.set_owner_kind(changed.id, None)
        assert build_inspector(config, catalog, changed.id).kind is None
        assert line(build_inspector(config, catalog, changed.id), "Kind") == "screenshot (medium) (judged as other bytes; not judged now)"

        # The owner may speak before the pass has: no judgement is claimed.
        fresh = record(catalog, "/staging/personal/IMG_0003.JPG", "c", asset_id="A3")
        catalog.set_owner_kind(fresh.id, "photo")
        spoken = build_inspector(config, catalog, fresh.id)
        assert spoken.judged_kind is None and spoken.kind == "photo"
        assert line(spoken, "Kind") == "photo, your word (the pass says not judged yet (run classify))"


def test_audit_lines_are_read_across_the_rotated_files_newest_first(tmp_path: Path) -> None:
    def line(event: str, ts: str, file_id: int = 12) -> str:
        return json.dumps({"event": event, "ts": ts, "run_id": "r", "file_id": file_id})

    log = tmp_path / "photoflow.jsonl"
    (tmp_path / "photoflow.20261001-000000.jsonl").write_text(line("first", "t1") + "\n" + line("other", "t1b", 99) + "\n", encoding="utf-8")
    (tmp_path / "photoflow.20261002-000000.jsonl").write_text(line("second", "t2") + "\n", encoding="utf-8")
    log.write_text(line("third", "t3") + "\n", encoding="utf-8")

    assert [entry.event for entry in read_audit_lines(log, 12)] == ["third", "second", "first"]
    assert [entry.event for entry in read_audit_lines(log, 12, limit=2)] == ["third", "second"]
    assert read_audit_lines(log, 99)[0].event == "other"


def test_audit_lines_still_read_when_only_rotated_files_remain(tmp_path: Path) -> None:
    log = tmp_path / "photoflow.jsonl"
    (tmp_path / "photoflow.20261001-000000.jsonl").write_text(
        json.dumps({"event": "only", "ts": "t", "run_id": "r", "file_id": 5}) + "\n", encoding="utf-8"
    )
    assert [entry.event for entry in read_audit_lines(log, 5)] == ["only"]
