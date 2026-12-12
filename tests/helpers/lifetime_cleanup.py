"""External guards for owned-child cleanup in lifetime-budget tests.

The in-suite pytest timeout bounds a whole test, but a wedged recipe can block
inside ``asyncio.run`` while the child it should have stopped keeps running.
:class:`ExternalWatchdog` is independent of the event loop: a daemon thread
kills every recorded process whose identity-safe handle was retained when the
bound expires, which unblocks the body, and the context manager then reports
the expiry. It also kills and reports any such process that survives an
otherwise successful body, so a child, descendant, reader, or writer that
outlived owned cleanup is never silent. A process recorded without a ``pidfd``
is reported but never signalled by numeric PID, which may since have named an
unrelated replacement.

The task checks that complement the process check live in
:mod:`tests.helpers.task_cleanup`: they answer the same question, did owned
cleanup actually finish?

The process guard signals only through an identity-safe ``pidfd``. A platform
without pidfds cannot stop a blocked child without risking a recycled PID, so
:class:`ExternalWatchdog` refuses to start there rather than defer a failure
to a context exit a wedged body may never reach. The cases that need the guard
skip on such a platform.

The process predicates themselves stay in :mod:`tests.helpers.timeouts`, which
owns the child fixtures and the shared ``pending_tasks`` helper.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
import time
import typing as typ

from tests.helpers.live_byte_support import wait_ended
from tests.helpers.timeouts import process_is_running

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import types
    from pathlib import Path


_RECLAIM_GRACE_S = 60.0
"""How long the guard waits for a parent's reclaim acknowledgement before
 treating it as a survivor. The parent is the only identity-safe route to its
 descendant, so killing it early can strand that descendant."""


class ExternalCleanupUnavailableError(RuntimeError):
    """Raised when a recorded process cannot be signalled identity-safely."""


class ReclaimUnconfirmedError(ExternalCleanupUnavailableError):
    """Raised when a parent-mediated reclaim was requested but not acknowledged.

    The parent is the only identity-safe route to the descendant. Terminating it
    before it acknowledges would remove that route, so the ownership context
    leaves it running and reports this failure instead.
    """


class ExternalWatchdog:
    """Fail a case whose owned child outlives a hard external bound.

    The in-suite pytest timeout bounds a whole test, but a wedged recipe can
    block inside ``asyncio.run`` while the child it should have stopped keeps
    running. This watchdog is independent of the event loop: a daemon thread
    kills every recorded process whose identity-safe handle was retained when
    the bound expires, which unblocks the body, and the context manager then
    reports the expiry. It also kills and reports any such process that
    survives an otherwise successful body, so a child, descendant, reader, or
    writer that outlived owned cleanup is never silent. A process recorded
    without a ``pidfd`` is reported but never signalled by numeric PID, which
    may since have named an unrelated replacement.

    Record the direct child as soon as its PID is known, and record a
    descendant as soon as its pid file reveals it. The context manager checks
    exactly the PIDs recorded — it cannot discover an unrecorded descendant.
    """

    def __init__(self, seconds: float, *, context: str) -> None:
        """Create a watchdog that expires after *seconds*."""
        self._seconds = max(0.1, seconds)
        self._context = context
        self._pids: dict[int, bool] = {}
        self._pidfds: dict[int, int] = {}
        self._reclaim_acks: dict[int, Path] = {}
        self._reclaim_exhausted: set[int] = set()
        self._lock = threading.Lock()
        self._expired = threading.Event()
        self._snapshot_done = threading.Event()
        self._timer: threading.Timer | None = None

    def __enter__(self) -> ExternalWatchdog:
        """Start the timer and return this watchdog for recording.

        Returns
        -------
        ExternalWatchdog
            This watchdog, ready for recording.

        Raises
        ------
        ExternalCleanupUnavailableError
            If the platform has no identity-safe ``pidfd``. Expiry could not
            stop a blocked child without risking a recycled PID, and a refusal
            reported only at context exit would never reach a wedged body.
        """
        if not pidfds_available():
            message = (
                f"{self._context}: identity-safe pidfds are unavailable; "
                "refusing external cleanup that could signal a recycled PID"
            )
            raise ExternalCleanupUnavailableError(message)
        self._timer = threading.Timer(self._seconds, self._expire)
        self._timer.name = f"external-watchdog:{self._context}"
        self._timer.daemon = True
        self._timer.start()
        return self

    def record(
        self,
        pid: int | None,
        *,
        owned: bool = True,
        reclaim_ack: Path | None = None,
    ) -> None:
        """Record a PID that must be gone when owned cleanup finishes.

        ``owned`` distinguishes the direct child, whose owner must reap it,
        from a descendant, whose zombie may be left to an inheritor. An
        identity-safe ``pidfd`` is retained where the platform provides one,
        so a recycled PID cannot be signalled in place of the recorded process.

        ``reclaim_ack`` registers a parent's pending reclaim before the PID
        becomes visible to the expiry, so expiry never observes a recorded
        parent without seeing that it may be the descendant's only safe route.
        A non-positive PID is refused: ``os.kill(-1, SIGKILL)`` would signal
        every process the test user may signal, and PID 0 the caller's own
        process group. A PID recorded after expiry is signalled immediately
        through its retained ``pidfd``, because the expiry snapshot has already
        been taken; without one, the guard refuses to signal it rather than
        risk a recycled PID. A ``reclaim_ack`` makes that immediate attempt
        wait for the acknowledgement instead.

        Raises
        ------
        ValueError
            If *pid* is zero or negative.
        ExternalCleanupUnavailableError
            If the platform cannot supply an identity-safe handle for a
            process that has not been reported gone. The observer failure
            propagates to the ownership context, which settles the started
            child without signalling a recycled PID.
        """  # ruff: ignore[docstring-extraneous-exception] - _open_pidfd raises the instance this helper propagates
        if pid is None:
            return
        if pid <= 0:
            message = f"{self._context}: refusing non-positive PID {pid}"
            raise ValueError(message)
        pidfd = _open_pidfd(pid)
        if reclaim_ack is not None:
            self.expect_reclaim(pid, reclaim_ack)
        with self._lock:
            self._pids.setdefault(pid, owned)
            if pidfd is not None:
                self._pidfds.setdefault(pid, pidfd)
            expired = self._expired.is_set()
        if expired:
            self.kill(pid)

    def expect_reclaim(self, pid: int, ack: Path) -> None:
        """Wait for *ack* before treating *pid* as a recorded survivor.

        The guard must not kill a parent that is still reclaiming its own
        descendant: doing so removes the only identity-safe route to it.
        """
        with self._lock:
            self._reclaim_acks[pid] = ack
            self._reclaim_exhausted.discard(pid)

    def cancel_reclaim(self, pid: int) -> None:
        """Stop waiting for a reclaim that is no longer pending."""
        with self._lock:
            self._reclaim_acks.pop(pid, None)
            self._reclaim_exhausted.discard(pid)

    def _wait_for_reclaim(self, pid: int) -> bool:
        """Wait for a pending reclaim acknowledgement, reporting whether it came.

        The wait ends when the acknowledgement appears or the expectation is
        withdrawn, and outlives the grace only while a pending expectation
        remains unconfirmed. A withdrawn expectation lets the caller signal
        the parent again.

        Returns
        -------
        bool
            Whether the caller may stop treating the parent as protected.
        """
        with self._lock:
            ack = self._reclaim_acks.get(pid)
            exhausted = pid in self._reclaim_exhausted
        if ack is None:
            return True
        if exhausted:
            return False
        deadline = time.monotonic() + _RECLAIM_GRACE_S
        while time.monotonic() < deadline:
            if ack.exists():
                return True
            with self._lock:
                if pid not in self._reclaim_acks:
                    return True
            time.sleep(0.02)
        with self._lock:
            pending = pid in self._reclaim_acks
            if pending and not ack.exists():
                self._reclaim_exhausted.add(pid)
                return False
        return True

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
        try:
            if self._expired.is_set():
                refused = self._kill_all(pids)
                signalled = sorted(pid for pid in pids if pid not in refused)
                message = (
                    f"{self._context}: external watchdog expired after "
                    f"{self._seconds:.2f}s; killed {signalled}"
                )
                message += _refusal_note(refused)
                raise AssertionError(message) from exc
            survivors = [pid for pid in pids if not self._has_stopped(pid)]
            if survivors:
                refused = self._kill_all(survivors)
                message = (
                    f"{self._context}: recorded processes survived owned cleanup: "
                    f"{sorted(survivors)}"
                )
                message += _refusal_note(refused)
                raise AssertionError(message) from exc
        finally:
            self._close_pidfds()

    def _has_stopped(self, pid: int) -> bool:
        """Whether *pid* has stopped, allowing a descendant's zombie to remain.

        Returns
        -------
        bool
            ``True`` when a directly owned child has disappeared, or an
            orphaned descendant has ended (a zombie counts as ended).
        """
        with self._lock:
            expected = pid in self._reclaim_acks
        if expected:
            if not self._wait_for_reclaim(pid):
                return False
            with self._lock:
                expected = pid in self._reclaim_acks
            if expected:
                return _wait_for_process_death(pid, seconds=5.0)
        with self._lock:
            owned = self._pids.get(pid, True)
        if owned:
            return _wait_for_process_death(pid, seconds=5.0)
        return wait_ended(pid, 5.0)

    def _expire(self) -> None:
        """Announce expiry and kill every recorded PID."""
        self._expired.set()
        self._kill_all(self._snapshot())
        self._snapshot_done.set()

    def _snapshot(self) -> tuple[int, ...]:
        """Return a stable copy of the recorded PIDs."""
        with self._lock:
            return tuple(self._pids)

    def kill(self, pid: int) -> bool:
        """Kill a recorded process through its retained identity-safe handle.

        Parameters
        ----------
        pid : int
            A process registered with :meth:`record`.

        Returns
        -------
        bool
            ``True`` when the kill was attempted through a retained ``pidfd``,
            or a pending reclaim was acknowledged; ``False`` when no
            identity-safe action was possible, because signalling a recycled
            PID is worse than leaving cleanup unperformed.
        """
        with self._lock:
            expected = pid in self._reclaim_acks
        if expected:
            if not self._wait_for_reclaim(pid):
                # The parent may still be the descendant's only safe route.
                return False
            with self._lock:
                expected = pid in self._reclaim_acks
            if expected:
                # The parent acknowledged its own reclaim; never signal it.
                return True
        with self._lock:
            pidfd = self._pidfds.get(pid)
        if pidfd is None:
            return False
        with contextlib.suppress(OSError):
            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
        return True

    def _kill_all(self, pids: cabc.Iterable[int]) -> tuple[int, ...]:
        """Kill every PID in *pids*, returning those with no safe handle."""
        return tuple(pid for pid in pids if not self.kill(pid))

    def _close_pidfds(self) -> None:
        """Release every retained process handle."""
        with self._lock:
            pidfds = tuple(self._pidfds.values())
            self._pidfds.clear()
        for pidfd in pidfds:
            with contextlib.suppress(OSError):
                os.close(pidfd)


def _refusal_note(refused: cabc.Iterable[int]) -> str:
    """Describe PIDs the guard declined to signal without a safe handle."""
    pids = sorted(refused)
    if not pids:
        return ""
    note = "no retained identity-safe pidfd, or a pending reclaim was not confirmed"
    return f"; refused to signal {pids}: {note}"


def pidfds_available() -> bool:
    """Whether the platform supplies identity-safe process handles."""
    return hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")


def _open_pidfd(pid: int) -> int | None:
    """Return an identity-safe handle for *pid*, or ``None`` if it has gone.

    Returns
    -------
    int | None
        The descriptor, or ``None`` when the process has already gone and no
        cleanup can be needed.

    Raises
    ------
    ExternalCleanupUnavailableError
        If the platform or the process refuses a handle for a process that has
        not been reported gone. Continuing without one would leave a blocked
        body with no independent cleanup.
    """
    if not pidfds_available():
        message = "identity-safe pidfds are unavailable"
        raise ExternalCleanupUnavailableError(message)
    try:
        return int(os.pidfd_open(pid))
    except ProcessLookupError:
        return None
    except OSError as exc:
        message = f"cannot open an identity-safe pidfd: {exc}"
        raise ExternalCleanupUnavailableError(message) from exc


def _wait_for_process_death(pid: int, *, seconds: float) -> bool:
    """Wait for *pid* to disappear, reporting whether it did."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not process_is_running(pid):
            return True
        time.sleep(0.05)
    return not process_is_running(pid)
