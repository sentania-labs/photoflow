"""GUI tests keep the window's state file out of the working directory."""
import sys

import pytest

from photoflow.gui import state


@pytest.fixture(autouse=True)
def _gui_state_in_tmp(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("gui-state")
    original = state.state_path_for

    def redirected(config):
        path = original(config)
        return folder / state.GUI_STATE_NAME if path is not None and not path.is_absolute() else path

    browser = sys.modules.get("photoflow.gui.tabs.browser")
    if browser is not None:
        monkeypatch.setattr(browser, "state_path_for", redirected)


@pytest.fixture(autouse=True)
def _no_release_check_network(monkeypatch):
    from photoflow import releases

    monkeypatch.setattr(releases, "newer_release", lambda version: None)


@pytest.fixture(autouse=True)
def _closing_a_window_never_opens_a_modal(monkeypatch):
    """Answer "Wait and close" without a box, so a test's teardown cannot block on one.

    `MainWindow.closeEvent` asks before closing while the engine is running a
    foreground job. A test that closes its window in a `finally` races the
    engine's own startup job: when the job is still running, a modal box opens
    that nobody answers, and its nested event loop lets other threads and the
    cyclic collector run Qt finalizers off the GUI thread. CI saw that as a
    segfault (exit 139) in tests/gui/test_home.py; locally it shows as a hang.
    "Wait and close" is the box's default button and what the window does
    anyway (it joins the worker), so the stand-in changes nothing but the box.
    A test that wants the real prompt patches `confirm_close` itself, after
    this runs.
    """
    from photoflow.gui import main_window

    monkeypatch.setattr(main_window, "confirm_close", lambda parent, job_label: True)


@pytest.fixture(autouse=True)
def _cyclic_gc_never_runs_beside_a_worker_thread(monkeypatch):
    """Collect cycles only on the GUI thread, with no engine worker alive.

    CI saw the suite die with exit 139 several times a day, and every
    faulthandler dump had the same shape: a thread inside "Garbage-collecting".
    Either an engine worker (`photoflow-runner`) was running the collector,
    which finalized an unreferenced Qt wrapper off the GUI thread, or the
    main thread was in the collector while a worker was importing (PySide6
    replaces `__import__`, and its feature switch is not safe to run beside
    a collection). Both need the collector to fire at an arbitrary moment
    while a worker thread is alive. Most tests build a window, which starts a
    worker, and many only hide it (closing joins the worker and can wait on
    a job), so a worker routinely outlived its test and the collector hit it
    at a random later one. The crash needs luck, which is why a rerun passed.

    So the automatic collector is off while a test runs, every engine the
    test built is closed (joining its worker) once the test is done, and the
    cycles the test left (windows, bridges and dialogs reference each other)
    are collected after that, on the GUI thread, where Qt objects may be
    destroyed. Nothing here changes what a test asserts.
    """
    import gc
    import threading

    from photoflow.gui.engine import RunEngine

    engines = []
    original_init = RunEngine.__init__

    def tracking_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        engines.append(self)

    monkeypatch.setattr(RunEngine, "__init__", tracking_init)
    gc.disable()
    try:
        yield
    finally:
        try:
            for engine in engines:
                engine.close(30)
            still_running = [
                thread.name
                for thread in threading.enumerate()
                if thread.name.startswith("photoflow-runner") and thread.is_alive()
            ]
            try:
                from PySide6.QtCore import QCoreApplication, QEvent
                from PySide6.QtWidgets import QApplication
            except ImportError:
                QApplication = None
            if QApplication is not None and QApplication.instance() is not None:
                # close() hides windows; Qt signal ownership can retain them
                # after Python collection. Delete them on the GUI thread only
                # after every engine worker has joined.
                for widget in QApplication.topLevelWidgets():
                    widget.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                QCoreApplication.processEvents()
            gc.collect()
            assert not still_running, (
                f"engine worker threads still running at teardown: {still_running}; "
                "a job did not finish within 30 seconds of the engine closing"
            )
        finally:
            gc.enable()
