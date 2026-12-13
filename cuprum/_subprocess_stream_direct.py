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

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._subprocess_startup_abandon import _release_output_transports
from cuprum._subprocess_stdin_reclaim import _retrieve_task_outcome
from cuprum._subprocess_stream_post_exit import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._subprocess_stream_settlement import _cancel_settlement, _run_release
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    from cuprum._subprocess_stream_deadline import _CollectionContext, _Reconcile
    from cuprum._subprocess_wait_types import _DrainPair

_LOGGER = logging.getLogger(__name__)


def _start_settle(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> asyncio.Task[_DrainPair]:
    """Start the reconciliation as a task this module can observe."""
    return asyncio.ensure_future(
        reconcile(
            ctx.process,
            ctx.execution,
            ctx.tasks,
            _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=False),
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
    # The reconciliation was abandoned. Its own shielded teardown — the only
    # other place the pipes and spill files are closed — never runs, so both
    # are released here: the consumers are cancelled again, the capture sinks
    # are closed, and the process is asked to release its output transports.
    # Closing is idempotent, so a route that also releases its own pipes is
    # unaffected.
    _cancel_settlement(settle, ctx.tasks)
    await _release_captures(ctx)
    await _release_transports(ctx)
    if cancelled is not None:
        raise cancelled
    return None


async def _release_transports(ctx: _CollectionContext) -> None:
    """Ask the process to release the pipes the abandoned run stopped reading.

    A cancellation arriving during the close is re-raised once it has been
    attempted, so the caller's request is never replaced by the release.
    """
    cancelled = await _run_release(
        lambda: _release_output_transports(ctx.process, ctx.execution)
    )
    if cancelled is not None:
        raise cancelled


async def _reconcile_unbounded(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile a run's tasks under the unbounded shield every other policy uses.

    This is the historical behaviour: a caller's cancellation is deferred until
    the drain finishes, with no cleanup allowance. It is kept for ``INHERIT``,
    ``OWN_GROUP``, ``lines()``, pipelines, and owned handles, whose contracts
    issue #779 leaves unchanged.

    Returns
    -------
    _DrainPair | None
        The drained results, records included. The ``None`` case is
        unreachable here and exists so both routes share one return type.
    """
    settle = _start_settle(ctx, reconcile)
    cancelled = await _await_unbounded_work(settle)
    return _settled_or_cancelled(settle, cancelled)


async def _await_unbounded_work(
    settle: asyncio.Task[_DrainPair],
) -> asyncio.CancelledError | None:
    """Wait for *settle* with no bound, absorbing a caller cancellation.

    A cancellation of this wait is handed back rather than raised, so the
    caller's cancellation still propagates only once the drain it shielded has
    finished. That is the unbounded shield the other policies have always had.

    Returns
    -------
    asyncio.CancelledError | None
        The first cancellation the wait absorbed, or ``None`` when it was not
        cancelled.
    """
    cancelled: asyncio.CancelledError | None = None
    while not settle.done():
        try:
            await asyncio.wait({settle})
        except asyncio.CancelledError as error:
            cancelled = cancelled or error
    return cancelled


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


async def _release_captures(ctx: _CollectionContext) -> None:
    """Close the capture sinks an abandoned reconciliation left open.

    A cancellation arriving during the close is re-raised once the close has
    been attempted, so the caller's request is never replaced by the release.
    """
    cancelled = await _run_release(
        lambda: _finalize_capture_handles((), ctx.tasks.captures)
    )
    if cancelled is not None:
        raise cancelled
