"""The bounded reconciliation that follows a collection expiry.

A settled drain still races the run's work window. The settlement is shielded,
so a cancellation of the caller must not abandon the readers, captures, and
transports it holds, and an expired settlement must hand back whatever drains
it already has. These helpers live here so the post-exit activity records and
the drain state machine can share them without one module owning the other's
concerns.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_stream_post_exit import (
    _INCOMPLETE_CLEANUP_DRAIN_S,
    _INCOMPLETE_WORK_SETTLE_S,
)
from cuprum._subprocess_wait import _drain_context

_LOGGER = logging.getLogger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stream_deadline import _CollectionContext, _Reconcile
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership


def _settlement_bound(execution: _SubprocessExecution) -> float:
    """Return the bound for settling consumers during reconciliation."""
    if execution.timeout is None:
        return _INCOMPLETE_WORK_SETTLE_S
    remaining = _deadline_for_collection(execution)
    if remaining is None:
        return _INCOMPLETE_WORK_SETTLE_S
    # Even an expired run deadline gets the short settlement window, so a
    # fragment callback can finish and its captured output can be reported.
    return max(_INCOMPLETE_CLEANUP_DRAIN_S, remaining)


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
    settle = asyncio.ensure_future(
        reconcile(
            ctx.process,
            ctx.execution,
            ctx.tasks,
            _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=False),
        )
    )
    cancelled = await _await_bounded_work(settle)
    if settle.done() and not settle.cancelled():
        if cancelled is not None:
            # The drain finished while the caller's request was outstanding.
            # Its outcome is retrieved rather than re-raised, so a settlement
            # failure cannot replace the cancellation the caller is owed.
            _retrieve_outcome(settle)
            raise cancelled
        return settle.result()
    # The reconciliation was abandoned: cancel the consumers again, then close
    # the capture sinks the run created. An output transport belongs to the
    # process rather than to this reconciliation, so the routes that own one
    # release it themselves.
    _cancel_settlement(settle, ctx.tasks)
    await _release_captures(ctx)
    if cancelled is not None:
        raise cancelled
    return None


async def _reconcile_unbounded(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair:
    """Reconcile a run's tasks under the unbounded shield every other policy uses.

    This is the historical behaviour: a caller's cancellation is deferred until
    the drain finishes, with no cleanup allowance. It is kept for ``INHERIT``,
    ``OWN_GROUP``, ``lines()``, pipelines, and owned handles, whose contracts
    issue #779 leaves unchanged.

    Returns
    -------
    _DrainPair
        The drained results, records included. A caller's cancellation is
        re-raised only once the drain has settled.

    """
    settle = asyncio.ensure_future(
        reconcile(
            ctx.process,
            ctx.execution,
            ctx.tasks,
            _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=False),
        )
    )
    cancelled = await _await_unbounded_work(settle)
    if cancelled is not None:
        _retrieve_outcome(settle)
        raise cancelled
    return settle.result()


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


def _retrieve_outcome(settle: asyncio.Task[_DrainPair]) -> None:
    """Retrieve a finished settlement's outcome without re-raising it."""
    if settle.cancelled():
        return
    with contextlib.suppress(BaseException):
        settle.exception()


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


async def _reconcile_bounded(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile consumers under the work window, returning None on expiry."""
    settle = asyncio.ensure_future(
        reconcile(
            ctx.process,
            ctx.execution,
            ctx.tasks,
            _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
        )
    )
    timer = asyncio.ensure_future(asyncio.sleep(_settlement_bound(ctx.execution)))
    try:
        done, _ = await asyncio.wait(
            {settle, timer},
            return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        # A caller's cancellation must not leave the reconciliation running
        # behind a shield. Stop it, reclaim the consumers, and let it finish
        # before the cancellation propagates, even if the caller cancels again.
        # No release is needed here: the cancellation reaches the reconcile
        # coroutine, whose shielded finally closes the captures and transports
        # before it settles. Only a settlement abandoned while still running
        # outlives that teardown, and that case is the expiry branch's.
        _cancel_settlement(settle, ctx.tasks)
        await _await_settlement_after_cancellation(settle)
        raise
    finally:
        await _dispose_timer(timer)
    if settle in done:
        return settle.result()
    return await _reclaim_expired_settlement(ctx, settle)


async def _dispose_timer(timer: asyncio.Task[None]) -> None:
    """Cancel and await the reconciliation timer, preserving cancellation.

    The timer's own cancellation is expected and swallowed. A cancellation of
    the caller arriving during this disposal is not: letting it through keeps
    a run whose settlement already finished from returning a result after its
    caller asked it to stop. An earlier cancellation the caller already caught
    leaves the task's count non-zero, so only an increase across the await is
    a new request.

    Raises
    ------
    asyncio.CancelledError
        When a new cancellation arrived during the disposal.
    """
    task = asyncio.current_task()
    requested = task.cancelling() if task is not None else 0
    timer.cancel()
    try:
        await timer
    except asyncio.CancelledError:
        if task is not None and task.cancelling() > requested:
            raise


async def _reclaim_expired_settlement(
    ctx: _CollectionContext,
    settle: asyncio.Task[_DrainPair],
) -> _DrainPair | None:
    """Reclaim a settlement that outlived the work window.

    A cancelled reader may start a fragment callback while it unwinds, so the
    consumers are cancelled again before the settlement gets the short window
    to hand back whatever drains it already has.

    Returns
    -------
    _DrainPair | None
        The settlement's drains, or ``None`` when it did not finish.

    Raises
    ------
    asyncio.CancelledError
        When the caller's cancellation arrived before the window expired.
    """
    task = asyncio.current_task()
    requested = task.cancelling() if task is not None else 0
    _cancel_consumers(ctx.tasks)
    try:
        return await _settle_within_window(settle)
    except asyncio.CancelledError:
        if task is None or task.cancelling() == requested:
            # The settlement was cancelled, not the caller. An earlier handled
            # cancellation leaves the count non-zero, so only an increase
            # across this window is a new caller request.
            return None
        _cancel_settlement(settle, ctx.tasks)
        await _await_settlement_after_cancellation(settle)
        raise
    finally:
        if not settle.done():
            # The window expired with the settlement still parked. Abandon it
            # and let the run report an incomplete cleanup; `wait_for` would
            # instead wait for the cancelled settlement to finish, which a
            # reader that ignores cancellation never does.
            _cancel_settlement(settle, ctx.tasks)
            await _release_abandoned_run(ctx)


async def _release_abandoned_run(ctx: _CollectionContext) -> None:
    """Release an abandoned run's captures and parent-side output pipes.

    A settlement abandoned at the cleanup window never reaches its own
    teardown, which is where the spill files and output descriptors are
    normally closed. Neither close depends on the readers, so both run here
    rather than waiting for a reader that will not stop. Their failures are
    suppressed: the caller is already owed the timeout this route reports, and
    a cleanup failure must not replace it.
    """
    # Both releases are attempted even when the first fails, and neither is
    # allowed to swallow the caller's cancellation: an ordinary release failure
    # defers to the timeout this route reports, but a cancellation is a request
    # that the task stop and must still reach the caller.
    cancelled: asyncio.CancelledError | None = None
    for release in _release_steps(ctx):
        error = await _run_release(release)
        cancelled = cancelled or error
    if cancelled is not None:
        raise cancelled


async def _run_release(
    release: cabc.Callable[[], cabc.Awaitable[object]],
) -> asyncio.CancelledError | None:
    """Run one release step; report a cancellation without abandoning the rest."""
    try:
        await release()
    except asyncio.CancelledError as error:
        return error
    except Exception as error:
        # An ordinary release failure defers to the timeout this route reports,
        # but it is still recorded rather than vanishing.
        _LOGGER.debug("abandoned-run release failed", exc_info=error)
    return None


def _release_steps(
    ctx: _CollectionContext,
) -> tuple[cabc.Callable[[], cabc.Awaitable[object]], ...]:
    """Return the abandonment's release steps, captures then transports."""
    from cuprum._subprocess_startup_abandon import _release_output_transports

    return (
        lambda: _finalize_capture_handles((), ctx.tasks.captures),
        lambda: _release_output_transports(ctx.process, ctx.execution),
    )


async def _settle_within_window(
    settle: asyncio.Task[_DrainPair],
) -> _DrainPair | None:
    """Observe the settlement for one window; return ``None`` when it expired.

    ``asyncio.wait`` observes the task without cancelling it or waiting for it,
    so the window is a real bound even when a cancelled reader keeps running.
    A settlement that finished inside it hands back its drains; one that was
    cancelled on its own reports an expiry.

    Returns
    -------
    _DrainPair | None
        The settlement's drains, or ``None`` when the window expired.
    """
    done, _ = await asyncio.wait(
        {settle},
        timeout=_INCOMPLETE_CLEANUP_DRAIN_S,
    )
    if settle not in done or settle.cancelled():
        return None
    return settle.result()


async def _await_settlement_after_cancellation(
    settle: asyncio.Task[_DrainPair],
) -> None:
    """Wait for a cancelled settlement, bounded by the cleanup allowance.

    A further cancellation is absorbed rather than abandoning the run-owned
    readers, captures, and transports the settlement holds. The wait is still
    bounded: a reader that suppresses cancellation must not hold the caller's
    cancellation for ever, so the settlement gets the cleanup window and is
    abandoned when that expires. The caller's cancellation then propagates.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _INCOMPLETE_CLEANUP_DRAIN_S
    while not settle.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            settle.cancel()
            break
        try:
            await asyncio.wait({settle}, timeout=remaining)
        except asyncio.CancelledError:
            # A further cancellation of the caller is absorbed: cleanup runs
            # to completion before the first cancellation returns.
            continue
    if not settle.cancelled():
        # Retrieve any failure so it is not reported as unretrieved; the
        # cancellation already propagating is the outcome that matters.
        with contextlib.suppress(BaseException):
            settle.exception()


def _cancel_consumers(tasks: _RunTaskOwnership) -> None:
    """Cancel every run-owned consumer that is still pending."""
    for consumer in tasks.consumers:
        if consumer is not None:
            consumer.cancel()


def _cancel_settlement(
    settle: asyncio.Future[typ.Any],
    tasks: _RunTaskOwnership,
) -> None:
    """Cancel the settlement and every run-owned consumer again."""
    settle.cancel()
    _cancel_consumers(tasks)
