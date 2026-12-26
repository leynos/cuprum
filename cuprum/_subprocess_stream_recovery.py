"""Recovering a settled stream's text when the settlement expires.

A bounded settlement that ran out of time still owes the caller whatever its
streams had already captured. Each stream is read independently: a reader that
suppresses cancellation must not hold the run past the timeout it is being
reported for, and must not discard its neighbour's completed capture either.
"""

from __future__ import annotations

import typing as typ

from cuprum._stream_drain import _decode_consumer_drains
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum._subprocess_wait_types import (
        _CollectionContext,
        _Consumer,
        _ConsumerPair,
    )

__all__ = [
    "_cancel_and_collect_settled_payloads",
    "_settled_consumer_failure",
    "_settled_consumer_results",
]


def _cancel_and_collect_settled_payloads(
    ctx: _CollectionContext,
) -> tuple[str | bytes | None, str | bytes | None]:
    """Cancel unfinished consumers, then collect what has already settled.

    The name states the command because the cancel is part of the contract,
    not an implementation detail: the caller reaches this fallback after its
    own cleanup budget is spent, so asking each reader to stop is what makes
    the following read return. A consumer that was cancelled while its
    callback parked contributes the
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
    # The caller reaches this fallback only after a bounded settlement and its
    # reclamation wait have both expired, so the cleanup budget is already
    # spent: this route reads what has settled and must not open a second
    # window on top of it. Each consumer is asked to stop, then only the
    # results already available are read. A reader that is still parked
    # contributes the empty capture its stream's policy owed, exactly as it
    # would have at the end of any further wait.
    for consumer in ctx.tasks.consumers:
        if consumer is not None and not consumer.done():
            consumer.cancel()
    results = _settled_consumer_results(ctx.tasks.consumers)
    drains = _decode_consumer_drains(
        results,
        context=_drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
    )
    return drains[0].payload, drains[1].payload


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


def _settled_consumer_failure(consumers: _ConsumerPair) -> BaseException | None:
    """Read a settled consumer's own failure, excluding cancellation."""
    for consumer in consumers:
        if consumer is None or not consumer.done():
            continue
        if consumer.cancelled():
            continue
        failure = consumer.exception()
        if failure is not None:
            return failure
    return None
