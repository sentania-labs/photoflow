"""A button greys only while work that collides with it is running or waiting.

The owner's sequence, with a real window and a real engine worker: confirm
a batch of dates, then open People. Downloading the face models has nothing
to do with filing a photo, so "Download face models" must stay live while
the dates drain, while the pages read themselves again afterwards, and once
everything is done. The catalog work is stood in for (a date job that waits
on the test, reads that wait on the test), so the test decides exactly what
is on the worker at each look.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import replace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip(
    "PySide6.QtWidgets",
    reason="the Qt runtime is unavailable (PySide6 missing, or its native libraries are)",
    exc_type=ImportError,
)

from PySide6.QtWidgets import QApplication  # noqa: E402

from photoflow.catalog import Catalog  # noqa: E402
from photoflow.exit_codes import RunStatus  # noqa: E402
from photoflow.gui import app as gui_app  # noqa: E402
from photoflow.gui.engine import Job, JobKind, _Components  # noqa: E402
from photoflow.gui.main_window import MainWindow  # noqa: E402
from photoflow.providers import AiConfig  # noqa: E402

TIMEOUT = 10.0


@pytest.fixture(scope="session")
def qapp():
    application = QApplication.instance() or QApplication([])
    yield application


def pump_until(application, predicate, timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    application.processEvents()
    return predicate()


class _Quiet:
    def emit(self, event, fields):
        return None

    def close(self):
        return None


class _Stage:
    """A window on a real engine whose catalog work is stood in for and waits on the test."""

    def __init__(self, tmp_path, *, with_people: bool = False, real_catalog: bool = False) -> None:
        from photoflow.browser import build_browser
        from photoflow.dashboard import build_dashboard
        from photoflow.faces import build_people_view

        self.config = replace(gui_app.build_offline_config(), ai=AiConfig(enabled=True))
        if real_catalog:
            # The engine's worker opens this scratch catalog itself, so the page reads' own thread can open it read-only.
            self.config = replace(
                self.config, catalog_path=tmp_path / "catalog.sqlite", audit_log_dir=tmp_path / "audit", staging_root=tmp_path / "staging"
            )
        with Catalog(tmp_path / "catalog.sqlite") as catalog:
            if with_people:
                _two_people(catalog, tmp_path)
            self.people_view = build_people_view(self.config, catalog, models_directory=tmp_path / "no-models")
            dashboard = build_dashboard(self.config, catalog)
            index = build_browser(self.config, catalog)
        #: Set to let the date jobs through, and the pages' reads that follow them.
        self.dates_gate = threading.Event()
        self.reads_gate = threading.Event()
        self.dates_filed = 0
        self.window = MainWindow(self.config, check_sessions_on_launch=False)
        engine = self.engine = self.window.controller.engine
        if not real_catalog:
            engine._components = _Components(sink=_Quiet(), index=object(), coverage=None, real_sink=_Quiet())
            engine._components_config = engine._config

        def file_a_date(config, **kwargs):
            self.dates_gate.wait(TIMEOUT)
            self.dates_filed += 1
            return RunStatus.OK

        def read(value):
            def reader(*args, **kwargs):
                self.reads_gate.wait(TIMEOUT)
                return value

            return reader

        #: Set to let a people change or the model download through.
        self.people_gate = threading.Event()
        self.people_gate.set()

        def change_people(config, **kwargs):
            self.people_gate.wait(TIMEOUT)
            return RunStatus.OK

        engine._run_review = file_a_date
        engine._run_people = change_people
        engine._run_faces = change_people
        engine._build_credentials = lambda config: None
        engine._build_people = lambda config, index, **_query: self.people_view
        engine._build_dashboard = read(dashboard)
        engine._build_browser = read(index)
        self.people = self.window.tab_widgets["people"]

    def drained(self) -> bool:
        return self.engine.current_job is None and self.engine.pending() == 0 and self.engine._outstanding == 0

    def buttons(self) -> list[tuple[str, bool]]:
        """Every button in the window by its words, and whether it can be pressed."""
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QPushButton

        # A page that drew itself again has let go of its old buttons; they are gone once Qt is told to delete them.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        tabs = self.window.tab_widgets
        # Every page that used to grey whenever the engine was not idle. (Photos never did: its buttons follow the selection.)
        pages = [self.window.home, self.window.settings_page.people, *(tabs[key] for key in ("people", "suggestions", "compare", "providers", "dashboard"))]
        return sorted({(button.text(), button.isEnabled()) for page in pages for button in page.findChildren(QPushButton)})

    def close(self) -> None:
        self.dates_gate.set()
        self.reads_gate.set()
        self.people_gate.set()
        self.window.close()


class _HeldLane:
    """The background preparation with a long request in hand: it takes what it is asked and does not get to the end of it."""

    paused = False

    def __init__(self) -> None:
        self.tasks: list = []

    def request(self, task) -> bool:
        self.tasks.append(task)
        return True

    def task_keys(self) -> frozenset:
        return frozenset(task.key for task in self.tasks if task.key)

    def wake(self, *args, **kwargs) -> None:
        return None

    def request_stop(self) -> None:
        return None

    def stop(self, *args, **kwargs) -> bool:
        return True

    def settings_changed(self) -> None:
        return None


def _two_people(catalog, tmp_path) -> None:
    """Two people, one named, from drawn-up faces: nothing here is a real photo."""
    from photoflow.catalog import NewFace
    from photoflow.faces import match_faces, name_face, pack_embedding

    same = pack_embedding([1.0] + [0.0] * 127)
    other = pack_embedding([0.0, 1.0] + [0.0] * 126)
    for n in (1, 2, 3):
        catalog.record(sha256=f"{n:064x}", path=str(tmp_path / f"IMG_{n:04d}.JPG"), account="personal", asset_id=f"a{n}", byte_size=10, role="original")
    copies = {copy.asset_id: copy for copy in catalog.copies_for_account("personal")}
    for asset, faces in (
        ("a1", [NewFace((0.1, 0.1, 0.3, 0.3), (), 0.9, same, "k1")]),
        ("a2", [NewFace((0.2, 0.2, 0.3, 0.3), (), 0.9, same, "k2"), NewFace((0.6, 0.2, 0.3, 0.3), (), 0.9, other, "k3")]),
        ("a3", [NewFace((0.2, 0.2, 0.3, 0.3), (), 0.9, same, "k4"), NewFace((0.6, 0.2, 0.3, 0.3), (), 0.9, other, "k5")]),
    ):
        catalog.record_file_faces(copies[asset].id, sha256=copies[asset].sha256, provider="t", model="m", version="1", faces=faces)
    match_faces(catalog, sink=_Quiet())
    name_face(catalog.who_leads(1, questions_out=False)[0].face_id, "Alice", catalog=catalog, sink=_Quiet())


def test_download_face_models_stays_live_while_a_batch_of_dates_is_filed_and_after(qapp, tmp_path) -> None:
    stage = _Stage(tmp_path)
    people, engine, controller = stage.people, stage.engine, stage.window.controller
    seen: dict[str, bool] = {}
    try:
        # The launch read: the models are missing, so the button is offered.
        people.request_refresh()
        assert pump_until(qapp, lambda: people.view is not None and stage.drained())
        assert people.download_button.isEnabled(), "the models are missing and nothing is running"

        # A batch of dates, one job each, then the People page.
        for file_id in range(1, 7):
            assert controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=file_id, value="2024-05-01"))
        stage.window.open_people()
        assert pump_until(qapp, lambda: not stage.window.home._idle), "the first date is being filed"
        qapp.processEvents()
        seen["while the dates are being filed"] = people.download_button.isEnabled()

        # The dates drain. Every page reads itself again, and those reads are on the worker now.
        stage.dates_gate.set()
        assert pump_until(qapp, lambda: stage.dates_filed == 6 and people.reads_drawn >= 2)
        assert pump_until(qapp, lambda: stage.window.home._idle)
        job = engine.current_job
        assert job is not None and job.kind in JobKind.QUERIES, "a page's read is on the worker"
        seen["while another page reads itself"] = people.download_button.isEnabled()

        # Everything is done: nothing running, nothing waiting.
        stage.reads_gate.set()
        assert pump_until(qapp, stage.drained), "the queue of date jobs drains; it is not stuck"
        qapp.processEvents()
        seen["once everything is done"] = people.download_button.isEnabled()

        assert seen == {
            "while the dates are being filed": True,
            "while another page reads itself": True,
            "once everything is done": True,
        }
    finally:
        stage.close()


def test_a_people_page_never_read_is_read_at_once_while_a_batch_of_dates_is_filed(qapp, tmp_path) -> None:
    """The owner's first visit: the page's read has its own thread and read-only connection, so it does not wait for the dates."""
    stage = _Stage(tmp_path, real_catalog=True)
    people, controller = stage.people, stage.window.controller
    try:
        assert people.view is None, "the page has never been read"
        assert not people.download_button.isEnabled() and people.download_button.toolTip() == "PhotoFlow is reading the faces."
        for file_id in range(1, 5):
            assert controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=file_id, value="2024-05-01"))
        assert pump_until(qapp, lambda: not stage.window.home._idle), "the first date is being filed"
        assert stage.dates_filed == 0

        stage.window.open_people()
        assert pump_until(qapp, lambda: people.view is not None), "the read did not wait for the dates"
        qapp.processEvents()
        assert stage.dates_filed == 0, "and the dates are still being filed"
        assert people.download_button.isEnabled(), "Download face models is offered, whatever is being filed"
        assert people.busy_note.isHidden()

        stage.dates_gate.set()
        stage.reads_gate.set()
        assert pump_until(qapp, lambda: stage.dates_filed == 4 and stage.drained()), "the dates drain and nothing is left counted as waiting"
        assert people.download_button.isEnabled()
    finally:
        stage.close()


def test_a_first_visit_to_a_page_does_not_wait_for_a_long_request_the_preparation_has_in_hand(qapp, tmp_path) -> None:
    """A face search can hold the preparation's thread for an hour. A page opened meanwhile is still read at once."""
    from photoflow.gui.people_model import PeopleRequest

    stage = _Stage(tmp_path, with_people=True, real_catalog=True)
    people, engine, controller = stage.people, stage.engine, stage.window.controller
    lane = engine.preparer = _HeldLane()
    engine._preparing = True
    reads = {JobKind.SUGGEST_LIST: "the suggestions", JobKind.COMPARE_READ: "the comparisons", JobKind.AI_STATUS: "the AI status"}
    engine._build_suggestions = lambda config, index: reads[JobKind.SUGGEST_LIST]
    engine._build_compare = lambda config, index, **kw: reads[JobKind.COMPARE_READ]
    engine._build_ai_status = lambda **kw: reads[JobKind.AI_STATUS]
    answers: dict[str, object] = {}
    controller.job_finished.connect(lambda result: answers.__setitem__(result.job.kind, result.payload))
    try:
        # The window's worker opens the catalog with its first job, and is then busy with a date for the rest of the test.
        controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        assert pump_until(qapp, lambda: engine.current_job is not None and engine._catalog_opened is not None)
        # Find faces is asked for: the preparation takes it, and it runs for as long as this test does.
        assert controller.submit(Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("scan")))
        assert [task.key for task in lane.tasks] == ["faces"]

        assert people.view is None, "the page has never been read"
        stage.window.open_people()
        for kind in reads:
            assert controller.submit(Job(kind, "*"))
        assert pump_until(qapp, lambda: people.view is not None and set(reads) <= set(answers)), "no read waited for the face search or the date"
        assert {kind: answers[kind] for kind in reads} == reads
        assert len(lane.tasks) == 1 and stage.dates_filed == 0, "both are still going, and no read was handed to the lane"
        qapp.processEvents()
        assert people.download_button.isEnabled(), "Download face models is offered"
        # What the search does collide with says so; what it does not is live.
        assert not people.remove_all_action.isEnabled()
        assert people.remove_all_action.toolTip() == "Looking for faces right now. This comes back when it is done."
    finally:
        stage.close()


def test_nothing_in_the_window_is_left_grey_once_a_batch_of_dates_and_the_reads_behind_it_are_done(qapp, tmp_path) -> None:
    """The stale state the owner found, for every page at once: what could be pressed before can be pressed after."""
    stage = _Stage(tmp_path, with_people=True)
    people, controller = stage.people, stage.window.controller
    try:
        # One date first, all the way through, so every page has read itself once before the look that is compared.
        stage.dates_gate.set()
        stage.reads_gate.set()
        people.request_refresh()
        controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=9, value="2024-05-01"))
        assert pump_until(qapp, lambda: people.view is not None and stage.dates_filed == 1 and stage.drained())
        qapp.processEvents()
        people.select_unit(next(iter(people.who_tiles)))
        qapp.processEvents()
        before = stage.buttons()
        assert ("Dismiss", True) in before and ("Get earlier photos...", True) in before
        stage.dates_gate.clear()
        stage.reads_gate.clear()

        for file_id in range(1, 5):
            controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=file_id, value="2024-05-01"))
        stage.window.open_people()
        assert pump_until(qapp, lambda: stage.engine.current_job is not None and not stage.window.home.import_more.isEnabled())
        during = dict(stage.buttons())
        # Only what works on the same photos waits for a date. People, suggestions, comparisons and the AI page do not.
        for words in ("Dismiss", "  Alice", "Dismissed (0)", "Download (about 38 MB)",
                      "Forget AI comparisons", "Add a connection...", "Refresh"):
            assert during[words] is True, words
        events = stage.window.tab_widgets["suggestions"]
        assert events.to_name.isEnabled() and events.saved.isEnabled()
        assert during["Get earlier photos..."] is False
        assert stage.window.home.busy_note.text() == "Saving a photo's date right now. The buttons here come back when it is done."

        stage.dates_gate.set()
        stage.reads_gate.set()
        assert pump_until(qapp, stage.drained)
        qapp.processEvents()
        assert stage.buttons() == before
        assert stage.window.home.busy_note.isHidden() and people.busy_note.isHidden()
    finally:
        stage.close()


def test_a_people_change_waits_only_for_another_people_change_and_its_button_says_so(qapp, tmp_path) -> None:
    stage = _Stage(tmp_path, with_people=True)
    people, controller = stage.people, stage.window.controller
    try:
        people.request_refresh()
        assert pump_until(qapp, lambda: people.view is not None and stage.drained())
        qapp.processEvents()
        people.select_unit(next(iter(people.who_tiles)))
        usual_tip = people.dismiss_button.toolTip()
        assert people.dismiss_button.isEnabled() and usual_tip.startswith("Hide this face and the ones just like it")
        assert people.busy_note.isHidden()
        # Nothing typed is a reason of the page's own, said in the tip and not in the line about work.
        assert not people.name_button.isEnabled() and people.name_button.toolTip() == "Type a name first."
        assert list(people.pick_buttons) == [people.view.people[0].id], "the one name already given is offered as one click"

        # A date is being filed, and a rename is asked for: it waits its turn behind the date.
        controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        assert pump_until(qapp, lambda: stage.engine.current_job is not None)
        qapp.processEvents()
        people.name_edit.setText("Bob")
        assert people.name_button.isEnabled() and people.name_button.text() == "This is Bob: name 2 faces", "a date being filed is not a people change"
        people.name_button.click()
        qapp.processEvents()
        waiting = "Updating people is waiting its turn. This comes back when it is done."
        for button in (people.name_button, people.dismiss_button, *people.pick_buttons.values(), people.remove_all_action):
            assert not button.isEnabled() and button.toolTip() == waiting, button.text()
        assert people.busy_note.isVisibleTo(people) and people.busy_note.text() == waiting
        assert people.download_button.isEnabled(), "it has nothing to do with a name"
        assert people.name_edit.text() == "Bob", "looking at the buttons again does not undo what was typed"

        # The date is filed and the rename starts: the same buttons, and the line says it is happening now.
        stage.people_gate.clear()
        stage.dates_gate.set()
        assert pump_until(qapp, lambda: getattr(stage.engine.current_job, "kind", None) == JobKind.PEOPLE_ACTION)
        assert pump_until(qapp, lambda: people.busy_note.text() == "Updating people right now. This comes back when it is done.")
        assert not people.dismiss_button.isEnabled()

        stage.people_gate.set()
        stage.reads_gate.set()
        assert pump_until(qapp, stage.drained)
        qapp.processEvents()
        assert people.dismiss_button.isEnabled() and people.dismiss_button.toolTip() == usual_tip, "the usual tip comes back with the button"
        assert people.busy_note.isHidden()
    finally:
        stage.close()


def test_download_face_models_greys_only_for_its_own_download_and_says_so(qapp, tmp_path) -> None:
    stage = _Stage(tmp_path, with_people=True)
    people = stage.people
    try:
        stage.dates_gate.set()
        stage.reads_gate.set()
        people.request_refresh()
        assert pump_until(qapp, lambda: people.view is not None and stage.drained())
        qapp.processEvents()
        assert people.download_button.isEnabled()
        assert not people.look_action.isEnabled() and people.look_action.toolTip() == "The face models are not downloaded yet."
        people.select_unit(next(iter(people.who_tiles)))

        stage.people_gate.clear()
        people.download_button.click()
        assert pump_until(qapp, lambda: stage.engine.current_job is not None and not people.download_button.isEnabled())
        downloading = "Downloading the face models right now. This comes back when it is done."
        assert people.download_button.toolTip() == downloading and people.busy_note.text() == downloading
        assert people.dismiss_button.isEnabled() and people.remove_all_action.isEnabled(), "a download touches no person"
        assert stage.window.home.import_more.isEnabled() and stage.window.home.busy_note.isHidden(), "nor a check for new photos"

        stage.people_gate.set()
        assert pump_until(qapp, stage.drained)
        qapp.processEvents()
        assert people.download_button.isEnabled() and people.busy_note.isHidden()
        assert people.bar_text.text() == "The face models are downloaded."
    finally:
        stage.close()


def test_whose_photos_still_waits_for_anything_that_writes_and_now_says_what(qapp, tmp_path) -> None:
    """The lock that protects the settings stays. Sign in waits only for work on the same sign-in."""
    stage = _Stage(tmp_path)
    sources, controller = stage.window.settings_page.people, stage.window.controller
    try:
        row = next(iter(sources._rows.values()))
        assert sources.add_account_btn.isEnabled() and row.remove_btn.isEnabled() and sources.busy_note.isHidden()

        controller.submit(Job(JobKind.REVIEW_SET, "personal", file_id=1, value="2024-05-01"))
        assert pump_until(qapp, lambda: not sources.add_account_btn.isEnabled())
        saving = "Saving a photo's date right now. This comes back when it is done."
        assert sources.add_account_btn.toolTip() == saving and sources.busy_note.text() == saving
        assert not row.remove_btn.isEnabled() and row.remove_btn.toolTip() == saving
        assert row.sign_in_btn.isEnabled() and row.rename_btn.isEnabled(), "a date is not a sign-in, and a rename changes only what is shown"

        stage.dates_gate.set()
        stage.reads_gate.set()
        assert pump_until(qapp, stage.drained)
        qapp.processEvents()
        assert sources.add_account_btn.isEnabled() and row.remove_btn.isEnabled() and sources.busy_note.isHidden()
    finally:
        stage.close()
