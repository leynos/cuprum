"""The post-exit drain bound, decided from the run's own deadline.

The drain that follows a supervised command is bounded by what remains of the
run's deadline; cleanup is waited for outside that bound, but its time is not
granted back to line work or to the stdin writer. An incomplete cleanup keeps
its synthetic bound unless the run's earlier deadline owns the outcome, and a
reader released by cleanup is still allowed a brief settle window. The bound is
re-evaluated after the drain so a callback for an unterminated line cannot
finish late unnoticed.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_timeout import _handle_stream_timeout
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._capture_types import CaptureSink
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import (
        _DrainContext,
        _DrainPair,
        _RunTaskOwnership,
    )


# A run with no configured timeout is unbounded, so an incomplete cleanup
# bounds the post-exit drain itself to keep a stuck pipe from hanging it.
_INCOMPLETE_CLEANUP_DRAIN_S = 1.0
# A cleanup that outlasted the run's deadline still releases the pipes its
# descendants held. Readers woken by that release have already spent the I/O
# budget, but they need a brief settle window to finish; a consumer that is
# genuinely slow cannot finish inside it.
_EXPIRED_DEADLINE_SETTLE_S = 1.0
# With no run deadline, active callback or producer work gets this long to
# settle before the synthetic EOF bound applies. It is deliberately longer
# than the EOF window so a normal callback is not cancelled by the pipe guard.
_INCOMPLETE_WORK_SETTLE_S = 5.0


@dc.dataclass(slots=True)
class _WriterCompletion:
    """When the stdin writer finished, if it finished after the watch began."""

    finished_at: float | None = None
    cancelled: bool = False


@dc.dataclass(frozen=True, slots=True)
class _PostExitDrain:
    """The facts the post-exit drain bound is decided from."""

    remaining: float | None
    bounded_drain: bool
    tasks: _RunTaskOwnership
    writer: _WriterCompletion


@dc.dataclass(frozen=True, slots=True)
class _CollectionContext:
    """The run state one streamed post-exit collection reconciles."""

    process: asyncio.subprocess.Process
    execution: _SubprocessExecution
    tasks: _RunTaskOwnership
    pid: int | None


@dc.dataclass(frozen=True, slots=True)
class _CollectionExpiry:
    """The expiry facts the collection timeout handler decides from."""

    deadline: asyncio.Timeout | None
    bounded_drain: bool


type _Reconcile = cabc.Callable[
    [
        asyncio.subprocess.Process,
        _SubprocessExecution,
        _RunTaskOwnership,
        _DrainContext,
    ],
    cabc.Awaitable[_DrainPair],
]


async def _reconcile_collection_timeout(
    ctx: _CollectionContext,
    exc: TimeoutError,
    reconcile: _Reconcile,
    expiry: _CollectionExpiry,
) -> _DrainPair | None:
    """Reconcile a collection expiry, returning only a bounded drain."""
    if expiry.deadline is None or not expiry.deadline.expired():
        # Not this scope's expiry, so an ordinary failure wearing a
        # ``TimeoutError``. Reconcile without capturing, then re-raise it
        # unchanged for the same reason every other failure route does.
        await reconcile(
            ctx.process,
            ctx.execution,
            ctx.tasks,
            _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=False),
        )
        raise exc
    # Capture-aware, matching the exit-wait route: a capturing run's text is
    # what the resulting ``TimeoutExpired`` reports, so discarding it here
    # would lose output the caller was explicitly promised.
    stdout_drain, stderr_drain = await reconcile(
        ctx.process,
        ctx.execution,
        ctx.tasks,
        _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
    )
    if expiry.bounded_drain:
        return stdout_drain, stderr_drain
    _handle_stream_timeout(
        exc,
        stdout_text=stdout_drain.payload,
        stderr_text=stderr_drain.payload,
        timeout=ctx.execution.timeout,
    )
    return None


def _work_settled(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
) -> bool:
    """Return whether line and stdin work has already finished."""
    if tasks.stdin_task is not None and not tasks.stdin_task.done():
        return False
    if getattr(execution, "on_line", None) is None:
        return True
    activity = getattr(execution, "line_activity", None)
    if activity is None:
        return False
    if activity.cancelled or activity.in_flight:
        return False
    return activity.last_completed is not None


def _collection_deadline(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
) -> tuple[float | None, bool]:
    """Return the collection deadline and whether it is a synthetic bound."""
    if getattr(process, "cleanup_incomplete", False):
        if getattr(execution, "on_line", None) is None and tasks.stdin_task is None:
            # Only capture or echo: the synthetic bound protects the drain
            # from a survivor-held pipe, and no callback can be cancelled.
            return _INCOMPLETE_CLEANUP_DRAIN_S, True
        if _work_settled(execution, tasks):
            # Normal work has finished, so only the EOF wait remains; bound it
            # with the short window instead of the run's whole budget.
            return _INCOMPLETE_CLEANUP_DRAIN_S, True
        if execution.timeout is None:
            return _INCOMPLETE_WORK_SETTLE_S, True
        remaining = _deadline_for_collection(execution)
        if remaining is None:
            return _INCOMPLETE_WORK_SETTLE_S, True
        return max(0.0, remaining), True
    # The I/O deadline is the run's own, measured where it is used: the
    # consumers were running while the run held the budget, so cleanup time is
    # not granted back to them. Cleanup-only waiting stays outside this bound
    # because settlement is awaited before the deadline is applied.
    return _deadline_for_collection(execution), False


def _io_tasks(tasks: _RunTaskOwnership) -> list[asyncio.Future[typ.Any]]:
    """Return the run's stream consumers and stdin writer."""
    owned: list[asyncio.Future[typ.Any]] = [
        consumer for consumer in tasks.consumers if consumer is not None
    ]
    if tasks.stdin_task is not None:
        owned.append(tasks.stdin_task)
    return owned


def _io_tasks_settled(tasks: _RunTaskOwnership) -> bool:
    """Return whether every stream consumer and the stdin writer finished."""
    return all(task.done() for task in _io_tasks(tasks))


def _watch_writer_completion(
    tasks: _RunTaskOwnership,
    execution: _SubprocessExecution,
) -> _WriterCompletion:
    """Record when the stdin writer finishes, from now on."""
    completion = _WriterCompletion()
    writer = tasks.stdin_task
    if writer is None or writer.done():
        # No writer, or one that finished before the watch began, so nothing
        # it did can be late relative to a deadline checked after this point.
        completion.finished_at = 0.0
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

    writer.add_done_callback(record)
    return completion


def _deadline_expired(remaining: float | None) -> bool:
    """Return whether a configured collection deadline has no time left."""
    return remaining is not None and remaining <= 0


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
        ``True`` when a callback is running or finished after the deadline.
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
        ``True`` when the writer is pending or finished after the deadline.
    """
    if writer.cancelled:
        return True
    if writer.finished_at is None:
        return True
    if execution.timeout is None:
        return False
    return writer.finished_at > execution.started_at + execution.timeout


def _drain_bound_after_cleanup(
    execution: _SubprocessExecution,
    drain: _PostExitDrain,
) -> float | None:
    """Return the drain bound to apply once cleanup has settled.

    When cleanup outlasted the run's deadline, line-driven I/O that finished
    late - or is still pending - is a timeout, because that consumer spent the
    budget while working. Finished I/O needs no bound at all, and a capture
    with no line work was waiting only for pipes the cleanup released, so it
    gets the brief settle window instead. Policies that never had cleanup
    accommodation keep the deadline exactly as it was.

    Returns
    -------
    float | None
        The seconds to allow the drain, or ``None`` when it cannot block.
    """
    if drain.bounded_drain:
        return drain.remaining
    if not _deadline_expired(drain.remaining):
        return drain.remaining
    if not execution.supervises_descendants:
        return drain.remaining
    if _io_finished_late(execution, drain.writer):
        return 0.0
    if _io_tasks_settled(drain.tasks):
        return None
    return _EXPIRED_DEADLINE_SETTLE_S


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
        timeout=execution.timeout,
    )


def _post_exit_drain_bound(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    writer: _WriterCompletion,
) -> tuple[float | None, bool]:
    """Return the drain bound and whether its expiry preserves the result."""
    remaining, bounded = _collection_deadline(process, execution, tasks)
    bound = _drain_bound_after_cleanup(
        execution,
        _PostExitDrain(
            remaining=remaining,
            bounded_drain=bounded,
            tasks=tasks,
            writer=writer,
        ),
    )
    return bound, bounded


__all__ = [
    "_CollectionContext",
    "_CollectionExpiry",
    "_collection_deadline",
    "_drain_bound_after_cleanup",
    "_late_io_after_drain",
    "_post_exit_drain_bound",
    "_raise_if_io_finished_late",
    "_reconcile_collection_timeout",
    "_watch_writer_completion",
]
