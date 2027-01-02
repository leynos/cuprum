"""The public reader over one live output stream.

A ``ByteStreamReader`` is what ``RunningBytesCommand.stdout`` and
``RunningBytesCommand.stderr`` return. It turns the queue's bytes into
``ByteChunk`` values, publishes the queue's terminal state, and translates the
one terminal state that is an error — ``FAILED`` — into a chained
``LiveStreamError``.

The reader owns no task and no pipe. Its lifecycle is the queue's: closing the
reader releases that stream's queue, and settlement releases it if the consumer
never does. That split is what lets a caller close one stream while the other
and the child remain live.

It also owns nothing but a claim token, because exactly one consumer may read
it at a time. The token is ``FREE`` between reads, ``MANUAL`` while one
``__anext__`` is awaiting the queue, and ``DRAIN`` for the whole of one
``RunningBytesCommand.drain``. The rules live in
:mod:`cuprum._byte_stream.claim`; the reader only carries the slot.
"""

import typing as typ

from cuprum._byte_stream.byte_queue import _ByteQueue
from cuprum._byte_stream.claim import (
    _release_manual_claim,
    _StreamClaim,
    _take_manual_claim,
)
from cuprum._process_handle_errors import LiveStreamError
from cuprum.byte_streams import ByteChunk, StreamClosure
from cuprum.echo_events import EchoStream

__all__ = ["ByteStreamReader"]


class ByteStreamReader:
    """An independent byte reader over one stream of a running command.

    Iterate the reader with ``async for`` to receive :class:`ByteChunk` values
    in per-stream order. Iteration ends normally for ``EOF``,
    ``READER_CLOSED``, and ``TRUNCATED_BY_SETTLEMENT``. ``EOF`` and
    ``TRUNCATED_BY_SETTLEMENT`` drain the queued chunks first; ``READER_CLOSED``
    does not, because closing discards them. A ``FAILED`` stream raises
    :class:`~cuprum.sh.LiveStreamError` instead, chained to the original cause.
    Closing the reader after ``FAILED`` keeps that closure: iteration calls
    started after the close stop normally, while a call already waiting for a
    chunk raises ``LiveStreamError``, as ``wait_eof()`` does.

    ``wait_eof()`` observes only this stream's end, which may arrive while the
    other stream and the child remain live. ``aclose()`` closes only this
    reader, publishing ``READER_CLOSED`` unless a closure was already published,
    and in either case discarding anything still queued — so read the chunks
    wanted before closing. It does not stop the child, the other stream, or the
    capture.

    The reader is not thread-safe and must be used from the event loop that
    runs the command. One consumer per reader is supported: a second concurrent
    consumer would split the stream between them, so it is refused with
    :class:`~cuprum.sh.StreamClaimedError` rather than silently shared. The
    refusal covers genuine overlap only — a helper drain running while a manual
    read is in flight, two overlapping helper drains, or two manual reads
    awaiting the same reader. Finishing one manual loop and then calling
    ``drain()`` is supported, because the manual claim is held only while a read
    is awaiting the queue.

    Examples
    --------
    >>> async for chunk in handle.stdout:
    ...     buffer.extend(chunk.data)
    >>> assert handle.stdout.at_eof
    """

    __slots__ = ("_claim", "_closed", "_queue", "_sequence", "_stream")

    def __init__(self, stream: EchoStream, queue: _ByteQueue) -> None:
        """Bind one stream name to the queue that feeds it."""
        self._stream = stream
        self._queue = queue
        self._sequence = 0
        self._closed = False
        self._claim = _StreamClaim.FREE

    @property
    def stream(self) -> EchoStream:
        """Which of the child's streams this reader observes.

        Returns
        -------
        EchoStream
            ``EchoStream.STDOUT`` or ``EchoStream.STDERR``.
        """
        return self._stream

    @property
    def closure(self) -> StreamClosure | None:
        """The terminal state, or ``None`` while the reader is live.

        Returns
        -------
        StreamClosure | None
            The first terminal state published for this stream.
        """
        return self._queue.ending

    @property
    def at_eof(self) -> bool:
        """Whether this stream reached a clean end.

        Returns
        -------
        bool
            ``True`` exactly when the terminal state is
            :attr:`~cuprum.byte_streams.StreamClosure.EOF`.
        """
        return self._queue.ending is StreamClosure.EOF

    @property
    def capacity_waiting(self) -> bool:
        """Whether this stream's producer is parked waiting for queue space.

        A full queue alone does not prove the drain is blocked: a read can end
        exactly at the bound and its ``put`` return before the next read. This
        flag is true only while a ``put`` is actually awaiting capacity, which
        is what a caller or a test needs to establish before acting on the
        backpressure.

        Returns
        -------
        bool
            ``True`` while the drain is blocked on this stream's queue.
        """
        return self._queue.capacity_waiting

    @property
    def buffered_bytes(self) -> int:
        """The payload bytes queued for this reader and not yet consumed.

        Returns
        -------
        int
            The queued byte count, never above the run's
            ``max_buffered_bytes``.
        """
        return self._queue.buffered_bytes

    def __aiter__(self) -> "ByteStreamReader":
        """Return self; a reader is its own async iterator."""
        return self

    async def __anext__(self) -> ByteChunk:
        """Return the next chunk, or stop once this stream has ended.

        Returns
        -------
        ByteChunk
            The next chunk, with this stream's name and a per-stream sequence
            number.

        Raises
        ------
        StopAsyncIteration
            When the reader was closed, or when its terminal state was reached
            and every queued chunk had been consumed.
        LiveStreamError
            When the terminal state is ``FAILED``. The original failure is
            chained as ``__cause__``.
        StreamClaimedError
            When ``drain()`` owns this reader, or another manual read is
            already awaiting it.
        """  # ruff: ignore[docstring-extraneous-exception] - the terminal and claim helpers raise for this method
        _take_manual_claim(self)
        try:
            return await self._read_chunk()
        finally:
            _release_manual_claim(self)

    async def _read_chunk(self) -> ByteChunk:
        """Take the next chunk without consulting the claim.

        The claim belongs to whoever owns this reader: the manual path holds a
        manual claim, and ``drain()`` holds a drain claim for its whole run. So
        the read itself is claim-agnostic and the ownership decision happens
        once, at the boundary, rather than again for every chunk.

        Returns
        -------
        ByteChunk
            The next chunk, with this stream's name and sequence number.

        Raises
        ------
        StopAsyncIteration
            When the reader was closed, or when its terminal state was reached
            and every queued chunk had been consumed.
        LiveStreamError
            When the terminal state is ``FAILED``, chained to its cause.
        """  # ruff: ignore[docstring-extraneous-exception] - the terminal helper raises
        if self._closed:
            raise StopAsyncIteration
        data = await self._queue.get()
        if data is None:
            self._end_iteration()
        chunk = ByteChunk(self._stream, data, self._sequence)
        self._sequence += 1
        return chunk

    def _end_iteration(self) -> typ.Never:
        """Stop iteration, or raise the failure the reader published."""
        if self._queue.ending is not StreamClosure.FAILED:
            self._closed = True
            raise StopAsyncIteration
        # A failed reader must keep raising: closing it silently would report
        # ordinary exhaustion for a stream that never ended.
        failure = self._queue.failure
        if failure is not None:
            raise LiveStreamError(self._stream, cause=failure) from failure
        raise LiveStreamError(self._stream)

    async def wait_eof(self) -> StreamClosure:
        """Wait for this stream's terminal state and report it.

        Returns
        -------
        StreamClosure
            ``EOF``, ``READER_CLOSED``, or ``TRUNCATED_BY_SETTLEMENT``.

        Raises
        ------
        LiveStreamError
            When the terminal state is ``FAILED``. The original failure is
            chained as ``__cause__``.
        """
        ending = await self._queue.wait_terminal()
        if ending is StreamClosure.FAILED:
            failure = self._queue.failure
            if failure is not None:
                raise LiveStreamError(self._stream, cause=failure) from failure
            raise LiveStreamError(self._stream)
        return ending

    async def aclose(self) -> None:
        """Close this reader, releasing its queue and later live chunks.

        Idempotent, and safe after the stream has already ended: an existing
        terminal state is never overwritten. Queued chunks are discarded in
        either case, so a reader closed after ``EOF`` still keeps ``EOF`` but
        yields nothing further. Closing a ``FAILED`` reader likewise keeps
        ``FAILED``: iteration calls started after the close stop normally, a
        call already waiting for a chunk raises ``LiveStreamError``, and
        ``wait_eof()`` still raises. The other stream and the child are
        unaffected.
        """
        self._closed = True
        self._queue.close_reader()
