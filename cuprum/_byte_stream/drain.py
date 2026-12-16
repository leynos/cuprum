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
import contextlib
import functools
import typing as typ

from cuprum._byte_stream.claim import _claim_for_drain, _release_drain_claims
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_consumer_errors import ConsumerCancelledError
from cuprum.byte_streams import StreamClosure, StreamClosures
from cuprum.echo_events import EchoStream

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._byte_stream.reader import ByteStreamReader
    from cuprum._byte_stream.wiring import _ByteStreams
    from cuprum.byte_streams import ByteChunk, ByteConsumer

__all__ = ["drain_streams"]

# The two streams in the order every diagnostics message reports them. Indexed
# by the position of the matching task in the supervisor's list.
_STREAM_NAMES: tuple[EchoStream, ...] = (
    EchoStream.STDOUT,
    EchoStream.STDERR,
)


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
        await asyncio.gather(*supervisor.tasks, return_exceptions=True)
    finally:
        # A caller cancellation reaches this block before the tasks it
        # interrupted have stopped. Cancelling and joining them under a shield
        # keeps a second cancellation from abandoning a consumer mid-read.
        await _join_workers(supervisor.tasks)
    failure = supervisor.failure()
    if failure is not None:
        raise failure


async def _join_workers(tasks: list[asyncio.Task[None]]) -> None:
    """Cancel every running worker, then join them under one shield."""
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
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


@contextlib.asynccontextmanager
async def _contained(stream: EchoStream) -> cabc.AsyncIterator[None]:
    """Turn a loop-escaping ``BaseException`` into a worker failure.

    ``SystemExit`` and ``KeyboardInterrupt`` raised by a consumer do not become
    a task result: asyncio re-raises them out of the event loop, so ``gather``
    never returns, the sibling is never joined, and the error never surfaces at
    ``await drain()``. Converting it to :class:`_EscapedError` keeps it inside
    the supervisor; :meth:`_Supervisor.failure` unwraps it so the caller still
    receives the consumer's own exception, unchanged.

    Yields
    ------
    None
        Nothing; the block runs with the containment in place.

    Raises
    ------
    _EscapedError
        If the block raises ``SystemExit`` or ``KeyboardInterrupt``, wrapping
        the original as ``__cause__``.
    """
    try:
        yield
    except (SystemExit, KeyboardInterrupt) as escaped:
        raise _EscapedError(stream, escaped) from escaped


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


class _EscapedError(Exception):
    """A loop-escaping exception a consumer raised, carried to the supervisor.

    The original is the cause, and it is what :class:`_Supervisor` re-raises, so
    a caller sees the consumer's own ``SystemExit`` or ``KeyboardInterrupt``
    rather than a wrapper.
    """

    def __init__(self, stream: EchoStream, cause: BaseException) -> None:
        """Record the stream and chain *cause*."""
        super().__init__(f"consumer on {stream.value} raised {type(cause).__name__}")
        self.stream = stream
        self.__cause__ = cause


class _Supervisor:
    """The drain's workers, the outcome each recorded, and who ended the run.

    A worker records its own ending *before* the supervisor cancels its
    sibling, and the sibling's resulting cancellation is marked as the
    supervisor's doing. Without both halves the caller is told the wrong story:
    two cancelled tasks read alike, and the first of them — which may be the
    innocent sibling — would be reported as the stream that failed.
    """

    __slots__ = ("_cancelled_by_us", "_endings", "tasks")

    def __init__(self) -> None:
        """Create an empty supervisor; ``register`` adds each worker."""
        self.tasks: list[asyncio.Task[None]] = []
        self._endings: dict[asyncio.Task[None], tuple[EchoStream, object]] = {}
        self._cancelled_by_us: set[asyncio.Task[None]] = set()

    def register(
        self,
        stream: EchoStream,
        coroutine: cabc.Coroutine[object, object, None],
    ) -> None:
        """Create and track one worker, and attach its ending callback.

        A task factory may raise while creating the task; the coroutine is
        closed in that case so it does not warn, and workers already
        registered stay tracked for the caller to join.

        Parameters
        ----------
        stream : EchoStream
            Which stream the worker consumes.
        coroutine : collections.abc.Coroutine
            The worker coroutine to schedule.

        Raises
        ------
        BaseException
            Whatever the task factory raised, after closing *coroutine*.
        """  # ruff: ignore[docstring-extraneous-exception] - the factory's error propagates
        try:
            task = asyncio.ensure_future(coroutine)
        except BaseException:
            coroutine.close()
            raise
        self.tasks.append(task)
        task.add_done_callback(functools.partial(self._notify, stream))

    def _notify(self, stream: EchoStream, finished: asyncio.Task[None]) -> None:
        """Record how *finished* ended, then cancel any running sibling."""
        if finished not in self._cancelled_by_us:
            self._endings[finished] = (stream, _ending_of(finished))
        if finished.cancelled() or finished.exception() is not None:
            self._cancel_others(finished)

    def _cancel_others(self, finished: asyncio.Task[None]) -> None:
        """Cancel every sibling still running, marking them as ours."""
        for task in self.tasks:
            if task is not finished and not task.done():
                self._cancelled_by_us.add(task)
                task.cancel()

    def failure(self) -> BaseException | None:
        """Return the failure to raise, or ``None`` for a clean drain.

        A real exception outranks a cancellation, and among exceptions the
        order is stdout then stderr. A worker the supervisor cancelled because
        its sibling ended the run is not itself a failure.

        Returns
        -------
        BaseException | None
            The failure to raise, or ``None`` when both streams ended normally.
        """
        for task in self.tasks:
            failure = _task_failure(task)
            if failure is not None:
                return failure
        for task in self.tasks:
            if task in self._endings and task.cancelled():
                stream, _ = self._endings[task]
                return ConsumerCancelledError(stream.value)
        return None


def _ending_of(task: asyncio.Task[None]) -> object:
    """Return a worker's exception, a sentinel cancellation, or ``None``.

    Returns
    -------
    object
        The task's exception, :data:`_CANCELLED`, or ``None``.
    """
    if task.cancelled():
        return _CANCELLED
    return task.exception()


def _task_failure(task: asyncio.Task[None]) -> BaseException | None:
    """Return the failure one worker represents, or ``None``.

    An ordinary exception is returned unchanged. A worker that ended cancelled
    of its own accord becomes :class:`ConsumerCancelledError`, chained to the
    cancellation. A loop-escaping exception is unwrapped so the caller sees the
    consumer's own ``SystemExit`` or ``KeyboardInterrupt``.

    Returns
    -------
    BaseException | None
        The failure this worker represents, or ``None`` when it did not fail.
    """
    if task.cancelled():
        return None
    error = task.exception()
    if isinstance(error, _EscapedError) and error.__cause__ is not None:
        return error.__cause__
    return error


#: Marker for a worker that ended cancelled, distinct from a real exception.
_CANCELLED = object()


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
