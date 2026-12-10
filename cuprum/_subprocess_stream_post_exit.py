"""The post-exit phase of a streamed single-command run.

Split from ``cuprum._subprocess_stream_run`` because the boundary between the
child's exit and its completed gather is a phase of its own with its own
hazards, and it is the part of that module whose correctness is least obvious
from reading a run loop top to bottom.

Every await in this phase can be cancelled and each needs the same aftermath,
so each one is written to hand its failure to a coordinator rather than to
repair it locally. Two of them are here:

- :func:`_settle_owned_group_before_draining` terminates a group the run owns,
  because the direct child exiting is not settlement while a descendant still
  holds the write end of the run's pipes.
- :func:`_await_stdin_writer` waits for the writer that closes the child's
  stdin, which must finish before the consumers are gathered.

The third, the exit wait itself, lives in
``cuprum._subprocess_stream_exit`` and this module does not restate it. A
second copy here would be a binding no call path resolves, and the run module
imports the one from the exit module.

``cuprum._subprocess_stream_run`` re-imports both helpers, and that re-import is
load-bearing rather than cosmetic: the callers of ``_await_stdin_writer`` and
``_settle_owned_group_before_draining`` remained behind in the run module, so
it is *its* globals those callers read. Re-importing keeps the names bound
there, which is what lets the teardown-boundary tests keep patching them on the
run module — where the production call path still resolves them.

This module is a leaf with respect to the run module: it imports nothing from
it, so the re-export direction is one-way and no cycle is introduced.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import time
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup, _terminate_all_shielded
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_stdin_reclaim import (
    _await_stdin_writer as _await_stdin_writer,
)
from cuprum._subprocess_timeout import _handle_stream_timeout
from cuprum._subprocess_wait import _drain_context
from cuprum._teardown_policy import _TeardownPolicy

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._capture_types import CaptureSink
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stream_deadline import _CollectionContext, _Reconcile
    from cuprum._subprocess_wait_types import _DrainPair, _RunTaskOwnership


async def _settle_owned_group_before_draining(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> None:
    """Terminate the run's owned group so the drain that follows can reach EOF.

    Once the direct child has exited, this module still has stream consumers to
    collect. For an owning run that exit is not settlement: a descendant the
    child left behind is still in the group, still holds the write end of the
    run's pipes, and no signal aimed at the leader can reach it. Draining first
    would spend the bounded capture grace on readers that cannot reach EOF and
    then discard output the descendant was still producing.

    So the group is settled on every teardown that would otherwise be blocked
    by it, and it lives here rather than beside any one run shape because
    three of them call it: the streamed run before its gather, the line stream
    before its post-exit drain, and the direct run's teardown — which reclaims
    its writer first and settles the group second, hence the ordering note
    below. Two neighbouring shapes answer the same question without calling
    it. The owned handle has its own helper in
    :mod:`cuprum._process_handle.coordinator`, which takes the handle's record
    rather than a bundle; pipelines reach the capped wait through
    ``_terminate_all_shielded``, because they own several stage groups rather
    than one.

    Only the exit paths that are already tearing a run down settle. The
    success path of a direct run, whose child exited within its budget and
    whose writer finished, does not: descendants a caller deliberately left
    running are the caller's to manage, and killing the group there would
    contradict what ``run()`` promises. The direct run's own teardown reclaims
    the writer *first* and settles the group second, so the pair shares one
    shield; that order is the opposite of the gather-based paths, where
    settlement must precede a drain that would otherwise wait for EOF the
    descendant never provides.

    The teardown is shielded like every other one on a failure path, so a
    cancellation arriving during its grace period cannot skip the escalation.

    A run that does not own its group has nothing to do here — its only
    teardown target is the direct child, which has already exited on every path
    reaching this helper — so the call is skipped rather than made a no-op.
    """
    if not execution.owns_process_group:
        return
    await _terminate_all_shielded(
        (process,),
        _TeardownPolicy(
            execution.ctx.cancel_grace,
            owns_group=True,
        ),
        observations=(execution.observation,),
    )


# With no run deadline, active callback or producer work gets this long to
# settle before the EOF window applies. It is deliberately longer than the EOF
# window so a normal callback is not cancelled by the pipe guard.
_INCOMPLETE_WORK_SETTLE_S = 5.0


@dc.dataclass(slots=True)
class _WriterCompletion:
    """When the stdin writer finished, if it finished after the watch began."""

    finished_at: float | None = None
    cancelled: bool = False
    idle: asyncio.Event | None = None


def _reported_timeout(execution: _SubprocessExecution) -> float:
    """Return the timeout to report for a work-window expiry."""
    if execution.timeout is not None:
        return execution.timeout
    return _INCOMPLETE_WORK_SETTLE_S


def _watch_writer_completion(
    tasks: _RunTaskOwnership,
    execution: _SubprocessExecution,
) -> _WriterCompletion:
    """Record when the stdin writer finishes, from now on."""
    idle = asyncio.Event()
    completion = _WriterCompletion(idle=idle)
    writer = tasks.stdin_task
    if writer is None or writer.done():
        # No writer, or one that finished before the watch began, so nothing
        # it did can be late relative to a deadline checked after this point.
        completion.finished_at = 0.0
        idle.set()
        return completion
    clock: cabc.Callable[[], float] = getattr(
        getattr(execution, "observation", None),
        "monotonic_clock",
        time.monotonic,
    )

    def record(task: asyncio.Future[typ.Any]) -> None:
        """Record the writer's completion or cancellation."""
        completion.cancelled = task.cancelled()
        completion.finished_at = clock()
        idle.set()

    writer.add_done_callback(record)
    return completion


def _line_work_finished_late(execution: _SubprocessExecution) -> bool:
    """Return whether caller line work finished after the run's deadline.

    The consumer task's completion is not evidence either way: a descendant can
    hold the pipe open after every callback has run, so the task can finish late
    merely because cleanup released the pipe. Only the callback record shows
    whether line work itself overran. Echo is synchronous and cannot still be
    running once its chunk has been written.

    Returns
    -------
    bool
        ``True`` when a callback is running, cancelled, or finished late.
    """
    if getattr(execution, "on_line", None) is None:
        return False
    activity = execution.line_activity
    if activity.cancelled or activity.in_flight:
        return True
    if execution.timeout is None:
        return False
    last = activity.last_completed
    if last is None:
        return False
    return last > execution.started_at + execution.timeout


def _writer_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
) -> bool:
    """Return whether the stdin writer was still running at the deadline.

    Returns
    -------
    bool
        ``True`` when the writer is pending, cancelled, or finished late.
    """
    if writer.cancelled:
        return True
    if writer.finished_at is None:
        return True
    if execution.timeout is None:
        return False
    return writer.finished_at > execution.started_at + execution.timeout


def _io_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
) -> bool:
    """Return whether line or stdin work finished after the run deadline."""
    return _line_work_finished_late(execution) or _writer_finished_late(
        execution,
        writer,
    )


def _late_io_after_drain(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
) -> bool:
    """Return whether line or stdin work finished after the run deadline.

    The pre-drain check cannot see a callback for an unterminated line that
    only runs when the reader reaches end-of-file, so it is repeated after the
    drain while the allowance for a reader released by cleanup still applies
    to the settle window.

    Returns
    -------
    bool
        ``True`` when supervised line or stdin work finished late.
    """
    if not execution.supervises_descendants:
        return False
    return _io_finished_late(execution, writer)


async def _raise_if_io_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
    drains: _DrainPair,
    captures: tuple[CaptureSink | None, CaptureSink | None],
) -> None:
    """Raise the run timeout for late I/O after finalizing capture handles.

    A capture spill must be finalized before the timeout leaves this frame:
    the normal finalization after a completed drain is unreachable once the
    late-I/O check raises.
    """
    if not _late_io_after_drain(execution, writer):
        return
    await _shielded_cleanup(_finalize_capture_handles(drains, captures))
    _handle_stream_timeout(
        TimeoutError(),
        stdout_text=drains[0].payload,
        stderr_text=drains[1].payload,
        timeout=_reported_timeout(execution),
    )


# A run with no configured timeout is unbounded, so settled cleanup bounds its
# wait for a survivor-held pipe; the window keeps a stuck pipe from hanging it.
_INCOMPLETE_CLEANUP_DRAIN_S = 2.0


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
        # before the cancellation propagates.
        _cancel_settlement(settle, ctx.tasks)
        with contextlib.suppress(BaseException):
            await asyncio.shield(settle)
        raise
    finally:
        timer.cancel()
        with contextlib.suppress(BaseException):
            await timer
    if settle in done:
        return settle.result()
    return await _reclaim_expired_settlement(ctx, settle)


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
    _cancel_consumers(ctx.tasks)
    try:
        return await asyncio.wait_for(settle, _INCOMPLETE_CLEANUP_DRAIN_S)
    except TimeoutError:
        _cancel_settlement(settle, ctx.tasks)
        with contextlib.suppress(BaseException):
            await asyncio.shield(settle)
        return None
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is None or task.cancelling() == 0:
            # The settlement was cancelled, not the caller.
            return None
        _cancel_settlement(settle, ctx.tasks)
        with contextlib.suppress(BaseException):
            await asyncio.shield(settle)
        raise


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


__all__ = [
    "_WriterCompletion",
    "_await_stdin_writer",
    "_io_finished_late",
    "_late_io_after_drain",
    "_raise_if_io_finished_late",
    "_reported_timeout",
    "_settle_owned_group_before_draining",
    "_watch_writer_completion",
]
