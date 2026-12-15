"""Recovering a settled stream's text when the settlement expires.

A bounded settlement that ran out of time still owes the caller whatever its
streams had already captured. Each stream is read independently: a reader that
suppresses cancellation must not hold the run past the timeout it is being
reported for, and must not discard its neighbour's completed capture either.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._stream_drain import _decode_consumer_drains
from cuprum._subprocess_stream_post_exit import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum._subprocess_stream_deadline import _CollectionContext
    from cuprum._subprocess_wait_types import _Consumer, _ConsumerPair

__all__ = ["_settled_consumer_payloads", "_settled_consumer_results"]


async def _settled_consumer_payloads(
    ctx: _CollectionContext,
) -> tuple[str | bytes | None, str | bytes | None]:
    """Return the payloads of streams whose consumers already settled.

    A consumer that was cancelled while its callback parked contributes the
    empty capture its stream's policy owed, so its neighbour's completed text
    keeps its own position in the reported timeout. Each stream settles
    independently: a reader that suppresses cancellation must not hold the run
    past the timeout it is being reported for, and must not discard the other
    stream's completed capture either.

    Returns
    -------
    tuple[str | bytes | None, str | bytes | None]
        The settled stdout and stderr payloads, in stream order.
    """
    await _cancel_and_bound_consumers(ctx.tasks.consumers)
    results = _settled_consumer_results(ctx.tasks.consumers)
    drains = _decode_consumer_drains(
        results,
        context=_drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
    )
    return drains[0].payload, drains[1].payload


async def _cancel_and_bound_consumers(consumers: _ConsumerPair) -> None:
    """Cancel unfinished consumers and observe them for the cleanup window."""
    for consumer in consumers:
        if consumer is not None and not consumer.done():
            consumer.cancel()
    pending = {consumer for consumer in consumers if consumer is not None}
    if pending:
        await asyncio.wait(pending, timeout=_INCOMPLETE_CLEANUP_DRAIN_S)


def _settled_consumer_results(
    consumers: _ConsumerPair,
) -> tuple[_CapturedDrain | None, _CapturedDrain | None]:
    """Return each consumer's capture, or ``None`` where it did not settle.

    The bound and the read are separate so a stream parked past the cleanup
    window reads as unsettled without hiding the neighbour that did finish.

    Returns
    -------
    tuple[_CapturedDrain | None, _CapturedDrain | None]
        The stdout and stderr captures, in stream order.
    """
    stdout, stderr = consumers
    return _settled_result(stdout), _settled_result(stderr)


def _settled_result(consumer: _Consumer) -> _CapturedDrain | None:
    """Return one consumer's capture, or ``None`` when it did not settle."""
    if consumer is None or not consumer.done():
        return None
    if consumer.cancelled():
        # A cancelled reader contributes no capture; the decode step supplies
        # the empty capture its stream's policy owed.
        return None
    if consumer.exception() is not None:
        # A reader that failed contributes no capture either. Its failure is
        # already reported on the run's own path; this route exists to report
        # the timeout the caller is owed.
        return None
    return consumer.result()
