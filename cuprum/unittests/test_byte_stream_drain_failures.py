"""Refusal, failure, and cancellation contracts for ``drain()``.

These tests prove what happens when a drain is misused or interrupted: a second
consumer is refused, a consumer failure propagates, a cancellation propagates,
and every path releases the reader claims. The delivery and closure contracts
live beside them in ``test_byte_stream_drain.py``.
"""

from __future__ import annotations

import asyncio
import io
import tracemalloc
import typing as typ

import pytest

from cuprum import (
    ConsumerCancelledError,
    EchoStream,
    ExecutionContext,
    LiveStreamError,
    RunOutputOptions,
    StreamClosure,
)
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    PAYLOAD as _PAYLOAD,
)
from cuprum.unittests._byte_stream_drain_support import start as _start
from cuprum.unittests._byte_stream_drain_support import (
    wait_until_claimed as _wait_until_claimed,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    from cuprum import ByteChunk


def test_drain_propagates_a_consumer_failure_and_releases_the_sibling() -> None:
    """A raising consumer propagates unchanged and does not strand its peer."""

    async def scenario() -> None:
        """Fail the stdout consumer while stderr is still live."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        failure = ValueError("consumer exploded")

        async def failing(_chunk: ByteChunk) -> None:
            """Do a turn of work, then raise the failure the drain must relay."""
            await asyncio.sleep(0)
            raise failure

        async with await _start(code) as handle:
            with pytest.raises(ValueError, match="consumer exploded") as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=failing),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value is failure, "the consumer's own error must propagate"
            # The stderr task must have been cancelled and joined, not left
            # parked: the drain returned, and a reader claim it did not release
            # would refuse the drain below.
            assert handle.result is None, "the child must still be unsettled"
            closures = await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            assert closures.both_ended_cleanly(), (
                "a drain after the failure must find both readers free, "
                f"got {closures!r}"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_reports_a_self_cancelled_consumer_as_a_consumer_error() -> None:
    """A consumer that raises ``CancelledError`` is not caller cancellation."""

    async def scenario() -> None:
        """Cancel the consumer from inside its own callback."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )

        async def cancelling(_chunk: ByteChunk) -> None:
            """End the consumer with a cancellation of its own."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        async with await _start(code) as handle:
            with pytest.raises(ConsumerCancelledError) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=cancelling),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.stream == "stdout", (
                f"the error must name stdout, got {raised.value.stream!r}"
            )
            assert isinstance(raised.value.__cause__, asyncio.CancelledError), (
                "the consumer's cancellation must be chained"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_names_the_consumer_that_initiated_the_stop() -> None:
    """The stream named is the one whose consumer stopped, not its sibling.

    stderr cancels itself while stdout is still waiting for input, so a
    supervisor that reported the first *cancelled* task would blame stdout.
    The error must name stderr and chain stderr's own cancellation.
    """

    async def scenario() -> None:
        """Cancel the stderr consumer while stdout is parked on the queue."""

        async def cancelling(_chunk: ByteChunk) -> None:
            """End the stderr consumer with its own cancellation."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        code = (
            "import sys, time\n"
            "sys.stderr.buffer.write(b'e')\n"
            "sys.stderr.buffer.flush()\n"
            "time.sleep(1.0)\n"
            "sys.stdout.buffer.write(b'o')\n"
            "sys.stdout.buffer.flush()\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(ConsumerCancelledError) as raised:
                await asyncio.wait_for(
                    handle.drain(stderr=cancelling),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.stream == "stderr", (
                f"the initiator is stderr, got {raised.value.stream!r}"
            )
            assert isinstance(raised.value.__cause__, asyncio.CancelledError), (
                "the initiator's cancellation must be chained"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_preserves_a_consumer_task_cancellations_message() -> None:
    """A consumer that cancels its own task keeps the message in the cause."""

    async def scenario() -> None:
        """Cancel the worker task from inside its consumer, with a message."""

        async def cancelling(_chunk: ByteChunk) -> None:
            """Cancel the task the consumer runs on, then let it be delivered."""
            task = asyncio.current_task()
            assert task is not None, "a consumer must run in a task"
            task.cancel("sink closed")
            await asyncio.sleep(0)

        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(ConsumerCancelledError) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=cancelling),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.stream == "stdout", (
                f"the initiator is stdout, got {raised.value.stream!r}"
            )
            cause = raised.value.__cause__
            assert isinstance(cause, asyncio.CancelledError), (
                "the worker's cancellation must be chained"
            )
            assert cause.args == ("sink closed",), (
                f"the cancellation message must survive, got {cause.args!r}"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


class _FalseyError(Exception):
    """An exception a naive ``or`` fallback would discard as absent."""

    def __bool__(self) -> bool:
        """Report false, as Python permits for an exception."""
        return False


def test_drain_propagates_a_falsey_consumer_exception() -> None:
    """A consumer's exception is selected by presence, not by truth value.

    Python lets an exception define ``__bool__``; a selection that treats a
    falsey exception as absent would return success for a failed drain.
    """

    async def scenario() -> None:
        """Raise an exception whose truth value is false."""
        failure = _FalseyError("consumer failed")

        async def failing(_chunk: ByteChunk) -> None:
            """Do a turn of work, then raise the falsey failure."""
            await asyncio.sleep(0)
            raise failure

        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(_FalseyError) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=failing),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value is failure, "the falsey failure must propagate"
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_surfaces_a_base_exception_from_a_consumer() -> None:
    """A consumer's ``SystemExit`` reaches the caller, not the event loop.

    Without containment it would escape the worker task, so ``gather`` would
    never return and the caller would never see it.
    """

    async def scenario() -> None:
        """Raise ``SystemExit`` from the stdout consumer."""

        async def exiting(_chunk: ByteChunk) -> None:
            """End the consumer with a base exception."""
            await asyncio.sleep(0)
            raise SystemExit(3)

        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 4096)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            with pytest.raises(SystemExit) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=exiting),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.code == 3, (
                f"the consumer's own exit must propagate, got {raised.value!r}"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_propagates_a_reader_failure_as_live_stream_error() -> None:
    """A failed drain reaches the caller as ``LiveStreamError``, cause intact."""

    async def scenario() -> None:
        """Fail the child's drain through a failing echo sink."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'out\\n')\n"
            "sys.stdout.buffer.flush()\n"
        )
        sink = _FailingSink()
        handle = await _PYTHON("-c", code).start_bytes(
            output=RunOutputOptions(echo=True),
            context=ExecutionContext(stdout_sink=sink, cancel_grace=0.2),
        )
        try:
            with pytest.raises(LiveStreamError) as raised:
                await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            assert raised.value.stream is EchoStream.STDOUT, (
                f"the failing sink feeds stdout, got {raised.value.stream!r}"
            )
            assert raised.value.closure is StreamClosure.FAILED, (
                "a failed drain must report the FAILED closure"
            )
            assert raised.value.__cause__ is not None, (
                "the echo failure must be chained as the cause"
            )
        finally:
            with pytest.raises(LiveStreamError):
                await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_caller_cancellation_propagates_and_releases_the_claims() -> None:
    """Cancelling the drain stops both tasks, releases both readers, and raises."""

    async def scenario() -> None:
        """Cancel a drain that is waiting on a quiet child, then drain again."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        async with await _start(code) as handle:
            running = asyncio.ensure_future(handle.drain())
            await _wait_until_claimed(handle.stdout)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            # Both claims must be free again: a second drain has to be accepted.
            await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_drain_retains_nothing_between_callbacks() -> None:
    """The helper accumulates no payload; its traced peak stays far below it."""

    async def scenario() -> tuple[list[int], int]:
        """Record queue depth at each callback and the peak traced growth."""
        code = (
            "import sys\n"
            f"sys.stdout.buffer.write(b'a' * {_PAYLOAD})\n"
            "sys.stdout.buffer.flush()\n"
        )
        observed: list[int] = []
        handle = await _PYTHON("-c", code).start_bytes(
            max_buffered_bytes=512,
            output=RunOutputOptions(capture=False),
        )
        async with handle:

            async def inspect(_chunk: ByteChunk) -> None:
                """Record the queue depth after a chunk was handed over."""
                await asyncio.sleep(0)
                observed.append(handle.stdout.buffered_bytes)

            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                await asyncio.wait_for(
                    handle.drain(stdout=inspect),
                    _AWAIT_TIMEOUT_S,
                )
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        return observed, peak

    observed, peak = asyncio.run(scenario())
    assert observed, "the consumer must have been invoked"
    assert max(observed) <= 512, (
        f"the queue must never exceed its bound, saw {max(observed)}"
    )
    assert peak < _PAYLOAD // 2, (
        f"the helper must not retain the payload: traced peak growth was {peak} "
        f"bytes for {_PAYLOAD} bytes of stdout"
    )


class _FailingSink(io.StringIO):
    """A text sink whose write always fails, failing the drain that echoes."""

    def write(self, _text: str) -> int:
        """Fail the echo write."""
        message = "sink failed"
        raise ValueError(message)
