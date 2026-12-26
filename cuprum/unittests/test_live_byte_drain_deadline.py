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
from tests.helpers.live_byte_drain_scenarios import (
    CLOSED_OUTPUT_CHILD as _CLOSED_OUTPUT_CHILD,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk

#: A child that keeps its output open while the timeout expires during drain.
_SLOW_CHILD = (
    "import sys, time\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "time.sleep(30)\n"
)


async def _with_watchdog(operation: cabc.Awaitable[None]) -> None:
    """Bound readiness as well as the deadline and owned cleanup under test."""
    await asyncio.wait_for(operation, _AWAIT_TIMEOUT_S)


def test_outer_timeout_expires_during_a_pending_drain() -> None:
    """A deadline expiring inside ``drain`` cancels it and settles the child."""

    async def scenario() -> None:
        """Start a drain whose consumer waits, then expire the outer timeout."""
        handle = await _PYTHON("-c", _SLOW_CHILD).start_bytes(
            context=ExecutionContext(cancel_grace=0.2)
        )
        deadline = asyncio.timeout(None)
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def blocking(_chunk: ByteChunk) -> None:
            """Hold the drain until its worker is cancelled."""
            entered.set()
            deadline.reschedule(asyncio.get_running_loop().time() + 0.5)
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def bounded_drain() -> None:
            """Run the documented outer-timeout recipe around the drain."""
            async with deadline, handle:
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

    asyncio.run(_with_watchdog(scenario()))


def test_outer_timeout_covers_drain_and_subsequent_wait() -> None:
    """Expiry after a successful drain cancels the pending wait."""

    async def scenario() -> None:
        """Drain closed outputs, then let the same timeout expire during wait."""
        handle, release = await _start_held(
            _CLOSED_OUTPUT_CHILD,
            context=ExecutionContext(cancel_grace=0.2),
        )
        recorded: list[StreamClosures] = []
        deadline = asyncio.timeout(None)

        async def bounded_interaction() -> None:
            """Arm the short deadline once both outputs have ended."""
            async with deadline, handle:
                closures = await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
                deadline.reschedule(asyncio.get_running_loop().time() + 0.5)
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

    asyncio.run(_with_watchdog(scenario()))


_BUDGET_S = 3.0
_DRAIN_HOLD_S = 1.5


def test_one_outer_timeout_budget_is_shared_by_drain_and_wait() -> None:
    """Drain consumes part of the outer budget; wait expires at the same deadline."""

    async def scenario() -> None:
        """Spend part of one timeout in drain, then let wait hit the deadline."""
        loop = asyncio.get_running_loop()
        handle, release = await _start_held(
            _CLOSED_OUTPUT_CHILD,
            context=ExecutionContext(cancel_grace=0.2),
        )
        recorded: list[StreamClosures] = []
        drain_returned = 0.0
        started = 0.0
        deadline = asyncio.timeout(None)

        async def hold_first_chunk(_chunk: ByteChunk) -> None:
            """Hold the drain for a substantial part of the outer budget."""
            nonlocal started
            if deadline.when() is not None:
                return
            started = loop.time()
            deadline.reschedule(started + _BUDGET_S)
            await asyncio.sleep(_DRAIN_HOLD_S)

        async def bounded_interaction() -> None:
            """Arm the short deadline once both outputs have ended."""
            nonlocal drain_returned
            async with deadline, handle:
                closures = await handle.drain(stdout=hold_first_chunk)
                recorded.append(closures)
                drain_returned = loop.time()
                assert handle.result is None, "drain must not settle before wait"
                await handle.wait()

        try:
            with pytest.raises(TimeoutError):
                await bounded_interaction()
            finished = loop.time()
            assert recorded, "the drain must complete before wait spends the rest"
            assert recorded[0].both_ended_cleanly(), (
                f"both streams must end cleanly, got {recorded[0]!r}"
            )
            assert drain_returned - started >= _DRAIN_HOLD_S * 0.8, (
                "drain must spend a substantial part of the budget, spent "
                f"{drain_returned - started:.2f}s"
            )
            assert drain_returned - started < _BUDGET_S, (
                f"drain must finish inside the budget, spent "
                f"{drain_returned - started:.2f}s"
            )
            assert finished - started < _BUDGET_S + 0.7, (
                "wait must expire at the original outer deadline; a restarted "
                f"{_BUDGET_S:.1f}s budget would finish near "
                f"{drain_returned - started + _BUDGET_S:.1f}s, "
                f"saw {finished - started:.2f}s"
            )
            assert handle.result is not None, "expiry must settle the held child"
            assert not handle.result.ok, "the stopped child must not report success"
        finally:
            release()

    asyncio.run(_with_watchdog(scenario()))
