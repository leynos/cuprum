"""Reader-level contracts for live byte streams.

The queue tests prove that bytes are neither lost nor over-retained. These
tests prove what a *caller* sees: per-stream sequence numbers, an EOF that is
observable independently of iteration, a close that stops only one stream, and
the chained ``LiveStreamError`` a failed stream raises from both iteration and
``wait_eof``.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum._byte_stream.byte_queue import _ByteQueue
from cuprum._byte_stream.reader import ByteStreamReader
from cuprum._process_handle_errors import LiveStreamError
from cuprum.byte_streams import ByteChunk, StreamClosure
from cuprum.echo_events import EchoStream


def _reader(capacity: int = 64) -> tuple[ByteStreamReader, _ByteQueue]:
    """Return a stdout reader and the queue behind it."""
    queue = _ByteQueue(capacity)
    return ByteStreamReader(EchoStream.STDOUT, queue), queue


def test_iteration_reports_stream_name_and_sequence() -> None:
    """Every chunk names its stream and carries a zero-based sequence."""

    async def scenario() -> None:
        """Publish two chunks and iterate them."""
        reader, queue = _reader()
        await queue.put(b"one")
        await queue.put(b"two")
        queue.note_eof()
        queue.complete()
        chunks = [chunk async for chunk in reader]
        assert [chunk.data for chunk in chunks] == [b"one", b"two"], (
            f"iteration changed the payloads: {chunks!r}"
        )
        assert [chunk.sequence for chunk in chunks] == [0, 1], (
            f"sequence numbers must be per-stream and ordered, got {chunks!r}"
        )
        assert all(chunk.stream is EchoStream.STDOUT for chunk in chunks), (
            "every chunk must name the reader's stream"
        )

    asyncio.run(scenario())


def test_eof_is_observable_before_queued_items_are_consumed() -> None:
    """``wait_eof`` reports the producer's end while items remain queued."""

    async def scenario() -> None:
        """Publish a chunk and EOF, then observe EOF before iterating."""
        reader, queue = _reader()
        await queue.put(b"queued")
        queue.note_eof()
        queue.complete()
        ending = await reader.wait_eof()
        assert ending is StreamClosure.EOF, f"expected EOF, got {ending!r}"
        assert reader.at_eof, "at_eof must follow the published EOF"
        assert reader.buffered_bytes == len(b"queued"), (
            "observing EOF must not consume queued bytes"
        )
        chunks = [chunk async for chunk in reader]
        assert [chunk.data for chunk in chunks] == [b"queued"], (
            "the queued item must still be delivered after EOF"
        )

    asyncio.run(scenario())


def test_aclose_stops_iteration_and_reports_reader_closed() -> None:
    """Closing one reader is idempotent and leaves the other stream live."""

    async def scenario() -> None:
        """Close stdout while stderr still holds bytes."""
        stdout, stdout_queue = _reader()
        stderr = ByteStreamReader(EchoStream.STDERR, _ByteQueue(64))
        await stdout_queue.put(b"dropped")
        await stdout.aclose()
        await stdout.aclose()
        assert stdout.closure is StreamClosure.READER_CLOSED, (
            f"a closed reader must report READER_CLOSED, got {stdout.closure!r}"
        )
        assert stdout_queue.buffered_bytes == 0, "a closed reader must release bytes"
        assert [chunk async for chunk in stdout] == [], (
            "a closed reader must yield nothing"
        )
        assert stderr.closure is None, "closing one reader must not touch the other"

    asyncio.run(scenario())


def test_truncation_at_settlement_drains_queued_items_first() -> None:
    """A truncated stream still delivers what it had already queued."""

    async def scenario() -> None:
        """Begin settlement with one queued item, then finalize."""
        reader, queue = _reader()
        await queue.put(b"kept")
        queue.begin_settlement()
        queue.finalize_settlement()
        chunks = [chunk async for chunk in reader]
        assert [chunk.data for chunk in chunks] == [b"kept"], (
            "truncation must drain the queued chunk before iteration stops"
        )
        assert reader.closure is StreamClosure.TRUNCATED_BY_SETTLEMENT, (
            f"expected truncation, got {reader.closure!r}"
        )

    asyncio.run(scenario())


def test_failed_stream_raises_a_chained_error_from_iteration() -> None:
    """A drain failure reaches the consumer with its cause attached."""

    async def scenario() -> None:
        """Fail a stream that still holds an item."""
        reader, queue = _reader()
        await queue.put(b"pending")
        cause = RuntimeError("drain broke")
        queue.fail(cause)
        with pytest.raises(LiveStreamError) as raised:
            await anext(reader)
        assert raised.value.stream is EchoStream.STDOUT, (
            "the error must name the failed stream"
        )
        assert raised.value.closure is StreamClosure.FAILED, (
            "the error must report FAILED"
        )
        assert raised.value.__cause__ is cause, (
            "the original failure must be chained as the cause"
        )

    asyncio.run(scenario())


def test_failed_stream_raises_from_wait_eof() -> None:
    """``wait_eof`` raises the same chained error as iteration."""

    async def scenario() -> None:
        """Wait on a stream that fails before any item is queued."""
        reader, queue = _reader()
        cause = OSError("pipe broke")
        queue.fail(cause)
        with pytest.raises(LiveStreamError) as raised:
            await reader.wait_eof()
        assert raised.value.__cause__ is cause, (
            "the waiting caller must see the original cause"
        )

    asyncio.run(scenario())


def test_byte_chunk_rejects_values_the_contract_cannot_represent() -> None:
    """A chunk's payload is bytes and its sequence is non-negative."""
    with pytest.raises(TypeError, match="bytes"):
        ByteChunk(EchoStream.STDOUT, typ.cast("bytes", "text"), 0)
    with pytest.raises(ValueError, match="non-negative"):
        ByteChunk(EchoStream.STDOUT, b"data", -1)


def test_close_after_eof_keeps_the_clean_terminal_state() -> None:
    """Closing a reader that already reached EOF does not rewrite history.

    The published ``EOF`` survives, but the queue is still released: a close
    discards anything still queued, whichever state the reader reports. That
    is the distinction the class docstring draws between the states that drain
    and the close that does not.
    """

    async def scenario() -> None:
        """Reach EOF with a queued chunk, then close."""
        reader, queue = _reader()
        await queue.put(b"unread")
        queue.note_eof()
        queue.complete()
        await reader.wait_eof()
        await reader.aclose()
        assert reader.closure is StreamClosure.EOF, (
            f"EOF must survive a later close, got {reader.closure!r}"
        )
        assert queue.buffered_bytes == 0, (
            "a close must discard the queued chunk even after EOF"
        )
        assert [chunk async for chunk in reader] == [], (
            "a reader closed after EOF must yield nothing further"
        )

    asyncio.run(scenario())


def test_failed_iteration_keeps_raising_on_a_later_attempt() -> None:
    """A failed reader never reports ordinary exhaustion on a second pass."""

    async def scenario() -> None:
        """Fail a reader, consume the error, then attempt iteration again."""
        reader, queue = _reader()
        cause = RuntimeError("drain broke")
        queue.fail(cause)
        with pytest.raises(LiveStreamError):
            await anext(reader)
        with pytest.raises(LiveStreamError) as raised:
            await anext(reader)
        assert raised.value.__cause__ is cause, (
            "the repeated attempt must still carry the original cause"
        )

    asyncio.run(scenario())


def test_closing_a_failed_reader_stops_iteration_but_wait_eof_still_raises() -> None:
    """A close after ``FAILED`` keeps the closure yet ends iteration normally.

    ``__anext__`` checks the reader's own closed flag before it consults the
    terminal state, so iteration calls started after closing a failed reader
    report ordinary exhaustion while ``wait_eof()`` keeps raising the chained
    failure. A call that was already waiting for a chunk when the failure was
    published is the exception, and is pinned separately below.
    """

    async def scenario() -> None:
        """Fail a reader, close it, then inspect both exit paths."""
        reader, queue = _reader()
        cause = RuntimeError("drain broke")
        queue.fail(cause)
        await reader.aclose()
        assert reader.closure is StreamClosure.FAILED, (
            f"a later close must keep FAILED, got {reader.closure!r}"
        )
        assert [chunk async for chunk in reader] == [], (
            "iteration after a close must stop normally, not raise"
        )
        with pytest.raises(LiveStreamError) as raised:
            await reader.wait_eof()
        assert raised.value.__cause__ is cause, (
            "the wait must still chain the original failure"
        )

    asyncio.run(scenario())


def test_a_call_waiting_when_a_failed_reader_is_closed_still_raises() -> None:
    """Closing after ``FAILED`` does not silence a chunk fetch already parked.

    A call in ``queue.get()`` resumes after ``queue.fail()`` publishes
    ``FAILED`` and wakes the waiter, and the terminal ``FAILED`` is what it
    observes: it raises the chained failure rather than ordinary exhaustion.
    A later ``close_reader()`` returns early on the existing terminal state
    without waking anyone. Only a call whose ``__anext__`` starts after the
    close sees the reader's closed flag first.
    """

    async def scenario() -> None:
        """Park an ``anext`` call, fail and close the reader, then await it."""
        reader, queue = _reader()
        cause = RuntimeError("drain broke")
        waiting = asyncio.create_task(anext(reader))
        await asyncio.sleep(0)
        assert not waiting.done(), "the fetch must be parked before the failure"
        queue.fail(cause)
        await reader.aclose()
        assert reader.closure is StreamClosure.FAILED, (
            f"the close must keep FAILED, got {reader.closure!r}"
        )
        with pytest.raises(LiveStreamError) as raised:
            await waiting
        assert raised.value.__cause__ is cause, (
            "a parked fetch must still chain the original failure"
        )
        assert await anext(reader, None) is None, (
            "a later fetch starts after the close and must stop normally"
        )

    asyncio.run(scenario())


def test_a_drain_failure_after_a_close_does_not_change_the_reader() -> None:
    """A closed reader ends normally even if its drain later fails."""

    async def scenario() -> None:
        """Close the reader, then fail the queue behind it."""
        reader, queue = _reader()
        await reader.aclose()
        queue.fail(RuntimeError("late drain failure"))
        assert reader.closure is StreamClosure.READER_CLOSED, (
            f"the close must remain final, got {reader.closure!r}"
        )
        assert [chunk async for chunk in reader] == [], (
            "a closed reader must not turn a later drain failure into output"
        )

    asyncio.run(scenario())


def test_a_drain_failure_after_eof_still_delivers_the_queued_tail() -> None:
    """A reader told a clean end keeps that end and the bytes it is owed."""

    async def scenario() -> None:
        """Reach EOF with a queued item, then fail the queue."""
        reader, queue = _reader()
        await queue.put(b"tail")
        queue.note_eof()
        queue.complete()
        queue.fail(RuntimeError("late finalization failure"))
        assert reader.at_eof, "the published EOF must remain final"
        chunks = [chunk async for chunk in reader]
        assert [chunk.data for chunk in chunks] == [b"tail"], (
            "a late failure must not discard the queued tail"
        )

    asyncio.run(scenario())


def test_wait_eof_waits_for_the_drain_task_to_complete() -> None:
    """A reader observes EOF only once the drain has finalized."""

    async def scenario() -> None:
        """Note EOF, check the waiter, then complete the drain."""
        reader, queue = _reader()
        waiter = asyncio.create_task(reader.wait_eof())
        await asyncio.sleep(0)
        queue.note_eof()
        await asyncio.sleep(0)
        assert not waiter.done(), "a noted end must not release the waiter"
        queue.complete()
        assert await asyncio.wait_for(waiter, 1.0) is StreamClosure.EOF, (
            "completion must publish the noted EOF"
        )

    asyncio.run(scenario())
