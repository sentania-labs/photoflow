"""The engine's slice 9 lanes: a thumbnail batch waits behind everything, and chains. No Qt.

`test_engine.py` proves the one-worker serialization. This file proves what
slice 9 adds to the queue: a priority, so a batch queued first still runs
after a download queued second; the chain, so a batch reporting more left
re-queues itself at the back; and the real `thumbnail_batch` running on
the worker against a real catalog with a real JPEG, through the same
components the other jobs use, with the audit line written.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import time
from pathlib import Path

from PIL import Image

from photoflow import cli
from photoflow.browser import BrowserIndex
from photoflow.catalog import Catalog
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.engine import (
    EVERY_SOURCE,
    PRIORITY_BACKGROUND,
    PRIORITY_NORMAL,
    PRIORITY_ON_DEMAND,
    THUMBNAIL_BATCH,
    EngineCallbacks,
    Job,
    JobKind,
    RunEngine,
)
from photoflow.gui.prompts import PromptBroker
from photoflow.icloud.adapter import AccountRef
from photoflow.thumbnails import SIZE_GRID, BatchReport, ThumbnailCache, thumbnails_root_for

TIMEOUT = 5.0


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="p@example.invalid", session_dir=tmp_path / "s"),),
        period=cli.PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default="last-month"),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
    )


class Recorder:
    def __init__(self) -> None:
        self.started: list[Job] = []
        self.finished: list = []
        self.audit: list[tuple[str, dict]] = []
        self._lock = threading.Lock()

    def callbacks(self) -> EngineCallbacks:
        return EngineCallbacks(
            on_job_started=lambda job: self._append(self.started, job),
            on_job_finished=lambda result: self._append(self.finished, result),
            on_audit=lambda event, fields: self._append(self.audit, (event, fields)),
        )

    def _append(self, target: list, value) -> None:
        with self._lock:
            target.append(value)

    def wait_for_finished(self, count: int) -> None:
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.finished) >= count:
                    return
            time.sleep(0.005)
        raise AssertionError(f"only {len(self.finished)} jobs finished, wanted {count}")


def test_the_job_kinds_and_priorities() -> None:
    assert Job(JobKind.DOWNLOAD, "personal").priority == PRIORITY_NORMAL
    assert Job(JobKind.BROWSER, EVERY_SOURCE).priority == PRIORITY_NORMAL
    assert Job(JobKind.THUMBNAILS, EVERY_SOURCE).priority == PRIORITY_BACKGROUND
    assert Job(JobKind.THUMBNAILS, EVERY_SOURCE, file_ids=(3, 4)).priority == PRIORITY_ON_DEMAND
    assert PRIORITY_NORMAL < PRIORITY_ON_DEMAND < PRIORITY_BACKGROUND
    assert JobKind.BROWSER in JobKind.QUERIES and JobKind.THUMBNAILS in JobKind.BACKGROUND
    assert JobKind.QUIET == JobKind.QUERIES | JobKind.BACKGROUND
    assert JobKind.THUMBNAILS not in JobKind.PROMPTING and JobKind.BROWSER not in JobKind.PROMPTING
    assert Job(JobKind.THUMBNAILS, EVERY_SOURCE).label == "thumbnails batch (every source)"
    assert Job(JobKind.THUMBNAILS, "personal", file_ids=(1, 2, 3)).label == "thumbnails for 3 file(s) in view"
    assert Job(JobKind.BROWSER, EVERY_SOURCE).label == "read browser"
    try:
        Job(JobKind.DOWNLOAD, "personal", file_ids=(1,))
    except ValueError as exc:
        assert "takes no file ids" in str(exc)
    else:
        raise AssertionError("a download with file ids was accepted")


def test_a_batch_queued_first_runs_after_the_download_queued_second(tmp_path: Path) -> None:
    recorder = Recorder()
    gate = threading.Event()
    order: list[str] = []

    def slow_auth(*args, **kwargs):
        # The first job holds the worker so the others queue up behind it.
        gate.wait(TIMEOUT)
        order.append("auth")
        return RunStatus.OK

    def fake_batch(config, **kwargs):
        order.append("batch" if kwargs.get("file_ids") is None else "demand")
        return BatchReport(remaining=0)

    def fake_download(*args, **kwargs):
        order.append("download")

        class Report:
            status = RunStatus.OK
            exit_code = ExitCode.OK
            message = ""

        return Report()

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=slow_auth,
        run_download=fake_download,
        thumbnail_batch=fake_batch,
        build_browser=lambda config, catalog: BrowserIndex((), "UTC", tmp_path),
    )
    try:
        engine.submit(Job(JobKind.AUTH_STATUS, "personal"))
        time.sleep(0.05)  # let the worker pick the auth up and block
        assert engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
        assert engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE, file_ids=(1, 2)))
        assert engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        assert engine.submit(Job(JobKind.BROWSER, EVERY_SOURCE))
        assert engine.pending() == 4
        gate.set()
        recorder.wait_for_finished(5)
    finally:
        engine.close(TIMEOUT)

    assert order == ["auth", "download", "demand", "batch"]
    finished = [result.job for result in recorder.finished]
    assert [job.kind for job in finished] == [
        JobKind.AUTH_STATUS, JobKind.DOWNLOAD, JobKind.BROWSER, JobKind.THUMBNAILS, JobKind.THUMBNAILS
    ]
    assert finished[3].file_ids == (1, 2), "the cells in view before the background pass"
    assert finished[4].file_ids is None
    assert [job.kind for job in recorder.started] == [JobKind.DOWNLOAD], (
        "neither a batch nor a read for a tab starts as far as the tabs are told, so no button is disabled for them"
    )


def test_a_batch_with_more_left_chains_itself_behind_a_normal_job(tmp_path: Path) -> None:
    recorder = Recorder()
    remaining = iter([2, 1, 0])
    seen: list[str] = []

    def fake_batch(config, **kwargs):
        seen.append("batch")
        # Long enough that a job queued while this batch runs is in the
        # queue before the chain's next batch is pulled.
        time.sleep(0.15)
        return BatchReport(generated=1, remaining=next(remaining))

    def fake_dashboard(config, catalog, next_run=None):
        seen.append("dashboard")
        return "dashboard"

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=lambda *a, **k: RunStatus.OK,
        thumbnail_batch=fake_batch,
        build_dashboard=fake_dashboard,
    )
    try:
        gate = threading.Event()
        engine._run_auth = lambda *a, **k: (gate.wait(TIMEOUT), RunStatus.OK)[1]
        engine.submit(Job(JobKind.AUTH_STATUS, "personal"))
        time.sleep(0.05)
        engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
        gate.set()
        recorder.wait_for_finished(2)  # auth, first batch (which re-queued itself)
        time.sleep(0.03)  # the worker is inside the second batch now
        # A read queued now goes ahead of the third batch.
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        recorder.wait_for_finished(5)
    finally:
        engine.close(TIMEOUT)

    kinds = [result.job.kind for result in recorder.finished]
    assert kinds == [JobKind.AUTH_STATUS, JobKind.THUMBNAILS, JobKind.THUMBNAILS, JobKind.DASHBOARD, JobKind.THUMBNAILS]
    assert seen == ["batch", "batch", "dashboard", "batch"]
    assert [r.payload.remaining for r in recorder.finished if r.job.kind == JobKind.THUMBNAILS] == [2, 1, 0]


def test_a_chain_of_batches_never_ends_the_idle_state_and_carries_the_cursor(tmp_path: Path) -> None:
    """The review's finding: a chain must not keep every button disabled, and must walk the catalog once."""
    recorder = Recorder()
    idle: list[bool] = []
    recorder_callbacks = recorder.callbacks()
    recorder_callbacks.on_idle_changed = idle.append
    cursors: list[int] = []

    def fake_batch(config, **kwargs):
        cursors.append(kwargs["after_id"])
        cursor = kwargs["after_id"] + 24
        return BatchReport(generated=1, remaining=max(0, 100 - cursor), cursor=cursor)

    engine = RunEngine(
        make_config(tmp_path), PromptBroker(lambda request: None), recorder_callbacks,
        run_auth=lambda *a, **k: RunStatus.OK, thumbnail_batch=fake_batch,
    )
    try:
        engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
        recorder.wait_for_finished(5)
        assert idle == [], "no batch flipped the idle state"
        engine.submit(Job(JobKind.AUTH, "personal"))
        recorder.wait_for_finished(6)
    finally:
        engine.close(TIMEOUT)
    assert cursors == [0, 24, 48, 72, 96], "each batch starts where the last one stopped"
    assert idle == [False, True], "a real job still goes busy and idle around itself"
    assert all(not engine.busy for _ in [0])


def test_an_on_demand_batch_chains_only_the_ids_it_did_not_reach(tmp_path: Path) -> None:
    recorder = Recorder()
    calls: list[tuple] = []

    def fake_batch(config, **kwargs):
        ids = tuple(kwargs["file_ids"])
        calls.append(ids)
        done = ids[: kwargs["limit"]]
        return BatchReport(generated=len(done), remaining=len(ids) - len(done), file_ids=done)

    engine = RunEngine(
        make_config(tmp_path), PromptBroker(lambda request: None), recorder.callbacks(), thumbnail_batch=fake_batch
    )
    try:
        engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE, limit=2, file_ids=(5, 6, 7, 8, 9)))
        recorder.wait_for_finished(3)
    finally:
        engine.close(TIMEOUT)
    assert calls == [(5, 6, 7, 8, 9), (7, 8, 9), (9,)]


def test_a_failed_batch_is_not_chained_and_close_abandons_the_background_lane(tmp_path: Path) -> None:
    recorder = Recorder()

    def failing_batch(config, **kwargs):
        raise OSError("cache folder is read only")

    engine = RunEngine(
        make_config(tmp_path), PromptBroker(lambda request: None), recorder.callbacks(), thumbnail_batch=failing_batch
    )
    try:
        engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
        recorder.wait_for_finished(1)
        time.sleep(0.05)
    finally:
        engine.close(TIMEOUT)
    assert len(recorder.finished) == 1 and not recorder.finished[0].ok
    assert "cache folder is read only" in recorder.finished[0].message

    # Close with batches queued behind a blocked job: the batches never run.
    recorder = Recorder()
    gate = threading.Event()
    ran: list[str] = []
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=lambda *a, **k: (gate.wait(TIMEOUT), RunStatus.OK)[1],
        thumbnail_batch=lambda config, **k: ran.append("batch") or BatchReport(remaining=5),
    )
    engine.submit(Job(JobKind.AUTH_STATUS, "personal"))
    time.sleep(0.05)
    engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
    engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE, file_ids=(1,)))
    gate.set()
    assert engine.close(TIMEOUT)
    assert ran == [] and [r.job.kind for r in recorder.finished] == [JobKind.AUTH_STATUS]


def test_the_real_batch_runs_on_the_worker_with_the_audit_line_written(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    source = config.staging_root / "personal" / "IMG_0001.JPG"
    source.parent.mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (640, 480), (20, 200, 20)).save(buffer, format="JPEG")
    source.write_bytes(buffer.getvalue())
    sha256 = hashlib.sha256(buffer.getvalue()).hexdigest()
    with Catalog(config.catalog_path) as catalog:
        catalog.record(sha256=sha256, path=str(source), account="personal", asset_id="A1", byte_size=1)
        file_id = catalog.copy_for_path(str(source)).id

    recorder = Recorder()
    engine = RunEngine(config, PromptBroker(lambda request: None), recorder.callbacks())
    try:
        engine.submit(Job(JobKind.BROWSER, EVERY_SOURCE))
        engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE, file_ids=(file_id,)))
        engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
        recorder.wait_for_finished(3)
    finally:
        engine.close(TIMEOUT)

    browse, demand, background = recorder.finished
    assert browse.ok and isinstance(browse.payload, BrowserIndex) and len(browse.payload) == 1
    assert browse.payload.items[0].file_id == file_id and browse.payload.items[0].year is None
    assert demand.ok and demand.payload.generated == 1 and demand.payload.file_ids == (file_id,)
    assert background.ok and background.payload.present == 1 and background.payload.done
    assert background.payload.cursor == file_id
    assert demand.job.limit is None and THUMBNAIL_BATCH > 0
    cache = ThumbnailCache(thumbnails_root_for(config))
    assert cache.lookup(file_id, sha256, SIZE_GRID).ready
    events = [(event, fields["outcome"]) for event, fields in recorder.audit if event == "thumbnails.item"]
    assert events == [("thumbnails.item", "generated")], "a batch writes no line for a row already present"
    lines = (config.audit_log_dir / "photoflow.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["outcome"] for line in lines if '"thumbnails.item"' in line] == ["generated"]
