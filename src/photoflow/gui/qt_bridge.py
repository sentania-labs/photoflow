"""The Qt shim: marshals worker-thread events onto the UI thread.

Thin on purpose. All the logic that can be wrong lives in `prompts.py` and
`engine.py`, which have no Qt in them and are tested without a QApplication.
What is left here is the one thing Qt has to do: get a call that happened on
the worker thread onto the UI thread, where widgets may be touched.

The mechanism is a queued signal. Both objects here live in the main thread,
and the callbacks that emit their signals run on the worker thread, so Qt's
automatic connection type resolves to `QueuedConnection` and the slot runs on
the UI thread. That is what keeps `deliver` non-blocking, which `PromptBroker`
requires of it: emitting a queued signal posts an event and returns at once
rather than waiting for the slot.
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal

from photoflow.gui.engine import EngineCallbacks, Job, JobKind, JobResult, RunEngine, Work
from photoflow.gui.prompts import PromptBroker, PromptKind, PromptRequest

__all__ = ["PromptBridge", "RunController"]


class PromptBridge(QObject):
    """Carries a prompt request from the worker thread to a modal.

    Owns a `PromptBroker` and gives the engine the callables the seam wants.
    The dialog itself is supplied by the window through `set_dialog_factory`,
    so this module never imports a widget and the bridge stays testable with
    a stub factory.
    """

    #: Emitted on the UI thread with the `PromptRequest` to answer.
    prompt_requested = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.broker = PromptBroker(self._deliver)
        self._dialog_factory = None
        self._open_dialog = None
        self._controller = None
        self.prompt_requested.connect(self._show_prompt)

    def set_controller(self, controller) -> None:
        self._controller = controller

    def set_dialog_factory(self, factory) -> None:
        """`factory(request) -> QDialog`, called on the UI thread."""
        self._dialog_factory = factory

    def _deliver(self, request: PromptRequest) -> None:
        """Called on the worker thread. Must not block, and does not."""
        self.prompt_requested.emit(request)

    def _show_prompt(self, request: PromptRequest) -> None:
        """Called on the UI thread. Opens the modal and answers the request."""
        if request.resolved:
            # Shutdown beat the delivery here. Opening a dialog for a request
            # that is already cancelled would show the user a two-factor prompt
            # during application exit, and whatever he typed would go nowhere.
            return
        if self._dialog_factory is None:
            request.cancel()
            return

        if self._open_dialog is not None and getattr(self._open_dialog, "is_active", False):
            self._open_dialog.set_request(request)
            return

        dialog = self._dialog_factory(request)
        self._open_dialog = dialog
        if hasattr(dialog, "retry_requested") and self._controller is not None:
            if not (dialog.parent() is not None and getattr(dialog.parent(), "controller", None) is self._controller):
                dialog.retry_requested.connect(
                    lambda acct: self._controller.submit(Job(JobKind.AUTH, acct))
                )
        try:
            dialog.exec()
        finally:
            self._open_dialog = None

        # The dialog resolves the request itself when the human submits a
        # code. This is the safety net for every other way out: cancel, the
        # window-close button, Escape, or a dialog that returned without
        # resolving at all. Unconditional on purpose, because the one thing
        # that must never happen is a closed dialog leaving a worker blocked
        # forever on a request nobody will answer again.
        #
        # It cannot clobber a submitted code: resolution is first-writer-wins,
        # so this is a no-op whenever the dialog already answered.
        request.cancel()

    def on_audit(self, event: str, fields: dict) -> None:
        """Handle sign-in audit events.

        The sheet sits in its checking state after the human answers, because
        only the adapter knows whether Apple accepted. Its `auth.ok` shows the
        signed-in frame; its `auth.failed` shows what happened and offers
        retry or cancellation rather than dismissing the sheet.
        """
        dialog = self._open_dialog
        if dialog is None or not getattr(dialog, "is_active", False):
            return
        if fields.get("account") != dialog.account:
            return
        if event == "auth.ok":
            dialog.show_signed_in()
        elif event == "auth.failed":
            reason = str(fields.get("reason", ""))
            message = fields.get("message")
            if hasattr(dialog, "show_failed"):
                dialog.show_failed(reason=reason, message=message)
            else:
                dialog.reject()

    def shutdown(self) -> int:
        """Cancel outstanding prompts and close any dialog showing one.

        Called from the UI thread on close. The broker resolves the request,
        and rejecting the open dialog is what actually takes it off the
        screen: it is sitting in its own nested event loop and will not
        notice the resolution on its own.
        """
        cancelled = self.broker.shutdown()
        dialog = self._open_dialog
        if dialog is not None:
            dialog.reject()
        return cancelled


class RunController(QObject):
    """Turns the engine's worker-thread callbacks into Qt signals.

    Every signal below is emitted from the worker thread and delivered on the
    UI thread, so slots may touch widgets freely.
    """

    job_started = Signal(object)
    job_finished = Signal(object)
    _result_ready = Signal(object)
    line_logged = Signal(str)
    audit_event = Signal(str, object)
    idle_changed = Signal(bool)
    queue_changed = Signal(int)
    #: the documented contract: what a person asked for that is running or waiting just
    #: changed, so a page looks again at which of its buttons collide with it
    #: (`photoflow.gui.collisions.blocked`). Always delivered from the event loop, never inside the
    #: `submit` that caused it, so a page is not re-entered mid-click.
    work_changed = Signal()
    _work_ping = Signal()
    #: the documented contract, the background preparation. Emitted from its thread and
    #: delivered on the UI thread like the rest: how far it is (a
    #: `photoflow.prepare.Progress`), the file ids whose thumbnails were just
    #: made (a tuple), and "a sweep changed something the screens show".
    preparation_changed = Signal(object)
    thumbnails_ready = Signal(object)
    prepared = Signal()

    def __init__(self, config, bridge: PromptBridge, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bridge = bridge
        bridge.set_controller(self)
        self.audit_event.connect(bridge.on_audit)
        self._result_ready.connect(self._deliver_result)
        self._work_ping.connect(self.work_changed, Qt.ConnectionType.QueuedConnection)
        self.engine = RunEngine(
            config,
            bridge.broker,
            EngineCallbacks(
                on_job_started=self.job_started.emit,
                on_job_finished=self._result_ready.emit,
                on_line=self.line_logged.emit,
                on_audit=lambda event, fields: self.audit_event.emit(event, fields),
                on_idle_changed=self.idle_changed.emit,
                on_queue_changed=self.queue_changed.emit,
                on_work_changed=self._work_ping.emit,
                on_preparation=self.preparation_changed.emit,
                on_thumbnails=self.thumbnails_ready.emit,
                on_prepared=self.prepared.emit,
            ),
        )

    def _deliver_result(self, result) -> None:
        try:
            self.job_finished.emit(result)
        finally:
            self.engine.acknowledge_result()

    def set_config(self, config) -> None:
        self.engine.set_config(config)

    def submit(self, job: Job) -> bool:
        return self.engine.submit(job)

    def submit_all(self, jobs: list[Job]) -> int:
        return self.engine.submit_all(jobs)

    def has_background_pass(self, kind: str) -> bool:
        return self.engine.has_background_pass(kind)

    def start_preparation(self) -> None:
        """Begin getting photos ready in the background the documented contract. Once, at launch."""
        self.engine.start_preparation()

    def wake_preparation(self) -> None:
        """The window regained focus: look at the library folder again (files may have been copied in)."""
        self.engine.wake_preparation()

    def pause_preparation(self) -> None:
        self.engine.pause_preparation()

    def resume_preparation(self) -> None:
        self.engine.resume_preparation()

    def request_thumbnails(self, file_ids) -> bool:
        """Thumbnails for the cells in view, ahead of everything else the preparation has to do."""
        return self.engine.request_thumbnails(file_ids)

    @property
    def preparing(self) -> bool:
        """The window started the background preparation (it may be paused or idle)."""
        return self.engine.preparing

    @property
    def preparation(self):
        """The preparation's last word on how far it is (`photoflow.prepare.Progress`)."""
        return self.engine.preparer.progress

    def work(self) -> tuple[Work, ...]:
        """What a person asked for that is running or waiting its turn (`RunEngine.work`)."""
        return self.engine.work()

    @property
    def busy(self) -> bool:
        return self.engine.busy

    @property
    def writing(self) -> bool:
        return self.engine.writing

    def reconfigure(self, new_config) -> None:
        """Update the engine configuration in place."""
        self.engine.reconfigure(new_config)

    def close(self, timeout: float = 30.0) -> bool:
        """Shut the prompt bridge down first, then wait for the worker.

        Order matters and is the same order `RunEngine.close` uses
        internally; doing it here as well means a caller that holds a bridge
        and a controller cannot get it wrong by closing them the other way
        round.
        """
        self._bridge.shutdown()
        return self.engine.close(timeout)
