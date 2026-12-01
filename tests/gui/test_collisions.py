"Which work collides with which button the documented contract: the table, the engine's word on what is in hand, and the words. No Qt."

from __future__ import annotations

import re
import threading
import time

from photoflow.batch import ACTION_SET, ACTION_SUGGEST_ACCEPT, validate_request
from photoflow.exit_codes import RunStatus
from photoflow.gui import collisions
from photoflow.gui.collisions import HOLDS, NEEDS, blocker, holds, plain_job, reason
from photoflow.gui.engine import EVERY_SOURCE, EngineCallbacks, Job, JobKind, JobResult, RunEngine, Work
from photoflow.gui.people_model import ACTIONS as PEOPLE_ACTIONS
from photoflow.gui.people_model import PeopleRequest
from photoflow.gui.prompts import PromptBroker
from photoflow.gui.suggestions_model import SuggestRequest

from prepare_helpers import make_config
from test_preparer import SpyPreparer

TIMEOUT = 5.0

#: Words a person should never be shown.
JARGON = re.compile(r"\b(job|queue|queued|worker|thread|catalog|lock|locked|mutex|sqlite|engine|lane)\b", re.IGNORECASE)


def people(action: str) -> Job:
    return Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=PeopleRequest(action))


def suggest(action: str) -> Job:
    return Job(JobKind.SUGGEST_ACTION, EVERY_SOURCE, suggest=SuggestRequest(action))


def date(file_id: int = 1) -> Job:
    return Job(JobKind.REVIEW_SET, "personal", file_id=file_id, value="2024-05-01")


DOWNLOAD_MODELS = people("download-models")
CHECK = Job(JobKind.SYNC, EVERY_SOURCE)

#: One job of every kind that holds something, and the ones that cover several things by what was asked.
WRITERS = [
    CHECK,
    Job(JobKind.DOWNLOAD, "personal"),
    Job(JobKind.IMPORT_LOCAL, "card"),
    Job(JobKind.AUTH, "personal"),
    Job(JobKind.VERIFY, "personal"),
    Job(JobKind.VERIFY, "personal", repair=True),
    Job(JobKind.LOCAL_REPAIR, "personal", file_id=1, value="2"),
    date(),
    Job(JobKind.REVIEW_ACCEPT, "personal", file_id=1, value="exif:DateTimeOriginal"),
    Job(JobKind.REVIEW_UNDO, "personal", file_id=1),
    Job(JobKind.CLASSIFY_SET, "personal", file_id=1, value="screenshot"),
    Job(JobKind.BATCH, EVERY_SOURCE, batch=validate_request(ACTION_SET, "2024-05-01", (1, 2))),
    Job(JobKind.BATCH, EVERY_SOURCE, batch=validate_request(ACTION_SUGGEST_ACCEPT, None, (1, 2))),
    Job(JobKind.CONSOLIDATE, "personal", file_id=1, value="g1"),
    Job(JobKind.CONSOLIDATE_UNDO, "personal", value="g1"),
    Job(JobKind.EXPORT_EXCLUSION, EVERY_SOURCE, file_ids=(1,), value="exclude"),
    Job(JobKind.INDEX_FORGET, EVERY_SOURCE),
    *(people(action) for action in PEOPLE_ACTIONS),
    *(suggest(action) for action in ("run", "refresh", "accept", "decline", "forget")),
]
#: The reads for a page and the background batches.
QUIET = [
    Job(JobKind.DASHBOARD, EVERY_SOURCE),
    Job(JobKind.BROWSER, EVERY_SOURCE),
    Job(JobKind.PEOPLE, EVERY_SOURCE),
    Job(JobKind.SUGGEST_LIST, EVERY_SOURCE),
    Job(JobKind.COMPARE_READ, EVERY_SOURCE),
    Job(JobKind.AI_STATUS, EVERY_SOURCE),
    Job(JobKind.MISMATCH_LIST, EVERY_SOURCE),
    Job(JobKind.INSPECT, EVERY_SOURCE, file_id=1),
    Job(JobKind.THUMBNAILS, EVERY_SOURCE),
    Job(JobKind.INDEX, EVERY_SOURCE),
    Job(JobKind.AUTH_STATUS, "personal"),
]


def collides(action: str, job: Job) -> bool:
    return blocker(action, [Work(job)]) is not None


# ----------------------------------------------------------------------
# The table
# ----------------------------------------------------------------------


def test_every_kind_of_job_that_writes_says_what_it_holds_and_every_read_holds_nothing() -> None:
    """A new kind of job cannot be added without deciding what it collides with."""
    assert set(HOLDS) == JobKind.ALL - JobKind.QUIET - {JobKind.AUTH_STATUS}
    for kind, held in HOLDS.items():
        assert held and held <= collisions.EVERYTHING, kind
    for action, needed in NEEDS.items():
        assert needed and needed <= collisions.EVERYTHING, action
    for job in QUIET:
        assert holds(job) == frozenset(), job.kind
    for job in WRITERS:
        assert holds(job), job.label


def test_downloading_the_face_models_collides_with_nothing_but_itself() -> None:
    for job in WRITERS + QUIET:
        assert collides(collisions.FACE_MODELS_DOWNLOAD, job) == (job == DOWNLOAD_MODELS), job.label
    # And while the models download, nothing else on the People page waits for it but the search that needs them.
    for action in NEEDS:
        expected = action in (collisions.FACE_MODELS_DOWNLOAD, collisions.FIND_FACES, collisions.RESCAN_FACES, collisions.SETTINGS)
        assert collides(action, DOWNLOAD_MODELS) == expected, action


def test_filing_a_date_greys_what_works_on_the_same_photos_and_nothing_else() -> None:
    blocked = {action for action in NEEDS if collides(action, date())}
    assert blocked == {collisions.CHECK, collisions.REPAIR, collisions.SETTINGS}


def test_a_read_for_a_page_and_a_background_batch_grey_nothing_at_all() -> None:
    for job in QUIET:
        for action in NEEDS:
            assert not collides(action, job), (job.kind, action)


def test_a_change_of_settings_waits_for_everything_that_writes() -> None:
    """The lock that protects the settings and the records stays as wide as it was: it only says why now."""
    for job in WRITERS:
        assert collides(collisions.SETTINGS, job), job.label
        # Work the background preparation took was never in its way: a change of settings stops the preparation itself.
        assert blocker(collisions.SETTINGS, [Work(job, handed=True)]) is None, job.label
        # Wherever it runs, it collides with the same buttons otherwise.
        for action in set(NEEDS) - {collisions.SETTINGS}:
            assert (blocker(action, [Work(job, handed=True)]) is None) == (not collides(action, job)), (job.label, action)


def test_people_changes_wait_for_each_other_and_for_a_scan_of_everything_but_not_for_find_faces() -> None:
    for action in ("name", "yes", "no", "take-out", "dismiss", "bring-back", "rename", "unname", "undo", "remove", "restore", "erase", "refresh"):
        assert collides(collisions.PEOPLE_EDIT, people(action)), action
    # "Find faces" adds faces beside the ones there, as the background search does all day.
    assert not collides(collisions.PEOPLE_EDIT, people("scan"))
    assert collides(collisions.FIND_FACES, people("scan")) and collides(collisions.FIND_FACES, people("refresh"))
    assert collides(collisions.FORGET_FACES, people("scan")), "removing every face while they are being found is a collision"
    # And the other way round: while every face is being removed, brought back or erased, a search must not start on the preparation's thread.
    for whole in ("remove", "restore", "erase"):
        every_face = Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=PeopleRequest(whole, all_people=True))
        for action in (collisions.FIND_FACES, collisions.RESCAN_FACES, collisions.FORGET_FACES, collisions.PEOPLE_EDIT):
            assert collides(action, every_face), (whole, action)
        assert reason(collisions.FIND_FACES, [Work(every_face)]) == "Updating people right now. This comes back when it is done."
    # Removing one person's face data leaves the files' scan rows and every other crop alone, so a search does not wait for it.
    assert not collides(collisions.FIND_FACES, people("remove"))
    # A check for new photos, an export and an AI change have nothing to do with people.
    for job in (CHECK, date(), Job(JobKind.INDEX_FORGET, EVERY_SOURCE), suggest("run")):
        assert not collides(collisions.PEOPLE_EDIT, job), job.label


def test_answering_a_suggestion_waits_for_a_refresh_that_drops_them_but_not_for_a_run_that_adds_to_them() -> None:
    assert not collides(collisions.SUGGESTIONS_EDIT, suggest("run"))
    assert collides(collisions.SUGGESTIONS_EDIT, suggest("refresh"))
    assert collides(collisions.SUGGESTIONS_RUN, suggest("run")) and collides(collisions.SUGGESTIONS_RUN, suggest("accept"))
    bulk = Job(JobKind.BATCH, EVERY_SOURCE, batch=validate_request(ACTION_SUGGEST_ACCEPT, None, (1, 2)))
    assert collides(collisions.SUGGESTIONS_EDIT, bulk) and not collides(collisions.CHECK, bulk)


def test_a_repair_also_holds_the_sign_in_and_a_check_of_the_files_does_not() -> None:
    assert collides(collisions.SIGN_IN, Job(JobKind.VERIFY, "personal", repair=True))
    assert not collides(collisions.SIGN_IN, Job(JobKind.VERIFY, "personal"))
    assert collides(collisions.SIGN_IN, CHECK) and collides(collisions.SIGN_IN, Job(JobKind.AUTH, "personal"))


# ----------------------------------------------------------------------
# The words
# ----------------------------------------------------------------------


def test_the_reason_names_the_work_in_plain_words_and_says_whether_it_has_started() -> None:
    assert reason(collisions.CHECK, []) == ""
    assert reason(collisions.CHECK, [Work(date())]) == "Saving a photo's date right now. This comes back when it is done."
    assert reason(collisions.PEOPLE_EDIT, [Work(date()), Work(people("name"), waiting=True)]) == (
        "Updating people is waiting its turn. This comes back when it is done."
    )
    assert reason(collisions.FACE_MODELS_DOWNLOAD, [Work(DOWNLOAD_MODELS)]).startswith("Downloading the face models right now.")
    assert reason(collisions.FIND_FACES, [Work(people("scan"))]).startswith("Looking for faces right now.")
    assert reason(collisions.SUGGESTIONS_RUN, [Work(suggest("run"))]).startswith("Looking for event ideas right now.")
    # The running work is named before anything waiting behind it.
    assert reason(collisions.CHECK, [Work(date(1)), Work(CHECK, waiting=True)]).startswith("Saving a photo's date right now.")


def test_no_reason_uses_a_word_a_person_would_not() -> None:
    for job in WRITERS:
        for waiting in (False, True):
            text = collisions.line(Work(job, waiting=waiting))
            assert not JARGON.search(text), text
            assert "/" not in text and "\\" not in text
            assert plain_job(job) in text


# ----------------------------------------------------------------------
# The engine's word on what is in hand
# ----------------------------------------------------------------------


def wait_for(predicate, timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def make_engine(tmp_path, **kw):
    finished: list[JobResult] = []
    changes: list[int] = []
    engine = RunEngine(
        make_config(tmp_path),
        PromptBroker(lambda request: None),
        EngineCallbacks(on_job_finished=finished.append, on_work_changed=lambda: changes.append(1)),
        **kw,
    )
    return engine, finished, changes


def test_the_engine_names_what_is_running_and_what_waits_and_never_a_read(tmp_path) -> None:
    gate = threading.Event()
    engine, finished, changes = make_engine(
        tmp_path,
        run_review=lambda config, **kw: gate.wait(TIMEOUT) and RunStatus.OK,
        run_people=lambda config, **kw: RunStatus.OK,
        build_people=lambda config, index: "the people",
        build_dashboard=lambda *a, **k: "the dashboard",
    )
    try:
        assert engine.work() == ()
        first, second, naming = date(1), date(1), people("name")
        assert first == second, "two jobs asking the same thing are equal; the engine still tells them apart"
        for job in (first, second, Job(JobKind.DASHBOARD, EVERY_SOURCE), naming, Job(JobKind.PEOPLE, EVERY_SOURCE)):
            assert engine.submit(job)
        assert wait_for(lambda: engine.current_job is first)
        work = engine.work()
        assert [item.waiting for item in work] == [False, True, True]
        assert work[0].job is first and work[1].job is second and work[2].job is naming, "the reads are not in it"
        # While dates are being filed, the model download is free and a people change waits for the one in hand.
        assert reason(collisions.FACE_MODELS_DOWNLOAD, work) == ""
        assert reason(collisions.PEOPLE_EDIT, work) == "Updating people is waiting its turn. This comes back when it is done."
        assert reason(collisions.CHECK, work).startswith("Saving a photo's date right now.")

        before = len(changes)
        gate.set()
        assert wait_for(lambda: len(finished) == 5)
        assert wait_for(lambda: engine.work() == ()), "everything drains; nothing is left named"
        assert len(changes) > before, "every start and end was said, so no page can be left looking at old work"
        assert reason(collisions.CHECK, engine.work()) == ""
    finally:
        gate.set()
        engine.close(TIMEOUT)


def test_every_change_in_the_work_in_hand_is_said_and_a_read_says_nothing(tmp_path) -> None:
    engine, finished, changes = make_engine(
        tmp_path,
        run_review=lambda config, **kw: RunStatus.OK,
        build_dashboard=lambda *a, **k: "the dashboard",
    )
    try:
        engine.submit(Job(JobKind.DASHBOARD, EVERY_SOURCE))
        assert wait_for(lambda: len(finished) == 1)
        assert changes == [], "a read for a page is nobody's collision"
        engine.submit(date())
        assert wait_for(lambda: len(finished) == 2 and len(changes) == 3), "asked, started, ended"
    finally:
        engine.close(TIMEOUT)


def test_the_face_model_download_is_taken_by_the_preparation_and_named_until_it_is_done(tmp_path) -> None:
    """It touches no photo and no person, so it does not wait behind the dates on the window's worker."""

    class Spy(SpyPreparer):
        def __init__(self) -> None:
            super().__init__()
            self.keys: set[str] = set()

        def request(self, task) -> bool:
            if self.running and task.key:
                self.keys.add(task.key)
            return super().request(task)

        def task_keys(self) -> frozenset[str]:
            return frozenset(self.keys)

    spy = Spy()
    gate = threading.Event()
    downloads: list[dict] = []
    engine, finished, changes = make_engine(
        tmp_path,
        preparer=spy,
        run_review=lambda config, **kw: gate.wait(TIMEOUT) and RunStatus.OK,
        run_faces=lambda config, **kw: downloads.append(kw) or RunStatus.OK,
        build_people=lambda config, index: "the refreshed people",
    )
    try:
        engine.start_preparation()
        spy.running = True
        spy.paused = True  # the person's Pause is about getting photos ready, not about what they just asked for
        engine.submit(date())
        assert wait_for(lambda: engine.current_job is not None and len(changes) == 2), "the date was asked for and has started"
        before = len(changes)
        assert engine.submit(DOWNLOAD_MODELS) is True
        task = spy.calls[-1][1]
        assert spy.calls[-1][0] == "task" and task.key == "face-models"
        assert engine.pending() == 0, "it is not behind the date on the window's worker"
        assert len(changes) == before + 1
        work = engine.work()
        assert [(item.job, item.waiting, item.handed) for item in work] == [(DOWNLOAD_MODELS, False, True), (date(), False, False)]
        assert reason(collisions.FACE_MODELS_DOWNLOAD, work).startswith("Downloading the face models right now.")
        assert reason(collisions.PEOPLE_EDIT, work) == ""

        # The preparation runs it on its own thread and connection, paused or not, and the page hears the answer.
        preparation = type("Prep", (), {})()
        preparation.catalog, preparation.sink, preparation.credentials = "its catalog", "its sink", "its keys"
        preparation.effective_config = lambda: "its config"
        result = task.run(preparation)
        assert result.ok and result.payload == "the refreshed people" and result.job == DOWNLOAD_MODELS
        assert downloads[0]["action"] == "download-models" and downloads[0]["index"] == "its catalog"
        spy.keys.discard(task.key)
        task.done(result)
        assert result in finished
        assert [item.job for item in engine.work()] == [date()], "the download is no longer named"
        assert reason(collisions.FACE_MODELS_DOWNLOAD, engine.work()) == ""
    finally:
        gate.set()
        engine.close(TIMEOUT)


def test_with_no_preparation_running_the_download_is_a_job_like_before_and_is_named_while_it_waits(tmp_path) -> None:
    gate = threading.Event()
    engine, finished, _changes = make_engine(
        tmp_path,
        run_review=lambda config, **kw: gate.wait(TIMEOUT) and RunStatus.OK,
        run_faces=lambda config, **kw: RunStatus.OK,
        build_people=lambda config, index: "the people",
    )
    try:
        engine.submit(date())
        engine.submit(DOWNLOAD_MODELS)
        assert wait_for(lambda: engine.current_job is not None)
        assert reason(collisions.FACE_MODELS_DOWNLOAD, engine.work()) == (
            "Downloading the face models is waiting its turn. This comes back when it is done."
        )
        gate.set()
        assert wait_for(lambda: len(finished) == 2 and engine.work() == ())
    finally:
        gate.set()
        engine.close(TIMEOUT)


def test_asking_twice_for_the_same_thing_leaves_nothing_counted_once_it_is_answered(tmp_path) -> None:
    """The preparation takes a repeat of a request it already has as the same request and answers once.

    The engine counts answers still on their way to the window, and a move
    of PhotoFlow's records waits for that count to reach nothing. Counting
    each request instead left one behind for every repeat, and the records
    could not be moved again until PhotoFlow was restarted.
    """

    class Spy(SpyPreparer):
        def __init__(self) -> None:
            super().__init__()
            self.keys: set[str] = set()
            self.taken: list = []

        def request(self, task) -> bool:
            if not self.running:
                return False
            if task.key and task.key in self.keys:
                return True  # the same request: no second task, no second answer
            self.keys.add(task.key)
            self.taken.append(task)
            return True

        def task_keys(self) -> frozenset[str]:
            return frozenset(self.keys)

    spy = Spy()
    engine, finished, _changes = make_engine(
        tmp_path, preparer=spy, run_faces=lambda config, **kw: RunStatus.OK, build_people=lambda config, index: "the people",
    )
    try:
        engine.start_preparation()
        spy.running = True
        assert engine.submit(people("scan")) and engine.submit(people("scan")) and engine.submit(DOWNLOAD_MODELS)
        assert engine.submit(DOWNLOAD_MODELS)
        assert len(spy.taken) == 2, "two requests, each asked for twice"
        assert engine._outstanding == 0, "nothing is on its way to the window yet"

        preparation = type("Prep", (), {})()
        preparation.catalog, preparation.sink, preparation.credentials = "its catalog", "its sink", "its keys"
        preparation.effective_config = lambda: "its config"
        for task in spy.taken:
            spy.keys.discard(task.key)
            task.done(task.run(preparation))
        assert len(finished) == 2 and engine._outstanding == 2, "two answers on their way"
        for _ in finished:
            engine.acknowledge_result()  # what the window does as each answer reaches a page
        assert engine._outstanding == 0

        # So PhotoFlow's records can be moved: nothing is still counted as waiting.
        spy.running = False
        assert engine.begin_catalog_switch() is True
        engine.end_catalog_switch()
    finally:
        engine.close(TIMEOUT)
