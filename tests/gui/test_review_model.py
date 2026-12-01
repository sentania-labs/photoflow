"""The Needs Review view model, and the engine's slice 8 job kinds. No Qt.

Two layers. `NeedsReviewModel` is tested with a list standing in for the
engine's `submit`: what rows it shows, what each action queues, what it
refuses before queueing. Then the engine runs the real `cli.run_review_command`
against a real catalog holding a held file, so "set and accept act through
the existing engine, never the CLI as a subprocess" is proven on the worker
thread with the worker's own catalog connection.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from photoflow import cli
from photoflow.catalog import Catalog, ReviewRow
from photoflow.dashboard import Dashboard, ReviewItem, build_dashboard
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.engine import EVERY_SOURCE, EngineCallbacks, Job, JobKind, RunEngine
from photoflow.gui.prompts import PromptBroker
from photoflow.gui.review_model import COLUMNS, NeedsReviewModel
from photoflow.icloud.adapter import AccountRef
from photoflow.review import ReviewError

TIMEOUT = 5.0

CONFLICT = ReviewItem(
    file_id=7,
    source="personal",
    path="/staging/personal/IMG_0007.HEIC",
    reason="conflict",
    message="trustworthy date sources disagree; a person decides which is right",
    candidates=(
        ("exif", "DateTimeOriginal", "2025-04-12T14:03:00"),
        ("icloud_asset_date", "asset_date", "2025-05-01T00:00:00+00:00"),
    ),
)
NO_EVIDENCE = ReviewItem(
    file_id=9,
    source="exports",
    path="/staging/exports/scan.jpg",
    reason="no_evidence",
    message="no date evidence at all; a person supplies the date",
    candidates=(),
    note="scanned",
)


def model_with(*items: ReviewItem) -> tuple[NeedsReviewModel, list[Job]]:
    queued: list[Job] = []
    model = NeedsReviewModel(lambda job: queued.append(job) or True)
    model.replace(items)
    return model, queued


# ----------------------------------------------------------------------
# The view model
# ----------------------------------------------------------------------


def test_rows_are_the_held_items_in_order_with_every_cell_a_string() -> None:
    model, _ = model_with(CONFLICT, NO_EVIDENCE)

    assert len(model) == 2
    rows = model.rows()
    assert [row.file_id for row in rows] == [7, 9]
    assert len(rows[0].cells) == len(COLUMNS)
    assert rows[0].cells == (
        "7",
        "personal",
        "conflict",
        "/staging/personal/IMG_0007.HEIC",
        "exif:DateTimeOriginal 2025-04-12T14:03:00; icloud_asset_date:asset_date 2025-05-01T00:00:00+00:00",
    )
    assert rows[0].message.startswith("trustworthy date sources disagree")
    assert rows[1].cells[4] == "none"
    assert rows[1].note == "scanned"
    assert model.candidates(7) == ("exif:DateTimeOriginal", "icloud_asset_date:asset_date")
    assert model.candidates(9) == ()
    assert model.candidates(99) == ()


def test_replace_swaps_the_whole_list() -> None:
    model, _ = model_with(CONFLICT, NO_EVIDENCE)
    model.replace([NO_EVIDENCE])
    assert [row.file_id for row in model.rows()] == [9]
    assert model.item(7) is None


def test_set_date_queues_a_review_set_job_with_the_normalised_date() -> None:
    model, queued = model_with(CONFLICT)

    job = model.set_date(7, " 2025-04-12 ")

    assert queued == [job]
    assert job.kind == JobKind.REVIEW_SET
    assert job.account == "personal"
    assert job.file_id == 7
    assert job.value == "2025-04-12T00:00:00", "parsed and normalised the way the CLI does"
    assert job.label == "review set 7 2025-04-12T00:00:00"


def test_accept_queues_a_review_accept_job_by_source_or_source_key() -> None:
    model, queued = model_with(CONFLICT)

    by_key = model.accept(7, "exif:DateTimeOriginal")
    by_source = model.accept(7, "icloud_asset_date")

    assert queued == [by_key, by_source]
    assert by_key.kind == JobKind.REVIEW_ACCEPT and by_key.value == "exif:DateTimeOriginal"
    assert by_source.value == "icloud_asset_date"
    assert by_key.file_id == 7 and by_key.account == "personal"


def test_bad_input_is_refused_before_anything_is_queued() -> None:
    model, queued = model_with(CONFLICT, NO_EVIDENCE)

    with pytest.raises(ReviewError, match="could not read"):
        model.set_date(7, "yesterday")
    with pytest.raises(ReviewError, match="not a plausible date"):
        model.set_date(7, "1492-01-01")
    with pytest.raises(ReviewError, match="no candidate 'filename'"):
        model.accept(7, "filename")
    with pytest.raises(ReviewError, match="no candidate dates"):
        model.accept(9, "exif")
    with pytest.raises(ReviewError, match="not held for review"):
        model.set_date(42, "2025-01-01")
    with pytest.raises(ReviewError, match="not held for review"):
        model.accept(42, "exif")

    assert queued == []


def test_a_closing_engine_is_reported_not_swallowed() -> None:
    model = NeedsReviewModel(lambda job: False)
    model.replace([CONFLICT])
    with pytest.raises(ReviewError, match="closing"):
        model.set_date(7, "2025-01-01")


def test_review_jobs_need_a_file_and_a_value() -> None:
    with pytest.raises(ValueError):
        Job(JobKind.REVIEW_SET, "personal")
    with pytest.raises(ValueError):
        Job(JobKind.REVIEW_ACCEPT, "personal", file_id=1)
    assert Job(JobKind.REVIEW_ACCEPT, "personal", file_id=1, value="exif").label == "review accept 1 exif"
    assert Job(JobKind.VERIFY, "personal", repair=True).label == "verify personal with repair"
    assert Job(JobKind.VERIFY, "personal").label == "verify personal"
    assert Job(JobKind.DASHBOARD, EVERY_SOURCE).label == "refresh dashboard"
    assert JobKind.DASHBOARD in JobKind.QUERIES
    assert JobKind.VERIFY in JobKind.PROMPTING
    assert JobKind.DASHBOARD not in JobKind.PROMPTING


# ----------------------------------------------------------------------
# The engine, on a real catalog
# ----------------------------------------------------------------------


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(
            AccountRef(
                name="personal",
                apple_id="personal@example.invalid",
                session_dir=tmp_path / "sessions" / "personal",
            ),
        ),
        period=cli.PeriodConfig(
            timezone="America/Chicago", book_year_start_month=4, book_year_start_day=1, default="last-month"
        ),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
    )


def held_catalog(config: cli.Config) -> int:
    """A catalog with one staged file held `conflict`. Returns its file id."""
    path = str(config.staging_root / "personal" / "IMG_0001.HEIC")
    with Catalog(config.catalog_path) as catalog:
        catalog.record(sha256="a" * 64, path=path, account="personal", asset_id="A1", byte_size=10)
        copy = catalog.copy_for_path(path)
        assert copy is not None and copy.id is not None
        catalog.hold_for_review(
            ReviewRow(
                file_id=copy.id,
                sha256="a" * 64,
                reason="conflict",
                confidence="conflict",
                candidates_json=(
                    '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"},'
                    ' {"source": "icloud_asset_date", "key": "asset_date", "value": "2025-05-01T00:00:00+00:00"}]'
                ),
            )
        )
        return copy.id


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


def engine_for(config: cli.Config, finished: Finished, **overrides) -> RunEngine:
    kwargs = dict(
        run_auth=lambda *a, **k: RunStatus.OK,
        run_download=lambda *a, **k: None,
        next_run=lambda: None,
    )
    kwargs.update(overrides)
    return RunEngine(
        config,
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.results.append),
        **kwargs,
    )


def test_review_set_through_the_engine_records_the_date_on_the_workers_catalog(tmp_path) -> None:
    config = make_config(tmp_path)
    file_id = held_catalog(config)
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        model = NeedsReviewModel(engine.submit)
        model.replace([ReviewItem(file_id, "personal", "p", "conflict", "m", CONFLICT.candidates)])
        job = model.set_date(file_id, "2025-04-12T14:03")
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)

    assert result.job == job
    assert result.ok, result.message
    assert result.status == RunStatus.OK
    with Catalog(config.catalog_path) as catalog:
        review = catalog.review_for(file_id)
        assert review is not None and review.resolved
        assert review.resolved_date == "2025-04-12T14:03:00"
        assert review.resolved_how == "set"
        assert catalog.held_for_review("personal") == [], "an answered hold has left the section"
    audit = (config.audit_log_dir / cli.AUDIT_LOG_NAME).read_text(encoding="utf-8")
    assert "review.set" in audit, "the action left its audit line like the CLI would"


def test_review_accept_through_the_engine_takes_the_named_candidate(tmp_path) -> None:
    config = make_config(tmp_path)
    file_id = held_catalog(config)
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        model = NeedsReviewModel(engine.submit)
        model.replace([ReviewItem(file_id, "personal", "p", "conflict", "m", CONFLICT.candidates)])
        model.accept(file_id, "icloud_asset_date:asset_date")
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)

    assert result.ok, result.message
    with Catalog(config.catalog_path) as catalog:
        review = catalog.review_for(file_id)
        assert review is not None
        assert review.resolved_date == "2025-05-01T00:00:00+00:00"
        assert review.resolved_how == "accepted:icloud_asset_date:asset_date"


def test_a_review_the_catalog_refuses_is_a_failed_job_with_the_reason(tmp_path) -> None:
    """The model's check and the worker's check can disagree: the catalog moved on."""
    config = make_config(tmp_path)
    file_id = held_catalog(config)
    with Catalog(config.catalog_path) as catalog:
        catalog.resolve_review(file_id, date="2024-01-01", how="set")
    finished = Finished()
    engine = engine_for(config, finished)
    try:
        engine.submit(Job(JobKind.REVIEW_SET, "personal", file_id=file_id, value="2025-01-01"))
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)

    assert not result.ok
    assert result.exit_code == ExitCode.CONFIG_ERROR
    assert "already has a date set" in result.message
    with Catalog(config.catalog_path) as catalog:
        assert catalog.review_for(file_id).resolved_date == "2024-01-01", "nothing changed"


def test_the_dashboard_job_returns_the_dashboard_as_its_payload(tmp_path) -> None:
    config = make_config(tmp_path)
    file_id = held_catalog(config)
    finished = Finished()
    engine = engine_for(config, finished, next_run=lambda: "10/25/2026 2:00:00 AM")
    try:
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)

    assert result.ok
    assert isinstance(result.payload, Dashboard)
    assert result.payload.held_by_reason == {"conflict": 1}
    assert [item.file_id for item in result.payload.review_items] == [file_id]
    assert result.payload.next_run == "10/25/2026 2:00:00 AM"
    assert result.payload.timezone == "America/Chicago"
    with Catalog(config.catalog_path) as catalog:
        assert catalog.runs_for("personal", kind=None) == [], "a read leaves no run row"


def test_the_dashboard_job_uses_the_real_query_by_default(tmp_path) -> None:
    config = make_config(tmp_path)
    held_catalog(config)
    finished = Finished()
    engine = RunEngine(
        config,
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.results.append),
        next_run=lambda: None,
    )
    try:
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)
    assert isinstance(result.payload, Dashboard)
    assert result.payload.held == 1
    with Catalog(config.catalog_path) as catalog:
        assert result.payload.review_items == build_dashboard(config, catalog).review_items


def test_verify_through_the_engine_passes_repair_and_the_prompt_providers(tmp_path) -> None:
    config = make_config(tmp_path)
    seen: list[dict] = []

    class Report:
        status = RunStatus.INCOMPLETE
        exit_code = ExitCode.INCOMPLETE
        message = "personal: verify did not finish"

    def fake_verify(cfg, **kwargs):
        seen.append(kwargs)
        print("personal: verify line", file=kwargs["stream"])
        return [Report()]

    lines: list[str] = []
    finished = Finished()
    engine = RunEngine(
        config,
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.results.append, on_line=lines.append),
        run_verify=fake_verify,
        next_run=lambda: None,
    )
    try:
        engine.submit(Job(JobKind.VERIFY, "personal", repair=True))
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)

    assert len(seen) == 1
    call = seen[0]
    assert call["account_name"] == "personal"
    assert call["repair"] is True
    assert call["interactive"] is False
    assert callable(call["password_provider"]) and callable(call["code_prompt"])
    assert isinstance(call["index"], Catalog)
    assert result.status == RunStatus.INCOMPLETE
    assert result.exit_code == ExitCode.INCOMPLETE
    assert result.message == "personal: verify did not finish"
    assert "personal: verify line" in lines


def test_verify_through_the_engine_by_default_reaches_the_real_walk(tmp_path) -> None:
    """A check-only verify of a local-free catalog with one missing file: the real code path."""
    config = make_config(tmp_path)
    held_catalog(config)
    finished = Finished()
    engine = RunEngine(
        config,
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.results.append),
        next_run=lambda: None,
    )
    try:
        engine.submit(Job(JobKind.VERIFY, "personal"))
        result = finished.wait(1)[0]
    finally:
        engine.close(TIMEOUT)

    assert result.status == RunStatus.INCOMPLETE, "the staged file was never written, so it is missing"
    with Catalog(config.catalog_path) as catalog:
        run = catalog.last_run("personal", "verify")
        assert run is not None and run.finished
        assert run.counts["missing"] == 1
        dashboard = build_dashboard(config, catalog)
        assert dashboard.damaged == 1
