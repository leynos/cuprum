"""Control-channel reader doubles for supervised process contract tests."""

from __future__ import annotations

import asyncio

_COMMAND_PID = 4_100_001


def _exit_record() -> dict[str, object]:
    """Report command exit before descendant cleanup finishes."""
    return {
        "type": "exited",
        "status": 0,
        "exit_code": 3,
        "usage": None,
    }


def _survivor_record() -> dict[str, object]:
    """Report the same exit with one survivor after escalation."""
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


class _FinalReader:
    """A control reader holding one successful final record."""

    @staticmethod
    async def next_message() -> dict[str, object]:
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


class _SilentReader:
    """A control reader that never produces a record."""

    @staticmethod
    async def next_message() -> dict[str, object]:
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
            return _exit_record()
        await self._release.wait()
        return _survivor_record()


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
        self.reads = 0

    async def next_message(self) -> dict[str, object]:
        """Return the exit record once, then a final record with a survivor."""
        self.reads += 1
        if not self._sent_exit:
            self._sent_exit = True
            return _exit_record()
        return _survivor_record()


class _NoFinalReader:
    """A control reader with an exit record and no final record."""

    def __init__(self) -> None:
        """Start before the exit record."""
        self._sent_exit = False

    async def next_message(self) -> dict[str, object] | None:
        """Return the exit record once, then end the channel."""
        if not self._sent_exit:
            self._sent_exit = True
            return _exit_record()
        return None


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

    @staticmethod
    async def next_message() -> dict[str, object] | None:
        """End the channel without a record."""
        return None


class _ChattyChannelReader:
    """A control reader that never ends, yielding a record on every read.

    A drain with one shared budget stops when that budget elapses. A drain
    that re-armed its read timeout on every record would keep reading this
    channel for as long as it was allowed to, which is what the shared-budget
    regression discriminates against.
    """

    @staticmethod
    async def next_message() -> dict[str, object]:
        """Yield another started record at once, for ever."""
        await asyncio.sleep(0.01)
        return {"type": "started", "pid": _COMMAND_PID}
