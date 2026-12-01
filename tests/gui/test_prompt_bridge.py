'The prompt-bridge spike: the worker-to-modal handshake, all five cases.'

from __future__ import annotations

import threading

import pytest

from photoflow.gui.prompts import PromptBroker, PromptKind, PromptRequest

# A stand-in code. Six digits like Apple's, and entirely synthetic: it is
# typed by nothing, sent by nobody, and validated by the fake below.
FAKE_CODE = "424242"

TIMEOUT = 5.0


class MFARequired(Exception):
    """Stands in for the adapter's own MFARequired, without importing it."""


def _authenticate_like_the_adapter(code_prompt, *, valid_codes: set[str]) -> str:
    """Mirror of the adapter's 2FA branch. See the module docstring."""
    code = code_prompt()
    if code is None:
        raise MFARequired("cancelled")
    code = code.strip()
    if code not in valid_codes:
        raise MFARequired("bad code")
    return "session"


class Worker:
    """A worker thread that authenticates and records what happened.

    Daemon on purpose, and the reasoning is worth keeping because the obvious
    choice is wrong. What catches a deadlock here is `join`'s timeout and the
    assertion after it, not the thread's lifetime. A non-daemon worker still
    fails the assertion, but it then blocks interpreter exit, so the suite
    *hangs* instead of terminating. the documented contract item 7 makes exactly this point
    about CI: a hang is worse than a failure, because it burns the runner's
    whole timeout and reports nothing useful. Both halves of the deadlock fix
    were mutation-checked against these tests, and with daemon threads each
    mutant fails in seconds and the process still exits.
    """

    def __init__(self, broker: PromptBroker, *, account: str = "personal", valid=(FAKE_CODE,)):
        self.broker = broker
        self.account = account
        self.valid_codes = set(valid)
        self.result: str | None = None
        self.error: Exception | None = None
        self.prompt_calls = 0
        self._thread = threading.Thread(target=self._run, name="spike-worker", daemon=True)

    def _counting_prompt(self):
        inner = self.broker.code_prompt_for(self.account)

        def prompt():
            self.prompt_calls += 1
            return inner()

        return prompt

    def _run(self) -> None:
        try:
            self.result = _authenticate_like_the_adapter(
                self._counting_prompt(), valid_codes=self.valid_codes
            )
        except Exception as exc:  # noqa: BLE001 - recorded and asserted on
            self.error = exc

    def start(self) -> Worker:
        self._thread.start()
        return self

    def join(self) -> None:
        self._thread.join(TIMEOUT)
        assert not self._thread.is_alive(), (
            "worker thread did not finish within the timeout, which means it is "
            "blocked waiting for a prompt nobody will answer. This is the "
            "shutdown deadlock."
        )


class FakeUI:
    """Stands in for the UI thread's delivery of a request to a modal.

    Records what it was handed and, like the real Qt shim, returns
    immediately without blocking the worker.
    """

    def __init__(self) -> None:
        self.delivered: list[PromptRequest] = []
        self.arrived = threading.Event()
        self.raise_on_deliver = False

    def __call__(self, request: PromptRequest) -> None:
        if self.raise_on_deliver:
            raise RuntimeError("the window is gone")
        self.delivered.append(request)
        self.arrived.set()

    def wait_for_prompt(self, count: int = 1) -> PromptRequest:
        """Block the *test* thread until the worker has asked."""
        deadline = threading.Event()
        for _ in range(int(TIMEOUT * 200)):
            if len(self.delivered) >= count:
                return self.delivered[count - 1]
            deadline.wait(0.005)
        raise AssertionError(f"no prompt was delivered to the UI (wanted {count})")


# ----------------------------------------------------------------------
# The five cases the documented contract named
# ----------------------------------------------------------------------


def test_case_1_success() -> None:
    """The human types the code and the worker receives exactly it."""
    ui = FakeUI()
    broker = PromptBroker(ui)
    worker = Worker(broker).start()

    request = ui.wait_for_prompt()
    assert request.kind == PromptKind.CODE
    assert request.account == "personal"

    assert request.resolve(FAKE_CODE) is True
    worker.join()

    assert worker.result == "session"
    assert worker.error is None
    assert worker.prompt_calls == 1
    assert broker.outstanding_count() == 0


def test_case_2_cancel() -> None:
    """Cancel is `None`, and it lands on the adapter's existing MFA path.

    Not a new status, not a new exit code: `run_auth` turns MFARequired into
    `auth_required` and exit 2 today, which is what the pinned cross-slice
    contract requires cancel to map onto.
    """
    ui = FakeUI()
    broker = PromptBroker(ui)
    worker = Worker(broker).start()

    ui.wait_for_prompt().cancel()
    worker.join()

    assert worker.result is None
    assert isinstance(worker.error, MFARequired)
    assert broker.outstanding_count() == 0


def test_case_3_invalid_code_can_be_asked_again() -> None:
    """A rejected code leaves the bridge reusable for a second prompt.

    A broker that worked once and then wedged would look fine in every
    single-prompt test and fail the first time Scott fat-fingers a digit.
    """
    ui = FakeUI()
    broker = PromptBroker(ui)

    def retrying_authenticate(code_prompt, *, valid_codes):
        for _ in range(2):
            try:
                return _authenticate_like_the_adapter(code_prompt, valid_codes=valid_codes)
            except MFARequired:
                continue
        raise MFARequired("out of attempts")

    result: dict[str, object] = {}

    def run():
        try:
            result["value"] = retrying_authenticate(
                broker.code_prompt_for("personal"), valid_codes={FAKE_CODE}
            )
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=run, name="spike-retry", daemon=True)
    thread.start()

    ui.wait_for_prompt(1).resolve("000000")
    ui.wait_for_prompt(2).resolve(FAKE_CODE)

    thread.join(TIMEOUT)
    assert not thread.is_alive()
    assert result.get("value") == "session"
    assert len(ui.delivered) == 2
    assert broker.outstanding_count() == 0


def test_case_4_window_close_unblocks_an_outstanding_prompt() -> None:
    """Closing the window while a modal is up must not strand the worker.

    This is the first half of the deadlock. The worker is genuinely blocked
    in `wait()` when `shutdown()` runs, and `Worker.join` asserts it comes
    back. Before the fix this test hangs for the full timeout and then fails.
    """
    ui = FakeUI()
    broker = PromptBroker(ui)
    worker = Worker(broker).start()

    ui.wait_for_prompt()
    assert broker.outstanding_count() == 1

    cancelled = broker.shutdown()

    assert cancelled == 1, "close should report the prompt it interrupted"
    worker.join()
    assert isinstance(worker.error, MFARequired)
    assert broker.outstanding_count() == 0


def test_case_5_prompt_after_shutdown_never_reaches_the_ui() -> None:
    """The second half: a prompt raised *after* shutdown returns at once.

    Without the flag checked under the broker lock, this worker registers a
    request against a UI that is already gone and waits forever. Asserting
    that nothing was delivered is the point: it proves the request was
    refused rather than delivered to a window that cannot answer.
    """
    ui = FakeUI()
    broker = PromptBroker(ui)
    broker.shutdown()

    worker = Worker(broker).start()
    worker.join()

    assert isinstance(worker.error, MFARequired)
    assert ui.delivered == [], "no modal may be raised after shutdown"
    assert broker.is_shutdown is True


# ----------------------------------------------------------------------
# The races and the promises around the five cases
# ----------------------------------------------------------------------


def test_shutdown_racing_a_worker_that_is_about_to_ask() -> None:
    """Hammer the ask/shutdown interleaving that the lock exists to close.

    Each round starts a worker and shuts the broker down without
    synchronising the two, so the request lands on both sides of the flag
    across the run. Every worker must come back either way.
    """
    for _ in range(60):
        ui = FakeUI()
        broker = PromptBroker(ui)
        worker = Worker(broker).start()
        broker.shutdown()
        worker.join()
        assert isinstance(worker.error, MFARequired)
        assert broker.outstanding_count() == 0


def test_resolution_is_first_writer_wins_in_both_orders() -> None:
    """A human answer and a shutdown cannot both be delivered."""
    answered_first = PromptRequest(PromptKind.CODE, "personal")
    assert answered_first.resolve(FAKE_CODE) is True
    assert answered_first.cancel() is False
    assert answered_first.wait(0) == FAKE_CODE

    cancelled_first = PromptRequest(PromptKind.CODE, "personal")
    assert cancelled_first.cancel() is True
    assert cancelled_first.resolve(FAKE_CODE) is False
    assert cancelled_first.wait(0) is None


def test_the_request_keeps_no_copy_of_the_code() -> None:
    """Nothing stores the code. The constitution's line, as a test.

    After the worker takes the value, the request must hold nothing anyone
    could log, cache, retry from, or pre-fill a later dialog with. `__slots__`
    keeps this honest: there is no `__dict__` for a stray attribute to hide a
    second copy in.
    """
    request = PromptRequest(PromptKind.CODE, "personal")
    request.resolve(FAKE_CODE)

    assert request.wait(0) == FAKE_CODE
    assert request.wait(0) is None, "the value must be gone once taken"

    assert not hasattr(request, "__dict__")
    remaining = {slot: getattr(request, slot, None) for slot in PromptRequest.__slots__}
    assert FAKE_CODE not in repr(remaining)


def test_a_broken_ui_is_a_cancel_not_an_exception() -> None:
    """If delivery raises, the worker cancels rather than blocking or blowing up.

    A worker deep inside authentication has no better recovery than the
    cancel path that already exists, and propagating here would surface a
    dead window as an authentication failure that misdescribes itself.
    """
    ui = FakeUI()
    ui.raise_on_deliver = True
    broker = PromptBroker(ui)
    worker = Worker(broker).start()
    worker.join()

    assert isinstance(worker.error, MFARequired)
    assert broker.outstanding_count() == 0


def test_shutdown_is_idempotent() -> None:
    ui = FakeUI()
    broker = PromptBroker(ui)
    assert broker.shutdown() == 0
    assert broker.shutdown() == 0
    assert broker.is_shutdown is True


def test_unknown_prompt_kind_is_refused_before_it_reaches_the_ui() -> None:
    """A typo must not become a blank modal that a worker then blocks on."""
    ui = FakeUI()
    broker = PromptBroker(ui)
    with pytest.raises(ValueError):
        broker.ask("passwrod", "personal")
    assert ui.delivered == []


def test_password_provider_uses_the_same_bridge() -> None:
    ui = FakeUI()
    broker = PromptBroker(ui)
    got: list[str | None] = []

    thread = threading.Thread(
        target=lambda: got.append(broker.password_provider_for("work")()), daemon=True
    )
    thread.start()

    request = ui.wait_for_prompt()
    assert request.kind == PromptKind.PASSWORD
    assert request.account == "work"
    request.resolve("hunter2")

    thread.join(TIMEOUT)
    assert not thread.is_alive()
    assert got == ["hunter2"]
