"""Build the run-owned worker from resolved stream destinations and sink ownership.

Command and pipeline configuration use this composition point to share one FIFO,
worker admission and setup callbacks. Production runs use the interpreter-wide
_DELIVERY_POOL supplied by the worker constructor.
"""

from __future__ import annotations

import typing as typ

from cuprum import _bounded_delivery
from cuprum.echo_events import EchoStream

if typ.TYPE_CHECKING:
    from cuprum._bounded_delivery import (
        BoundedDelivery,
        _DeliveryDestination,
        _DeliveryWorker,
    )
    from cuprum._sink_lifecycle import _SinkBracket
    from cuprum.sh import RunOutputOptions


def _configure_delivery(
    output: RunOutputOptions,
    stdout: _DeliveryDestination,
    stderr: _DeliveryDestination,
    *,
    bracket: _SinkBracket,
) -> _DeliveryWorker | None:
    """Attach one lazy owner only for runs that can present output."""
    if output.delivery is None or not _has_presentation(output):
        return None
    return _attach_delivery_worker(output.delivery, stdout, stderr, bracket=bracket)


def _has_presentation(output: RunOutputOptions) -> bool:
    """Detect configured presentation independently of capture and timeout."""
    return any((
        any(output.resolved_echo),
        output.sink is not None,
        output.idle_after is not None,
    ))


def _attach_delivery_worker(
    delivery: BoundedDelivery,
    stdout_destination: _DeliveryDestination,
    stderr_destination: _DeliveryDestination,
    *,
    bracket: _SinkBracket,
) -> _DeliveryWorker:
    """Build the shared worker from enabled options and resolved sinks.

    Command and pipeline setup own destination resolution, disabled-option
    handling, and setup-failure cleanup. This helper centralizes only the
    worker's common stream mapping and byte-capacity construction.

    Returns
    -------
    _DeliveryWorker
        The run-owned worker configured for the resolved stream destinations.
    """
    if bracket.opening is not None:
        bracket.opening.destinations = {
            EchoStream.STDOUT: stdout_destination,
            EchoStream.STDERR: stderr_destination,
        }
    worker = _bounded_delivery._DeliveryWorker(
        destinations={
            EchoStream.STDOUT: stdout_destination,
            EchoStream.STDERR: stderr_destination,
        },
        max_queued_bytes=delivery.max_queued_bytes,
        startup=(lambda: True)
        if bracket.opening is None
        else bracket.opening.startup.run,
    )
    worker.bind_operation_lock(bracket.writer_lock)
    bracket.attach_worker(worker)
    return worker
