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
from cuprum._process_lifecycle import _shielded_cleanup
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


async def _reconcile_bounded(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile consumers under the work window, returning None on expiry.

    The bound applies only to ``SUPERVISE_DESCENDANTS``. ``INHERIT`` and
    ``OWN_GROUP`` keep the capture-aware, unbounded reconciliation they have
    always had on this route, because issue #779 requires those policies'
    behaviour to stay exactly as it is; bounding them would report empty stdout
    for a run whose callback was still active past the allowance.

    Returns
    -------
    _DrainPair | None
        The drained results, or ``None`` when the supervised allowance expired.
    """
    if not getattr(ctx.execution, "supervises_descendants", False):
        # Deferred: the direct module imports this one for its release helpers,
        # so a module-level import here would close the cycle at load time.
        from cuprum._subprocess_stream_direct import _reconcile_unbounded

        return await _reconcile_unbounded(ctx, reconcile)
    settle = asyncio.ensure_future(
        _release_after_drain(
            reconcile(
                ctx.process,
                ctx.execution,
                ctx.tasks,
                _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
            ),
            ctx,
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
        #
        # The reconciliation runs under a shield, and that shield waits for its
        # inner task without a bound. A reader that suppresses cancellation
        # keeps that task in the consumer gather, so it never reaches capture
        # finalization or leaves the transport-release context — and the
        # caller's cancellation must not wait for it. The allowance bounds the
        # wait: once it expires with the settlement still running, the run is
        # abandoned exactly as an expired one is, and its captures and
        # transports are released before the cancellation propagates.
        _cancel_settlement(settle, ctx.tasks)
        await _await_settlement_after_cancellation(settle)
        if not settle.done():
            await _release_abandoned_run(ctx)
        raise
    finally:
        await _dispose_timer(timer)
    if settle in done:
        return settle.result()
    return await _reclaim_expired_settlement(ctx, settle)


async def _release_after_drain(
    drains: cabc.Awaitable[_DrainPair],
    ctx: _CollectionContext,
) -> _DrainPair:
    """Return a reconciliation's drains, releasing a parked writer first.

    Every completed-reconciliation route ends here, because each of them can
    finish while `_cancel_stdin_writer` has already spent its budget on a
    producer that is still parked: the first bounded wait, a settlement that
    finishes during the cleanup window, and the direct routes' allowance. The
    release is shielded and bounded so it cannot replace the drains the caller
    is owed.

    Returns
    -------
    _DrainPair
        The drains the reconciliation produced.
    """
    try:
        return await drains
    finally:
        await _shielded_cleanup(_release_parked_stdin(ctx))


async def _release_parked_stdin(ctx: _CollectionContext) -> None:
    """Close stdin when the reconciliation finished but its writer did not.

    `_cancel_stdin_writer` returns once its bounded wait expires even though the
    writer is still parked inside the producer, so the writer's own stdin close
    — which lives in the frame that finishes the write — never runs. The
    reconciliation can then finish on its consumers alone and report a clean
    drain while the parent-side pipe stays open to a descendant.

    Only the supervised policy is affected: the other policies keep the
    contract they have always had, and issue #779 requires that.

    A cancellation arriving during the close is re-raised once the close has
    been attempted, so the caller's request is never replaced by the drain.
    """
    if not getattr(ctx.execution, "supervises_descendants", False):
        return
    writer = getattr(ctx.tasks, "stdin_task", None)
    if writer is None or writer.done():
        return
    cancelled = await _run_release(lambda: _close_child_stdin(ctx))
    if cancelled is not None:
        raise cancelled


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
    #
    # The capture close is shielded because it is not restartable: a spill
    # handle marks itself closed before it awaits the file close, so a
    # cancellation landing inside that await would skip the unlink and leave
    # the file behind with no retry left. The transport close needs no shield —
    # closing a descriptor twice is a no-op — so it is attempted afterwards
    # either way.
    cancelled: asyncio.CancelledError | None = None
    stdin, captures, transports = _release_steps(ctx)
    error = await _run_release(lambda: _shielded_cleanup(captures()))
    cancelled = cancelled or error
    error = await _run_release(stdin)
    cancelled = cancelled or error
    error = await _run_release(transports)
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
) -> tuple[
    cabc.Callable[[], cabc.Awaitable[object]],
    cabc.Callable[[], cabc.Awaitable[object]],
    cabc.Callable[[], cabc.Awaitable[object]],
]:
    """Return the abandonment's release steps: stdin, captures, transports."""
    from cuprum._subprocess_startup_abandon import _release_output_transports

    return (
        lambda: _close_child_stdin(ctx),
        lambda: _finalize_capture_handles((), ctx.tasks.captures),
        lambda: _release_output_transports(ctx.process, ctx.execution),
    )


async def _close_child_stdin(ctx: _CollectionContext) -> None:
    """Close the child's stdin, releasing the pipe if the close stalls.

    A stream that is already closing is *forced* rather than skipped. That
    state is an in-progress close owned by another frame — the shielded one
    `_release_after_drain` runs — and a graceful close can still be waiting for
    buffered bytes to reach a reader end that never drains. Skipping it would
    leave the descriptor to that other frame, which may not run again before
    the run returns.

    A writer that finished cleanly has already released its transport, so the
    forced release there is the same best-effort abort a completed close makes
    of an already-closed pipe.
    """
    from cuprum._subprocess_stdin import _abort_stdin_transport, _close_stdin

    stdin = getattr(ctx.process, "stdin", None)
    if stdin is None:
        return
    if stdin.is_closing():
        _abort_stdin_transport(ctx.process, stdin)
        return
    await _close_stdin(ctx.process, stdin, ctx.execution.observation)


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
