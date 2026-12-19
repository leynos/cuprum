"""Drain the buffered prefix while the native hand-off holds its pair.

The pair is acquired before the first suspension, then held across the
buffered drain, so the drain is the window in which a failure must give the
pair back. This module owns that window and every way it can end, keeping the
release identical on all of them: the pair closes exactly once, the reader
resumes, and the bounded hand-off outcome names what actually happened.

It also owns the close of a pair that never reached activation, because that is
the same gesture: a release that happens before any submission. Activation
fails after the drain has succeeded, so its caller asks this module for it
rather than repeating the close order there.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._pipeline_stream_fds import (
    _close_native_pump_worker_fd,
    _NativePumpWorkerFds,
    _ReaderPause,
    _resume_reader_transport,
)
from cuprum.pump_events import RustPumpHandoffOutcome
from cuprum.pump_observation import (
    _emit_rust_pump_hold,
    _settle_hold_outcome,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _close_unactivated_rust_pump_fds(worker_fds: _NativePumpWorkerFds) -> None:
    """Close an acquired pair that never reached blocking activation."""
    try:
        _close_native_pump_worker_fd(worker_fds.reader_fd)
    finally:
        _close_native_pump_worker_fd(worker_fds.writer_fd)


def _release_unactivated_pair(
    worker_fds: _NativePumpWorkerFds,
    reader_pause: _ReaderPause,
    outcome: RustPumpHandoffOutcome,
) -> None:
    """Close the unactivated pair, resume the reader, and settle ``outcome``."""
    _close_unactivated_rust_pump_fds(worker_fds)
    _resume_reader_transport(reader_pause.resume)
    _settle_hold_outcome(outcome)


async def _drain_before_rust_pump_submission(
    worker_fds: _NativePumpWorkerFds,
    reader_pause: _ReaderPause,
    drain: cabc.Callable[[], cabc.Awaitable[bool]],
) -> bool:
    """Drain the buffered prefix while holding the acquired pair.

    A failed or cancelled drain never falls back: the pair closes, the reader
    resumes, and the error travels. ``drain`` is injected to keep its test seam
    with the coordinator owning the ordering.

    Each failure carries its own bounded outcome, because an operator reading
    the hand-off counter has different questions for each. ``DRAIN_CANCELLED``
    is the caller's own ``CancelledError`` reaching the drain, ``DRAIN_FAILED``
    is an error the drain itself raised, and ``HOLD_OBSERVER_SHUTDOWN`` is a
    shutdown signal from a hold observer raised while the acquisition was being
    published, before the drain began. Publishing that acquisition is a
    separate guarded step: the observer's signal is not a drain failure, and
    reporting it as one would hide the drain never having started.

    Returns
    -------
    bool
        Whether the drained prefix found the downstream already gone. The
        caller must not submit a worker then: the close is already known, and
        the bounded settle is the only thing left to run.

    Raises
    ------
    asyncio.CancelledError
        When the caller cancels the drain. The pair is released and the
        cancellation re-raised, so the hop settles without a submission.
    """
    try:
        # Publication can itself raise the shutdown signal this guard handles.
        _emit_rust_pump_hold(1)
    except BaseException:
        _release_unactivated_pair(
            worker_fds,
            reader_pause,
            RustPumpHandoffOutcome.HOLD_OBSERVER_SHUTDOWN,
        )
        raise
    try:
        downstream_closed = await drain()
    except asyncio.CancelledError:
        _release_unactivated_pair(
            worker_fds,
            reader_pause,
            RustPumpHandoffOutcome.DRAIN_CANCELLED,
        )
        raise
    except BaseException:
        _release_unactivated_pair(
            worker_fds,
            reader_pause,
            RustPumpHandoffOutcome.DRAIN_FAILED,
        )
        raise
    return downstream_closed


def _complete_settled_future(settled: asyncio.Future[None]) -> None:
    """Complete a paused-reader settlement unless cancellation already did."""
    if not settled.done():
        settled.set_result(None)


async def _settle_paused_reader_callbacks() -> None:
    """Let callbacks queued before a transport pause finish filling its buffer."""
    loop = asyncio.get_running_loop()
    settled: asyncio.Future[None] = loop.create_future()
    loop.call_soon(_complete_settled_future, settled)
    await settled


async def _drain_reader_buffer(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
) -> bool:
    """Deliver asyncio-buffered bytes before handing its descriptor to Rust.

    Returns
    -------
    bool
        Whether the write found the downstream already gone. A pipeline hop
        must not submit a worker then: the worker's next read is the
        unbounded one this whole path exists to avoid, so the close has to be
        settled from here instead.
    """
    await _settle_paused_reader_callbacks()
    # The raw descriptor cannot replay bytes the StreamReader already owns.
    # ``getattr`` leaves the native path available on compatible reader types
    # without this CPython implementation detail.
    buffered: bytearray | None = getattr(reader, "_buffer", None)
    if not buffered:
        return False
    downstream_closed = False
    try:
        if writer is not None:
            writer.write(bytes(buffered))
            await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The close is reported, not swallowed: on the pipeline contract the
        # worker would otherwise block on a read nothing will ever satisfy.
        downstream_closed = True
    finally:
        buffered.clear()
    return downstream_closed
