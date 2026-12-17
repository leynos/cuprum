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
    Program,
    ProgramCatalogue,
    StdinStream,
    StreamClaimedError,
    StreamClosure,
    sh,
)
from cuprum.unittests._byte_stream_drain_support import (
    wait_until_claimed as _wait_until_claimed,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk, ByteStreamReader

_CATALOGUE = ProgramCatalogue.from_programs(sys.executable, name="drain-cancel")
_PYTHON = sh.make(Program(sys.executable), catalogue=_CATALOGUE)

_AWAIT_TIMEOUT_S = 30.0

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


async def _held_handle() -> tuple[typ.Any, asyncio.Event, cabc.Callable[[], None]]:
    """Start the held child and return it with its release event and callback."""
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Wait for the test to release the child, then close its stdin."""
        await released.wait()
        # An async generator that yields nothing once released: the loop below
        # is unreachable, and exists only to give the producer its generator
        # shape so ``StdinStream`` can close the child's stdin.
        for _ in ():
            yield b""

    handle = await _PYTHON("-c", _HELD_CHILD).start_bytes(
        stdin=StdinStream(produce()),
        context=ExecutionContext(cancel_grace=0.2),
    )

    def release() -> None:
        """Let the producer finish, which closes the child's stdin."""
        released.set()

    return handle, released, release


async def _quiet(_chunk: ByteChunk) -> None:
    """Consume a chunk without retaining it."""


def test_repeated_cancellation_of_a_drain_leaves_both_readers_free() -> None:
    """A drain cancelled twice still stops both tasks and releases both claims."""

    async def scenario() -> None:
        """Cancel a drain repeatedly, then prove a fresh drain is accepted."""
        handle, _event, release = await _held_handle()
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
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'o' * 262144)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        handle = await _PYTHON("-c", code).start_bytes(max_buffered_bytes=512)
        # A blocking consumer is what keeps the queue full: with none, the
        # drain would discard chunks and the producer would never stay parked.
        held = asyncio.Event()

        async def blocking(_chunk: ByteChunk) -> None:
            """Hold the drain on the first chunk, leaving the queue to fill."""
            await held.wait()

        async with handle:
            running = asyncio.ensure_future(handle.drain(stdout=blocking))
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
        code = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'x' * 262144)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(1.0)\n"
        )
        handle = await _PYTHON("-c", code).start_bytes(max_buffered_bytes=512)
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


def test_terminate_during_a_drain_settles_and_reports_closures() -> None:
    """``terminate()`` may interrupt a drain; the drain still reports closures."""

    async def scenario() -> None:
        """Start a drain on a held child, then terminate it."""
        handle, _event, release = await _held_handle()
        try:
            running = asyncio.ensure_future(handle.drain(stdout=_quiet))
            await _wait_until_claimed(handle.stdout)
            result = await asyncio.wait_for(handle.terminate(), _AWAIT_TIMEOUT_S)
            closures = await asyncio.wait_for(running, _AWAIT_TIMEOUT_S)
            expected = {1} if sys.platform == "win32" else {-15, -9}
            assert result.exit_code in expected, result.exit_code
            assert closures.stdout in {
                StreamClosure.EOF,
                StreamClosure.TRUNCATED_BY_SETTLEMENT,
            }, f"a terminated drain must report a real closure, got {closures.stdout!r}"
        finally:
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
        handle, _event, release = await _held_handle()
        try:
            first = asyncio.ensure_future(handle.drain(stdout=_quiet))
            # Let the first drain claim both readers before the second is made.
            await _wait_until_claimed(handle.stdout)
            with pytest.raises(StreamClaimedError):
                await handle.drain(stderr=_quiet)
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
            release()

    asyncio.run(scenario())
