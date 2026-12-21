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

from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S, _retrieve_task_outcome
from cuprum._fail_open_logging import _emit_record
from cuprum._stream_late_io import _INCOMPLETE_WORK_SETTLE_S
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_stream_release import (
    _close_child_stdin as _close_child_stdin,
)
from cuprum._subprocess_stream_release import (
    _release_abandoned_run as _release_abandoned_run,
)
from cuprum._subprocess_stream_release import (
    _release_after_drain as _release_after_drain,
)
from cuprum._subprocess_stream_release import (
    _release_parked_stdin as _release_parked_stdin,
)
from cuprum._subprocess_stream_release import (
    _release_steps as _release_steps,
)
from cuprum._subprocess_stream_release import (
    _run_release as _run_release,
)
from cuprum._subprocess_wait import _drain_context

_LOGGER = logging.getLogger(__name__)


def _report_abandoned_settlement(
    logger: logging.Logger,
    *,
    pid: int | None,
    allowance_s: float,
) -> None:
    """Report a settlement abandoned when its cleanup allowance expired.

    The record intentionally omits captured payloads and exception text: those
    belong to the caller's output, not to a bounded warning.
    """
    _emit_record(
        logger,
        logging.WARNING,
        ("reconciliation_abandoned_at_cleanup_allowance", ()),
        extra={
            "cuprum_pid": pid,
            "cuprum_cleanup_allowance_s": allowance_s,
        },
    )


if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stream_reconcile import _Reconcile
    from cuprum._subprocess_wait_types import (
        _CollectionContext,
        _DrainPair,
        _RunTaskOwnership,
    )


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
    settle = asyncio.ensure_future(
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
    settle.add_done_callback(_retrieve_task_outcome)
    return settle


async def _reconcile_bounded(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile consumers under the work window, returning None on expiry.

    Returns
    -------
    _DrainPair | None
        The drained results, or ``None`` when the allowance expired. The
        caller recovers a settled stream's text on ``None``, so this route
        keeps its bound for every policy: it is what lets an expired callback
        be reported rather than awaited, and the recovery preserves the output
        either way.
    """
    settle = _start_settle(ctx, reconcile, preserve=True)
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
            _report_abandoned_settlement(
                _LOGGER,
                pid=ctx.pid,
                allowance_s=_INCOMPLETE_CLEANUP_DRAIN_S,
            )
            await _release_abandoned_run(ctx)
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
            await _abandon_settlement(
                settle,
                ctx,
                logger=_LOGGER,
                allowance_s=_INCOMPLETE_CLEANUP_DRAIN_S,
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


async def _abandon_settlement(
    settle: asyncio.Future[typ.Any],
    ctx: _CollectionContext,
    *,
    logger: logging.Logger,
    allowance_s: float,
) -> None:
    """Report, cancel, and release a settlement abandoned at its allowance."""
    _report_abandoned_settlement(
        logger,
        pid=ctx.pid,
        allowance_s=allowance_s,
    )
    _cancel_settlement(settle, ctx.tasks)
    await _release_abandoned_run(ctx)
