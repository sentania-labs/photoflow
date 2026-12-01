"The page reads' own thread and read-only connection the documented contract. No Qt."

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from photoflow.catalog import Catalog
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.engine import EVERY_SOURCE, EngineCallbacks, Job, JobKind, JobResult, RunEngine
from photoflow.gui.people_model import PeopleRequest
from photoflow.gui.prompts import PromptBroker
from photoflow.gui.reader import Reader

from prepare_helpers import RecordingSink, make_config
from test_preparer import SpyPreparer

TIMEOUT = 5.0
PAGE_READS = (JobKind.PEOPLE, JobKind.SUGGEST_LIST, JobKind.COMPARE_READ, JobKind.AI_STATUS)


def wait_for(predicate, timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def record(catalog: Catalog, tmp_path, n: int) -> None:
    catalog.record(sha256=f"{n:064x}", path=str(tmp_path / f"IMG_{n:04d}.JPG"), account="personal", asset_id=f"a{n}", byte_size=10, role="original")


# ----------------------------------------------------------------------
# The connection that can only read
# ----------------------------------------------------------------------


def test_the_reading_connection_sees_what_was_written_and_cannot_write(tmp_path) -> None:
    path = tmp_path / "catalog.sqlite"
    with pytest.raises(FileNotFoundError):
        Catalog.reader(path)
    assert not path.exists(), "it never creates a catalog"

    with Catalog(path) as writer:
        record(writer, tmp_path, 1)
        reader = Catalog.reader(path)
        try:
            assert reader.read_only and not writer.read_only
            assert [copy.asset_id for copy in reader.copies_for_account("personal")] == ["a1"]
            # A row written after it was opened, by a writer that is still open: read without waiting for it.
            record(writer, tmp_path, 2)
            assert [copy.asset_id for copy in reader.copies_for_account("personal")] == ["a1", "a2"]
            with pytest.raises(sqlite3.OperationalError):
                record(reader, tmp_path, 3)
            with pytest.raises(sqlite3.OperationalError):
                reader.conn.execute("DELETE FROM files")
        finally:
            reader.close()
        assert [copy.asset_id for copy in writer.copies_for_account("personal")] == ["a1", "a2"], "nothing it tried went in"


def test_every_page_read_runs_on_the_reading_connection(tmp_path) -> None:
    """The four reads the reader takes, by the real functions, against a real catalog that already holds something of each."""
    from photoflow.faces import build_people_view, match_faces, name_face, pack_embedding
    from photoflow.catalog import NewFace
    from photoflow.gui.compare_model import build_compare
    from photoflow.gui.suggestions_model import build_suggestions
    from photoflow.providers import NoCredentialStore, build_ai_status, effective_ai_config

    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    same = pack_embedding([1.0] + [0.0] * 127)
    with Catalog(config.catalog_path) as writer:
        for n in (1, 2):
            record(writer, tmp_path, n)
        for copy in writer.copies_for_account("personal"):
            writer.record_file_faces(copy.id, sha256=copy.sha256, provider="t", model="m", version="1", faces=[NewFace((0.1, 0.1, 0.3, 0.3), (), 0.9, same, f"k{copy.id}")])
        match_faces(writer, sink=sink)
        name_face(writer.who_leads(1, questions_out=False)[0].face_id, "Alice", catalog=writer, sink=sink)
        # The AI page's read groups the connections once, which is a write: done here, as the window's worker does it.
        expected_status = build_ai_status(ai=config.ai, catalog=writer, credentials=NoCredentialStore())
        expected_people = build_people_view(config, writer, models_directory=tmp_path / "no-models")

        reader = Catalog.reader(config.catalog_path)
        try:
            people = build_people_view(config, reader, models_directory=tmp_path / "no-models")
            assert people == expected_people and [person.name for person in people.people] == ["Alice"]
            assert build_suggestions(config, reader) == build_suggestions(config, writer)
            assert build_compare(config, reader, credentials=NoCredentialStore()) == build_compare(config, writer, credentials=NoCredentialStore())
            assert build_ai_status(ai=config.ai, catalog=reader, credentials=NoCredentialStore()) == expected_status
            assert effective_ai_config(config.ai, reader) == effective_ai_config(config.ai, writer)
        finally:
            reader.close()


# ----------------------------------------------------------------------
# The reader's thread
# ----------------------------------------------------------------------


def test_the_reader_answers_each_read_once_in_order_with_its_connection_already_closed(tmp_path) -> None:
    path = tmp_path / "catalog.sqlite"
    with Catalog(path) as writer:
        record(writer, tmp_path, 1)
    reader = Reader()
    answers: list[object] = []
    seen: list[Catalog] = []
    threads: set[str] = set()

    def read(catalog: Catalog):
        seen.append(catalog)
        threads.add(threading.current_thread().name)
        return [copy.asset_id for copy in catalog.copies_for_account("personal")]

    def answer(outcome: object) -> None:
        # The connection is closed before the answer is given: a move of PhotoFlow's records waits only for answers.
        with pytest.raises(sqlite3.ProgrammingError):
            seen[-1].conn.execute("SELECT 1")
        answers.append(outcome)

    try:
        assert reader.submit(path, read, answer) and reader.submit(path, lambda catalog: "second", answers.append)
        assert reader.submit(path, lambda catalog: 1 / 0, answers.append)
        assert reader.submit(tmp_path / "missing.sqlite", read, answers.append)
        assert wait_for(lambda: len(answers) == 4)
        assert answers[:2] == [["a1"], "second"]
        assert isinstance(answers[2], ZeroDivisionError), "a read that breaks is answered with what broke, and the thread goes on"
        assert isinstance(answers[3], FileNotFoundError), "so is a catalog that is not there"
        assert threads == {"photoflow-reader"}
    finally:
        assert reader.close(TIMEOUT) is True
    assert reader.submit(path, read, answers.append) is False, "closed: nothing more is taken"
    assert Reader().close(TIMEOUT) is True, "a reader that never read started no thread"


# ----------------------------------------------------------------------
# The engine: which reads go there, and what still waits for what
# ----------------------------------------------------------------------


def make_engine(tmp_path, **kw):
    finished: list[JobResult] = []
    engine = RunEngine(
        make_config(tmp_path, ai=True),
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.append),
        build_people=lambda config, index: ("people", index.read_only, threading.current_thread().name),
        build_suggestions=lambda config, index: ("suggestions", index.read_only, threading.current_thread().name),
        build_compare=lambda config, index, **k: ("comparisons", index.read_only, threading.current_thread().name),
        build_ai_status=lambda **k: ("ai", k["catalog"].read_only, threading.current_thread().name),
        build_dashboard=lambda *a, **k: "the dashboard",
        build_credentials=lambda config: None,
        **kw,
    )
    return engine, finished


def payloads(finished, kinds=PAGE_READS):
    return {result.job.kind: result.payload for result in finished if result.job.kind in kinds}


def test_a_page_read_waits_for_neither_the_windows_worker_nor_the_preparation(tmp_path) -> None:
    gate = threading.Event()
    spy = SpyPreparer()
    engine, finished = make_engine(tmp_path, preparer=spy, run_review=lambda config, **kw: gate.wait(TIMEOUT) and RunStatus.OK)
    try:
        # Before the worker has opened the catalog there is nothing for the reader to open: the read is a job, as before.
        engine.submit(Job(JobKind.PEOPLE, EVERY_SOURCE))
        assert wait_for(lambda: len(finished) == 1)
        assert finished[0].payload == ("people", False, "photoflow-runner")

        # A date is being filed on the worker, and a face search is in the preparation's hands, neither near its end.
        engine.start_preparation()
        spy.running = True
        engine.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        engine.submit(Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=PeopleRequest("scan")))
        assert wait_for(lambda: engine.current_job is not None)
        for kind in PAGE_READS:
            assert engine.submit(Job(kind, EVERY_SOURCE))
        assert wait_for(lambda: len(payloads(finished[1:])) == 4), "all four came back with the date still being filed"
        assert engine.current_job is not None and engine.current_job.kind == JobKind.REVIEW_SET
        assert payloads(finished[1:]) == {
            JobKind.PEOPLE: ("people", True, "photoflow-reader"),
            JobKind.SUGGEST_LIST: ("suggestions", True, "photoflow-reader"),
            JobKind.COMPARE_READ: ("comparisons", True, "photoflow-reader"),
            JobKind.AI_STATUS: ("ai", True, "photoflow-reader"),
        }
        assert [call[0] for call in spy.calls].count("task") == 1, "only the face search was handed to the preparation"
        assert all(result.ok for result in finished)

        # Any other read still takes its turn on the worker: it may see a check part-way, and its pages allow for that.
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        time.sleep(0.05)
        assert JobKind.DASHBOARD not in [result.job.kind for result in finished]
        gate.set()
        assert wait_for(lambda: JobKind.DASHBOARD in [result.job.kind for result in finished])
    finally:
        gate.set()
        engine.close(TIMEOUT)


def test_a_read_that_turns_out_to_need_a_write_is_done_by_the_worker_in_its_turn(tmp_path) -> None:
    """The AI page's first read on a catalog groups its connections once. The reader cannot; the worker does, as it always did."""
    seen: list[tuple[bool, str]] = []

    def ai_status(**kw):
        catalog = kw["catalog"]
        seen.append((catalog.read_only, threading.current_thread().name))
        catalog.conn.execute("INSERT INTO ai_settings (key, value) VALUES ('seen', '1') ON CONFLICT(key) DO UPDATE SET value = '1'")
        return "the AI status"

    engine, finished = make_engine(tmp_path, run_review=lambda config, **kw: RunStatus.OK)
    engine._build_ai_status = ai_status
    try:
        engine.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        assert wait_for(lambda: len(finished) == 1)
        engine.submit(Job(JobKind.AI_STATUS, EVERY_SOURCE))
        assert wait_for(lambda: len(finished) == 2)
        assert seen == [(True, "photoflow-reader"), (False, "photoflow-runner")]
        assert finished[1].ok and finished[1].payload == "the AI status", "one answer, the worker's"
    finally:
        engine.close(TIMEOUT)


def test_a_read_that_breaks_is_answered_as_a_failed_read_and_the_next_one_still_runs(tmp_path) -> None:
    engine, finished = make_engine(tmp_path, run_review=lambda config, **kw: RunStatus.OK)
    engine._build_suggestions = lambda config, index: 1 / 0
    try:
        engine.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        assert wait_for(lambda: len(finished) == 1)
        engine.submit(Job(JobKind.SUGGEST_LIST, EVERY_SOURCE))
        engine.submit(Job(JobKind.PEOPLE, EVERY_SOURCE))
        assert wait_for(lambda: len(finished) == 3)
        failed, people = finished[1], finished[2]
        assert failed.job.kind == JobKind.SUGGEST_LIST and not failed.ok and failed.exit_code == ExitCode.CONFIG_ERROR
        assert failed.message == "read suggestions failed: division by zero"
        assert people.ok and people.payload == ("people", True, "photoflow-reader")
    finally:
        engine.close(TIMEOUT)


def test_a_move_of_the_records_still_waits_for_a_read_and_nothing_is_read_from_a_catalog_the_worker_has_not_opened(tmp_path) -> None:
    """The lock that protects the records is where it was: no connection of the reader's is open once every answer is in."""
    gate, started = threading.Event(), threading.Event()

    def slow_people(config, index):
        started.set()
        gate.wait(TIMEOUT)
        return "the people"

    engine, finished = make_engine(tmp_path, run_review=lambda config, **kw: RunStatus.OK)
    engine._build_people = slow_people
    try:
        engine.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        assert wait_for(lambda: len(finished) == 1)
        engine.acknowledge_result()
        engine.submit(Job(JobKind.PEOPLE, EVERY_SOURCE))
        assert started.wait(TIMEOUT)
        assert engine.begin_catalog_switch() is False, "a read is in hand, with its connection open"
        gate.set()
        assert wait_for(lambda: len(finished) == 2)
        assert engine.begin_catalog_switch() is False, "its answer has not reached the window yet"
        engine.acknowledge_result()
        assert engine.begin_catalog_switch() is True
        assert engine.submit(Job(JobKind.PEOPLE, EVERY_SOURCE)) is False, "nothing is read while the records move"
        engine.end_catalog_switch()

        # The records are somewhere else now. Until the worker has opened that catalog, a read is a job on its queue.
        from dataclasses import replace

        engine._build_people = lambda config, index: ("people", index.read_only, threading.current_thread().name)
        moved = replace(engine._config, catalog_path=tmp_path / "moved" / "catalog.sqlite")
        engine.reconfigure(moved)
        engine.submit(Job(JobKind.PEOPLE, EVERY_SOURCE))
        assert wait_for(lambda: len(finished) == 3)
        assert finished[2].payload == ("people", False, "photoflow-runner")
        engine.submit(Job(JobKind.PEOPLE, EVERY_SOURCE))
        assert wait_for(lambda: len(finished) == 4)
        assert finished[3].payload == ("people", True, "photoflow-reader"), "and from then on it is the reader's again"
    finally:
        gate.set()
        engine.close(TIMEOUT)
    assert not [thread for thread in threading.enumerate() if thread.name == "photoflow-reader" and thread.is_alive()], "closing ends the reader's thread"
