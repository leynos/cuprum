"""Coordinated settlement race between ``wait()`` and an in-flight ``drain()``.

The race fixes both sides with observable preconditions: the child's producer
is parked on a full live queue while a consumer holds the first chunk, then
settlement begins. That forces ``TRUNCATED_BY_SETTLEMENT`` rather than letting
the test accept either closure, and proves the closure and settled result are
shared with the drain.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum import StreamClosure
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    stop_pending as _stop_pending,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    from cuprum import ByteChunk, RunningBytesCommand

_PAYLOAD = b"x" * (64 * 1024)
_CODE = (
    f"import sys\nsys.stdout.buffer.write({_PAYLOAD!r})\nsys.stdout.buffer.flush()\n"
)


async def _wait_until_backpressured(handle: RunningBytesCommand) -> None:
    """Wait until the child's stdout producer is parked on a full queue."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _AWAIT_TIMEOUT_S
    while not handle.stdout.capacity_waiting:
        assert loop.time() < deadline, "the child never filled the stdout queue"
        await asyncio.sleep(0.01)


def test_settlement_race_publishes_truncation_and_shares_the_result() -> None:
    """A wait started mid-drain truncates deterministically and shares its result."""

    async def scenario() -> None:
        """Race settlement against a drain blocked on its consumer."""
        released = asyncio.Event()
        seen = bytearray()

        async def blocking(chunk: ByteChunk) -> None:
            """Hold the first chunk so the queue fills and the producer parks."""
            seen.extend(chunk.data)
            await released.wait()

        handle = await _PYTHON("-c", _CODE).start_bytes(max_buffered_bytes=512)
        running: asyncio.Future[typ.Any] | None = None
        async with handle:
            try:
                running = asyncio.ensure_future(handle.drain(stdout=blocking))
                await _wait_until_backpressured(handle)
                result = await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
                assert handle.stdout.closure is StreamClosure.TRUNCATED_BY_SETTLEMENT, (
                    "settlement while the queue is full must publish truncation, "
                    f"got {handle.stdout.closure!r}"
                )
                assert result is handle.result, (
                    "wait() must expose the same settled result on the handle"
                )
                assert result.stdout == _PAYLOAD, (
                    "capture must retain every byte despite live truncation"
                )
                released.set()
                closures = await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
                assert closures.stdout is StreamClosure.TRUNCATED_BY_SETTLEMENT, (
                    f"the drain must report truncation, got {closures.stdout!r}"
                )
                assert closures.stderr is StreamClosure.EOF, (
                    f"stderr ended as {closures.stderr!r}"
                )
                assert seen, "the consumer must have received the first chunk"
                assert len(seen) < len(_PAYLOAD), (
                    "the blocked consumer must not have received the full payload"
                )
                assert handle.stdout._claim is _StreamClaim.FREE, (
                    "stdout's claim must be released after the raced drain"
                )
                assert handle.stderr._claim is _StreamClaim.FREE, (
                    "stderr's claim must be released after the raced drain"
                )
            finally:
                released.set()
                await _stop_pending(running)

    asyncio.run(scenario())
