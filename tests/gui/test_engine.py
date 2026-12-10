"""The GUI seam's run engine: serialization, fan-out, and the shutdown path.

No Qt. The engine is deliberately Qt-free (see `engine.py`), so these run in
the same environment as the rest of the suite and cover the parts where being
wrong is expensive: global serialization, the audit tee, and close.

`run_auth` and `run_download` are injected throughout. That is not only for
speed, it keeps this slice's tests independent of the seam slice's signature,
so the two can be built in parallel worktrees without one blocking the other.
`test_seam_contract.py` is where the real signatures are checked.
"""

from __future__ import annotations

import threading
import time

import pytest

from photoflow import cli
from photoflow.exit_codes import ExitCode, RunStatus
from photoflow.gui.engine import EngineCallbacks, Job, JobKind, RunEngine
from photoflow.gui.prompts import PromptBroker
from photoflow.gui.sinks import FanOutSink, LineStream, LogTail
from photoflow.icloud.adapter import AccountRef

TIMEOUT = 5.0


def make_config(tmp_path) -> cli.Config:
    """A real `cli.Config` on temporary paths.

    Real rather than a stub on purpose. The engine builds the core's
    collaborators through `cli.build_sink`/`build_index`/`build_coverage`, and
    building them for real is what proves they are built on the worker thread:
    `photoflow.catalog` opens sqlite with `check_same_thread` at its default,
    so a `Catalog` constructed on the wrong thread raises `ProgrammingError`
    the moment a job touches it. A stubbed builder would sail past that.
    """
    return cli.Config(
        accounts=(
            AccountRef(
                name="personal",
                apple_id="personal@example.invalid",
                session_dir=tmp_path / "sessions" / "personal",
            ),
        ),
        period=cli.PeriodConfig(
            timezone="UTC",
            book_year_start_month=4,
            book_year_start_day=1,
            default="last-month",
        ),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
    )


class FakeReport:
    def __init__(self, status=RunStatus.OK, exit_code=ExitCode.OK, message=""):
        self.status = status
        self.exit_code = exit_code
        self.message = message


class Recorder:
    """Collects callbacks and lets a test wait for a count of them."""

    def __init__(self) -> None:
        self.started: list[Job] = []
        self.finished: list = []
        self.lines: list[str] = []
        self.audit: list[tuple[str, dict]] = []
        self.idle: list[bool] = []
        self._lock = threading.Lock()

    def callbacks(self) -> EngineCallbacks:
        return EngineCallbacks(
            on_job_started=lambda job: self._append(self.started, job),
            on_job_finished=lambda result: self._append(self.finished, result),
            on_line=lambda line: self._append(self.lines, line),
            on_audit=lambda event, fields: self._append(self.audit, (event, fields)),
            on_idle_changed=lambda idle: self._append(self.idle, idle),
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


def _engine(recorder: Recorder, tmp_path, *, run_auth=None, run_download=None, run_organize=None, broker=None):
    extra = {"run_organize": run_organize} if run_organize is not None else {}
    return RunEngine(
        make_config(tmp_path),
        broker or PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=run_auth or (lambda *a, **k: RunStatus.OK),
        run_download=run_download or (lambda *a, **k: FakeReport()),
        **extra,
    )


# ----------------------------------------------------------------------
# Serialization, which the documented contract settled as a correctness requirement
# ----------------------------------------------------------------------


def test_run_all_never_runs_two_jobs_at_once(tmp_path) -> None:
    """The catalog has one writer at a time, structurally.

    Two accounts share the SQLite catalog and the core does not support
    concurrent writers, so this is the test that keeps the GUI from
    introducing a race the CLI never had. It fails if the engine ever grows a
    second worker thread or dispatches on the caller's thread.
    """
    concurrent = 0
    peak = 0
    lock = threading.Lock()

    def slow_download(*args, **kwargs):
        nonlocal concurrent, peak
        with lock:
            concurrent += 1
            peak = max(peak, concurrent)
        time.sleep(0.02)
        with lock:
            concurrent -= 1
        return FakeReport()

    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=slow_download)
    try:
        engine.submit_all(
            [Job(JobKind.DOWNLOAD, f"account-{n}", period="2025-04") for n in range(6)]
        )
        recorder.wait_for_finished(6)
    finally:
        engine.close(TIMEOUT)

    assert peak == 1, f"{peak} jobs ran concurrently; the catalog has one writer"
    assert len(recorder.finished) == 6


def test_jobs_run_in_submission_order(tmp_path) -> None:
    order: list[str] = []
    recorder = Recorder()
    engine = _engine(
        recorder,
        tmp_path,
        run_download=lambda *a, **k: (order.append(k["account_name"]), FakeReport())[1],
    )
    try:
        engine.submit_all([Job(JobKind.DOWNLOAD, name) for name in ("a", "b", "c")])
        recorder.wait_for_finished(3)
    finally:
        engine.close(TIMEOUT)

    assert order == ["a", "b", "c"]


def test_submit_does_not_block_the_calling_thread(tmp_path) -> None:
    """A click must never freeze the window."""
    release = threading.Event()
    recorder = Recorder()
    engine = _engine(
        recorder, tmp_path, run_download=lambda *a, **k: (release.wait(TIMEOUT), FakeReport())[1]
    )
    try:
        started = time.monotonic()
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        engine.submit(Job(JobKind.DOWNLOAD, "work"))
        assert time.monotonic() - started < 0.5
    finally:
        release.set()
        engine.close(TIMEOUT)


# ----------------------------------------------------------------------
# The non-prompting launch check
# ----------------------------------------------------------------------


def test_session_check_is_never_given_a_prompt_provider(tmp_path) -> None:
    """`auth --status` earns its place by not prompting. Keep it that way.

    the documented contract puts this on launch so Scott confirms config, staging, and
    catalog are healthy before anything asks Apple for a code. Handing it a
    provider would silently make it capable of prompting, and the safety
    property would be gone with no visible change.
    """
    seen: dict = {}
    recorder = Recorder()
    engine = _engine(
        recorder,
        tmp_path,
        run_auth=lambda *a, **k: (seen.update(k), RunStatus.OK)[1],
    )
    try:
        engine.submit(Job(JobKind.AUTH_STATUS, "personal"))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)

    assert seen["status_only"] is True
    assert "password_provider" not in seen
    assert "code_prompt" not in seen
    assert JobKind.AUTH_STATUS not in JobKind.PROMPTING


def test_interactive_sign_in_passes_both_providers_and_interactive_false(tmp_path) -> None:
    """The pinned seam contract, asserted from the calling side.

    A windowed binary has no tty, so `interactive=False` plus explicitly
    passed providers is exactly the combination that has to work. If the seam
    ever went back to gating on the tty check, this is what would catch it.
    """
    seen: dict = {}
    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_auth=lambda *a, **k: (seen.update(k), RunStatus.OK)[1])
    try:
        engine.submit(Job(JobKind.AUTH, "personal"))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)

    assert seen["status_only"] is False
    assert seen["interactive"] is False
    assert callable(seen["password_provider"])
    assert callable(seen["code_prompt"])


def test_download_passes_both_providers_and_interactive_false(tmp_path) -> None:
    seen: dict = {}
    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=lambda *a, **k: (seen.update(k), FakeReport())[1])
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal", period="2025-04", limit=7))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)

    assert seen["interactive"] is False
    assert seen["period_spec"] == "2025-04"
    assert seen["limit"] == 7
    assert seen["full_inventory"] is False
    assert callable(seen["password_provider"])
    assert callable(seen["code_prompt"])


def test_download_falls_back_to_the_configured_default_period(tmp_path) -> None:
    seen: dict = {}
    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=lambda *a, **k: (seen.update(k), FakeReport())[1])
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)

    assert seen["period_spec"] == "last-month"


# ----------------------------------------------------------------------
# Close: the shutdown-cancels-outstanding-prompts path
# ----------------------------------------------------------------------


def test_close_unblocks_a_worker_waiting_on_a_prompt(tmp_path) -> None:
    """Scott closes the window while the two-factor dialog is open.

    The worker is genuinely blocked inside `code_prompt()` when `close()`
    runs. If close joined the thread before shutting the broker down, this
    hangs forever with no window left to explain why. The assertion is that
    close returns True, meaning the thread actually joined.
    """
    prompted = threading.Event()
    answered: list = []

    def blocking_auth(config, **kwargs):
        prompted.set()
        answered.append(kwargs["code_prompt"]())
        return RunStatus.AUTH_REQUIRED

    recorder = Recorder()
    # A broker whose delivery goes nowhere, which is exactly a modal that is
    # open and will never be answered.
    broker = PromptBroker(lambda request: None)
    engine = _engine(recorder, tmp_path, run_auth=blocking_auth, broker=broker)

    engine.submit(Job(JobKind.AUTH, "personal"))
    assert prompted.wait(TIMEOUT), "the worker never reached the prompt"

    assert engine.close(TIMEOUT) is True, "close did not join the worker: deadlock"
    assert answered == [None], "the interrupted prompt must resolve as cancel"


def test_close_waits_for_the_running_job_rather_than_interrupting_it(tmp_path) -> None:
    """Ruling Q3: there is no Stop, and close is a slower close, not a Stop.

    A job interrupted between enumeration and `coverage.mark_completed` would
    record a partially staged period as complete and permanently hole the
    catalog. So the running job must reach its own end.
    """
    finished_cleanly = threading.Event()
    started = threading.Event()

    def slow_download(*args, **kwargs):
        started.set()
        time.sleep(0.15)
        finished_cleanly.set()
        return FakeReport()

    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=slow_download)
    engine.submit(Job(JobKind.DOWNLOAD, "personal"))
    assert started.wait(TIMEOUT)

    assert engine.close(TIMEOUT) is True
    assert finished_cleanly.is_set(), "close cut a running job short"
    assert len(recorder.finished) == 1


def test_submit_after_close_is_refused(tmp_path) -> None:
    recorder = Recorder()
    engine = _engine(recorder, tmp_path)
    engine.close(TIMEOUT)

    assert engine.submit(Job(JobKind.DOWNLOAD, "personal")) is False
    assert recorder.started == []


def test_close_is_safe_to_call_twice(tmp_path) -> None:
    recorder = Recorder()
    engine = _engine(recorder, tmp_path)
    assert engine.close(TIMEOUT) is True
    assert engine.close(TIMEOUT) is True


def test_a_crashing_job_does_not_kill_the_worker(tmp_path) -> None:
    """One bad run must not leave a live window with dead buttons behind it."""

    def explode_once(*args, **kwargs):
        # Only the first account fails, so the second job proves the worker
        # is still alive and still pulling from the queue afterwards.
        if kwargs["account_name"] == "personal":
            raise RuntimeError("boom")
        return FakeReport()

    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=explode_once)
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(1)
        engine.submit(Job(JobKind.DOWNLOAD, "work"))
        recorder.wait_for_finished(2)
    finally:
        engine.close(TIMEOUT)

    first = recorder.finished[0]
    assert first.exit_code == ExitCode.CONFIG_ERROR
    assert "boom" in first.message
    assert first.detail, "a crash should keep its traceback for the log"
    assert recorder.finished[1].ok


def test_unknown_job_kind_is_refused_at_construction() -> None:
    with pytest.raises(ValueError):
        Job("reconcile", "personal")


# ----------------------------------------------------------------------
# Fan-out and the log tail
# ----------------------------------------------------------------------


def test_fan_out_writes_the_durable_sink_before_the_gui() -> None:
    """Ordering is the guarantee. The audit record lands first."""
    order: list[str] = []

    class Sink:
        def __init__(self, name):
            self.name = name

        def emit(self, event, fields):
            order.append(self.name)

    FanOutSink((Sink("audit"),), (Sink("gui"),)).emit("run.started", {})
    assert order == ["audit", "gui"]


def test_a_throwing_gui_listener_cannot_cost_the_run_its_audit_record() -> None:
    """The GUI is a spectator. It does not get to abort a download."""
    written: list = []
    errors: list = []

    class Good:
        def emit(self, event, fields):
            written.append(event)

    class Bad:
        def emit(self, event, fields):
            raise RuntimeError("widget is gone")

    sink = FanOutSink(
        (Good(),), (Bad(), Good()), on_error=lambda s, e: errors.append(e)
    )
    sink.emit("run.started", {})

    assert written == ["run.started", "run.started"]
    assert len(errors) == 1


# Round-3 external review, finding 2. A durable audit failure and an optional
# listener failure used to share one handler, so a full disk or a permission
# change was swallowed exactly like a dead widget and the download went on
# writing files and catalog rows with no durable record of any of it. These
# three tests pin the distinction from both sides.


def test_a_durable_audit_failure_is_fatal_and_is_not_swallowed() -> None:
    """No audit trail, no run. Auditability is not best-effort."""
    errors: list = []

    class FullDisk:
        def emit(self, event, fields):
            raise OSError(28, "No space left on device")

    sink = FanOutSink((FullDisk(),), (), on_error=lambda s, e: errors.append(e))

    with pytest.raises(OSError):
        sink.emit("download.installed", {})
    assert errors == [], "a durable failure must not be routed to the listener handler"


def test_a_durable_failure_aborts_before_any_listener_runs() -> None:
    """The GUI must not show progress for a run that is no longer recorded."""
    seen: list = []

    class Broken:
        def emit(self, event, fields):
            raise OSError("audit log is gone")

    class Listener:
        def emit(self, event, fields):
            seen.append(event)

    with pytest.raises(OSError):
        FanOutSink((Broken(),), (Listener(),)).emit("download.installed", {})
    assert seen == []


def test_a_failing_audit_log_stops_the_job_rather_than_downloading_on(
    tmp_path, monkeypatch
) -> None:
    """The whole finding, end to end through the engine's own wiring.

    Patching `cli.build_sink` rather than the engine's internals is the point:
    the engine constructs the fan-out itself, so a test that hands it a
    pre-built sink would pass even if `_build_components` went back to
    swallowing durable failures. This makes the *real* durable sink fail the
    way a full disk fails, and asserts the job reports the failure rather than
    reporting success over a run nothing recorded.
    """

    class FullDiskLog:
        def emit(self, event, fields):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli, "build_sink", lambda config: FullDiskLog())

    recorder = Recorder()
    # A stand-in run that emits, which is what every real observation does.
    # That emit is where the failure has to surface.
    def emitting_download(*args, **kwargs):
        kwargs["sink"].emit("download.installed", {})
        return FakeReport()

    engine = _engine(recorder, tmp_path, run_download=emitting_download)
    engine.submit(Job(JobKind.DOWNLOAD, "personal"))
    recorder.wait_for_finished(1)
    engine.close(TIMEOUT)

    result = recorder.finished[0]
    assert not result.ok, "a run that cannot be audited must not report success"
    assert "No space left on device" in (result.message + result.detail)


def test_log_tail_is_bounded_and_admits_what_it_dropped() -> None:
    tail = LogTail(capacity=3)
    for n in range(10):
        tail.append(f"line {n}")

    assert tail.lines() == ("line 7", "line 8", "line 9")
    assert tail.dropped == 7


def test_line_stream_reassembles_print_into_whole_lines() -> None:
    """`print` writes text and terminator separately; one line must stay one."""
    lines: list[str] = []
    stream = LineStream(lines.append)

    print("personal: ok (observed 3)", file=stream)
    print("second line", file=stream)

    assert lines == ["personal: ok (observed 3)", "second line"]


def test_line_stream_flush_emits_a_trailing_partial_line() -> None:
    lines: list[str] = []
    stream = LineStream(lines.append)
    stream.write("no newline here")
    assert lines == []
    stream.flush()
    assert lines == ["no newline here"]


def test_the_consolidation_jobs_call_the_console_function_with_the_inspectors_name(tmp_path) -> None:
    """Slice 15: CONSOLIDATE and CONSOLIDATE_UNDO go through `cli.run_consolidate_command`, via `inspector`."""
    seen: list[dict] = []
    recorder = Recorder()
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_consolidate=lambda *a, **k: (seen.append(k), RunStatus.OK)[1],
    )
    try:
        engine.submit(Job(JobKind.CONSOLIDATE, "personal", file_id=7, value="d0123456789ab"))
        engine.submit(Job(JobKind.CONSOLIDATE_UNDO, "personal", file_id=7, value="v3"))
        recorder.wait_for_finished(2)
    finally:
        engine.close(TIMEOUT)
    assert [(k["action"], k["group"], k["keep"], k["via"]) for k in seen] == [
        ("keep", "d0123456789ab", 7, "inspector"), ("undo", "v3", None, "inspector"),
    ]
    assert all(result.ok for result in recorder.finished)
    assert JobKind.CONSOLIDATE not in JobKind.QUIET and JobKind.CONSOLIDATE_UNDO not in JobKind.PROMPTING
    with pytest.raises(ValueError, match="keeper's file id and the group id"):
        Job(JobKind.CONSOLIDATE, "personal", file_id=7)
    with pytest.raises(ValueError, match="needs the group id"):
        Job(JobKind.CONSOLIDATE_UNDO, "personal")
    assert Job(JobKind.CONSOLIDATE, "personal", file_id=7, value="v3").label == "consolidate v3 keeping file 7"


def test_the_ai_jobs_read_the_status_and_run_the_console_function_with_the_key_as_stdin(tmp_path) -> None:
    """Slice 17: AI_STATUS is a query; AI_ACTION goes through `cli.run_ai_command` with the key reaching it as stdin only."""
    from photoflow.gui.providers_model import AiRequest
    from photoflow.providers import AiConfig, AiStatus

    seen: list[dict] = []
    statuses: list = []
    recorder = Recorder()
    sentinel = AiStatus(enabled=False, credential_store="fake", credential_fallback=False, profiles=(), choices=(), authorizations=())

    def fake_run_ai(config, **kwargs):
        stdin = kwargs.pop("stdin")
        kwargs["stdin_text"] = stdin.read() if stdin is not None else None
        kwargs.pop("sink"); kwargs.pop("index"); kwargs.pop("stream"); kwargs.pop("credentials")
        seen.append(kwargs)
        return RunStatus.OK

    def fake_status(**kwargs):
        statuses.append(kwargs)
        return sentinel

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_ai=fake_run_ai,
        build_ai_status=fake_status,
        build_credentials=lambda config: "the-store",
    )
    try:
        engine.submit(Job(JobKind.AI_STATUS, "*"))
        engine.submit(Job(JobKind.AI_ACTION, "*", ai=AiRequest("set-key", "oai", secret="sk-secret")))
        engine.submit(Job(JobKind.AI_ACTION, "*", ai=AiRequest("authorize", "oai", kind="thumbnail")))
        recorder.wait_for_finished(3)
    finally:
        engine.close(TIMEOUT)
    assert all(result.ok for result in recorder.finished)
    assert recorder.finished[0].payload is sentinel and recorder.finished[1].payload is sentinel
    assert statuses[0]["credentials"] == "the-store"
    assert seen[0]["action"] == "set-key" and seen[0]["key_stdin"] is True and seen[0]["stdin_text"] == "sk-secret\n"
    assert seen[0]["interactive"] is False and seen[0]["yes"] is True
    assert seen[1]["action"] == "authorize" and seen[1]["kind"] == "thumbnail" and seen[1]["key_stdin"] is False and seen[1]["stdin_text"] is None
    assert "sk-secret" not in " ".join(job.label for job in recorder.started)
    assert JobKind.AI_STATUS in JobKind.QUIET and JobKind.AI_ACTION not in JobKind.QUIET
    assert JobKind.AI_STATUS not in JobKind.PROMPTING and JobKind.AI_ACTION not in JobKind.PROMPTING
    with pytest.raises(ValueError, match="needs an AI request"):
        Job(JobKind.AI_ACTION, "*")
    with pytest.raises(ValueError, match="takes no AI request"):
        Job(JobKind.DASHBOARD, "*", ai=AiRequest("validate", "x"))
    assert Job(JobKind.AI_STATUS, "*").label == "read AI providers"


def test_the_people_jobs_read_the_view_and_run_the_console_functions(tmp_path) -> None:
    """Slice 18: PEOPLE is a query; PEOPLE_ACTION goes through `cli.run_people_command` or `cli.run_faces_command`."""
    from photoflow.gui.people_model import PeopleRequest

    people_calls: list[dict] = []
    faces_calls: list[dict] = []
    views: list = []
    recorder = Recorder()
    sentinel = object()

    def fake_people(config, **kwargs):
        kwargs.pop("sink"); kwargs.pop("index"); kwargs.pop("stream")
        people_calls.append(kwargs)
        return RunStatus.OK

    def fake_faces(config, **kwargs):
        kwargs.pop("sink"); kwargs.pop("index"); kwargs.pop("stream")
        faces_calls.append(kwargs)
        return [FakeReport(RunStatus.INCOMPLETE, ExitCode.INCOMPLETE)] if kwargs["refresh"] else RunStatus.OK

    def fake_view(config, catalog):
        views.append(catalog)
        return sentinel

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_people=fake_people,
        run_faces=fake_faces,
        build_people=fake_view,
        build_credentials=lambda config: "the-store",
    )
    try:
        engine.submit(Job(JobKind.PEOPLE, "*"))
        engine.submit(Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("name", face_id=3, name="Alice", face_ids=(3, 4), exclude_ids=(5,), expect=2)))
        engine.submit(Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("remove", all_people=True, expect=9)))
        engine.submit(Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("download-models")))
        engine.submit(Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("refresh")))
        recorder.wait_for_finished(5)
    finally:
        engine.close(TIMEOUT)
    assert [result.ok for result in recorder.finished] == [True, True, True, True, False]
    assert all(result.payload is sentinel for result in recorder.finished), "every people job returns the refreshed view"
    assert len(views) == 5
    assert people_calls[0]["action"] == "name" and people_calls[0]["face_id"] == 3 and people_calls[0]["name"] == "Alice"
    assert people_calls[0]["yes"] is True and people_calls[0]["interactive"] is False
    # The exact faces the page showed and the number on its button reach the console function with the request.
    assert (people_calls[0]["face_ids"], people_calls[0]["exclude_ids"], people_calls[0]["expect"]) == ((3, 4), (5,), 2)
    assert people_calls[1]["action"] == "remove" and people_calls[1]["all_people"] is True and people_calls[1]["yes"] is True
    assert people_calls[1]["expect"] == 9
    assert faces_calls[0]["action"] == "download-models" and faces_calls[0]["credentials"] == "the-store"
    assert faces_calls[1]["action"] is None and faces_calls[1]["refresh"] is True and faces_calls[1]["account_name"] is None
    assert recorder.finished[4].status is RunStatus.INCOMPLETE
    assert [job.label for job in recorder.started] == ["people name 3 Alice", "people remove --everyone", "faces download-models", "faces --refresh"], (
        "the read for the tab never starts the busy state; the four actions do"
    )


def test_the_index_jobs_run_the_batch_behind_everything_and_forget_through_the_console_function(tmp_path) -> None:
    """Slice 19: INDEX is one `semantic.index_batch` at the lowest priority, chained while more is left; INDEX_FORGET is `index forget`."""
    from photoflow.semantic import IndexBatchReport

    batches: list[dict] = []
    forgets: list[dict] = []
    recorder = Recorder()

    def fake_batch(config, **kwargs):
        kwargs.pop("sink"); kwargs.pop("catalog")
        kwargs["seen"].add(len(batches) + 1)
        batches.append(kwargs)
        return IndexBatchReport(files=kwargs["limit"], captioned=1, embedded=1, remaining=0 if len(batches) >= 2 else 10, more=len(batches) < 2)

    def fake_run_index(config, **kwargs):
        kwargs.pop("sink"); kwargs.pop("index"); kwargs.pop("stream")
        forgets.append(kwargs)
        return RunStatus.OK

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        index_batch=fake_batch,
        run_index=fake_run_index,
        build_credentials=lambda config: "the-store",
    )
    try:
        engine.submit(Job(JobKind.INDEX, "*"))
        recorder.wait_for_finished(2)
        engine.submit(Job(JobKind.INDEX_FORGET, "*"))
        recorder.wait_for_finished(3)
        engine.submit(Job(JobKind.INDEX, "*"))
        recorder.wait_for_finished(4)
    finally:
        engine.close(TIMEOUT)
    assert len(batches) == 3, "the first batch said more was left, so the engine queued one more; the second said no; the third is a fresh submit"
    assert batches[0]["limit"] == 24 and batches[0]["account_name"] is None and batches[0]["credentials"] == "the-store"
    assert batches[0]["seen"] is batches[1]["seen"] and batches[1]["seen"] == {1, 2}, "the chain's batches share one seen set, so a failed file is not taken again"
    assert batches[2]["seen"] == {3}, "a fresh INDEX job starts the set over"
    assert recorder.finished[1].job.chained and not recorder.finished[0].job.chained
    with pytest.raises(ValueError, match="never chained"):
        Job(JobKind.THUMBNAILS, "*", chained=True)
    assert all(result.ok for result in recorder.finished)
    assert recorder.finished[0].payload.more and not recorder.finished[1].payload.more
    assert forgets == [{"action": "forget", "account_name": None, "refresh": False}]
    assert recorder.started == [], "neither a background batch nor the quick forget starts the busy state, so Home stays live"
    assert JobKind.INDEX_FORGET in JobKind.LEAVES_HOME_ALONE and JobKind.INDEX in JobKind.LEAVES_HOME_ALONE
    assert Job(JobKind.INDEX, "*").priority == 2 and Job(JobKind.INDEX, "personal").label == "index batch (personal)"
    assert JobKind.INDEX in JobKind.BACKGROUND and JobKind.INDEX in JobKind.QUIET and JobKind.INDEX_FORGET not in JobKind.QUIET
    assert Job(JobKind.INDEX_FORGET, "*").label == "index forget"


def test_the_suggest_jobs_read_the_list_and_run_the_console_function_on_the_worker(tmp_path) -> None:
    """Slice 20: SUGGEST_LIST is a query; SUGGEST_ACTION goes through `cli.run_suggest_command` and returns the refreshed list."""
    from photoflow.catalog import AiSuggestionCounts
    from photoflow.gui.suggestions_model import SuggestRequest, Suggestions

    seen: list[dict] = []
    reads: list[tuple] = []
    recorder = Recorder()
    sentinel = Suggestions(rows=(), counts=AiSuggestionCounts(), enabled=False, profile="none")

    def fake_run_suggest(config, **kwargs):
        kwargs.pop("sink"); kwargs.pop("index"); kwargs.pop("stream")
        seen.append(kwargs)
        return RunStatus.OK if kwargs["action"] != "accept" else RunStatus.INCOMPLETE

    def fake_build(config, catalog):
        reads.append((config, catalog))
        return sentinel

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_suggest=fake_run_suggest,
        build_suggestions=fake_build,
        build_credentials=lambda config: "the-store",
    )
    try:
        engine.submit(Job(JobKind.SUGGEST_LIST, "*"))
        engine.submit(Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("run")))
        engine.submit(Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("accept", ids=(4,), name="Beach day")))
        engine.submit(Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("refresh", include_declined=True)))
        recorder.wait_for_finished(4)
    finally:
        engine.close(TIMEOUT)
    assert recorder.finished[0].ok and recorder.finished[0].payload is sentinel and len(reads) == 4
    assert seen[0]["action"] == "run" and seen[0]["credentials"] == "the-store" and seen[0]["via"] == "page"
    assert seen[1] == {"action": "accept", "ids": (4,), "name": "Beach day", "include_declined": False, "credentials": "the-store", "via": "page"}
    assert not recorder.finished[2].ok and recorder.finished[2].payload is sentinel, "a refused accept still re-renders the page"
    assert seen[2]["action"] == "refresh" and seen[2]["include_declined"] is True
    assert JobKind.SUGGEST_LIST in JobKind.QUIET and JobKind.SUGGEST_ACTION not in JobKind.QUIET
    assert JobKind.SUGGEST_LIST not in JobKind.PROMPTING and JobKind.SUGGEST_ACTION not in JobKind.PROMPTING
    assert Job(JobKind.SUGGEST_LIST, "*").label == "read suggestions"
    assert Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("accept", ids=(4, 5))).label == "suggest accept 4, 5"
    assert Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("refresh", include_declined=True)).label == "suggest refresh --declined"
    with pytest.raises(ValueError, match="needs a suggest request"):
        Job(JobKind.SUGGEST_ACTION, "*")
    with pytest.raises(ValueError, match="takes no suggest request"):
        Job(JobKind.DASHBOARD, "*", suggest=SuggestRequest("run"))


def test_the_suggestions_read_is_of_the_rows_the_page_asks_for(tmp_path) -> None:
    """the documented contract: the page's query rides on the read, and on an action so the list that comes back is of the same rows."""
    from photoflow.gui.suggestions_model import SuggestQuery, SuggestRequest

    reads: list[tuple] = []
    recorder = Recorder()

    def fake_build(config, catalog, *query):
        reads.append(query)
        return "the list"

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_suggest=lambda config, **kwargs: RunStatus.OK,
        build_suggestions=fake_build,
        build_credentials=lambda config: "the-store",
    )
    more = SuggestQuery(kind="tag", limit=200, before_id=4100)
    open_rows = SuggestQuery(kind="event", state=None, limit=600)
    try:
        engine.submit(Job(JobKind.SUGGEST_LIST, "*"))
        engine.submit(Job(JobKind.SUGGEST_LIST, "*", suggest_query=more))
        engine.submit(Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("decline", ids=(7,), query=open_rows)))
        engine.submit(Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("decline", ids=(8,))))
        recorder.wait_for_finished(4)
    finally:
        engine.close(TIMEOUT)
    assert sorted(reads, key=repr) == sorted([(), (more,), (open_rows,), ()], key=repr), "no query: the builder's own first screenful"
    assert SuggestRequest("decline", ids=(7,), query=open_rows) == SuggestRequest("decline", ids=(7,)), "the query is not part of what the action does"
    with pytest.raises(ValueError, match="takes no suggest query"):
        Job(JobKind.DASHBOARD, "*", suggest_query=more)



def test_the_compare_jobs_read_the_view_and_run_the_console_function_on_the_worker(tmp_path) -> None:
    """Slice 21: COMPARE_READ is a query; COMPARE_ACTION goes through `cli.run_compare_command` and returns the refreshed read."""
    from photoflow.gui.compare_model import CompareRequest, CompareView

    seen: list[dict] = []
    reads: list[tuple] = []
    recorder = Recorder()
    sentinel = CompareView(enabled=True)

    class FakeRun:
        def __init__(self, run_id):
            self.id = run_id

    class FakeReport:
        status = RunStatus.INCOMPLETE
        run = FakeRun(7)

    def fake_run_compare(config, **kwargs):
        kwargs.pop("sink"); kwargs.pop("index"); kwargs.pop("stream")
        seen.append(kwargs)
        if kwargs["action"] == "run":
            return FakeReport()
        return RunStatus.OK if kwargs["action"] != "decline" else RunStatus.INCOMPLETE

    def fake_build(config, catalog, *, credentials=None, run_id=None):
        reads.append((config, catalog, credentials, run_id))
        return sentinel

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_compare=fake_run_compare,
        build_compare=fake_build,
        build_credentials=lambda config: "the-store",
    )
    try:
        engine.submit(Job(JobKind.COMPARE_READ, "*"))
        engine.submit(Job(JobKind.COMPARE_READ, "*", compare=CompareRequest("show", run_id=3)))
        engine.submit(Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("run", task="caption", profiles=("spark", "ollama"), ids=(1, 2))))
        engine.submit(Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("accept", ids=(4,), run_id=7)))
        engine.submit(Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("decline", ids=(5,), run_id=7)))
        engine.submit(Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("forget")))
        recorder.wait_for_finished(6)
    finally:
        engine.close(TIMEOUT)
    assert recorder.finished[0].ok and recorder.finished[0].payload is sentinel
    assert [r[3] for r in reads] == [None, 3, 7, 7, 7, None], "a run shows the run it made; accept and decline re-read the run they were on"
    assert all(r[2] == "the-store" for r in reads)
    assert seen[0] == {
        "action": "run", "task": "caption", "profiles": ("spark", "ollama"), "ids": (1, 2), "run_id": None, "max_tokens": None,
        "logprobs": True, "credentials": "the-store", "via": "page",
    }
    assert not recorder.finished[2].ok and recorder.finished[2].status is RunStatus.INCOMPLETE and recorder.finished[2].payload is sentinel, "a run with a refusal is reported as incomplete and still re-renders"
    assert seen[1]["action"] == "accept" and seen[1]["ids"] == (4,) and recorder.finished[3].ok
    assert not recorder.finished[4].ok and recorder.finished[5].ok
    assert JobKind.COMPARE_READ in JobKind.QUIET and JobKind.COMPARE_ACTION not in JobKind.QUIET
    assert JobKind.COMPARE_READ not in JobKind.PROMPTING and JobKind.COMPARE_ACTION not in JobKind.PROMPTING
    assert Job(JobKind.COMPARE_READ, "*").label == "read comparisons"
    assert Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("run", task="caption", profiles=("a", "b"), ids=(1,))).label == "compare caption with a, b over 1 target(s)"
    assert Job(JobKind.COMPARE_ACTION, "*", compare=CompareRequest("accept", ids=(4, 5))).label == "compare accept 4, 5"
    with pytest.raises(ValueError, match="needs a compare request"):
        Job(JobKind.COMPARE_ACTION, "*")
    with pytest.raises(ValueError, match="takes no compare request"):
        Job(JobKind.DASHBOARD, "*", compare=CompareRequest("forget"))


def test_stop_targets_current_job_and_does_not_leak_to_next_job(tmp_path):
    from photoflow.stop import stop_requested
    entered, release = threading.Event(), threading.Event()
    observed = []

    def download(*args, **kwargs):
        if kwargs["account_name"] == "first":
            entered.set()
            assert release.wait(TIMEOUT)
        observed.append(stop_requested())
        status = RunStatus.STOPPED if stop_requested() else RunStatus.OK
        return FakeReport(status, ExitCode.INCOMPLETE if stop_requested() else ExitCode.OK)

    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=download)
    try:
        assert not engine.request_stop()
        engine.submit_all([Job(JobKind.DOWNLOAD, "first"), Job(JobKind.DOWNLOAD, "second")])
        assert entered.wait(TIMEOUT)
        assert engine.request_stop()
        release.set()
        recorder.wait_for_finished(2)
        assert observed == [True, False]
        assert recorder.finished[0].status is RunStatus.STOPPED
        assert recorder.finished[1].ok
    finally:
        release.set()
        engine.close(TIMEOUT)


def test_closing_stops_the_running_job_and_the_ones_queued_behind_it_after_their_file(tmp_path):
    """Close asks for the Stop button's cooperative stop, so the engine joins in moments, not after the whole job."""
    from photoflow.stop import stop_requested
    entered, release = threading.Event(), threading.Event()
    observed = []

    def download(*args, **kwargs):
        if kwargs["account_name"] == "first":
            entered.set()
            assert release.wait(TIMEOUT)
        observed.append((kwargs["account_name"], stop_requested()))
        stopped = stop_requested()
        return FakeReport(RunStatus.STOPPED if stopped else RunStatus.OK, ExitCode.INCOMPLETE if stopped else ExitCode.OK)

    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_download=download)
    try:
        engine.submit_all([Job(JobKind.DOWNLOAD, "first"), Job(JobKind.DOWNLOAD, "second")])
        assert entered.wait(TIMEOUT)
        engine.stop_for_close()
        release.set()
        assert engine.close(TIMEOUT), "the worker joined"
        assert observed == [("first", True), ("second", True)]
        assert [r.status for r in recorder.finished] == [RunStatus.STOPPED, RunStatus.STOPPED]
    finally:
        release.set()
        engine.close(TIMEOUT)


def test_closing_leaves_a_job_that_cannot_stop_to_finish_whole(tmp_path):
    from photoflow.stop import stop_requested
    entered, release = threading.Event(), threading.Event()
    seen = []

    def auth(*args, **kwargs):
        entered.set()
        assert release.wait(TIMEOUT)
        seen.append(stop_requested())
        return RunStatus.OK

    recorder = Recorder()
    engine = _engine(recorder, tmp_path, run_auth=auth)
    try:
        engine.submit(Job(JobKind.AUTH, "first"))
        assert entered.wait(TIMEOUT)
        engine.stop_for_close()
        release.set()
        assert engine.close(TIMEOUT)
        assert seen == [False] and recorder.finished[0].status is RunStatus.OK
        assert JobKind.AUTH not in JobKind.STOPPABLE
    finally:
        release.set()
        engine.close(TIMEOUT)


def _blocked_until_stopped(entered: threading.Event, result):
    """A library pass as the real ones behave: working file by file until a stop request is seen."""
    from photoflow.stop import stop_requested

    def work(*args, **kwargs):
        entered.set()
        deadline = time.monotonic() + TIMEOUT
        while not stop_requested():
            assert time.monotonic() < deadline, "the stop request never reached the running pass"
            time.sleep(0.005)
        return result

    return work


def _pass_engine(recorder, tmp_path, entered):
    from types import SimpleNamespace

    return RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        thumbnail_batch=_blocked_until_stopped(entered, SimpleNamespace(remaining=0)),
        index_batch=_blocked_until_stopped(entered, SimpleNamespace(more=False)),
        run_verify=_blocked_until_stopped(entered, []),
        run_faces=_blocked_until_stopped(entered, RunStatus.STOPPED),
        run_suggest=_blocked_until_stopped(entered, RunStatus.STOPPED),
        build_people=lambda config, catalog: None,
        build_suggestions=lambda config, catalog: None,
        build_credentials=lambda config: "the-store",
    )


def _library_pass_job(kind: str) -> Job:
    from photoflow.gui.people_model import PeopleRequest
    from photoflow.gui.suggestions_model import SuggestRequest

    return {
        JobKind.THUMBNAILS: Job(JobKind.THUMBNAILS, "*"),
        JobKind.INDEX: Job(JobKind.INDEX, "*"),
        JobKind.VERIFY: Job(JobKind.VERIFY, "personal"),
        JobKind.PEOPLE_ACTION: Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("scan")),
        JobKind.SUGGEST_ACTION: Job(JobKind.SUGGEST_ACTION, "*", suggest=SuggestRequest("run")),
    }[kind]


#: A wrong-folder click works through `photoflow.mismatch.move_mismatched`, whose stop between photos is
#: tested there (`tests/library/test_mismatch.py`); this fixture fakes the passes it can block.
#: A removal and a videos move stop between files the same way, tested where they are (`tests/place`).
@pytest.mark.parametrize(
    "kind", sorted(JobKind.PASSES - {JobKind.MISMATCH_ACTION, JobKind.REMOVED_ACTION, JobKind.VIDEOS_ACTION})
)
def test_closing_reaches_a_running_library_pass_so_the_close_returns_within_a_file(tmp_path, kind) -> None:
    """Thumbnails, the index, a verify, a faces scan and suggestions never looked at Stop; closing ended none of them."""
    job = _library_pass_job(kind)
    entered = threading.Event()
    recorder = Recorder()
    engine = _pass_engine(recorder, tmp_path, entered)
    try:
        engine.submit(job)
        assert entered.wait(TIMEOUT)
        started = time.monotonic()
        engine.stop_for_close()
        assert engine.close(TIMEOUT), "the worker joined"
        assert time.monotonic() - started < TIMEOUT
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)
    assert job.kind in JobKind.PASSES and job.kind in JobKind.STOPPED_BY_CLOSE and job.kind not in JobKind.STOPPABLE


def test_closing_a_window_on_a_background_pass_stops_that_pass_and_leaves_the_queue_behind_it_alone(tmp_path) -> None:
    from photoflow.stop import stop_requested

    entered, release = threading.Event(), threading.Event()
    observed = []

    def download(*args, **kwargs):
        observed.append(stop_requested())
        return FakeReport()

    recorder = Recorder()
    from types import SimpleNamespace

    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=lambda *a, **k: RunStatus.OK,
        run_download=download,
        thumbnail_batch=_blocked_until_stopped(entered, SimpleNamespace(remaining=0)),
    )
    try:
        engine.submit(Job(JobKind.THUMBNAILS, "*"))
        assert entered.wait(TIMEOUT)
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        engine.stop_running_pass()
        assert engine.close(TIMEOUT)
        recorder.wait_for_finished(2)
        assert observed == [False], "a person's queued job is not stopped by closing on a background batch"
    finally:
        release.set()
        engine.close(TIMEOUT)


def test_stop_reaches_a_running_export_and_an_incomplete_one_is_reported_incomplete(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from photoflow import export as export_module
    from photoflow.stop import stop_requested
    entered, release = threading.Event(), threading.Event()

    def fake_export(plan, *, catalog, sink, stream):
        if plan == "first":
            entered.set()
            assert release.wait(TIMEOUT)
            return SimpleNamespace(outcome="stopped" if stop_requested() else "complete", message="")
        return SimpleNamespace(outcome="incomplete", message="1 failed")

    monkeypatch.setattr(export_module, "run_export", fake_export)
    recorder = Recorder()
    engine = _engine(recorder, tmp_path)
    try:
        engine.submit_all([Job(JobKind.EXPORT, "*", export="first"), Job(JobKind.EXPORT, "*", export="second")])
        assert entered.wait(TIMEOUT)
        assert engine.request_stop()
        release.set()
        recorder.wait_for_finished(2)
        assert recorder.finished[0].status is RunStatus.STOPPED
        assert recorder.finished[1].status is RunStatus.INCOMPLETE
    finally:
        release.set()
        engine.close(TIMEOUT)


def test_the_export_screen_is_read_on_the_worker_from_the_pickers_choices(tmp_path):
    from photoflow.gui.export_model import ExportStateRequest
    from photoflow.gui.prompts import PromptBroker
    seen = []
    threads = []

    def build(config, catalog, **choices):
        seen.append(choices)
        threads.append(threading.current_thread())
        return "the-state"

    recorder = Recorder()
    engine = RunEngine(make_config(tmp_path), PromptBroker(lambda request: None), recorder.callbacks(), build_export_state=build)
    try:
        request = ExportStateRequest(selected_mode="albums", selected_album_names=("Lake",), convert_heic=False)
        engine.submit(Job(JobKind.EXPORT_STATE, "*", export_state=request))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)
    assert recorder.finished[0].ok and recorder.finished[0].payload == "the-state"
    assert threads[0] is not threading.main_thread()
    assert seen[0]["selected_mode"] == "albums" and seen[0]["selected_album_names"] == ("Lake",) and seen[0]["convert_heic"] is False
    assert JobKind.EXPORT_STATE in JobKind.QUIET
    with pytest.raises(ValueError, match="needs an export state request"):
        Job(JobKind.EXPORT_STATE, "*")
    with pytest.raises(ValueError, match="takes no export state request"):
        Job(JobKind.DASHBOARD, "*", export_state=ExportStateRequest())


def test_a_stopped_sync_with_a_failed_step_is_not_reported_as_stopped(tmp_path, monkeypatch):
    from photoflow import sync
    from photoflow.sync import OUTCOME_FAILED, StepResult, SyncReport

    def stopped_report(failed):
        report = SyncReport(stopped=True)
        report.steps = [StepResult("personal", "download", OUTCOME_FAILED if failed else "stopped", exit_code=2 if failed else 3)]
        return report

    recorder = Recorder()
    engine = _engine(recorder, tmp_path)
    try:
        for failed, expected in ((True, RunStatus.INCOMPLETE), (False, RunStatus.STOPPED)):
            monkeypatch.setattr(sync, "run_sync", lambda *a, _failed=failed, **k: stopped_report(_failed))
            engine.submit(Job(JobKind.SYNC, "*"))
            recorder.wait_for_finished(len(recorder.finished) + 1)
            assert recorder.finished[-1].status is expected
    finally:
        engine.close(TIMEOUT)


def test_connection_and_routing_actions_run_on_the_engine_and_keep_secrets_out_of_results(tmp_path):
    from types import SimpleNamespace
    from photoflow.gui.providers_model import AiRequest

    class Store:
        fallback = False
        def __init__(self): self.values = {}
        def get(self, name): return self.values.get(name)
        def set(self, name, value): self.values[name] = value
        def delete(self, name): return self.values.pop(name, None) is not None
        def describe(self): return "test store"

    store = Store()
    recorder = Recorder()
    engine = RunEngine(make_config(tmp_path), PromptBroker(lambda request: None), recorder.callbacks(),
                       build_credentials=lambda config: store)
    model = SimpleNamespace(identifier="example-model", name="fast", capabilities={"vision": "your word"})
    draft = SimpleNamespace(name="Example", provider_type="openai", base_url="https://api.openai.com/v1",
                            cloud_override=False, models=[model], routes={"vision": "fast"},
                            permissions={"thumbnail"}, secret="invented-secret")
    try:
        engine.submit(Job(JobKind.AI_ACTION, "*", ai=AiRequest("add-connection", "Example", connection=draft)))
        recorder.wait_for_finished(1)
        assert recorder.finished[0].ok, recorder.finished[0].message
        status = recorder.finished[0].payload
        assert len(status.connections) == 1
        profile = status.profiles[0]
        assert profile.authorized_kinds == ("thumbnail",)
        assert draft.secret == ""
        engine.submit(Job(JobKind.AI_ACTION, "*", ai=AiRequest("settings", "", enabled=True,
                      routes=(("caption", profile.profile.name),))))
        recorder.wait_for_finished(2)
        assert recorder.finished[1].ok
        assert recorder.finished[1].payload.enabled
        assert "invented-secret" not in repr(recorder.finished)
    finally:
        engine.close(TIMEOUT)


def test_export_exclusion_and_include_run_on_worker(tmp_path) -> None:
    from photoflow.catalog import Catalog

    config = make_config(tmp_path)
    path = tmp_path / "sample.jpg"
    path.write_bytes(b"invented sample")
    with Catalog(config.catalog_path) as catalog:
        catalog.record(sha256="a" * 64, path=str(path), account="personal", asset_id="sample", byte_size=15, role="original")
        file_id = catalog.copy_for_path(str(path)).id
    recorder = Recorder()
    engine = _engine(recorder, tmp_path)
    try:
        engine.submit(Job(JobKind.EXPORT_EXCLUSION, "*", file_ids=(file_id,), value="exclude"))
        recorder.wait_for_finished(1)
        assert recorder.finished[-1].ok
        with Catalog(config.catalog_path) as catalog:
            assert file_id in catalog.export_excluded_ids()
        engine.submit(Job(JobKind.EXPORT_EXCLUSION, "*", file_ids=(file_id,), value="include"))
        recorder.wait_for_finished(2)
        assert recorder.finished[-1].ok
        with Catalog(config.catalog_path) as catalog:
            assert file_id not in catalog.export_excluded_ids()
    finally:
        engine.close(TIMEOUT)

    with pytest.raises(ValueError):
        Job(JobKind.EXPORT_EXCLUSION, "*", file_ids=(), value="exclude")

def test_reconfigure_closes_the_old_catalog_on_the_worker_and_rebuilds(tmp_path) -> None:
    """The worker owns the catalog connection, so the worker closes it.

    Closing from the UI thread raises sqlite's thread check, which the old
    teardown swallowed, leaving the previous catalog open. The observable
    contract: after `reconfigure`, the next job runs against the new catalog
    file and the old connection is closed without error.
    """
    from dataclasses import replace

    recorder = Recorder()
    engine = _engine(recorder, tmp_path)
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(1)
        old_components = engine._components
        assert old_components is not None
        closed_on: list[int] = []
        real_close = old_components.index.close

        def close_and_note() -> None:
            closed_on.append(threading.get_ident())
            real_close()

        old_components.index.close = close_and_note

        new_catalog = tmp_path / "other" / "catalog.sqlite"
        engine.reconfigure(replace(engine._config, catalog_path=new_catalog))
        assert engine._components is old_components, "the UI thread must not touch the worker's collaborators"

        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(2)
        assert engine._components is not old_components
        assert new_catalog.exists()
        assert closed_on == [engine._thread.ident]
    finally:
        engine.close(TIMEOUT)


def test_only_a_job_that_writes_counts_as_writing_and_holds_the_settings_lock(tmp_path) -> None:
    from types import SimpleNamespace

    in_batch = threading.Event()
    release_batch = threading.Event()
    in_download = threading.Event()
    release_download = threading.Event()

    def blocking_batch(*args, **kwargs):
        in_batch.set()
        assert release_batch.wait(TIMEOUT)
        return SimpleNamespace(remaining=0)

    def blocking_download(*args, **kwargs):
        in_download.set()
        assert release_download.wait(TIMEOUT)
        return FakeReport()

    recorder = Recorder()
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=lambda *a, **k: RunStatus.OK,
        run_download=blocking_download,
        thumbnail_batch=blocking_batch,
    )
    try:
        engine.submit(Job(JobKind.THUMBNAILS, "*"))
        assert in_batch.wait(TIMEOUT)
        assert engine.busy and not engine.writing
        assert engine.settings_lock.acquire(blocking=False), "a thumbnail batch must not block applying settings"
        engine.settings_lock.release()
        release_batch.set()
        recorder.wait_for_finished(1)

        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        assert in_download.wait(TIMEOUT)
        assert engine.writing
        assert not engine.settings_lock.acquire(blocking=False)
        release_download.set()
        recorder.wait_for_finished(2)
        assert not engine.writing
    finally:
        release_batch.set()
        release_download.set()
        engine.close(TIMEOUT)


def test_a_configuration_applied_during_a_job_is_adopted_by_the_next_job(tmp_path) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    in_batch = threading.Event()
    release_batch = threading.Event()
    seen: list = []

    def blocking_batch(config, **kwargs):
        seen.append(config)
        in_batch.set()
        assert release_batch.wait(TIMEOUT)
        return SimpleNamespace(remaining=0)

    recorder = Recorder()
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        thumbnail_batch=blocking_batch,
    )
    try:
        original = engine._config
        engine.submit(Job(JobKind.THUMBNAILS, "*"))
        assert in_batch.wait(TIMEOUT)
        new_config = replace(original, audit_log_dir=tmp_path / "other-logs")
        engine.reconfigure(new_config)
        assert engine._config is original, "a running job keeps the configuration it started with"
        release_batch.set()
        recorder.wait_for_finished(1)

        engine.submit(Job(JobKind.THUMBNAILS, "*"))
        recorder.wait_for_finished(2)
        assert seen == [original, new_config]
    finally:
        release_batch.set()
        engine.close(TIMEOUT)


# ----------------------------------------------------------------------
# A download job organizes what is waiting, whatever the download came to
# ----------------------------------------------------------------------


class FakeOrganized:
    def __init__(self, failed=(), exit_code=ExitCode.OK, line="sync complete"):
        self.failed_steps = list(failed)
        self.exit_code = exit_code
        self._line = line

    def last_line(self) -> str:
        return self._line


@pytest.mark.parametrize("status", [RunStatus.OK, RunStatus.INCOMPLETE, RunStatus.AUTH_REQUIRED, RunStatus.EMPTY_PERIOD])
def test_a_download_job_organizes_the_account_whatever_the_download_came_to(tmp_path, status) -> None:
    organized: list[dict] = []
    code = ExitCode.OK if status in (RunStatus.OK, RunStatus.EMPTY_PERIOD) else cli.exit_code_for(status)
    recorder = Recorder()
    engine = _engine(
        recorder,
        tmp_path,
        run_download=lambda *a, **k: FakeReport(status=status, exit_code=code, message="download said"),
        run_organize=lambda config, **k: (organized.append(k), FakeOrganized())[1],
    )
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)

    assert [k["account_name"] for k in organized] == ["personal"]
    result = recorder.finished[0]
    # The job reports the download's own outcome; organizing never papers over a failed download.
    assert (result.status, result.exit_code, result.message) == (status, code, "download said")


def test_a_stopped_download_is_not_followed_by_organizing(tmp_path) -> None:
    organized: list = []
    recorder = Recorder()
    engine = _engine(
        recorder,
        tmp_path,
        run_download=lambda *a, **k: FakeReport(status=RunStatus.STOPPED, exit_code=ExitCode.INCOMPLETE),
        run_organize=lambda config, **k: organized.append(k),
    )
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)
    assert organized == []


def test_an_organize_step_that_fails_after_a_clean_download_makes_the_job_incomplete(tmp_path) -> None:
    recorder = Recorder()
    engine = _engine(
        recorder,
        tmp_path,
        run_organize=lambda config, **k: FakeOrganized(failed=["place personal"], exit_code=ExitCode.INCOMPLETE, line="sync did not finish"),
    )
    try:
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        recorder.wait_for_finished(1)
    finally:
        engine.close(TIMEOUT)
    result = recorder.finished[0]
    assert (result.status, result.exit_code, result.message) == (RunStatus.INCOMPLETE, ExitCode.INCOMPLETE, "sync did not finish")


def test_a_read_for_a_tab_a_session_look_and_a_quick_forget_never_flip_idle_but_work_of_its_own_kind_does(tmp_path) -> None:
    """The owner's report: Home's buttons went grey, with no word on why, while a tab was only reading."""
    recorder = Recorder()
    gate = threading.Event()
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        recorder.callbacks(),
        run_auth=lambda *a, **k: RunStatus.OK,
        run_download=lambda *a, **k: (gate.wait(5), FakeReport())[1],
        build_dashboard=lambda *a, **k: object(),
        build_people=lambda *a, **k: object(),
        build_suggestions=lambda *a, **k: object(),
        run_index=lambda *a, **k: RunStatus.OK,
    )
    try:
        for job in (
            Job(JobKind.DASHBOARD, "*"), Job(JobKind.PEOPLE, "*"), Job(JobKind.SUGGEST_LIST, "*"),
            Job(JobKind.AUTH_STATUS, "personal"), Job(JobKind.INDEX_FORGET, "*"),
        ):
            assert engine.submit(job)
        recorder.wait_for_finished(5)
        assert recorder.idle == [] and recorder.started == [], "none of those greyed anything or told Home they began"

        # A download holds the buttons; reads queued behind it do not keep them grey after it ends.
        engine.submit(Job(JobKind.DOWNLOAD, "personal"))
        deadline = time.monotonic() + TIMEOUT
        while recorder.idle != [False] and time.monotonic() < deadline:
            time.sleep(0.005)
        engine.submit(Job(JobKind.DASHBOARD, "*"))
        engine.submit(Job(JobKind.PEOPLE, "*"))
        gate.set()
        recorder.wait_for_finished(8)
        deadline = time.monotonic() + TIMEOUT
        while recorder.idle != [False, True] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert recorder.idle == [False, True]
        assert [job.kind for job in recorder.started] == [JobKind.DOWNLOAD]
    finally:
        gate.set()
        engine.close(TIMEOUT)


def test_the_wrong_folder_jobs_read_the_list_and_move_only_on_the_click(tmp_path) -> None:
    """MISMATCH_LIST is a query; MISMATCH_ACTION moves, leaves or mentions again on the worker's own catalog connection."""
    import io
    import os

    from PIL import Image

    from photoflow.catalog import Catalog
    from photoflow.gui.mismatch_model import LEAVE, MENTION_AGAIN, MOVE, MismatchRequest
    from photoflow.library_scan import run_library_scan

    from dataclasses import replace

    config = replace(make_config(tmp_path), library_root=tmp_path / "library")
    exif = Image.Exif()
    exif.get_ifd(0x8769)[0x9003] = "2025:06:14 10:00:00"
    exif.get_ifd(0x8769)[0x9011] = "-05:00"
    for number in (1, 2):
        path = config.library_root / "2023" / "03" / f"IMG_{number}.JPG"
        path.parent.mkdir(parents=True, exist_ok=True)
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), (number, 9, 9)).save(buffer, "JPEG", exif=exif)
        path.write_bytes(buffer.getvalue())
        os.utime(path, (time.time() - 3600,) * 2)
    with Catalog(config.catalog_path) as catalog:
        from tests.library.test_library_scan import RecordingSink

        run_library_scan(config, sink=RecordingSink(), catalog=catalog)
        ids = [c.id for c in catalog.adopted_library_files(config.library_root.as_posix() + "/")]
    assert len(ids) == 2

    recorder = Recorder()
    engine = RunEngine(config, PromptBroker(lambda request: None), recorder.callbacks())
    try:
        engine.submit(Job(JobKind.MISMATCH_LIST, "*"))
        recorder.wait_for_finished(1)
        assert [i.name for i in recorder.finished[0].payload.view.items()] == ["IMG_1.JPG", "IMG_2.JPG"]
        assert (config.library_root / "2023" / "03" / "IMG_1.JPG").is_file(), "reading moves nothing"

        engine.submit(Job(JobKind.MISMATCH_ACTION, "*", mismatch=MismatchRequest(LEAVE, (ids[1],))))
        engine.submit(Job(JobKind.MISMATCH_ACTION, "*", mismatch=MismatchRequest(MOVE, (ids[0],))))
        recorder.wait_for_finished(3)
        left, moved = recorder.finished[1].payload, recorder.finished[2].payload
        assert [i.name for i in left.view.left] == ["IMG_2.JPG"] and left.view.open == 1
        assert (moved.moved, moved.failed) == (1, 0) and moved.view.open == 0
        assert (config.library_root / "2025" / "06" / "IMG_1.JPG").is_file()
        assert not (config.library_root / "2023" / "03" / "IMG_1.JPG").exists()
        assert (config.library_root / "2023" / "03" / "IMG_2.JPG").is_file(), "left where it was"

        engine.submit(Job(JobKind.MISMATCH_ACTION, "*", mismatch=MismatchRequest(MENTION_AGAIN, (ids[1],))))
        recorder.wait_for_finished(4)
        assert recorder.finished[3].payload.view.open == 1 and recorder.finished[3].payload.view.left == ()
    finally:
        engine.close(TIMEOUT)
    assert all(result.ok for result in recorder.finished)
