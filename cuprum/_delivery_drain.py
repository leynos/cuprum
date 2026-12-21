"""Wait for presentation drain without admitting a second thread."""

from __future__ import annotations

import asyncio
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._bounded_delivery import _DeliveryWorker


async def _drain_delivery(worker: _DeliveryWorker, grace: float) -> None:
    """Stop admission and snapshot outstanding work at the shared expiry."""
    with worker._condition:
        worker._closing = True
        worker._condition.notify_all()
        started = worker._thread is not None
    try:
        remaining = worker._budget.remaining(grace)
        if started and remaining:
            # A timeout must leave the worker free to signal a late return.
            await asyncio.wait(
                {asyncio.wrap_future(worker._drained)}, timeout=remaining
            )
    finally:
        worker.close(0.0)
