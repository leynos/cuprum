"""The single-consumer refusal contract for ``drain()``.

A drain owns both readers for its whole run. These tests prove that a second
consumer is refused rather than silently sharing the stream, on either a
drain-versus-drain conflict or a live manual read, and that the refusal names
the reader it found busy.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

import pytest

from cuprum import EchoStream, StdinStream, StreamClaimedError
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    SMALL_BOUND as _SMALL_BOUND,
)
from cuprum.unittests._byte_stream_drain_support import discard as _discard
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteStreamReader, RunningBytesCommand

#: A child that writes one stdout byte and then blocks on stdin, so a consumer
#: that is holding the reader stays parked on the queue until the test closes
#: stdin. Nothing here depends on a timer: the claim cannot lapse mid-check.
_HELD_SHORT = (
    "import sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stdin.buffer.read()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
)


async def _refused_while_held(
    hold: cabc.Callable[[RunningBytesCommand], cabc.Awaitable[None]],
) -> None:
    """Start *hold*, prove a drain is refused, then release and drain again.

    Whether the reader is owned is observed through the reader itself, so the
    refusal check runs against the precondition it depends on rather than a
    fixed delay. A runner slow enough to matter makes this wait, not fail.
    """
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Hold the child's stdin open until the refusal assertion is done."""
        await released.wait()
        for _ in ():
            yield b""

    handle = await _PYTHON("-c", _HELD_SHORT).start_bytes(
        stdin=StdinStream(produce()),
        max_buffered_bytes=_SMALL_BOUND,
    )
    async with handle:
        held = asyncio.ensure_future(hold(handle))
        await _wait_until_claimed(handle.stdout)
        with pytest.raises(StreamClaimedError) as raised:
            await handle.drain(stderr=_discard)
        assert raised.value.stream is EchoStream.STDOUT, (
            f"the refusal must name the conflicting stdout reader, got "
            f"{raised.value.stream!r}"
        )
        released.set()
        await asyncio.wait_for(held, _AWAIT_TIMEOUT_S)
        await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
        result = await handle.wait()
    assert result.ok, f"the child exited {result.exit_code}"


async def _wait_until_claimed(reader: ByteStreamReader) -> None:
    """Wait until *reader* is claimed by a consumer other than this drain."""
    deadline = asyncio.get_running_loop().time() + _AWAIT_TIMEOUT_S
    while reader._claim is _StreamClaim.FREE:
        assert asyncio.get_running_loop().time() < deadline, (
            "the holding consumer never claimed its reader"
        )
        await asyncio.sleep(0.01)


def test_drain_refuses_a_reader_another_drain_owns() -> None:
    """Two overlapping drains are refused, and the refusal claims nothing."""

    async def holding_drain(handle: RunningBytesCommand) -> None:
        """Hold a drain open on stdout while the test attempts another."""
        await handle.drain(stdout=_discard)

    asyncio.run(_refused_while_held(holding_drain))


def test_drain_refuses_a_manual_read_in_flight() -> None:
    """A manual read awaiting the queue refuses a concurrent drain."""

    async def holding_read(handle: RunningBytesCommand) -> None:
        """Hold a manual read awaiting the queue while the test drains."""
        # The child writes once, so the first read returns; the second parks on
        # the queue and keeps the manual claim alive. Once the test releases
        # stdin the child exits, the queue ends, and the parked read stops.
        await anext(handle.stdout)
        with contextlib.suppress(StopAsyncIteration):
            await anext(handle.stdout)

    asyncio.run(_refused_while_held(holding_read))
