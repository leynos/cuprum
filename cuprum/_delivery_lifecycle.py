"""Close run-owned output workers and publish their loop-side diagnostics.

The run closes its cuprum._bounded_delivery worker through cuprum._delivery_drain.
Shielding from cuprum._process_lifecycle keeps cancellation from bypassing the
loss snapshot. On the event loop we update _stream_drain_state diagnostics and
publish categorical echo_events through echo_observation.
"""

from __future__ import annotations

import typing as typ

from cuprum._bounded_delivery import (
    _DELIVERY_DRAIN_GRACE_S,
    _DeliveryPayload,
    _DeliveryWorker,
)
from cuprum._delivery_drain import _drain_delivery
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum.echo_events import (
    EchoErrorCategory,
    EchoEvent,
    EchoStream,
    RelayFallback,
)
from cuprum.echo_observation import _emit_echo_event

if typ.TYPE_CHECKING:
    from cuprum._delivery_payload import _DeliveryOffer
    from cuprum._stream_drain_state import _RelayDiagnostics


async def _close_delivery_worker(
    worker: _DeliveryWorker | None,
    *,
    drain_grace_s: float | None = None,
) -> tuple[RelayFallback, ...]:
    """Close one worker off-loop and publish each deferred diagnostic once."""
    if worker is None:
        return ()
    grace = _DELIVERY_DRAIN_GRACE_S if drain_grace_s is None else drain_grace_s
    return await _shielded_cleanup(_settle_delivery(worker, grace))


async def _settle_delivery(
    worker: _DeliveryWorker, grace: float
) -> tuple[RelayFallback, ...]:
    """Publish loss before propagating cancellation to the caller."""
    await _drain_delivery(worker, grace)
    result = worker.take_close_result()
    if result is None:
        return ()
    fallbacks = [
        _record_delivery_event(
            failure.stream,
            EchoErrorCategory.DELIVERY_ERROR,
            diagnostics=failure.diagnostics,
        )
        for failure in result.failures
    ]
    fallbacks.extend(
        _record_delivery_event(
            pending.stream,
            EchoErrorCategory.UNDELIVERED,
            dropped_bytes=pending.byte_count,
            diagnostics=pending.diagnostics,
        )
        for pending in result.undelivered_bytes
    )
    return tuple(fallbacks)


def _queue_idle_diagnostic(
    worker: _DeliveryWorker,
    diagnostics: _RelayDiagnostics,
    line: str,
) -> None:
    """Queue one generated idle line through the run's stderr FIFO."""
    offer = worker.admit_and_enqueue(
        EchoStream.STDERR,
        _DeliveryPayload(value=line, source_bytes=len(line.encode("ascii"))),
        flush=True,
        diagnostics=diagnostics,
    )
    _report_refusal(EchoStream.STDERR, offer, diagnostics)


def _report_refusal(
    stream: EchoStream,
    offer: _DeliveryOffer,
    diagnostics: _RelayDiagnostics,
) -> None:
    """Record the refusal category and any bytes lost on a rejected offer."""
    if offer.category is not None and offer.lost_bytes:
        _record_delivery_event(
            stream,
            offer.category,
            dropped_bytes=offer.lost_bytes,
            diagnostics=diagnostics,
        )


def _record_delivery_event(
    stream: EchoStream,
    category: EchoErrorCategory,
    *,
    dropped_bytes: int | None = None,
    diagnostics: _RelayDiagnostics | None = None,
) -> RelayFallback:
    """Record categorical delivery loss on the loop-owned diagnostics path."""
    fallback = RelayFallback(stream=stream, error_category=category)
    if diagnostics is not None:
        diagnostics.record(
            fallback,
            dropped_bytes=dropped_bytes or 0,
        )
    _emit_echo_event(
        EchoEvent(
            stream=stream,
            error_category=category,
            dropped_bytes=dropped_bytes,
        ),
    )
    return fallback


__all__ = ["_close_delivery_worker", "_queue_idle_diagnostic"]
