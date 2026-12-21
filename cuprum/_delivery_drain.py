"""Wait for the run-owned delivery worker to drain without blocking the event loop.

The async command and pipeline teardown paths use this bridge to await the
worker's completion future within the remaining settlement allowance.
"""

from __future__ import annotations

import asyncio
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._bounded_delivery import _DeliveryWorker


async def _drain_delivery(worker: _DeliveryWorker, grace: float) -> None:
    """Stop admission and snapshot outstanding work at the shared expiry."""
    completion, remaining = worker.begin_drain(grace)
    try:
        if completion is not None and remaining:
            # A timeout must leave the worker free to signal a late return.
            await asyncio.wait({asyncio.wrap_future(completion)}, timeout=remaining)
    finally:
        worker.close(0.0)
