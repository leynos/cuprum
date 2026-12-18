"""Shared doubles for the supervised review-contract suites.

The fakes, constants, and socket-pair fixture live here so the split
contract modules exercise one seam each without copying the doubles.
"""

from __future__ import annotations

import asyncio
import signal
import sys
import typing as typ

import pytest

from cuprum._supervisor_process import (
    _SupervisedStatusMissingError,
)
from cuprum._supervisor_spawn import (
    _SupervisedSpawnConfig,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_COMMAND_PID = 4_100_001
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


class _FinalReader:
    """A control reader holding one successful final record."""

    async def next_message(self) -> dict[str, object]:
        """Return the command's final record."""
        return {
            "type": "final",
            "status": 0,
            "exit_code": 3,
            "usage": None,
            "survivors": [],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "escalated": False,
            "elapsed_s": 0.0,
        }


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
    )


class _SilentReader:
    """A control reader that never produces a record."""

    async def next_message(self) -> dict[str, object]:
        """Wait for a record that never arrives."""
        await asyncio.sleep(3600)
        return {}


class _HeldFinalReader:
    """A control reader that holds the final record until released.

    The exit record is delivered at once, so a test can prove that
    ``wait_for_exit()`` returns before cleanup settlement. The final record is
    released only when the test opens the gate.
    """

    def __init__(self, release: asyncio.Event) -> None:
        """Start before the exit record, gated on *release*."""
        self._release = release
        self._sent_exit = False

    async def next_message(self) -> dict[str, object] | None:
        """Return the exit record, then the final record once released."""
        if not self._sent_exit:
            self._sent_exit = True
            return {
                "type": "exited",
                "status": 0,
                "exit_code": 3,
                "usage": None,
            }
        await self._release.wait()
        return {
            "type": "final",
            "status": 0,
            "exit_code": 3,
            "usage": None,
            "survivors": [9_001],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "escalated": True,
            "elapsed_s": 0.1,
        }


class _IncompleteReader(_FinalReader):
    """A final record that names a surviving descendant."""

    async def next_message(self) -> dict[str, object]:
        """Return the final record with one survivor."""
        message = await super().next_message()
        message["survivors"] = [9_001]
        return message


class _SplitReader:
    """A control reader with an exit record followed by a final record."""

    def __init__(self) -> None:
        """Start before the exit record."""
        self._sent_exit = False

    async def next_message(self) -> dict[str, object]:
        """Return the exit record once, then a final record with a survivor."""
        if not self._sent_exit:
            self._sent_exit = True
            return {
                "type": "exited",
                "status": 0,
                "exit_code": 3,
                "usage": None,
            }
        return {
            "type": "final",
            "status": 0,
            "exit_code": 3,
            "usage": None,
            "survivors": [9_001],
            "signals_failed": [],
            "reap_failures": [],
            "budget_expired": False,
            "escalated": True,
            "elapsed_s": 0.1,
        }


class _NoFinalReader:
    """A control reader with an exit record and no final record."""

    def __init__(self) -> None:
        """Start before the exit record."""
        self._sent_exit = False

    async def next_message(self) -> dict[str, object] | None:
        """Return the exit record once, then end the channel."""
        if not self._sent_exit:
            self._sent_exit = True
            return {
                "type": "exited",
                "status": 0,
                "exit_code": 3,
                "usage": None,
            }
        return None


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


class _StartedThenEndReader:
    """A control reader holding a started record and no final record."""

    def __init__(self) -> None:
        """Start before the started record."""
        self._sent = False

    async def next_message(self) -> dict[str, object] | None:
        """Return the started record once, then end the channel."""
        if not self._sent:
            self._sent = True
            return {"type": "started", "pid": _COMMAND_PID}
        return None


class _MalformedThenEndReader:
    """A control reader that yields an undecodable frame, then ends."""

    def __init__(self) -> None:
        """Start before the malformed frame."""
        self._sent = False

    async def next_message(self) -> dict[str, object]:
        """Return a frame the protocol cannot decode, then end the channel."""
        if not self._sent:
            self._sent = True
            return {"type": "not-a-record-type"}
        raise OSError


class _StartedThenStallsReader:
    """A control reader that publishes a started record, then stalls.

    The channel never ends and never publishes a final record, so the reclaim's
    shared deadline expires while the drain is still reading. That makes it the
    case where partial progress either survives the cancellation or is lost.
    """

    def __init__(self) -> None:
        """Start before the started record."""
        self._sent = False

    async def next_message(self) -> dict[str, object] | None:
        """Yield the started record once, then never return again."""
        if not self._sent:
            self._sent = True
            return {"type": "started", "pid": _COMMAND_PID}
        await asyncio.sleep(3600)
        return None


class _FailureRecordReader:
    """A control reader that publishes one failure record, then ends."""

    def __init__(self, stage: str = "spawn") -> None:
        """Choose the stage the failure record reports."""
        self._stage = stage
        self._sent = False

    async def next_message(self) -> dict[str, object] | None:
        """Return the failure record once, then end the channel."""
        if not self._sent:
            self._sent = True
            return {
                "type": "error",
                "stage": self._stage,
                "errno": None,
                "message": "the command could not be created",
                "filename": None,
            }
        return None


class _EmptyChannelReader:
    """A control reader that ends before publishing anything.

    This is the channel a reclaim sees when the supervisor exits without a
    record. It is the mirror of ``_StartedThenEndReader``: the same missing
    final record, but no recovered statement about whether a command existed.
    """

    async def next_message(self) -> dict[str, object] | None:
        """End the channel without a record."""
        return None


class _ChattyChannelReader:
    """A control reader that never ends, yielding a record on every read.

    A drain with one shared budget stops when that budget elapses. A drain
    that re-armed its read timeout on every record would keep reading this
    channel for as long as it was allowed to, which is what the shared-budget
    regression discriminates against.
    """

    async def next_message(self) -> dict[str, object]:
        """Yield another started record at once, for ever."""
        await asyncio.sleep(0.01)
        return {"type": "started", "pid": _COMMAND_PID}
