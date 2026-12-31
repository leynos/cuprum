"""Transport and process delegate doubles for supervised review contracts."""

from __future__ import annotations

import asyncio
import signal
import sys
import time
import typing as typ

import pytest

from cuprum._supervisor_process import _SupervisedStatusMissingError
from cuprum._supervisor_spawn_request import _SupervisedSpawnConfig
from cuprum.unittests._supervisor_review_readers import (
    _COMMAND_PID,
    _ChattyChannelReader,
    _EmptyChannelReader,
    _FailureRecordReader,
    _FinalReader,
    _HeldFinalReader,
    _IncompleteReader,
    _MalformedThenEndReader,
    _NoFinalReader,
    _SilentReader,
    _SplitReader,
    _StartedThenEndReader,
    _StartedThenStallsReader,
)

__all__ = (
    "_COMMAND_PID",
    "_SUPERVISOR_PID",
    "_WORKER_PID",
    "_AsyncioDelegate",
    "_ChattyChannelReader",
    "_EmptyChannelReader",
    "_FailureRecordReader",
    "_FinalReader",
    "_HeldFinalReader",
    "_IncompleteReader",
    "_MalformedThenEndReader",
    "_MissingStatusProcess",
    "_NoFinalReader",
    "_ReapedDelegate",
    "_SettledDelegate",
    "_SettlementTask",
    "_SilentReader",
    "_SplitReader",
    "_StartedThenEndReader",
    "_StartedThenStallsReader",
    "_Stdin",
    "_Stream",
    "_Transport",
    "_UnreapableDelegate",
    "_linux_only",
    "_posix_only",
    "_spawn_config",
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SUPERVISOR_PID = 4_100_009
_WORKER_PID = 4_100_002
_linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the supervised descriptor transport is Linux-only",
)
_posix_only = pytest.mark.skipif(
    not hasattr(signal, "SIGKILL"),
    reason="the supervisor control mechanics need POSIX signals",
)


class _Transport:
    """A transport double that records its close."""

    def __init__(self) -> None:
        """Start open."""
        self.closed = False

    def close(self) -> None:
        """Record the close."""
        self.closed = True


class _Stream:
    """A stream double exposing its transport under asyncio's private name."""

    def __init__(self) -> None:
        """Attach a transport."""
        self._transport = _Transport()


class _AsyncioDelegate:
    """A delegate without the ``wait4`` owner's close method."""

    pid = _COMMAND_PID

    def __init__(self) -> None:
        """Expose the three streams the wrapper reads."""
        self.stdin = None
        self.stdout = _Stream()
        self.stderr = _Stream()


class _MissingStatusProcess:
    """A process double whose supervisor recorded no command status."""

    pid = _COMMAND_PID
    returncode: int | None = None

    def __init__(self) -> None:
        """Start unsettled, with a cleanup task the teardown can await."""
        self.settled = False
        self.cleanup_allowance = 1.0
        self.allowance_expired = False
        self.observation = None

    def settled_task(self) -> _SettlementTask:
        """Return a cleanup task that records its settlement when awaited."""
        return _SettlementTask(self)

    def start_cleanup(self) -> None:
        """Keep the cleanup task the case arranged."""

    def terminate(self) -> None:
        """Accept the graceful request."""

    def kill(self) -> None:
        """Accept the forced request."""

    def hard_kill(self) -> None:
        """Accept the last-resort kill."""

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Accept the cleanup marks."""

    async def wait(self) -> int:
        """Raise the missing-status failure immediately."""
        await asyncio.sleep(0)
        raise _SupervisedStatusMissingError


class _SettlementTask:
    """A cleanup task that records the settlement as soon as it is awaited."""

    def __init__(self, process: _MissingStatusProcess) -> None:
        """Remember the process this task settles."""
        self._process = process

    def __await__(self) -> cabc.Generator[typ.Any, None, None]:
        """Record the settlement and return at once."""
        self._process.settled = True
        return asyncio.sleep(0).__await__()


class _SettledDelegate:
    """A supervisor delegate that exits successfully."""

    pid = _COMMAND_PID

    def __init__(self, stdin: object = None) -> None:
        """Expose the given stdin and absent output streams."""
        self.stdin = stdin
        self.stdout = None
        self.stderr = None

    async def wait(self) -> int:
        """Return the supervisor's success status."""
        return 0

    def kill(self) -> None:
        """Accept the last-resort kill of the supervisor."""


class _Stdin:
    """A stdin writer double that records writes and closes."""

    def __init__(self, error: BaseException | None = None) -> None:
        """Optionally fail the first write."""
        self.error = error
        self.written: object = None
        self.closed = False

    def write(self, data: object) -> None:
        """Record the write, or raise the configured failure."""
        if self.error is not None:
            raise self.error
        self.written = data

    async def drain(self) -> None:
        """Accept the flush immediately."""

    def close(self) -> None:
        """Record the close."""
        self.closed = True


def _spawn_config() -> _SupervisedSpawnConfig:
    """Return a minimal spawn configuration for the request-size tests."""
    return _SupervisedSpawnConfig(
        argv=("/bin/true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=0.1,
        clock=time.monotonic,
        inherited_environment={},
    )


class _UnreapableDelegate:
    """A supervisor delegate that ignores SIGKILL."""

    pid = _COMMAND_PID

    def kill(self) -> None:
        """Accept the forced kill."""

    async def wait(self) -> int:
        """Never settle."""
        await asyncio.sleep(3600)
        return 0


class _ReapedDelegate:
    """A supervisor delegate that has already exited.

    Its pid is deliberately *not* the command's, so a report that attributes
    cleanup to the supervisor rather than the command is detectable.
    """

    pid = _SUPERVISOR_PID

    def kill(self) -> None:
        """Accept a forced kill that is never needed."""

    async def wait(self) -> int:
        """Report the supervisor's own exit at once."""
        await asyncio.sleep(0)
        return 0
