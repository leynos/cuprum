"""Refusal, failure, and cancellation contracts for ``drain()``.

These tests prove what happens when a drain is misused or interrupted: a second
consumer is refused, a consumer failure propagates, a cancellation propagates,
and every path releases the reader claims. The delivery and closure contracts
live beside them in ``test_byte_stream_drain.py``.
"""

from __future__ import annotations

import asyncio
import tracemalloc
import typing as typ
import weakref

import pytest

from cuprum import (
    ByteChunk,
    ConsumerCancelledError,
    EchoStream,
    ExecutionContext,
    LiveStreamError,
    RunOutputOptions,
    StreamClosure,
)
from cuprum._byte_stream.drain import _consume
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    HOLD_AFTER_STDOUT as _HOLD_AFTER_STDOUT,
)
from cuprum.unittests._byte_stream_drain_support import (
    PAYLOAD as _PAYLOAD,
)
from cuprum.unittests._byte_stream_drain_support import (
    FailingSink as _FailingSink,
)
from cuprum.unittests._byte_stream_drain_support import start as _start
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    from cuprum import ByteStreamReader


class _FalseyError(Exception):
    """An exception a naive ``or`` fallback would discard as absent."""

    def __bool__(self) -> bool:
        """Report false, as Python permits for an exception."""
        return False


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(ValueError("consumer exploded"), id="ordinary"),
        pytest.param(_FalseyError("consumer failed"), id="falsey"),
        pytest.param(SystemExit(3), id="base-exception"),
    ],
)
def test_drain_propagates_a_consumer_failure_and_releases_the_sibling(
    failure: BaseException,
) -> None:
    """A raising consumer propagates unchanged and does not strand its peer.

    The cases include a falsey exception, which a truthiness-based selection
    would discard as absent, and ``SystemExit``, which would otherwise escape
    the worker task so ``gather`` would never return.
    """

    async def scenario() -> None:
        """Fail the stdout consumer while stderr is still live."""

        async def failing(_chunk: ByteChunk) -> None:
            """Let the sibling run, then raise the failure the drain must relay."""
            await asyncio.sleep(0)
            raise failure

        async with await _start(_HOLD_AFTER_STDOUT) as handle:
            with pytest.raises(type(failure)) as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=failing),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value is failure, (
                "the consumer's own error must propagate unchanged"
            )
            if isinstance(failure, SystemExit):
                exit_error = raised.value
                assert isinstance(exit_error, SystemExit), (
                    f"the consumer's exit must propagate, got {exit_error!r}"
                )
                assert exit_error.code == 3, (
                    f"the consumer's exit code must propagate, got {exit_error!r}"
                )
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

        async def cancelling(_chunk: ByteChunk) -> None:
            """End the consumer with a cancellation of its own."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        async with await _start(_HOLD_AFTER_STDOUT) as handle:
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

        async with await _start(_HOLD_AFTER_STDOUT) as handle:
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


def test_drain_reports_an_ordinary_failure_over_a_consumer_cancellation() -> None:
    """A real consumer exception outranks a sibling's converted cancellation."""

    async def scenario() -> None:
        """Fail stderr while stdout's consumer cancels itself on its first chunk."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'o')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'e')\n"
            "sys.stderr.buffer.flush()\n"
        )
        failure = ValueError("stderr failed")

        async def cancelling(_chunk: ByteChunk) -> None:
            """Yield once, then end the stdout consumer with its own cancellation."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        async def failing(_chunk: ByteChunk) -> None:
            """Yield once, then raise the stderr failure the drain must report."""
            await asyncio.sleep(0)
            raise failure

        async with await _start(code) as handle:
            await asyncio.wait_for(handle.stdout.wait_eof(), _AWAIT_TIMEOUT_S)
            await asyncio.wait_for(handle.stderr.wait_eof(), _AWAIT_TIMEOUT_S)
            with pytest.raises(ValueError, match="stderr failed") as raised:
                await asyncio.wait_for(
                    handle.drain(stdout=cancelling, stderr=failing),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value is failure, (
                "the ordinary failure must outrank the converted cancellation"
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
        """Cancel a drain whose consumer is parked, then drain again."""
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def blocking(_chunk: ByteChunk) -> None:
            """Park until the drain cancels this consumer's worker."""
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async with await _start(code) as handle:
            running = asyncio.ensure_future(handle.drain(stdout=blocking))
            await asyncio.wait_for(entered.wait(), _AWAIT_TIMEOUT_S)
            running.cancel()
            with pytest.raises(asyncio.CancelledError) as raised:
                await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
            assert stopped.is_set(), (
                "the consumer's cleanup must finish before drain() raises"
            )
            assert isinstance(raised.value, asyncio.CancelledError), (
                "the caller's cancellation must propagate unchanged"
            )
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


class _TrackedChunk(ByteChunk):
    """A chunk a test can observe through a weak reference."""

    __slots__ = ("__weakref__",)


class _ReleaseCheckingReader:
    """A reader that checks the previous chunk is gone at each next read."""

    def __init__(self) -> None:
        """Start with no delivered chunk."""
        self.stream = EchoStream.STDOUT
        self._reads = 0
        self._previous: weakref.ref[ByteChunk] | None = None
        self.released_at_next_read: list[bool] = []

    async def _read_chunk(self) -> ByteChunk:
        """Verify the prior chunk is collectable, then yield the next one."""
        if self._previous is not None:
            self.released_at_next_read.append(self._previous() is None)
        self._reads += 1
        if self._reads > 3:
            raise StopAsyncIteration
        sequence = self._reads - 1
        chunk = _TrackedChunk(EchoStream.STDOUT, bytes([sequence]), sequence)
        self._previous = weakref.ref(chunk)
        return chunk


def test_consume_releases_the_delivered_chunk_before_the_next_read() -> None:
    """The worker drops the chunk local before awaiting the next read."""
    reader = _ReleaseCheckingReader()
    seen: list[bytes] = []

    async def consume(chunk: ByteChunk) -> None:
        """Record only the payload, retaining no chunk reference."""
        await asyncio.sleep(0)
        seen.append(chunk.data)

    asyncio.run(_consume(typ.cast("ByteStreamReader", reader), consume))
    assert seen == [b"\x00", b"\x01", b"\x02"], (
        f"the consumer must receive every chunk, saw {seen!r}"
    )
    assert reader.released_at_next_read == [True, True, True], (
        "the previous chunk must be collectable at each next read, observed "
        f"{reader.released_at_next_read!r}"
    )
