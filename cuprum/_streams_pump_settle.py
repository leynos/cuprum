"""Bounded post-close draining and settle policy for pipeline readers.

When a downstream stage stops reading, the pump is not finished with the
upstream reader: the producer may still be writing. This module owns the
bounded window that decides whether that reader reached end of input in time.
It performs no transport close itself beyond asking the release helper to
attempt one when the window expires or cancellation interrupts it, so the drain
policy and the transport release policy stay separately owned.

The timeout is supplied by the caller rather than baked in here: the pump edge
passes its configured post-close window, while tests can shorten it without
changing the settle rule.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import typing as typ

from cuprum._streams_pump_release import _release_stream_reader_transport
from cuprum.stream_events import StreamOperationOutcome
from cuprum.stream_observation import _record_stream_read

if typ.TYPE_CHECKING:
    from cuprum.stream_observation import _StreamOperationMeasurement

# The records belong to the pump lifecycle, so they stay on its logger even
# though this module owns only the drain half of that lifecycle.
_LOGGER = logging.getLogger("cuprum._streams_pump")


@dc.dataclass(slots=True)
class _DrainProgress:
    """Track bytes discarded by a cancellable reader drain."""

    discarded_bytes: int = 0
    measurement: _StreamOperationMeasurement | None = None


async def _settle_downstream_close(
    reader: asyncio.StreamReader,
    *,
    read_size: int,
    timeout_s: float,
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
            timeout_s=timeout_s,
            progress=progress,
        )
    except asyncio.CancelledError:
        _release_stream_reader_transport(
            reader,
            discarded_bytes=progress.discarded_bytes,
            timeout_s=timeout_s,
        )
        raise
    _LOGGER.debug(
        "stream_downstream_closed discarded_bytes=%s",
        discarded_bytes,
        extra={"cuprum_discarded_bytes": discarded_bytes},
    )
    if timed_out:
        _release_stream_reader_transport(
            reader,
            discarded_bytes=discarded_bytes,
            timeout_s=timeout_s,
        )
        return StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT
    return StreamOperationOutcome.DOWNSTREAM_CLOSED


async def _drain_stream_reader(
    reader: asyncio.StreamReader,
    progress: _DrainProgress,
    *,
    read_size: int,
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
    read_size: int,
    timeout_s: float,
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
        progress = _DrainProgress()
    try:
        discarded_bytes = await asyncio.wait_for(
            _drain_stream_reader(reader, progress, read_size=read_size),
            timeout=timeout_s,
        )
    except TimeoutError:
        _LOGGER.debug(
            "stream_reader_drain_timeout timeout_s=%s",
            timeout_s,
            extra={"cuprum_timeout_s": timeout_s},
        )
        return progress.discarded_bytes, True
    return discarded_bytes, False


__all__ = [
    "_DrainProgress",
    "_drain_stream_reader",
    "_drain_stream_reader_bounded_result",
    "_settle_downstream_close",
]
