"""Retain fixture worker capabilities before their numeric PIDs can be reused.

A Linux worker can transfer a pidfd opened for itself. Portable script fixtures
instead retain a guardian connection whose peer owns an unreaped direct child.
Both mechanisms retain ownership across readiness. Cleanup uses the handle
or connection and never acquires an identity from a PID file after execution.
"""

from __future__ import annotations

import contextlib
import select
import socket
import tempfile
import threading
import time
import typing as typ
from pathlib import Path

from tests.helpers._worker_capabilities import RetainedWorker, receive_worker, remaining

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_WAIT_S = 5.0


class WorkerOwner:
    """Retain one worker capability for the complete fixture lifetime.

    Attributes
    ----------
    address : str
        Unix socket path inside a private temporary directory. Producers
        connect to transfer ownership or retain control of the child.
    """

    def __init__(self) -> None:
        """Create the one-worker listener without spawning anything."""
        with contextlib.ExitStack() as resources:
            directory = resources.enter_context(
                tempfile.TemporaryDirectory(prefix="cuprum-worker-")
            )
            self.address = str(Path(directory) / "owner.sock")
            self._listener = resources.enter_context(
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            )
            self._listener.bind(self.address)
            self._listener.listen(1)
            self._resources = resources.pop_all()
        self._worker: RetainedWorker | None = None
        self._retired = False
        self._closed = False
        self._lock = threading.RLock()

    def stop(
        self,
        expected_pid: int | None,
        *,
        context: str,
        required: bool = True,
    ) -> int | None:
        """Stop the retained worker and report a missing or mismatched handoff.

        Parameters
        ----------
        expected_pid : int | None
            Readiness PID to match, or ``None`` before readiness publication.
        context : str
            Case description included in a cleanup failure.
        required : bool, default=True
            Require a handoff. False allows an unarmed, unconnected fixture.

        Returns
        -------
        int | None
            The retained worker PID, or ``None`` when no handoff was required
            and no worker connected. Repeated cleanup never signals again.

        Raises
        ------
        RuntimeError
            If the handoff is malformed, the readiness PID differs, or the
            peer does not confirm cleanup.
        TimeoutError
            If ownership, signalling, or cleanup confirmation exceeds the budget.
        OSError
            If a transport or descriptor operation fails.
        """  # ruff: ignore[docstring-extraneous-exception] - transport operations propagate OSError.
        deadline = time.monotonic() + _WAIT_S
        with self._cleanup_lock(context, deadline):
            try:
                return self._stop(expected_pid, required=required, deadline=deadline)
            except ValueError as error:
                msg = f"{context}: retained worker cleanup failed: {error}"
                raise RuntimeError(msg) from error

    @contextlib.contextmanager
    def _cleanup_lock(self, context: str, deadline: float) -> cabc.Iterator[None]:
        """Include contention with concurrent cleanup in the same deadline."""
        if not self._lock.acquire(timeout=remaining(deadline)):
            msg = f"{context}: retained worker cleanup is already in progress"
            raise TimeoutError(msg)
        try:
            yield
        finally:
            self._lock.release()

    def _stop(
        self, expected_pid: int | None, *, required: bool, deadline: float
    ) -> int | None:
        """Retire a known worker within one budget, retaining idempotence."""
        if self._retired:
            return self._confirmed_pid(expected_pid)
        if self._closed:
            msg = "the fixture worker owner closed before cleanup was confirmed"
            raise ValueError(msg)
        worker = self._ensure_worker(required=required, deadline=deadline)
        if worker is None:
            return None
        self._confirmed_pid(expected_pid)
        worker.stop(deadline)
        self._retired = True
        return worker.pid

    def _ensure_worker(
        self, *, required: bool, deadline: float
    ) -> RetainedWorker | None:
        """Accept ownership if required or if a producer has already connected."""
        if self._worker is None:
            ready, _, _ = select.select([self._listener], [], [], 0)
            if not required and not ready:
                return None
            self._worker = receive_worker(self._listener, deadline)
        return self._worker

    def _confirmed_pid(self, expected_pid: int | None) -> int | None:
        """Reject a readiness label differing from the retained capability."""
        worker = self._worker
        if worker is None:
            return None
        if expected_pid is not None and expected_pid != worker.pid:
            msg = "the readiness PID differs from the retained worker"
            raise ValueError(msg)
        return worker.pid

    def close(self) -> None:
        """Release descriptors and discovery resources exactly once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._worker is not None:
                    self._worker.close()
            finally:
                self._resources.close()
