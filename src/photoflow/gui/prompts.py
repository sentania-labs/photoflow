'The worker-to-modal prompt handshake, with no Qt in it.'

from __future__ import annotations

import threading
from collections.abc import Callable

__all__ = ["PromptKind", "PromptRequest", "PromptBroker"]


class PromptKind:
    """The prompts the GUI knows how to raise.

    A closed set, because each one needs a dialog that has been thought about.
    `ask()` rejects anything else rather than letting a typo reach the UI as a
    blank dialog that a worker then blocks on.
    """

    CODE = "code"
    PASSWORD = "password"

    ALL = frozenset({CODE, PASSWORD})


class PromptRequest:
    """One outstanding question to the human, and the answer coming back.

    Created on the worker thread, resolved on the UI thread (or by shutdown,
    from whichever thread calls it). Resolution is first-writer-wins and
    idempotent, which is what makes the shutdown-versus-submit race benign in
    both orders: if the human answered first their answer stands, and if
    shutdown got there first the late answer is dropped rather than handed to
    a worker that has already been told to cancel.
    """

    __slots__ = ("kind", "account", "rejected", "_event", "_lock", "_value", "_resolved")

    def __init__(self, kind: str, account: str, *, rejected: bool = False) -> None:
        self.kind = kind
        self.account = account
        self.rejected = rejected
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._value: str | None = None
        self._resolved = False

    def resolve(self, value: str | None) -> bool:
        """Answer the request. Returns True if this call is the one that decided it.

        The return value is not decoration. The UI uses it to tell "the human
        answered" from "shutdown beat them to it", so that a dialog closing
        under a resolved request does not report a submission that never
        reached the worker.
        """
        with self._lock:
            if self._resolved:
                return False
            self._resolved = True
            self._value = value
        self._event.set()
        return True

    def cancel(self) -> bool:
        """Resolve as cancelled. `None` is the whole vocabulary for cancel."""
        return self.resolve(None)

    @property
    def resolved(self) -> bool:
        with self._lock:
            return self._resolved

    def wait(self, timeout: float | None = None) -> str | None:
        """Block the worker until answered, then take the answer and forget it.

        Popping under the lock is what keeps the promise that nothing stores
        the code: after this returns, the request holds no copy for anyone to
        read, log, or retry from.

        `timeout` exists for tests. Production callers pass nothing and rely
        on shutdown to unblock them, because a timeout here would mean a
        human who was slow finding their phone gets their run cancelled.
        """
        self._event.wait(timeout)
        with self._lock:
            value, self._value = self._value, None
            return value


class PromptBroker:
    """Routes worker questions to the UI and survives the UI going away.

    `deliver` is called on the *worker* thread and must not block: it is
    expected to marshal the request onto the UI thread and return at once.
    `bridge.py` satisfies this with a queued Qt signal. A `deliver` that
    blocks would reintroduce exactly the deadlock this class exists to
    prevent, so that requirement is part of the contract rather than an
    implementation note.
    """

    def __init__(self, deliver: Callable[[PromptRequest], None]) -> None:
        self._deliver = deliver
        self._lock = threading.Lock()
        self._outstanding: set[PromptRequest] = set()
        self._shutdown = False

    @property
    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def ask(self, kind: str, account: str, *, rejected: bool = False) -> str | None:
        """Ask the human something and block this thread until answered.

        Returns the answer, or `None` for cancel. Called from the worker
        thread only. Never raises: a broken UI is a cancel, because a worker
        deep inside authentication has no better recovery than the cancel
        path that already exists, and an exception there would surface as a
        run failure that misdescribes what happened.
        """
        if kind not in PromptKind.ALL:
            raise ValueError(f"unknown prompt kind {kind!r}")

        request = PromptRequest(kind, account, rejected=rejected)
        with self._lock:
            # Checked under the same lock that `shutdown` sets the flag with.
            # This is the half of the deadlock fix that closes the race
            # rather than narrowing it: no request can be registered after
            # shutdown has swept the outstanding set.
            if self._shutdown:
                return None
            self._outstanding.add(request)

        try:
            self._deliver(request)
        except Exception:
            # The UI could not be reached, so nobody is going to answer this.
            # Cancel rather than propagate: `None` maps onto the cancel path
            # the core already has, and an exception here would become a run
            # failure that blames authentication for a dead window.
            request.cancel()

        try:
            return request.wait()
        finally:
            with self._lock:
                self._outstanding.discard(request)

    def shutdown(self) -> int:
        """Refuse further prompts and cancel every outstanding one.

        Returns how many outstanding requests were cancelled, which is what
        the window's close path uses to say something true about what it just
        interrupted. Idempotent, because close can be reached more than once.

        Requests are cancelled outside the broker lock. Resolution wakes a
        worker thread, and that thread's next move is to reacquire this lock
        in `ask`'s `finally`; waking it while holding the lock is a needless
        contention point in the one code path that must not stall.
        """
        with self._lock:
            self._shutdown = True
            outstanding = list(self._outstanding)
            self._outstanding.clear()

        for request in outstanding:
            request.cancel()
        return len(outstanding)

    def outstanding_count(self) -> int:
        with self._lock:
            return len(self._outstanding)

    # -- adapters onto the core's injected-callable contract ----------------
    #
    # The pinned cross-slice contract is that `run_auth`/`run_download` take
    # `password_provider` and `code_prompt`, both defaulting to `None`, and
    # that a prompt returning `None` means cancel. These build exactly those
    # callables. They close over the account name so the dialog can say which
    # account is being asked about, which matters with two configured.

    def code_prompt_for(self, account: str) -> Callable[..., str | None]:
        def code_prompt(*, rejected: bool = False) -> str | None:
            return self.ask(PromptKind.CODE, account, rejected=rejected)

        return code_prompt

    def password_provider_for(self, account: str) -> Callable[[], str | None]:
        def password_provider() -> str | None:
            return self.ask(PromptKind.PASSWORD, account)

        return password_provider
