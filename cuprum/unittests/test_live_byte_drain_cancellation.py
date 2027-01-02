"""Cancellation, competing-control, and recovery cases for ``drain()``.

The drain helper supervises two tasks. Every exit path has to leave both tasks
stopped and both readers free, or the next caller inherits a reader nobody can
read. These cases pin each of those paths with deterministic coordination rather
than sleeps: a consumer that signals when it started, and a child held open by
its own stdin so the test decides when any stream can end.
"""

from __future__ import annotations

import asyncio
import sys
import typing as typ

import pytest

from cuprum import (
    ConsumerCancelledError,
    ExecutionContext,
    StdinStream,
    StreamClaimedError,
    StreamClosure,
)
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    HOLD_AFTER_STDOUT as _HOLD_AFTER_STDOUT,
)
from cuprum.unittests._byte_stream_drain_support import discard as _quiet
from cuprum.unittests._byte_stream_drain_support import start_held as _start_held
from cuprum.unittests._byte_stream_drain_support import (
    stop_pending as _stop_pending,
)
from cuprum.unittests._byte_stream_drain_support import (
    wait_until_claimed as _wait_until_claimed,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON
from cuprum.unittests.test_byte_stream_claim_stateful import _LifecycleModel

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk, ByteStreamReader, RunningBytesCommand

#: A child that writes one byte and then blocks on stdin until the test releases
#: it, so no stream can end on its own schedule.
_HELD_CHILD = (
    "import sys\n"
    "sys.stdout.buffer.write(b'o')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'e')\n"
    "sys.stderr.buffer.flush()\n"
    "sys.stdin.buffer.read()\n"
)


async def _held_handle() -> tuple[RunningBytesCommand, cabc.Callable[[], None]]:
    """Start the held child and return it with its release callback."""
    return await _start_held(
        _HELD_CHILD,
        context=ExecutionContext(cancel_grace=0.2),
    )


def test_repeated_cancellation_of_a_drain_leaves_both_readers_free() -> None:
    """A drain cancelled twice still stops both tasks and releases both claims."""

    async def scenario() -> None:
        """Cancel a drain repeatedly, then prove a fresh drain is accepted."""
        handle, release = await _held_handle()
        running: asyncio.Future[typ.Any] | None = None
        async with handle:
            try:
                running = asyncio.ensure_future(handle.drain(stdout=_quiet))
                await _wait_until_claimed(handle.stdout)
                running.cancel()
                await asyncio.sleep(0)
                running.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
                release()
                closures = await asyncio.wait_for(
                    handle.drain(stdout=_quiet),
                    _AWAIT_TIMEOUT_S,
                )
                assert closures.stdout is StreamClosure.EOF, (
                    f"stdout ended as {closures.stdout!r}"
                )
                await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
            finally:
                await _stop_pending(running)
                release()

    asyncio.run(scenario())


class _StubbornConsumer:
    """A consumer that defers its first cancellation until told to return."""

    def __init__(self) -> None:
        """Create the events the test coordinates on."""
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.finished = asyncio.Event()
        self._allow_return = asyncio.Event()

    async def __call__(self, _chunk: ByteChunk) -> None:
        """Catch one cancellation and wait for permission to return."""
        self.entered.set()
        try:
            try:
                await self._allow_return.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                await self._allow_return.wait()
        finally:
            self.finished.set()

    def allow_return(self) -> None:
        """Permit the pending callback to return."""
        self._allow_return.set()


def test_cancelled_drain_holds_claims_until_its_pending_consumer_returns() -> None:
    """A deferred cancellation cannot stop a worker or release claims early."""
    model = _LifecycleModel()

    async def scenario() -> None:
        """Cancel a drain while its consumer defers the cancellation."""
        handle, release = await _held_handle()
        consumer = _StubbornConsumer()
        running: asyncio.Future[typ.Any] | None = None

        async with handle:
            try:
                running = asyncio.ensure_future(handle.drain(stdout=consumer))
                await asyncio.wait_for(consumer.entered.wait(), _AWAIT_TIMEOUT_S)
                model.start_drain()
                model.deliver("stdout")
                with pytest.raises(AssertionError, match="cannot deliver"):
                    model.deliver("stdout")
                model.assert_matches_claims(handle.stdout._claim, handle.stderr._claim)
                running.cancel()
                await asyncio.wait_for(consumer.cancelled.wait(), _AWAIT_TIMEOUT_S)
                model.request_stop()
                assert model.stdout_worker == "delivering", (
                    "a pending consumer keeps its worker from stopping"
                )
                assert model.stderr_worker == "stopped", (
                    "the reading stderr worker stops on cancellation"
                )
                with pytest.raises(AssertionError, match="cannot be released"):
                    model.release_claims()
                model.assert_matches_claims(handle.stdout._claim, handle.stderr._claim)
                assert not consumer.finished.is_set(), (
                    "the drain must wait for its pending consumer"
                )
                consumer.allow_return()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
                assert consumer.finished.is_set(), (
                    "the consumer must return before the drain raises"
                )
                model.finish_callback("stdout")
                model.release_claims()
                assert model.releases == 1, "claims release exactly once"
                model.assert_matches_claims(handle.stdout._claim, handle.stderr._claim)
            finally:
                consumer.allow_return()
                await _stop_pending(running)
                release()

    asyncio.run(scenario())


async def _wait_until_backpressured(reader: ByteStreamReader) -> None:
    """Wait until *reader*'s producer is actually parked on a full queue.

    Polling ``capacity_waiting`` is the precondition the cancellation test
    depends on; a fixed sleep could cancel a drain that was merely idle.
    """
    deadline = asyncio.get_running_loop().time() + _AWAIT_TIMEOUT_S
    while not reader.capacity_waiting:
        assert asyncio.get_running_loop().time() < deadline, (
            "the producer never parked on a full queue"
        )
        await asyncio.sleep(0.01)


def test_a_drain_cancelled_while_backpressured_releases_both_claims() -> None:
    """A drain parked on a full queue is cancelled cleanly and can be restarted."""

    async def scenario() -> None:
        """Fill the queue, cancel the drain while parked, then drain again."""
        handle = await _PYTHON("-c", _HOLD_AFTER_STDOUT).start_bytes(
            max_buffered_bytes=512
        )
        # A blocking consumer is what keeps the queue full: with none, the
        # drain would discard chunks and the producer would never stay parked.
        held = asyncio.Event()
        entered = asyncio.Event()

        async def blocking(_chunk: ByteChunk) -> None:
            """Hold the drain on the first chunk, leaving the queue to fill."""
            entered.set()
            await held.wait()

        async with handle:
            running = asyncio.ensure_future(handle.drain(stdout=blocking))
            await asyncio.wait_for(entered.wait(), _AWAIT_TIMEOUT_S)
            await _wait_until_backpressured(handle.stdout)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
            # The live queue caps retention at the bound regardless of the
            # payload.
            assert handle.stdout.buffered_bytes <= 512, (
                "the queue must never exceed its bound across a cancellation"
            )
            held.set()
            await asyncio.wait_for(
                handle.drain(stdout=_quiet, stderr=_quiet),
                _AWAIT_TIMEOUT_S,
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_concurrent_wait_truncates_an_in_flight_drain_without_error() -> None:
    """A ``wait()`` started first settles the run, and the drain reports it."""

    async def scenario() -> None:
        """Race a wait against a drain on a child that keeps writing."""
        handle = await _PYTHON("-c", _HOLD_AFTER_STDOUT).start_bytes(
            max_buffered_bytes=512
        )
        waiting = asyncio.ensure_future(handle.wait())
        await asyncio.sleep(0)
        closures = await asyncio.wait_for(
            handle.drain(stdout=_quiet, stderr=_quiet),
            _AWAIT_TIMEOUT_S,
        )
        result = await asyncio.wait_for(waiting, _AWAIT_TIMEOUT_S)
        assert result.ok, f"the child exited {result.exit_code}"
        assert closures.stdout in {
            StreamClosure.EOF,
            StreamClosure.TRUNCATED_BY_SETTLEMENT,
        }, f"a raced drain must report a real closure, got {closures.stdout!r}"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("signal_method", "expected_exit_codes"),
    [
        pytest.param(
            "terminate",
            frozenset({1} if sys.platform == "win32" else {-15, -9}),
            id="terminate",
        ),
        pytest.param(
            "kill",
            frozenset({1} if sys.platform == "win32" else {-9}),
            id="kill",
        ),
    ],
)
def test_a_stop_request_during_a_drain_settles_and_reports_closures(
    signal_method: typ.Literal["terminate", "kill"],
    expected_exit_codes: frozenset[int],
) -> None:
    """``terminate()`` or ``kill()`` may interrupt a drain, which reports closures."""

    async def scenario() -> None:
        """Start a drain on a held child, then send the requested stop."""
        handle, release = await _held_handle()
        running: asyncio.Future[typ.Any] | None = None
        async with handle:
            try:
                running = asyncio.ensure_future(handle.drain(stdout=_quiet))
                await _wait_until_claimed(handle.stdout)
                stop = handle.terminate if signal_method == "terminate" else handle.kill
                result = await asyncio.wait_for(stop(), _AWAIT_TIMEOUT_S)
                closures = await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
                assert result.exit_code in expected_exit_codes, result.exit_code
                assert closures.stdout in {
                    StreamClosure.EOF,
                    StreamClosure.TRUNCATED_BY_SETTLEMENT,
                }, (
                    f"a {signal_method} drain must report a real closure, got "
                    f"{closures.stdout!r}"
                )
            finally:
                await _stop_pending(running)
                release()

    asyncio.run(scenario())


def test_a_caught_consumer_failure_can_be_recovered_by_draining_again() -> None:
    """After a caught failure the caller may drain the remainder and settle."""

    async def scenario() -> tuple[bytes, bytes]:
        """Fail the first attempt, then release the child and drain the rest."""
        released = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Hold the child after its first bytes until the test releases it."""
            await released.wait()
            for _ in ():
                yield b""

        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'one-')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
            "sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(b'two')\n"
            "sys.stdout.buffer.flush()\n"
        )
        seen = bytearray()

        async def fail_once(chunk: ByteChunk) -> None:
            """Fail after the first chunk, leaving the rest unread."""
            await asyncio.sleep(0)
            seen.extend(chunk.data)
            message = "stop here"
            raise ValueError(message)

        handle = await _PYTHON("-c", code).start_bytes(
            stdin=StdinStream(produce()),
            max_buffered_bytes=512,
        )
        async with handle:
            try:
                with pytest.raises(ValueError, match="stop here"):
                    await asyncio.wait_for(
                        handle.drain(stdout=fail_once),
                        _AWAIT_TIMEOUT_S,
                    )
                released.set()
                rest = bytearray()

                async def take(chunk: ByteChunk) -> None:
                    """Record the remaining stdout bytes."""
                    await asyncio.sleep(0)
                    rest.extend(chunk.data)

                closures = await asyncio.wait_for(
                    handle.drain(stdout=take, stderr=_quiet),
                    _AWAIT_TIMEOUT_S,
                )
                result = await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
            finally:
                released.set()
        assert result.ok, f"the child exited {result.exit_code}"
        assert closures.both_ended_cleanly(), (
            "a recovered drain must reach a clean end on both streams"
        )
        return bytes(seen), bytes(rest)

    seen, rest = asyncio.run(scenario())
    assert rest, "the recovery must deliver the unread remainder, not an empty tail"
    assert seen == b"one-", f"the failed drain must have seen the prefix, saw {seen!r}"
    assert seen + rest == b"one-two", (
        f"no byte may be replayed or lost across the recovery, saw "
        f"{seen!r} then {rest!r}"
    )


def test_a_self_cancelled_stderr_consumer_names_stderr() -> None:
    """The stream named in the error is the one whose consumer cancelled."""

    async def scenario() -> None:
        """Cancel the stderr consumer while stdout continues."""

        async def cancelling(_chunk: ByteChunk) -> None:
            """End the consumer with its own cancellation."""
            await asyncio.sleep(0)
            raise asyncio.CancelledError

        code = "import sys\nsys.stderr.buffer.write(b'e')\nsys.stderr.buffer.flush()\n"
        async with await _PYTHON("-c", code).start_bytes() as handle:
            with pytest.raises(ConsumerCancelledError) as raised:
                await asyncio.wait_for(
                    handle.drain(stderr=cancelling),
                    _AWAIT_TIMEOUT_S,
                )
            assert raised.value.stream == "stderr", (
                f"the error must name stderr, got {raised.value.stream!r}"
            )
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)

    asyncio.run(scenario())


def test_two_simultaneous_drains_contend_and_exactly_one_is_refused() -> None:
    """Overlapping drains cannot share a reader: one wins, one is refused at once."""

    async def scenario() -> None:
        """Start one drain, then attempt a second while the first is in flight."""
        handle, release = await _held_handle()
        first: asyncio.Future[typ.Any] | None = None
        async with handle:
            try:
                first = asyncio.ensure_future(handle.drain(stdout=_quiet))
                # Let the first drain claim both readers before the second is made.
                await _wait_until_claimed(handle.stdout)
                with pytest.raises(StreamClaimedError):
                    await asyncio.wait_for(
                        handle.drain(stderr=_quiet),
                        _AWAIT_TIMEOUT_S,
                    )
                release()
                closures = await asyncio.wait_for(first, _AWAIT_TIMEOUT_S)
                assert closures.both_ended_cleanly(), (
                    f"the winning drain must finish cleanly, got {closures!r}"
                )
                await asyncio.wait_for(
                    handle.wait(timeout=_AWAIT_TIMEOUT_S),
                    _AWAIT_TIMEOUT_S,
                )
            finally:
                await _stop_pending(first)
                release()

    asyncio.run(scenario())
