"""Build the run-owned worker from resolved stream destinations and sink ownership.

Command and pipeline configuration use this composition point to share one FIFO,
worker admission and setup callbacks. Production runs use the interpreter-wide
_DELIVERY_POOL through the default resources at this boundary.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum import _bounded_delivery
from cuprum._delivery_admission import _DELIVERY_POOL
from cuprum.echo_events import EchoStream

if typ.TYPE_CHECKING:
    from cuprum._bounded_delivery import (
        BoundedDelivery,
        _DeliveryDestination,
        _DeliveryWorker,
    )
    from cuprum._sink_lifecycle import _SinkBracket
    from cuprum.sh import RunOutputOptions


_DEFAULT_RESOURCES = _bounded_delivery._DeliveryResources(_DELIVERY_POOL)


def _configure_delivery(
    output: RunOutputOptions,
    destinations: tuple[_DeliveryDestination, _DeliveryDestination],
    *,
    bracket: _SinkBracket,
    resources: _bounded_delivery._DeliveryResources | None = None,
) -> _DeliveryWorker | None:
    """Attach one lazy owner only for runs that can present output."""
    if output.delivery is None or not _has_presentation(output):
        return None
    return _attach_delivery_worker(
        output.delivery,
        destinations,
        bracket=bracket,
        resources=resources,
    )


def _has_presentation(output: RunOutputOptions) -> bool:
    """Detect configured presentation independently of capture and timeout."""
    return any((
        any(output.resolved_echo),
        output.sink is not None,
        output.idle_after is not None,
    ))


def _attach_delivery_worker(
    delivery: BoundedDelivery,
    destinations: tuple[_DeliveryDestination, _DeliveryDestination],
    *,
    bracket: _SinkBracket,
    resources: _bounded_delivery._DeliveryResources | None = None,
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
    stdout_destination, stderr_destination = destinations
    routes = {
        EchoStream.STDOUT: stdout_destination,
        EchoStream.STDERR: stderr_destination,
    }
    opening = bracket.opening
    worker = _bounded_delivery._DeliveryWorker(
        destinations=routes,
        max_queued_bytes=delivery.max_queued_bytes,
        resources=dc.replace(
            resources or _DEFAULT_RESOURCES, operation_lock=bracket.writer_lock
        ),
        startup=None if opening is None else opening.bind_destinations(routes),
    )
    bracket.attach_worker(worker)
    return worker
