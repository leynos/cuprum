"""Concurrent live consumption of both byte streams of one running child.

A caller who reads ``handle.stdout`` to end-of-stream and then reads
``handle.stderr`` can deadlock a child that filled stderr first: the child is
blocked writing a stream nobody is reading, so stdout never reaches its end and
the first loop never returns. The same hazard exists in mirror image. This
module is the library's answer, so an adopter does not have to rediscover the
ordering.

The rule the helper enforces is narrow and deliberate. It consumes both
*existing* readers concurrently and returns their actual terminal closures. It
does not read a pipe, buffer a payload, accumulate anything for the caller,
close stdin, signal the child, or start settlement. Settlement releases the
live queues under ADR-032 and can therefore truncate live delivery, so the
helper must never race the caller's own ``wait()``. The child's exit and both
stream ends remain three distinct events.

Failure handling is the part that needs care. ``asyncio.TaskGroup`` is not used
because it does not cancel siblings when a child raises
``asyncio.CancelledError`` (measured on CPython 3.15.2: the group never exits),
and ``asyncio.wait(return_when=FIRST_EXCEPTION)`` ignores cancelled futures.
A consumer that raises or cancels itself must not leave its sibling parked on a
queue, so the supervisor here cancels the sibling explicitly, joins both tasks
under a shield, and only then releases the claims and reports.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._byte_stream.claim import _claim_for_drain, _release_drain_claims
from cuprum._byte_stream.supervisor import (
    _contained,
    _Supervisor,
)
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_consumer_errors import ConsumerCancelledError
from cuprum.byte_streams import StreamClosure, StreamClosures

if typ.TYPE_CHECKING:
    from cuprum._byte_stream.reader import ByteStreamReader
    from cuprum._byte_stream.wiring import _ByteStreams
    from cuprum.byte_streams import ByteChunk, ByteConsumer
    from cuprum.echo_events import EchoStream

__all__ = ["drain_streams"]


async def drain_streams(
    streams: _ByteStreams,
    *,
    stdout: ByteConsumer | None = None,
    stderr: ByteConsumer | None = None,
) -> StreamClosures:
    """Consume both live readers concurrently and report their closures.

    Parameters
    ----------
    streams : _ByteStreams
        The bundle a ``RunningBytesCommand`` owns. Its two readers are the
        readers consumed; nothing else is touched.
    stdout : ByteConsumer | None, default=None
        An asynchronous callback awaited once per stdout chunk, in order. When
        omitted, stdout chunks are consumed and discarded.
    stderr : ByteConsumer | None, default=None
        The stderr counterpart of *stdout*.

    Returns
    -------
    StreamClosures
        Each stream's actual terminal closure, once both readers have stopped
        and every invoked callback has completed.

    Raises
    ------
    StreamClaimedError
        If either reader is already owned by another consumer. Raised before
        any chunk is delivered, and neither reader is claimed on refusal.
    LiveStreamError
        If either reader's drain failed. The original failure is chained as
        ``__cause__``.
    ConsumerCancelledError
        If a consumer ended cancelled while the caller was not cancelled. The
        consumer's own ``CancelledError`` is chained as ``__cause__``.
    BaseException
        Whatever a consumer raised, unchanged, with its own cause intact.
        Cancellation of the calling task propagates as ``asyncio.CancelledError``
        once both helper tasks have stopped.
    """  # ruff: ignore[docstring-extraneous-exception] - each listed failure propagates from a reader or a consumer
    readers = (streams.stdout, streams.stderr)
    _claim_for_drain(readers)
    try:
        await _run_consumers(streams, stdout=stdout, stderr=stderr)
    finally:
        # Released only after the supervisor has joined both tasks, so a
        # consumer cannot observe a free reader while its sibling still reads.
        _release_drain_claims(readers)
    return StreamClosures(
        stdout=_published_closure(streams.stdout),
        stderr=_published_closure(streams.stderr),
    )


async def _run_consumers(
    streams: _ByteStreams,
    *,
    stdout: ByteConsumer | None,
    stderr: ByteConsumer | None,
) -> None:
    """Drive both readers under one supervisor and raise what ended them.

    A task factory can raise while scheduling, so the workers are registered as
    each one starts: a failure to start the second must cancel and join the
    first before the claims are released, or a retry would compete with a live
    worker for chunks.
    """
    supervisor = _Supervisor()
    try:
        for reader, consumer in (
            (streams.stdout, stdout),
            (streams.stderr, stderr),
        ):
            supervisor.register(reader.stream, _consume(reader, consumer))
    except BaseException:
        await _join_workers(supervisor.tasks)
        raise
    try:
        # The wait is shielded so a caller cancellation reaches the finally
        # block immediately, where the workers are joined, rather than being
        # delivered to the unfinished children here and interrupting whatever
        # asynchronous cleanup a consumer is running.
        await asyncio.shield(asyncio.gather(*supervisor.tasks, return_exceptions=True))
    finally:
        # A caller cancellation reaches this block before the tasks it
        # interrupted have stopped. Joining them under a shield keeps a second
        # cancellation from abandoning a consumer mid-read.
        await _join_workers(supervisor.tasks)
    failure = supervisor.failure()
    if failure is not None:
        raise failure


async def _join_workers(tasks: list[asyncio.Task[None]]) -> None:
    """Cancel every worker that has not been asked to stop, then join them.

    Cancelling an already-cancelling task delivers a second request, which can
    interrupt an asynchronous cleanup the consumer is running. A worker with a
    pending cancellation is therefore left alone and only joined.
    """
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    if tasks:
        # No deadline bounds this join by contract: the issue forbids a second
        # stop mechanism, and a worker that outlives its stop request belongs
        # to a non-cooperative consumer. Releasing the claims before it stopped
        # would let another consumer race a still-running reader.
        await _shielded_cleanup(asyncio.gather(*tasks, return_exceptions=True))


async def _consume(
    reader: ByteStreamReader,
    consumer: ByteConsumer | None,
) -> None:
    """Read one stream to its end, awaiting *consumer* before the next chunk.

    The reader's claim is already held by the drain for its whole run, so this
    calls the claim-free read rather than ``__anext__``: re-entering the public
    iterator would ask for a manual claim and be refused by this very drain.

    Iteration itself ends normally for ``EOF``, ``READER_CLOSED``, and
    ``TRUNCATED_BY_SETTLEMENT``; only a ``FAILED`` reader raises, and that
    error is left to propagate with the reader's cause intact.

    A consumer that raises :class:`asyncio.CancelledError` must not be mistaken
    for the caller's cancellation. It is caught here, while the error is still
    in hand, and re-raised as :class:`ConsumerCancelledError` with the original
    cancellation chained as ``__cause__``. A cancellation actually delivered to
    this task — from the caller, or from the sibling that failed — leaves a
    pending cancellation request on it, which is what tells the two apart; that
    one is re-raised unchanged.

    Raises
    ------
    ConsumerCancelledError
        When the consumer raised ``CancelledError`` on its own.
    CancelledError
        When this task was itself cancelled; re-raised unchanged.
    _EscapedError
        When a consumer raised ``SystemExit`` or ``KeyboardInterrupt``, which
        would otherwise leave the event loop instead of reaching the supervisor.
    BaseException
        Whatever the consumer raised, or the reader's ``LiveStreamError``.
    """  # ruff: ignore[docstring-extraneous-exception] - the reader and the consumer raise
    while True:
        try:
            chunk = await reader._read_chunk()
        except StopAsyncIteration:
            return
        if consumer is not None:
            async with _contained(reader.stream):
                await _deliver(consumer, chunk, reader.stream)
        if _task_cancellation_requested():
            # The consumer may have swallowed a cancellation delivered to this
            # task. Reading again would keep the worker alive against the
            # drain's own stop request, and the join would then wait on a
            # child that never closes.
            raise asyncio.CancelledError
        # Release the delivered chunk before awaiting the next read, so the
        # worker retains no payload between callbacks.
        del chunk


async def _deliver(
    consumer: ByteConsumer,
    chunk: ByteChunk,
    stream: EchoStream,
) -> None:
    """Await one consumer call, translating a self-cancellation.

    A consumer's own ``CancelledError`` is reported as
    :class:`ConsumerCancelledError`; a cancellation delivered to this task —
    from the caller or from the sibling that failed — is re-raised unchanged.

    Raises
    ------
    ConsumerCancelledError
        When the consumer raised ``CancelledError`` on its own.
    CancelledError
        When this task was itself cancelled.
    """
    try:
        await consumer(chunk)
    except asyncio.CancelledError as cancelled:
        if _task_cancellation_requested():
            raise
        raise ConsumerCancelledError(stream.value) from cancelled


def _task_cancellation_requested() -> bool:
    """Report whether this task was itself asked to cancel.

    ``asyncio.Task.cancelling()`` counts the cancellation requests delivered to
    a task. It is non-zero when the caller cancelled the drain, or when the
    supervisor cancelled this task because its sibling failed, and zero when the
    consumer raised :class:`asyncio.CancelledError` of its own accord.

    Returns
    -------
    bool
        ``True`` when this task is being cancelled by something else.
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _published_closure(reader: ByteStreamReader) -> StreamClosure:
    """Return *reader*'s published closure, refusing to invent one.

    Iteration stops only once the queue published a terminal state, so a reader
    that reached this point normally always has one. Raising rather than
    defaulting to ``EOF`` is deliberate: a clean end is a promise about every
    byte, and a missing closure means the promise was never made.

    Returns
    -------
    StreamClosure
        The closure the reader published.

    Raises
    ------
    RuntimeError
        If the reader has no published closure, which would be an internal
        contradiction rather than a caller-visible outcome.
    """
    closure = reader.closure
    if closure is not None:
        return closure
    msg = f"live {reader.stream.value} stream ended without a closure"
    raise RuntimeError(msg)
