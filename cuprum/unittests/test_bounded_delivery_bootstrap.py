"""Worker startup observations must distinguish pending launch from actual exit."""

from __future__ import annotations

import sys
import threading
import typing as typ

import pytest

from cuprum._delivery_admission import _WorkerPool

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
    replacement = pool.start(invoked.set)
    replacement.join(2)
    assert invoked.is_set(), "a replacement must acquire the returned permit"


def test_interrupt_after_launcher_returns_preserves_reclamation() -> None:
    """Interrupt the launcher caller on its first line after successful return."""
    release = threading.Event()
    entered = threading.Event()
    launched: list[threading.Thread] = []
    caller: types.FrameType | None = None

    def hold() -> None:
        """Keep the original worker alive through the competing admission."""
        entered.set()
        release.wait(5)

    def launch(thread: threading.Thread) -> None:
        """Capture the thread and return normally."""
        launched.append(thread)
        thread.start()

    def trace(frame: types.FrameType, event: str, _arg: object) -> object:
        """Interrupt outside the launcher, before post-start bookkeeping."""
        nonlocal caller
        if event == "return" and frame.f_code is launch.__code__:
            caller = frame.f_back
        elif event == "line" and frame is caller:
            raise KeyboardInterrupt
        return trace

    pool = _WorkerPool(1, start_thread=launch)
    previous = sys.gettrace()
    try:
        try:
            sys.settrace(trace)
            with pytest.raises(KeyboardInterrupt):
                pool.start(hold)
        finally:
            sys.settrace(previous)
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
