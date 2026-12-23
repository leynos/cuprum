"""Worker startup observations must distinguish pending launch from actual exit."""

from __future__ import annotations

import contextlib
import sys
import threading
import typing as typ

import pytest

from cuprum._delivery_admission import _WorkerPool
from cuprum._delivery_bootstrap import _runtime_registry, _ThreadRegistry

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types


def test_interrupted_launch_holds_credit_until_exit() -> None:
    """A failed launcher can leave a live target behind."""
    entered = threading.Event()
    release = threading.Event()
    launched: list[threading.Thread] = []

    def hold() -> None:
        """Stay alive until the competing admission has been tried."""
        entered.set()
        release.wait(5)

    def interrupt_once(thread: threading.Thread) -> None:
        """Fail the first launch after its target has entered."""
        thread.start()
        if not launched:
            launched.append(thread)
            assert entered.wait(2), "the interrupted target must be alive"
            raise InterruptedError

    pool = _WorkerPool(1, start_thread=interrupt_once)
    try:
        with pytest.raises(InterruptedError):
            pool.start(hold)
        with pytest.raises(RuntimeError, match="capacity"):
            pool.start(lambda: None)
    finally:
        release.set()
        for thread in launched:
            thread.join(2)
    replacement = pool.start(lambda: None)
    replacement.join(2)
    assert not replacement.is_alive(), "exit must restore the sole permit"


@pytest.mark.parametrize("published", [False, True])
def test_interrupted_bootstrap_is_not_reaped(*, published: bool) -> None:
    """Neither missing identity nor false liveness proves a pending launch failed."""
    release = threading.Event()
    entered = threading.Event()
    launched: list[threading.Thread] = []

    class BootstrapThread(threading.Thread):
        """Hold the real target before entry and expose partial startup samples."""

        @property
        def ident(self) -> int | None:
            """Simulate both sides of identity publication."""
            return super().ident if published or release.is_set() else None

        def is_alive(self) -> bool:
            """Model the startup event remaining unset."""
            return release.is_set() and super().is_alive()

        def run(self) -> None:
            """Delay target entry until after competing admission."""
            entered.set()
            release.wait(5)
            super().run()

    def create(target: cabc.Callable[[], None]) -> threading.Thread:
        """Create a daemon whose bootstrap window can be held open."""
        return BootstrapThread(target=target, daemon=True)

    def interrupt(thread: threading.Thread) -> None:
        """Interrupt the launcher before the first target runs."""
        thread.start()
        if not launched:
            launched.append(thread)
            assert entered.wait(2), "the underlying thread must be running"
            raise InterruptedError

    pool = _WorkerPool(1, thread_factory=create, start_thread=interrupt)
    try:
        with pytest.raises(InterruptedError):
            pool.start(lambda: None)
        assert pool.sample() == (1, 0, 0), "bootstrap must count towards capacity"
        with pytest.raises(RuntimeError, match="capacity"):
            pool.start(lambda: None)
    finally:
        release.set()
        for thread in launched:
            thread.join(2)
    replacement = pool.start(lambda: None)
    replacement.join(2)
    assert pool.sample() == (0, 0, 0), "confirmed exit must restore capacity"


def test_normal_start_reclaims_exit_before_target_entry() -> None:
    """A tracing failure before target entry must not strand a confirmed exit."""
    intercepted = threading.Event()
    invoked = threading.Event()

    def fail_trace(_frame: types.FrameType, _event: str, _arg: object) -> None:
        """Fail on entry to Thread.run, before its target is called."""
        raise InterruptedError

    class TracedThread(threading.Thread):
        """Install the failing trace only in the first test worker."""

        def run(self) -> None:
            """Contain the injected exception so it cannot affect other tests."""
            sys.settrace(fail_trace)
            try:
                super().run()
            except InterruptedError:
                intercepted.set()
            finally:
                sys.settrace(None)

    def create(target: cabc.Callable[[], None]) -> threading.Thread:
        """Use an ordinary thread once the injected failure has occurred."""
        factory = threading.Thread if intercepted.is_set() else TracedThread
        return factory(target=target, daemon=True)

    pool = _WorkerPool(1, thread_factory=create)
    original = pool.start(invoked.set)
    original.join(2)
    assert intercepted.is_set(), "the trace must intercept Thread.run"
    assert not invoked.is_set(), "trace must precede entry"
    assert pool.sample() == (0, 0, 0), "the joined thread must not count as live"
    _verify_replacement(pool, invoked)


@contextlib.contextmanager
def _interrupt_on_return(boundary: types.CodeType) -> cabc.Iterator[None]:
    """Interrupt the caller after the selected operation has returned."""
    caller: types.FrameType | None = None

    def trace(frame: types.FrameType, event: str, _arg: object) -> object:
        """Interrupt outside the launcher, before post-start bookkeeping."""
        nonlocal caller
        if event == "return" and frame.f_code is boundary:
            caller = frame.f_back
        elif event == "line" and frame is caller:
            raise KeyboardInterrupt
        return trace

    previous = sys.gettrace()
    try:
        sys.settrace(trace)
        yield
    finally:
        sys.settrace(previous)


@pytest.mark.parametrize("before_launch", [True, False])
def test_interrupt_after_factory_or_launcher_return(*, before_launch: bool) -> None:
    """Interrupt the first caller line after construction or successful launch."""
    release = threading.Event()
    entered = threading.Event()
    launched: list[threading.Thread] = []

    def hold() -> None:
        """Keep the original worker alive through the competing admission."""
        entered.set()
        release.wait(5)

    def create(target: cabc.Callable[[], None]) -> threading.Thread:
        """Return a constructed thread before registration of its handle."""
        return threading.Thread(target=target, daemon=True)

    def launch(thread: threading.Thread) -> None:
        """Capture the thread and return normally."""
        launched.append(thread)
        thread.start()

    boundary = create if before_launch else launch

    pool = _WorkerPool(1, thread_factory=create, start_thread=launch)
    try:
        with _interrupt_on_return(boundary.__code__), pytest.raises(KeyboardInterrupt):
            pool.start(hold)
        if before_launch:
            assert not launched, "the interruption must precede launch"
            assert pool.sample() == (0, 0, 0), "construction must roll back"
        else:
            assert entered.wait(2), "the interrupted launch must have a live target"
            with pytest.raises(RuntimeError, match="capacity"):
                pool.start(lambda: None)
    finally:
        release.set()
        for thread in launched:
            thread.join(2)
    replacement = pool.start(lambda: None)
    replacement.join(2)
    assert not replacement.is_alive(), "exit must restore the interrupted permit"


def _verify_replacement(pool: _WorkerPool, invoked: threading.Event) -> None:
    """Require a second target to run using the original pool's sole slot."""
    replacement = pool.start(invoked.set)
    replacement.join(2)
    assert invoked.is_set(), "a replacement must acquire the returned permit"


def _interrupt_registration() -> None:
    """Exercise a real incomplete Thread.start inside a disposable interpreter."""
    pool = _WorkerPool(1)
    invoked = threading.Event()
    interrupted: list[threading.Thread] = []
    # A line event on the with-statement exit can interrupt the interpreter's
    # lock release itself. Exercise the gap after registration has completed.
    registry = _runtime_registry()

    def trace(frame: types.FrameType, event: str, _arg: object) -> object:
        """Interrupt after registration while the thread still lacks an identity."""
        if frame.f_code is threading.Thread.start.__code__ and event == "line":
            thread = frame.f_locals["self"]
            if registry.pending_after_registration(thread):
                interrupted.append(thread)
                raise KeyboardInterrupt
        return trace

    try:
        sys.settrace(trace)
        with pytest.raises(KeyboardInterrupt):
            pool.start(invoked.set)
    finally:
        sys.settrace(None)
    assert len(interrupted) == 1, "the interruption must follow registration"
    assert not invoked.is_set(), "the interrupted target must never run"
    assert interrupted[0] not in threading.enumerate(), "registration must retire"
    assert pool.sample() == (0, 0, 0), "confirmed refusal must restore the slot"
    _verify_replacement(pool, invoked)


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="CPython registration")
def test_interrupted_registration_restores_capacity() -> None:
    """Contain even a faulty implementation's stale thread registry entry."""
    import subprocess  # ruff: ignore[suspicious-subprocess-import] - isolate interpreter thread registration.

    probe = (
        "from cuprum.unittests.test_bounded_delivery_bootstrap "
        "import _interrupt_registration; _interrupt_registration()"
    )
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed local regression probe.
        [sys.executable, "-c", probe], check=True, timeout=15
    )


def test_registration_cleanup_requires_exact_pending_owner() -> None:
    """An injected registry permits removal of only the interrupted launch."""
    owner = threading.Thread(target=lambda: None)
    other = threading.Thread(target=lambda: None)
    registry = {owner: other, other: other}
    namespace: dict[str, object] = {
        "_limbo": registry,
        "_active_limbo_lock": threading.RLock(),
    }
    assert not _ThreadRegistry({}).remove_pending(owner), (
        "unknown layouts retain the charge"
    )
    assert not _ThreadRegistry(namespace).remove_pending(owner), (
        "a different owner must survive"
    )
    assert registry[owner] is other, "a refused removal must preserve registration"
    registry[owner] = owner
    assert _ThreadRegistry(namespace).remove_pending(owner), (
        "the matching launch can roll back"
    )
    assert registry == {other: other}, "no unrelated launch may be disturbed"


@pytest.mark.parametrize("confirmed", [True, False])
def test_registry_controls_failed_start_credit(*, confirmed: bool) -> None:
    """A refused rollback holds the reservation even when the thread looks idle."""
    failure = InterruptedError()
    attempted: list[threading.Thread] = []

    class Registry(_ThreadRegistry):
        """Decide whether the interrupted start can still run."""

        def undo_failed_start(
            self, thread: threading.Thread, error: BaseException
        ) -> bool:
            """Check that the pool consulted the registry for this launch."""
            assert error is failure, "preserve the interrupted start exception"
            assert attempted == [thread], "only the attempted launch may be retired"
            return confirmed

    def interrupt(thread: threading.Thread) -> None:
        """Expose a pending launch without registering a real thread."""
        attempted.append(thread)
        raise failure

    pool = _WorkerPool(1, registry=Registry({}), start_thread=interrupt)
    with pytest.raises(InterruptedError):
        pool.start(lambda: None)
    assert pool.sample() == (int(not confirmed), 0, 0), (
        "only proven refusal returns credit"
    )


def test_registration_guard_requires_released_lock() -> None:
    """Check the trace boundary independently of the interrupted-start probe."""
    owner = threading.current_thread()
    assert owner in threading.enumerate(), "the test needs a registered thread"
    assert not _ThreadRegistry({}).pending_after_registration(owner), (
        "an unknown registry lock must prevent rollback"
    )
    lock = threading.RLock()
    registry = _ThreadRegistry({"_active_limbo_lock": lock})
    with lock:
        assert not registry.pending_after_registration(owner), (
            "never interrupt the registration critical section"
        )
    assert registry.pending_after_registration(owner), (
        "the registered owner becomes observable after release"
    )
