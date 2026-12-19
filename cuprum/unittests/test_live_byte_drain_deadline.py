"""Expiry cases for the documented outer-``asyncio.timeout`` recipe.

``drain()`` takes no clock of its own. The supported single budget is an outer
timeout around the owned context, so these tests expire that deadline while a
drain is pending and across the following ``wait()``, proving the whole
interaction is cancelled and the child is settled rather than left running.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum import ExecutionContext, StreamClosure, StreamClosures
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import start_held as _start_held
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    from cuprum import ByteChunk

#: A child that keeps its output open while the timeout expires during drain.
_SLOW_CHILD = (
    "import sys, time\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "time.sleep(30)\n"
)

#: A child whose descriptors end while its stdin keeps the process alive.
_CLOSED_OUTPUT_CHILD = (
    "import os, sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
    "null = os.open(os.devnull, os.O_WRONLY)\n"
    "os.dup2(null, 1)\n"
    "os.dup2(null, 2)\n"
    "sys.stdin.buffer.read()\n"
)


def test_outer_timeout_expires_during_a_pending_drain() -> None:
    """A deadline expiring inside ``drain`` cancels it and settles the child."""

    async def scenario() -> None:
        """Start a drain whose consumer waits, then expire the outer timeout."""
        handle = await _PYTHON("-c", _SLOW_CHILD).start_bytes(
            context=ExecutionContext(cancel_grace=0.2)
        )
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def blocking(_chunk: ByteChunk) -> None:
            """Hold the drain until its worker is cancelled."""
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def bounded_drain() -> None:
            """Run the documented outer-timeout recipe around the drain."""
            async with asyncio.timeout(0.5):
                async with handle:
                    await handle.drain(stdout=blocking)

        with pytest.raises(TimeoutError):
            await bounded_drain()
        assert entered.is_set(), "the drain must have reached its consumer"
        assert stopped.is_set(), "expiry must cancel and join the consumer worker"
        assert handle.result is not None, "the context exit must settle the child"
        assert not handle.result.ok, "the stopped child must not report success"
        assert handle.stdout._claim is _StreamClaim.FREE, (
            "expiry must release stdout's claim"
        )
        assert handle.stderr._claim is _StreamClaim.FREE, (
            "expiry must release stderr's claim"
        )

    asyncio.run(scenario())


def test_outer_timeout_covers_drain_and_subsequent_wait() -> None:
    """One outer timeout remains active across ``drain()`` and ``wait()``."""

    async def scenario() -> None:
        """Drain closed outputs, then let the same timeout expire during wait."""
        handle, release = await _start_held(
            _CLOSED_OUTPUT_CHILD,
            context=ExecutionContext(cancel_grace=0.2),
        )
        recorded: list[StreamClosures] = []

        async def bounded_interaction() -> None:
            """Drain and then wait inside one outer timeout budget."""
            async with asyncio.timeout(0.5):
                async with handle:
                    closures = await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
                    recorded.append(closures)
                    assert handle.result is None, "drain must not settle before wait"
                    await handle.wait()

        try:
            with pytest.raises(TimeoutError):
                await bounded_interaction()
            assert recorded, "the drain must have returned before the wait expired"
            assert recorded[0].stdout is StreamClosure.EOF, (
                f"stdout ended as {recorded[0].stdout!r}"
            )
            assert recorded[0].stderr is StreamClosure.EOF, (
                f"stderr ended as {recorded[0].stderr!r}"
            )
            assert handle.result is not None, "expiry must settle the held child"
            assert not handle.result.ok, "the stopped child must not report success"
        finally:
            release()

    asyncio.run(scenario())
