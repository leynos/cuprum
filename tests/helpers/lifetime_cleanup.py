"""External guards for owned-child cleanup in lifetime-budget tests.

The in-suite pytest timeout bounds a whole test, but a wedged recipe can block
inside ``asyncio.run`` while the child it should have stopped keeps running.
:class:`ExternalWatchdog` is independent of the event loop: a daemon thread
kills every recorded PID when the bound expires, which unblocks the body, and
the context manager then reports the expiry. It also kills and reports any
recorded PID that survives an otherwise successful body, so a child,
descendant, reader, or writer that outlived owned cleanup is never silent.

The task checks complement the process check. A run that leaves a reader,
writer, or watchdog pending fails :func:`assert_owned_cleanup`, and the loop
exception recorder catches a task failure no caller retrieved. Both belong
beside the process guard because they answer the same question: did owned
cleanup actually finish?

The process predicates themselves stay in :mod:`tests.helpers.timeouts`, which
owns the child fixtures and the shared ``pending_tasks`` helper.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import signal
import threading
import time
import typing as typ

from tests.helpers.timeouts import pending_tasks, process_is_running

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types


class ExternalWatchdog:
    """Fail a case whose owned child outlives a hard external bound.

    The in-suite pytest timeout bounds a whole test, but a wedged recipe can
    block inside ``asyncio.run`` while the child it should have stopped keeps
    running. This watchdog is independent of the event loop: a daemon thread
    kills every recorded PID when the bound expires, which unblocks the body,
    and the context manager then reports the expiry. It also kills and reports
    any recorded PID that survives an otherwise successful body, so a child,
    descendant, reader, or writer that outlived owned cleanup is never silent.

    Record the direct child as soon as its PID is known, and record a
    descendant as soon as its pid file reveals it. The context manager checks
    exactly the PIDs recorded — it cannot discover an unrecorded descendant.
    """

    def __init__(self, seconds: float, *, context: str) -> None:
        """Create a watchdog that expires after *seconds*."""
        self._seconds = max(0.1, seconds)
        self._context = context
        self._pids: set[int] = set()
        self._lock = threading.Lock()
        self._expired = threading.Event()
        self._timer: threading.Timer | None = None

    def __enter__(self) -> ExternalWatchdog:
        """Start the timer and return this watchdog for recording."""
        self._timer = threading.Timer(self._seconds, self._expire)
        self._timer.name = f"external-watchdog:{self._context}"
        self._timer.daemon = True
        self._timer.start()
        return self

    def record(self, pid: int | None) -> None:
        """Record a PID that must be gone when owned cleanup finishes.

        A non-positive PID is refused: ``os.kill(-1, SIGKILL)`` would signal
        every process the test user may signal, and PID 0 the caller's own
        process group. A PID recorded after expiry is killed immediately,
        because the expiry snapshot has already been taken.

        Raises
        ------
        ValueError
            If *pid* is zero or negative.
        """
        if pid is None:
            return
        if pid <= 0:
            message = f"{self._context}: refusing non-positive PID {pid}"
            raise ValueError(message)
        with self._lock:
            self._pids.add(pid)
            expired = self._expired.is_set()
        if expired:
            self._kill(pid)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        """Stop the timer, then fail on expiry or a surviving recorded PID."""
        if self._timer is not None:
            self._timer.cancel()
            # ``cancel`` only stops a callback that has not begun. Joining
            # settles one already running, so the expiry check below cannot
            # miss a callback that is about to set the flag.
            self._timer.join()
        pids = self._snapshot()
        if self._expired.is_set():
            self._kill_all(pids)
            message = (
                f"{self._context}: external watchdog expired after "
                f"{self._seconds:.2f}s; killed {sorted(pids)}"
            )
            raise AssertionError(message) from exc
        survivors = [
            pid for pid in pids if not _wait_for_process_death(pid, seconds=5.0)
        ]
        if survivors:
            self._kill_all(survivors)
            message = (
                f"{self._context}: recorded processes survived owned cleanup: "
                f"{sorted(survivors)}"
            )
            raise AssertionError(message) from exc

    def _expire(self) -> None:
        """Announce expiry and kill every recorded PID."""
        self._expired.set()
        self._kill_all(self._snapshot())

    def _snapshot(self) -> tuple[int, ...]:
        """Return a stable copy of the recorded PIDs."""
        with self._lock:
            return tuple(self._pids)

    @staticmethod
    def _kill(pid: int) -> None:
        """Send ``SIGKILL`` to *pid*, ignoring a process that is already gone."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)

    def _kill_all(self, pids: cabc.Iterable[int]) -> None:
        """Kill every PID in *pids*."""
        for pid in pids:
            self._kill(pid)


def _wait_for_process_death(pid: int, *, seconds: float) -> bool:
    """Wait for *pid* to disappear, reporting whether it did."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not process_is_running(pid):
            return True
        time.sleep(0.05)
    return not process_is_running(pid)


@contextlib.contextmanager
def loop_task_exception_recorder() -> cabc.Iterator[list[str]]:
    """Record the running loop's task-exception reports for one scope.

    ``Task.__del__`` reports a never-retrieved exception through the loop's
    exception handler rather than to a caller, so a dropped task failure is
    invisible unless the handler is captured. The list is yielded for
    :func:`assert_owned_cleanup` to inspect after a forced collection.

    Yields
    ------
    list[str]
        The messages the loop handler reports while the scope is active.
    """
    loop = asyncio.get_running_loop()
    messages: list[str] = []
    previous = loop.get_exception_handler()

    def record_message(
        _loop: asyncio.AbstractEventLoop,
        context: dict[str, object],
    ) -> None:
        """Keep the bounded message, never the task's exception payload."""
        messages.append(str(context.get("message", "")))

    loop.set_exception_handler(record_message)
    try:
        yield messages
    finally:
        loop.set_exception_handler(previous)


def assert_owned_cleanup(loop_messages: cabc.Sequence[str]) -> None:
    """Fail if owned cleanup left running tasks or unobserved task failures.

    The pending-task check catches a reader, writer, or watchdog that was never
    reaped. The forced collection lets ``Task.__del__`` report an exception no
    caller retrieved; only the bounded message is asserted, never an exception
    payload.

    Raises
    ------
    AssertionError
        If a task is still running, or a task's exception was never retrieved.
    """
    pending = pending_tasks()
    if pending:
        message = f"owned cleanup left tasks running: {pending!r}"
        raise AssertionError(message)
    gc.collect()
    never_retrieved = [
        message for message in loop_messages if "never retrieved" in message
    ]
    if never_retrieved:
        message = f"owned cleanup left task exceptions unobserved: {never_retrieved!r}"
        raise AssertionError(message)
