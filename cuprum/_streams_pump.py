"""Pump one pipeline stage's stdout into the next stage's stdin.

The pure-Python home for the writer side of stream handling: ``_pump_stream``
and ``_relay_chunks`` copy chunks between stages with ``writer.drain()``
backpressure, draining to EOF without a writer and best-effort under a bounded
timeout after an early downstream close.
``_write_to_stream_writer`` reports broken-pipe state as a ``_WriteOutcome``
value, and ``_close_stream_writer`` tears the writer down while swallowing
already-closed-pipe errors.

A bounded drain that times out is the one case where draining the reader is not
enough. The reader is still attached to a pipe nobody will read again, so a
producer that keeps writing fills the pipe buffer and blocks indefinitely while
pipeline completion waits for every stage. ``_release_stream_reader_transport``
attempts to close that reader transport, which normally hands the producer a
broken pipe so its own write fails and it exits. The release is best-effort: a
transport that is absent or refuses to close may leave the producer unreleased,
an already-closing transport may complete the closure itself, and a producer
that handles the broken pipe without exiting keeps running. Use a configured
pipeline timeout when completion must be bounded whatever the producer does.

The bounded-window helpers live in ``cuprum/_streams_pump_settle.py`` and the
transport release in ``cuprum/_streams_pump_release.py``; both are re-exported
here so importers of this module keep their existing surface.

Consumed by ``cuprum._streams`` (which re-exports this surface) and the pipeline
execution layer. ``_pump_stream`` closes any supplied writer once relay
completes or when no reader is supplied, so callers must not reuse the writer
afterwards; the close of a reader whose bounded post-close drain timed out is
only attempted, so callers must not reuse that reader either.
"""

from __future__ import annotations

import contextlib
import contextvars
import enum
import logging
import typing as typ

from cuprum._streams_pump_release import (
    _release_stream_reader_transport as _release_reader_transport,
)
from cuprum._streams_pump_settle import (
    _drain_stream_reader as _drain_reader_to_eof,
)
from cuprum._streams_pump_settle import (
    _drain_stream_reader_bounded_result as _drain_reader_bounded_result,
)
from cuprum._streams_pump_settle import _DrainProgress as _DrainProgress
from cuprum._streams_pump_settle import (
    _settle_downstream_close as _settle_close_window,
)
from cuprum.pump_observation import _current_pump_event_exec_id
from cuprum.stream_events import StreamOperation, StreamOperationOutcome
from cuprum.stream_observation import (
    _measure_stream_operation,
    _record_stream_read,
)

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

    from cuprum.stream_observation import _StreamOperationMeasurement

_LOGGER = logging.getLogger(__name__)
_READ_SIZE = 65536
_POST_CLOSE_DRAIN_TIMEOUT_S = 0.25
# One event name per direction, so an operator can tell a writer teardown from
# the reader release that makes a still-writing producer fail. The reader
# release itself lives in ``_streams_pump_release``; this module keeps the
# writer-side name it emits.
_WRITER_CLOSE_EVENT = "stream_writer_close_suppressed"
_ACTIVE_READ_SIZE: contextvars.ContextVar[int] = contextvars.ContextVar(
    "cuprum_active_read_size",
    default=_READ_SIZE,
)


def _current_read_size() -> int:
    """Return the task-local read size active for this execution."""
    return _ACTIVE_READ_SIZE.get()


@contextlib.contextmanager
def _override_read_size(read_size: int) -> cabc.Generator[None, None, None]:
    """Use ``read_size`` for one benchmark worker without shared mutation."""
    token = _ACTIVE_READ_SIZE.set(read_size)
    try:
        yield
    finally:
        _ACTIVE_READ_SIZE.reset(token)


class _WriteOutcome(enum.Enum):
    """Whether a downstream writer is still accepting data after a write.

    Used by :func:`_write_to_stream_writer` to report broken-pipe state as a
    value rather than overloading a ``StreamWriter | None`` return, so the
    caller retains ownership of the writer and decides when to close it.

    Members
    -------
    OPEN
        The write succeeded and the downstream writer remains open.
    CLOSED
        The downstream closed early (broken pipe); stop writing to it.
    """

    OPEN = "open"
    CLOSED = "closed"


async def _settle_native_hop(
    reader: asyncio.StreamReader,
    *,
    read_size: int = _READ_SIZE,
    timeout_s: float = _POST_CLOSE_DRAIN_TIMEOUT_S,
) -> StreamOperationOutcome:
    """Settle a native hop's reader as its own observed operation."""

    async def settle(
        measurement: _StreamOperationMeasurement | None,
    ) -> StreamOperationOutcome:
        """Run the bounded window under the caller's measurement."""
        return await _settle_downstream_close(
            reader,
            read_size=read_size,
            timeout_s=timeout_s,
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
    timeout_s: float = _POST_CLOSE_DRAIN_TIMEOUT_S,
    measurement: _StreamOperationMeasurement | None = None,
) -> StreamOperationOutcome:
    """Settle an upstream reader after its downstream stopped reading."""
    return await _settle_close_window(
        reader,
        read_size=read_size,
        timeout_s=timeout_s,
        measurement=measurement,
    )


async def _drain_stream_reader(
    reader: asyncio.StreamReader,
    progress: _DrainProgress,
    *,
    read_size: int = _READ_SIZE,
) -> int:
    """Consume the reader to EOF, discarding the data and returning byte count."""
    return await _drain_reader_to_eof(reader, progress, read_size=read_size)


async def _drain_stream_reader_bounded_result(
    reader: asyncio.StreamReader,
    *,
    read_size: int = _READ_SIZE,
    timeout_s: float = _POST_CLOSE_DRAIN_TIMEOUT_S,
    progress: _DrainProgress | None = None,
) -> tuple[int, bool]:
    """Drain after closure and report its partial byte count and timeout state."""
    return await _drain_reader_bounded_result(
        reader,
        read_size=read_size,
        timeout_s=timeout_s,
        progress=progress,
    )


def _release_stream_reader_transport(
    reader: asyncio.StreamReader,
    *,
    discarded_bytes: int | None = None,
    timeout_s: float | None = None,
) -> None:
    """Close an upstream reader whose bounded post-close drain timed out."""
    resolved_timeout = _POST_CLOSE_DRAIN_TIMEOUT_S if timeout_s is None else timeout_s
    _release_reader_transport(
        reader,
        discarded_bytes=discarded_bytes,
        timeout_s=resolved_timeout,
    )


async def _pump_stream(
    reader: asyncio.StreamReader | None,
    writer: asyncio.StreamWriter | None,
    *,
    read_size: int = _READ_SIZE,
) -> None:
    """Stream stdout into stdin with backpressure via ``drain``.

    When the downstream stdin closes early (for example because the next stage
    terminates), this helper continues draining stdout to avoid deadlocking
    upstream stages. Cancellation while pumping propagates unchanged; the
    shared measurement records it before it does.
    """

    async def transfer(
        measurement: _StreamOperationMeasurement | None,
    ) -> StreamOperationOutcome:
        """Relay the hop and close the writer whatever the relay does."""
        outcome = StreamOperationOutcome.EOF
        try:
            if reader is not None:
                outcome = await _relay_chunks(
                    reader,
                    writer,
                    read_size=read_size,
                    measurement=measurement,
                )
        finally:
            _LOGGER.debug("stream_writer_close_start")
            await _close_stream_writer(writer)
        return outcome

    await _measure_stream_operation(
        StreamOperation.PIPELINE_TRANSFER,
        exec_id=_current_pump_event_exec_id(),
        work=transfer,
    )


async def _relay_chunks(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    *,
    read_size: int = _READ_SIZE,
    measurement: _StreamOperationMeasurement | None = None,
) -> StreamOperationOutcome:
    """Copy chunks downstream; drain to EOF with no writer, bounded after a close.

    A bounded drain that reaches EOF is the ordinary early-close outcome. One
    that times out leaves the upstream reader attached but unread, so the reader
    release is attempted before returning: the producer then normally meets a
    broken pipe instead of a pipe buffer that never drains. That release is
    best-effort, so a configured pipeline timeout still bounds completion when
    the producer survives the broken pipe or the close is skipped or fails.

    Returns
    -------
    StreamOperationOutcome
        ``EOF`` without a writer, ``DOWNSTREAM_CLOSED`` when the post-close
        drain finished, or ``POST_CLOSE_DRAIN_TIMEOUT`` when it timed out and
        the reader release was attempted.
    """
    if writer is None:
        await _drain_stream_reader(
            reader,
            _DrainProgress(measurement=measurement),
            read_size=read_size,
        )
        return StreamOperationOutcome.EOF
    while True:
        chunk = await reader.read(read_size)
        _record_stream_read(measurement, chunk)
        if not chunk:
            return StreamOperationOutcome.EOF
        if await _write_to_stream_writer(writer, chunk) is _WriteOutcome.CLOSED:
            break
    return await _settle_downstream_close(
        reader,
        read_size=read_size,
        measurement=measurement,
    )


async def _drain_stream_reader_bounded(
    reader: asyncio.StreamReader,
    *,
    read_size: int = _READ_SIZE,
) -> int:
    """Best-effort drain after downstream closure without waiting forever."""
    discarded_bytes, _ = await _drain_stream_reader_bounded_result(
        reader,
        read_size=read_size,
    )
    return discarded_bytes


async def _write_to_stream_writer(
    writer: asyncio.StreamWriter,
    chunk: bytes,
) -> _WriteOutcome:
    """Write a chunk; report whether the caller-owned downstream writer stays open."""
    try:
        writer.write(chunk)
        await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        _LOGGER.debug(
            "stream_write_closed bytes=%s",
            len(chunk),
            extra={"cuprum_attempted_bytes": len(chunk)},
        )
        return _WriteOutcome.CLOSED
    return _WriteOutcome.OPEN


async def _close_stream_writer(writer: asyncio.StreamWriter | None) -> None:
    """Close a writer, swallowing errors from already-closed pipes."""
    if writer is None:
        return
    try:
        writer.write_eof()
    except (
        AttributeError,
        NotImplementedError,
        BrokenPipeError,
        ConnectionResetError,
    ) as exc:
        _log_suppressed_stream_close_error(_WRITER_CLOSE_EVENT, "write_eof", exc)
    try:
        writer.close()
    except (BrokenPipeError, ConnectionResetError) as exc:
        _log_suppressed_stream_close_error(_WRITER_CLOSE_EVENT, "close", exc)
        return
    wait_closed = getattr(writer, "wait_closed", None)
    if wait_closed is None:
        return
    try:
        await wait_closed()
    except (
        AttributeError,
        NotImplementedError,
        BrokenPipeError,
        ConnectionResetError,
    ) as exc:
        _log_suppressed_stream_close_error(_WRITER_CLOSE_EVENT, "wait_closed", exc)


def _log_suppressed_stream_close_error(
    event: str,
    operation: str,
    exc: BaseException,
) -> None:
    """Log a cleanup error that cannot safely be raised during pipe teardown."""
    _LOGGER.debug(
        "%s operation=%s error=%s",
        event,
        operation,
        type(exc).__name__,
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={
            "cuprum_operation": operation,
            "cuprum_error_type": type(exc).__name__,
        },
    )


__all__ = [
    "_POST_CLOSE_DRAIN_TIMEOUT_S",
    "_READ_SIZE",
    "_DrainProgress",
    "_WriteOutcome",
    "_close_stream_writer",
    "_current_read_size",
    "_drain_stream_reader",
    "_drain_stream_reader_bounded",
    "_log_suppressed_stream_close_error",
    "_pump_stream",
    "_relay_chunks",
    "_release_stream_reader_transport",
    "_settle_downstream_close",
    "_settle_native_hop",
    "_write_to_stream_writer",
]
