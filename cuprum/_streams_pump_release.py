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
import dataclasses as dc
import logging
import typing as typ

from cuprum._stream_transport import _stream_transport
from cuprum.pump_observation import _current_pump_event_exec_id
from cuprum.stream_events import StreamOperation, StreamOperationOutcome
from cuprum.stream_observation import (
    _measure_stream_operation,
    _record_stream_read,
)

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
_READER_RELEASED_EVENT = "stream_reader_released"
_READER_RELEASE_SKIPPED_EVENT = "stream_reader_release_skipped"


@dc.dataclass(slots=True)
class _DrainProgress:
    """Track bytes discarded by a cancellable reader drain."""

    discarded_bytes: int = 0
    measurement: _StreamOperationMeasurement | None = None


async def _settle_native_hop(
    reader: asyncio.StreamReader,
    *,
    read_size: int = _READ_SIZE,
) -> StreamOperationOutcome:
    """Settle a native hop's reader as its own observed operation.

    The Rust worker has already written the hop's bytes by the time this runs,
    so what is measured here is the settle alone — the bytes a post-close
    window discards and whether it had to release the reader. Reporting it
    under ``NATIVE_HOP_SETTLE`` keeps that distinct from the pure-Python
    ``PIPELINE_TRANSFER``, whose byte count is the transfer itself; folding the
    two together would both understate the native transfer and double-count the
    reader. Without a registered observer nothing is measured, exactly as on
    the Python path.

    Returns
    -------
    StreamOperationOutcome
        ``DOWNSTREAM_CLOSED`` when the bounded drain reached end of input, or
        ``POST_CLOSE_DRAIN_TIMEOUT`` when it timed out and the reader release
        was attempted.
    """

    async def settle(
        measurement: _StreamOperationMeasurement | None,
    ) -> StreamOperationOutcome:
        """Run the bounded window under the caller's measurement."""
        return await _settle_downstream_close(
            reader,
            read_size=read_size,
            measurement=measurement,
        )

    return await _measure_stream_operation(
        StreamOperation.NATIVE_HOP_SETTLE,
        exec_id=_current_pump_event_exec_id(),
        work=settle,
    )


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

    Raises
    ------
    asyncio.CancelledError
        When the caller cancels the drain; the reader is released best-effort
        and the cancellation propagates.
    """
    progress = _DrainProgress(measurement=measurement)
    try:
        discarded_bytes, timed_out = await _drain_stream_reader_bounded_result(
            reader,
            read_size=read_size,
            measurement=measurement,
            progress=progress,
        )
    except asyncio.CancelledError:
        _release_stream_reader_transport(
            reader,
            discarded_bytes=progress.discarded_bytes,
        )
        raise
    _LOGGER.debug(
        "stream_downstream_closed discarded_bytes=%s",
        discarded_bytes,
        extra={"cuprum_discarded_bytes": discarded_bytes},
    )
    if timed_out:
        _release_stream_reader_transport(reader, discarded_bytes=discarded_bytes)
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
    progress: _DrainProgress | None = None,
) -> tuple[int, bool]:
    """Drain after closure and report its partial byte count and timeout state.

    The caller may supply its own ``progress`` record so a cancellation raised
    out of this helper still knows how many bytes the drain discarded.

    Returns
    -------
    tuple[int, bool]
        The bytes discarded so far and whether the bounded window timed out.
    """
    if progress is None:
        progress = _DrainProgress(measurement=measurement)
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


def _release_stream_reader_transport(
    reader: asyncio.StreamReader,
    *,
    discarded_bytes: int | None = None,
) -> None:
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

    All three terminal results are reported at ``WARNING``. A forced close is
    the cause of a failure an operator would otherwise see only as a
    broken-pipe pipeline stage, so it must be diagnosable without raising the
    log level; a skipped or failed close is the case where the intended release
    did not happen at all, and is equally worth seeing. The failure mode is
    routine and recoverable, so this is not an error, and the fields are
    bounded — no payload, path, or descriptor number.

    Parameters
    ----------
    reader : asyncio.StreamReader
        The upstream reader the pump has finished draining.
    discarded_bytes : int | None
        Bytes the bounded window discarded before giving up, when known.
    """
    context: dict[str, object] = {
        "cuprum_operation": "close",
        "cuprum_timeout_s": _POST_CLOSE_DRAIN_TIMEOUT_S,
        "cuprum_discarded_bytes": discarded_bytes,
        "cuprum_exec_id": _current_pump_event_exec_id(),
    }
    _attempt_reader_close(reader, context)


def _attempt_reader_close(
    reader: asyncio.StreamReader,
    context: dict[str, object],
) -> None:
    """Close the reader's transport, reporting which terminal result occurred.

    A transport that is absent or already closing is reported as a skipped
    release rather than treated as success, because in both cases nothing was
    released and a still-writing producer keeps its pipe.
    """
    transport = _stream_transport(reader)
    close = getattr(transport, "close", None)
    if not callable(close):
        _log_release_skipped("no_transport", context)
        return
    is_closing = getattr(transport, "is_closing", None)
    if callable(is_closing) and is_closing():
        _log_release_skipped("already_closing", context)
        return
    try:
        close()
    except (RuntimeError, OSError) as exc:
        _LOGGER.warning(
            "%s operation=close reason=close_failed error=%s",
            _READER_RELEASE_EVENT,
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
            extra={
                **context,
                "cuprum_reason": "close_failed",
                "cuprum_error_type": type(exc).__name__,
            },
        )
        return
    _LOGGER.warning(
        "%s operation=close timeout_s=%s discarded_bytes=%s",
        _READER_RELEASED_EVENT,
        context["cuprum_timeout_s"],
        context["cuprum_discarded_bytes"],
        extra=context,
    )


def _log_release_skipped(reason: str, context: dict[str, object]) -> None:
    """Report a release that could not close an open transport."""
    _LOGGER.warning(
        "%s operation=close reason=%s",
        _READER_RELEASE_SKIPPED_EVENT,
        reason,
        extra={**context, "cuprum_reason": reason},
    )


__all__ = [
    "_POST_CLOSE_DRAIN_TIMEOUT_S",
    "_READ_SIZE",
    "_DrainProgress",
    "_drain_stream_reader",
    "_drain_stream_reader_bounded_result",
    "_release_stream_reader_transport",
    "_settle_downstream_close",
    "_settle_native_hop",
]
