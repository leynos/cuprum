"""Public vocabulary for consuming a running command's streams as bytes.

``SafeCmd.start_bytes()`` hands back a :class:`~cuprum.sh.RunningBytesCommand`
whose ``stdout`` and ``stderr`` are independent readers. Each reader yields
:class:`ByteChunk` values and reaches its own terminal :class:`StreamClosure`.

The types here are the stable part of that contract. The queue, the reader, and
the owned handle live in private modules because their implementations are
free to change; a caller imports ``ByteChunk`` and ``StreamClosure`` from
``cuprum`` or ``cuprum.sh`` and reads the chunks it is given.

:class:`StreamClosures` names both streams' terminal states together, which is
what ``RunningBytesCommand.drain`` reports, and :data:`ByteConsumer` is the
callback shape it accepts.

Per-stream order is guaranteed. There is no total cross-stream order: the two
streams are drained independently, and a chunk boundary is the parent's read
boundary rather than the child's write boundary.
"""

from __future__ import annotations

import dataclasses as dc
import enum
import typing as typ

# ``EchoStream`` is a public field annotation and is named by the class
# docstring's example, so it must remain a runtime name: doctests and
# ``typing.get_type_hints`` both resolve it from this module's globals.
from cuprum.echo_events import (
    EchoStream,  # ruff: ignore[typing-only-first-party-import] - public annotation and doctest resolve at runtime
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["ByteChunk", "ByteConsumer", "StreamClosure", "StreamClosures"]

#: What ``RunningBytesCommand.drain`` accepts for one stream: an asynchronous
#: callback, awaited once per chunk, in that stream's order.
type ByteConsumer = cabc.Callable[[ByteChunk], cabc.Awaitable[None]]


class StreamClosure(enum.StrEnum):
    """How one live stream ended, once it has ended.

    A reader reports ``None`` while it is live and exactly one member once its
    terminal state is published. ``EOF`` and ``TRUNCATED_BY_SETTLEMENT`` drain
    any queued items before iteration stops. ``READER_CLOSED`` discards them,
    as does closing the reader after another terminal state is published,
    which keeps that state; :attr:`FAILED` takes precedence over pending items
    and is raised as :class:`~cuprum.sh.LiveStreamError` instead. Closing a
    ``FAILED`` reader keeps the closure: iteration calls started after the
    close stop normally, a call already waiting for a chunk raises
    ``LiveStreamError``, and ``wait_eof()`` still raises.

    Attributes
    ----------
    EOF:
        The drain observed the stream's end. Every byte the child wrote reached
        the reader's queue, and nothing was discarded before the end.
    READER_CLOSED:
        The consumer closed the reader. Queued items are discarded, and later
        live bytes are dropped from the reader while capture continues.
    TRUNCATED_BY_SETTLEMENT:
        Settlement began before the reader reached a clean end. Bytes that did
        not fit the queue afterwards exist only in the run's capture, and only
        when capture is enabled for that stream.
    FAILED:
        The drain or the supervisor failed. Iteration and ``wait_eof()`` raise
        a chained ``LiveStreamError``, except that iteration calls started
        after ``aclose()`` closed the reader stop normally. A call already
        waiting for a chunk when the failure is published raises, as
        ``wait_eof()`` does.

    Examples
    --------
    >>> StreamClosure.EOF.value
    'eof'
    >>> StreamClosure.TRUNCATED_BY_SETTLEMENT.value
    'truncated_by_settlement'
    """

    EOF = "eof"
    READER_CLOSED = "reader_closed"
    TRUNCATED_BY_SETTLEMENT = "truncated_by_settlement"
    FAILED = "failed"


@dc.dataclass(frozen=True, slots=True)
class ByteChunk:
    r"""One chunk of a running command's output, as the child's own bytes.

    Attributes
    ----------
    stream:
        Which of the child's streams produced this chunk.
    data:
        The bytes the parent read. They are passed through untouched, so
        malformed UTF-8, split multibyte characters, and protocol records
        without a trailing newline all survive.
    sequence:
        A zero-based counter for this stream only. It lets a consumer assert
        per-stream order without depending on read sizes or timing.

    Examples
    --------
    >>> chunk = ByteChunk(EchoStream.STDOUT, b"\xff\xfe", 0)
    >>> chunk.stream.value
    'stdout'
    >>> chunk.data
    b'\xff\xfe'
    """

    stream: EchoStream
    data: bytes
    sequence: int

    def __post_init__(self) -> None:
        """Reject a payload or sequence the contract cannot represent."""
        if not isinstance(self.data, bytes):
            msg = "ByteChunk data must be bytes"
            raise TypeError(msg)
        if self.sequence < 0:
            msg = "ByteChunk sequence must be non-negative"
            raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class StreamClosures:
    """How both live streams ended, as one immutable pair.

    Reported by ``RunningBytesCommand.drain`` once both readers have stopped.
    Each member is the closure that stream's own reader published, so a caller
    can tell a clean end from a truncated or closed one without reaching back
    into the handle. The pair is the *actual* terminal state; it is not proof
    that this drain call delivered the whole historical stream, because a
    reader that had already ended or been closed reports the closure it reached
    before the call.

    Attributes
    ----------
    stdout:
        The terminal state the stdout reader published.
    stderr:
        The terminal state the stderr reader published.

    Examples
    --------
    >>> closures = StreamClosures(StreamClosure.EOF, StreamClosure.READER_CLOSED)
    >>> closures.stdout.value
    'eof'
    >>> closures.stderr.value
    'reader_closed'
    """

    stdout: StreamClosure
    stderr: StreamClosure

    def both_ended_cleanly(self) -> bool:
        """Report whether both streams reached a clean end.

        A ``True`` answer means each stream reported
        :attr:`StreamClosure.EOF`: every byte the child wrote reached that
        reader and nothing was discarded before the end. It says nothing about
        the run's capture, which is a separate policy that may have dropped or
        spilled bytes.

        Returns
        -------
        bool
            ``True`` only when both streams ended with ``EOF``.

        Examples
        --------
        >>> StreamClosures(StreamClosure.EOF, StreamClosure.EOF).both_ended_cleanly()
        True
        >>> StreamClosures(
        ...     StreamClosure.EOF, StreamClosure.TRUNCATED_BY_SETTLEMENT
        ... ).both_ended_cleanly()
        False
        """
        return self.stdout is StreamClosure.EOF and self.stderr is StreamClosure.EOF
