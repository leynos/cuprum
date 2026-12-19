"""The direct reconciliation routes and their cleanup allowance.

The exit wait and the post-exit cancellation path reconcile the run's tasks
under a shield. For a supervised run that shield is bounded by one cleanup
allowance, so a callback that suppresses cancellation cannot hold the caller;
every other policy keeps the unbounded shield it has always had. This module
owns that choice, the bounded and unbounded waits behind it, and the release an
abandoned reconciliation still owes.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._subprocess_stdin_reclaim import _retrieve_task_outcome
from cuprum._subprocess_stream_settlement import (
    _cancel_settlement,
    _release_abandoned_run,
    _release_after_drain,
)
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    from cuprum._subprocess_stream_reconcile import _Reconcile
    from cuprum._subprocess_wait_types import _CollectionContext, _DrainPair

_LOGGER = logging.getLogger(__name__)


def _start_settle(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
    *,
    preserve: bool = False,
) -> asyncio.Task[_DrainPair]:
    """Start the reconciliation, closing a parked writer's stdin when it ends.

    The release lives here rather than at each return site because there are
    several — a settlement that completes on the first wait, one that finishes
    during the cleanup window, and one that is abandoned — and every one of them
    can finish while `_cancel_stdin_writer` has already spent its budget on a
    producer that is still parked. Wrapping the coroutine covers them once.

    *preserve* is the caller's choice of drain context, not this helper's: the
    routes that re-raise some other error settle without capturing, while the
    collection-expiry route for a legacy policy keeps the text its
    ``TimeoutExpired`` reports.

    Returns
    -------
    asyncio.Task[_DrainPair]
        The reconciliation task, which releases a parked writer before it
        settles.
    """
    return asyncio.ensure_future(
        _release_after_drain(
            reconcile(
                ctx.process,
                ctx.execution,
                ctx.tasks,
                _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=preserve),
            ),
            ctx,
        )
    )


def _settled_or_cancelled(
    settle: asyncio.Task[_DrainPair],
    cancelled: asyncio.CancelledError | None,
) -> _DrainPair | None:
    """Report a finished settlement, or ``None`` when it must be abandoned.

    A cancellation the caller asked for while the drain was finishing is
    re-raised after the settlement's own outcome is retrieved, so a settlement
    failure can never replace the cancellation the caller is owed.

    Returns
    -------
    _DrainPair | None
        The drained results, or ``None`` when the settlement did not finish and
        the caller must abandon and release it.
    """
    if not settle.done() or settle.cancelled():
        return None
    if cancelled is not None:
        _retrieve_task_outcome(settle)
        raise cancelled
    return settle.result()


async def _reconcile_within_allowance(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile a run's tasks within one cleanup allowance.

    The exit-wait and post-exit cancellation routes reconcile under a shield so
    a caller's cancellation cannot abandon the readers mid-drain, and a second
    cancellation arriving during that work must not end the helper before the
    drain is reached either. That shield is a guarantee only while the
    reconciliation can finish: a callback that suppresses cancellation would
    otherwise hold the caller indefinitely.

    The allowance applies only to ``SUPERVISE_DESCENDANTS``. ``INHERIT`` and
    ``OWN_GROUP`` keep the unbounded shield they have always had, because
    issue #779 requires those policies' behaviour to stay exactly as it is;
    ``lines()``, pipelines, and owned handles continue to use the unbounded
    drain for the same reason.

    So on a supervised run a cancellation is absorbed while the work runs, the
    work gets the allowance, and a reconciliation still running at its end is
    abandoned — its readers are already cancelled — before the caller's
    cancellation propagates. Every other policy waits as it always did.

    Returns
    -------
    _DrainPair | None
        The drained results, or ``None`` when the reconciliation was abandoned
        at the allowance.

    """
    if not getattr(ctx.execution, "supervises_descendants", False):
        return await _reconcile_unbounded(ctx, reconcile)
    settle = _start_settle(ctx, reconcile)
    cancelled = await _await_bounded_work(settle)
    settled = _settled_or_cancelled(settle, cancelled)
    if settled is not None:
        return settled
    # Report the abandonment once with the run's pid and the allowance that
    # expired. The record intentionally omits captured payloads and exception
    # text: those belong to the caller's output, not to a bounded warning.
    _LOGGER.warning(
        "reconciliation_abandoned_at_cleanup_allowance",
        extra={
            "cuprum_pid": ctx.pid,
            "cuprum_cleanup_allowance_s": _INCOMPLETE_CLEANUP_DRAIN_S,
        },
    )
    # The reconciliation was abandoned. Its own shielded teardown — the only
    # other place the pipes and spill files are closed — never runs, so both
    # are released here: the consumers are cancelled again, the capture sinks
    # are closed, and the process is asked to release its output transports.
    # Closing is idempotent, so a route that also releases its own pipes is
    # unaffected.
    _cancel_settlement(settle, ctx.tasks)
    await _release_abandoned_run(ctx)
    if cancelled is not None:
        raise cancelled
    return None


async def _reconcile_unbounded(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
    *,
    preserve: bool = False,
) -> _DrainPair:
    """Reconcile a run's tasks under the unbounded shield every other policy uses.

    This is the historical behaviour: the drain runs to completion with no
    cleanup allowance, and a caller's cancellation is deferred until it does.
    It is kept for ``INHERIT``, ``OWN_GROUP``, ``lines()``, pipelines, and
    owned handles, whose contracts issue #779 leaves unchanged.

    *preserve* forwards the caller's drain context: a collection-expiry route
    on a legacy policy asks for the text its ``TimeoutExpired`` reports, while
    the error routes settle without capturing.

    Returns
    -------
    _DrainPair
        The drained results, records included.
    """
    # Deliberately a direct await of the shielded task, not the bounded route's
    # settle-and-maybe-abandon dance: this route never abandons, so a
    # cancellation must reach the caller as a cancellation rather than be
    # reported as an abandoned drain. The old code awaited the same coroutine
    # here, which is what keeps these policies' behaviour unchanged.
    return await _shielded_cleanup(_start_settle(ctx, reconcile, preserve=preserve))


async def _await_bounded_work(
    settle: asyncio.Task[_DrainPair],
) -> asyncio.CancelledError | None:
    """Wait one cleanup allowance for *settle*, absorbing a cancellation.

    A cancellation of this wait is handed back rather than raised, so the
    caller can still abandon and release the work before it propagates. A
    further cancellation is absorbed the same way; the allowance is what keeps
    the absorption finite.

    Returns
    -------
    asyncio.CancelledError | None
        The first cancellation the wait absorbed, or ``None`` when it was not
        cancelled.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _INCOMPLETE_CLEANUP_DRAIN_S
    cancelled: asyncio.CancelledError | None = None
    while not settle.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait({settle}, timeout=remaining)
        except asyncio.CancelledError as error:
            cancelled = cancelled or error
    return cancelled
