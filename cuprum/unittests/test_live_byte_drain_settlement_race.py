"""Coordinated settlement race between ``wait()`` and an in-flight ``drain()``.

The race fixes both sides with observable preconditions: the child's producer
is parked on a full live queue while a consumer holds the first chunk, then
settlement begins. That forces ``TRUNCATED_BY_SETTLEMENT`` rather than letting
the test accept either closure, and proves the closure and settled result are
shared with the drain. The lifecycle model in
``test_byte_stream_claim_stateful.py`` is stepped alongside the real drain so
settlement, the pending callback, and claim release are compared directly.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum import StreamClosure
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    stop_pending as _stop_pending,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON
from cuprum.unittests.test_byte_stream_claim_stateful import _LifecycleModel

if typ.TYPE_CHECKING:
    from cuprum import ByteChunk, BytesCommandResult, RunningBytesCommand

_PAYLOAD = b"x" * (64 * 1024)
_CODE = (
    "import sys\n"
    f"sys.stdout.buffer.write(b'x' * {len(_PAYLOAD)})\n"
    "sys.stdout.buffer.flush()\n"
)


async def _wait_until_backpressured(handle: RunningBytesCommand) -> None:
    """Wait until the child's stdout producer is parked on a full queue."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _AWAIT_TIMEOUT_S
    while not handle.stdout.capacity_waiting:
        assert loop.time() < deadline, "the child never filled the stdout queue"
        await asyncio.sleep(0.01)


def _assert_model_claims(model: _LifecycleModel, handle: RunningBytesCommand) -> None:
    """Require the real claim slots to match the lifecycle model."""
    model.assert_matches_claims(handle.stdout._claim, handle.stderr._claim)


def _assert_one_pending_callback(
    model: _LifecycleModel, handle: RunningBytesCommand, calls: int
) -> None:
    """Require the pending callback to block progress, claims, and release."""
    assert calls == 1, (
        f"no second callback may begin while the first is pending, saw {calls} calls"
    )
    assert model.stdout_worker == "delivering", (
        "the pending consumer must still block its worker"
    )
    _assert_model_claims(model, handle)
    with pytest.raises(AssertionError, match="cannot be released"):
        model.release_claims()


def _assert_wait_truncated(
    handle: RunningBytesCommand, result: BytesCommandResult
) -> None:
    """Assert the settled result is shared and stdout is truncated."""
    assert handle.stdout.closure is StreamClosure.TRUNCATED_BY_SETTLEMENT, (
        "settlement while the queue is full must publish truncation, "
        f"got {handle.stdout.closure!r}"
    )
    assert result is handle.result, "wait() must expose the same settled result"
    assert result.stdout == _PAYLOAD, (
        "capture must retain every byte despite live truncation"
    )


def _finish_model_race(model: _LifecycleModel, handle: RunningBytesCommand) -> None:
    """Complete the model's race and require both claims to be free."""
    model.finish_callback("stdout")
    model.end_stream("stdout")
    model.release_claims()
    assert model.releases == 1, "claims release exactly once"
    _assert_model_claims(model, handle)
    assert handle.stdout._claim is _StreamClaim.FREE, (
        "stdout's claim must be released after the raced drain"
    )
    assert handle.stderr._claim is _StreamClaim.FREE, (
        "stderr's claim must be released after the raced drain"
    )


def test_settlement_race_publishes_truncation_and_shares_the_result() -> None:
    """A wait started mid-drain truncates deterministically and shares its result."""
    model = _LifecycleModel()

    async def scenario() -> None:
        """Race settlement against a drain blocked on its consumer."""
        released = asyncio.Event()
        entered = asyncio.Event()
        seen = bytearray()
        calls = 0

        async def blocking(chunk: ByteChunk) -> None:
            """Hold the first chunk so the queue fills and the producer parks."""
            nonlocal calls
            calls += 1
            seen.extend(chunk.data)
            entered.set()
            await released.wait()

        handle = await _PYTHON("-c", _CODE).start_bytes(max_buffered_bytes=512)
        running: asyncio.Future[typ.Any] | None = None
        async with handle:
            try:
                running = asyncio.ensure_future(handle.drain(stdout=blocking))
                await asyncio.wait_for(entered.wait(), _AWAIT_TIMEOUT_S)
                await _wait_until_backpressured(handle)
                model.start_drain()
                model.deliver("stdout")
                with pytest.raises(AssertionError, match="cannot deliver"):
                    model.deliver("stdout")
                _assert_one_pending_callback(model, handle, calls)
                model.begin_settlement()
                result = await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
                _assert_wait_truncated(handle, result)
                assert model.settlement_started, "the model must record settlement"
                _assert_one_pending_callback(model, handle, calls)
                model.end_stream("stderr")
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
                _finish_model_race(model, handle)
            finally:
                released.set()
                await _stop_pending(running)

    asyncio.run(scenario())
