"""Bounded post-close draining and release of an upstream reader.

When a downstream stage stops reading, the pump is not finished with the
upstream reader: the producer may still be writing. This module owns what
happens next. ``_settle_downstream_close`` runs one bounded window against the
reader; a reader that reaches end of input inside it is the ordinary early
close, and one that does not is the case where draining is not enough.

The second case is why this module exists. The reader is still attached to a
pipe nobody will read again, so a producer that keeps writing fills the pipe
buffer and blocks indefinitely while pipeline completion waits for every
stage. ``_release_stream_reader_transport`` attempts to close that reader
transport, which normally hands the producer a broken pipe so its own write
fails and it exits. The release is best-effort: a transport that is absent or
refuses to close may leave the producer unreleased, an already-closing
transport may complete the closure itself, and a producer that handles the
broken pipe without exiting keeps running. Use a configured pipeline timeout
when completion must be bounded whatever the producer does.

Both pumps settle through this module, so the window's length, the outcome it
reports, and the release it attempts cannot drift between the pure-Python and
native paths. The release runs on the event loop after a native worker has
settled, so it never closes a descriptor another thread is still using.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._stream_transport import _stream_transport
from cuprum.stream_events import StreamOperationOutcome
from cuprum.stream_observation import _record_stream_read

if typ.TYPE_CHECKING:
    from cuprum.stream_observation import _StreamOperationMeasurement

# The release is part of the pump's contract, not a separate subsystem, so its
# records stay on the pump's logger. An operator filtering `cuprum._streams_pump`
# sees the whole transfer lifecycle — write, close, and release — in one place,
# and splitting the module for size does not split the diagnostic surface.
_LOGGER = logging.getLogger("cuprum._streams_pump")

_READ_SIZE = 65536
_POST_CLOSE_DRAIN_TIMEOUT_S = 0.25
_READER_RELEASE_EVENT = "stream_reader_release_suppressed"


class _DrainProgress:
    """Track bytes discarded by a cancellable reader drain."""

    __slots__ = ("discarded_bytes", "measurement")

    def __init__(
        self,
        measurement: _StreamOperationMeasurement | None = None,
    ) -> None:
        """Start a drain with no discarded bytes and an optional measurement."""
        self.discarded_bytes = 0
        self.measurement = measurement


async def _settle_downstream_close(
    reader: asyncio.StreamReader,
    *,
    read_size: int = _READ_SIZE,
    measurement: _StreamOperationMeasurement | None = None,
) -> StreamOperationOutcome:
    """Settle an upstream reader after its downstream stopped reading.

    One bounded window decides the outcome, and both pumps share it. The pure
    Python pump reaches it with the reader still held open, so a finite burst
    finishes here and the producer is left alone. The native pump reaches it
    after its worker has settled and closed every duplicate, so only the
    transport's own descriptor remains — which is exactly what a release must
    close for the producer to meet a broken pipe.

    A clean transfer needs no special case. Its reader already reached end of
    input, so the bounded drain returns at once, reports ``DOWNSTREAM_CLOSED``,
    and releases nothing. Only a reader the pump stopped short of has bytes
    left for the window to spend, and that is precisely the early-close case
    the release exists for.

    Returns
    -------
    StreamOperationOutcome
        ``DOWNSTREAM_CLOSED`` when the bounded drain reached end of input, or
        ``POST_CLOSE_DRAIN_TIMEOUT`` when it timed out and the reader release
        was attempted.
    """
    discarded_bytes, timed_out = await _drain_stream_reader_bounded_result(
        reader,
        read_size=read_size,
        measurement=measurement,
    )
    _LOGGER.debug(
        "stream_downstream_closed discarded_bytes=%s",
        discarded_bytes,
        extra={"cuprum_discarded_bytes": discarded_bytes},
    )
    if timed_out:
        _release_stream_reader_transport(reader)
        return StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT
    return StreamOperationOutcome.DOWNSTREAM_CLOSED


async def _drain_stream_reader(
    reader: asyncio.StreamReader,
    progress: _DrainProgress,
    *,
    read_size: int = _READ_SIZE,
) -> int:
    """Consume the reader to EOF, discarding the data and returning byte count."""
    while True:
        chunk = await reader.read(read_size)
        _record_stream_read(progress.measurement, chunk)
        if not chunk:
            return progress.discarded_bytes
        progress.discarded_bytes += len(chunk)


async def _drain_stream_reader_bounded_result(
    reader: asyncio.StreamReader,
    *,
    read_size: int = _READ_SIZE,
    measurement: _StreamOperationMeasurement | None = None,
) -> tuple[int, bool]:
    """Drain after closure and report its partial byte count and timeout state."""
    progress = _DrainProgress(measurement)
    try:
        discarded_bytes = await asyncio.wait_for(
            _drain_stream_reader(reader, progress, read_size=read_size),
            timeout=_POST_CLOSE_DRAIN_TIMEOUT_S,
        )
    except TimeoutError:
        _LOGGER.debug(
            "stream_reader_drain_timeout timeout_s=%s",
            _POST_CLOSE_DRAIN_TIMEOUT_S,
            extra={"cuprum_timeout_s": _POST_CLOSE_DRAIN_TIMEOUT_S},
        )
        return progress.discarded_bytes, True
    return discarded_bytes, False


def _release_stream_reader_transport(reader: asyncio.StreamReader) -> None:
    """Close an upstream reader whose bounded post-close drain timed out.

    The drain's timeout means the pump is finished with this reader, but the
    reader is still attached to an open pipe. Left open, a producer that keeps
    writing fills the pipe buffer and blocks with no timeout, and pipeline
    completion waits for that stage forever. Closing the transport is what the
    loop would have done at EOF, and it normally makes the producer's next write
    fail with a broken pipe so the stage exits and the pipeline settles. The
    release is best-effort: a close that is skipped or fails, or a producer that
    handles the broken pipe without exiting, may leave the stage running, so a
    run that must settle whatever the producer does needs its own pipeline
    timeout. When the stage does exit on the broken pipe, that exit is an ordinary
    pipeline failure, so the fail-fast rule may then terminate other
    still-running stages, including a downstream stage that had stopped reading
    but had not yet finished.

    Nothing is released unless the transport is present and still open, so a
    reader without a transport — a test double, or an already-closed pipe —
    completes without error and repeated calls are safe. The reader itself is
    not reused afterwards; closing it discards any bytes still unread.

    Parameters
    ----------
    reader : asyncio.StreamReader
        The upstream reader the pump has finished draining.
    """
    transport = _stream_transport(reader)
    close = getattr(transport, "close", None)
    if not callable(close):
        return
    is_closing = getattr(transport, "is_closing", None)
    if callable(is_closing) and is_closing():
        return
    try:
        close()
    except (RuntimeError, OSError) as exc:
        _LOGGER.debug(
            "%s operation=close error=%s",
            _READER_RELEASE_EVENT,
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
            extra={
                "cuprum_operation": "close",
                "cuprum_error_type": type(exc).__name__,
            },
        )


__all__ = [
    "_POST_CLOSE_DRAIN_TIMEOUT_S",
    "_READ_SIZE",
    "_DrainProgress",
    "_drain_stream_reader",
    "_drain_stream_reader_bounded_result",
    "_release_stream_reader_transport",
    "_settle_downstream_close",
]
