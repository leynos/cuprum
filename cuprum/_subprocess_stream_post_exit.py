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
import dataclasses as dc
import time
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles

# Re-exported: the window is shared with the drain and the deadline, which
# cannot import this module without a cycle, so its one definition lives in the
# leaf module and every route reads it from there.
from cuprum._cleanup_windows import (
    _INCOMPLETE_CLEANUP_DRAIN_S as _INCOMPLETE_CLEANUP_DRAIN_S,
)
from cuprum._process_lifecycle import _shielded_cleanup, _terminate_all_shielded
from cuprum._subprocess_stdin_reclaim import (
    _await_stdin_writer as _await_stdin_writer,
)
from cuprum._subprocess_timeout import _handle_stream_timeout
from cuprum._teardown_policy import _TeardownPolicy

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._capture_types import CaptureSink
    from cuprum._subprocess_execution import _SubprocessExecution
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
    """When the stdin writer finished, and when the work window began.

    ``work_started`` travels here because it is the only figure the post-drain
    late-work checks cannot otherwise reach: the drain names it locally, and a
    run with ``timeout=None`` has no other deadline to judge work against.
    """

    finished_at: float | None = None
    cancelled: bool = False
    idle: asyncio.Event | None = None
    work_started: float | None = None
    # The run's task record, so the late check can read the writer's own
    # completion when the task has finished but its done-callback has not yet
    # run. That window is real: a task completes, and asyncio schedules its
    # callbacks for the next loop pass, so a drain round can see the writer
    # done while `finished_at` is still unset.
    tasks: _RunTaskOwnership | None = None


def _reported_timeout(execution: _SubprocessExecution) -> float:
    """Return the timeout to report for a work-window expiry."""
    if execution.timeout is not None:
        return execution.timeout
    return _INCOMPLETE_WORK_SETTLE_S


def _work_deadline(
    execution: _SubprocessExecution,
    work_started: float | None,
) -> float | None:
    """Return the instant the work window ends, or ``None`` when unbounded.

    With a run deadline the window is the run's own deadline. Without one, it
    is the fixed settle window measured from when the drain began, which is the
    only bound a run with ``timeout=None`` has. Returning ``None`` means the
    caller genuinely has no deadline to judge work against — never that the
    figure was merely unavailable.

    Returns
    -------
    float | None
        The work window's end, or ``None`` when there is no bound.
    """
    if execution.timeout is not None:
        return execution.started_at + execution.timeout
    # Without a run deadline the fixed settle window is the only bound, and it
    # cannot be derived from an unset start; that is no bound at all, not zero.
    unbounded = work_started is None
    return None if unbounded else work_started + _INCOMPLETE_WORK_SETTLE_S


def _recorded_completion(tasks: _RunTaskOwnership) -> float | None:
    """Return the writer's own completion reading, when it recorded one."""
    return getattr(tasks.stdin_log, "completed_at", None)


def _finished_writer_stamp(tasks: _RunTaskOwnership) -> float:
    """Return the writer's recorded completion, or the start-of-run stamp.

    A monotonic clock may read exactly ``0.0``; only an absent reading falls
    back to the start stamp, so an on-time completion is never replaced by a
    later clock reading.
    """
    recorded = _recorded_completion(tasks)
    return 0.0 if recorded is None else recorded


def _watch_writer_completion(
    tasks: _RunTaskOwnership,
    execution: _SubprocessExecution,
) -> _WriterCompletion:
    """Record when the stdin writer finishes, from now on."""
    idle = asyncio.Event()
    completion = _WriterCompletion(idle=idle, tasks=tasks)
    writer = tasks.stdin_task
    if writer is None:
        completion.finished_at = 0.0
        idle.set()
        return completion
    if writer.done():
        # A writer that finished before the watch began cannot be late, but a
        # cancelled one still has to be reported as cancelled: the drain's
        # late-work check reads that fact, not only the timestamp.
        completion.finished_at = _finished_writer_stamp(tasks)
        completion.cancelled = writer.cancelled()
        idle.set()
        return completion
    clock: cabc.Callable[[], float] = getattr(
        getattr(execution, "observation", None),
        "monotonic_clock",
        time.monotonic,
    )

    def record(task: asyncio.Future[typ.Any]) -> None:
        """Record the writer's completion, taken when the task settled.

        The task's completion point is not the callback's run point: a done
        callback is scheduled, not called at completion. The writer records
        its own completion time when it finishes, so a writer that finished
        inside the deadline is not judged late because the loop ran the
        callback a moment afterwards. The callback only fills in the value
        when the writer did not record one and wakes the idle waiters.
        """
        completion.cancelled = task.cancelled()
        # The writer records its own completion in the frame that finishes, so
        # a writer that finished inside the deadline is not judged late by a
        # callback the loop ran after it. The clock here is only the fallback
        # for a writer that never reached its own timestamp, such as one
        # cancelled before it started.
        #
        # The recorded value is tested against ``None`` rather than for truth:
        # a monotonic clock may legitimately read exactly ``0.0``, and a
        # truthiness test would replace that on-time stamp with the later
        # callback clock, turning a run that met its deadline into a timeout.
        if completion.finished_at is None:
            recorded = _recorded_completion(tasks)
            completion.finished_at = clock() if recorded is None else recorded
        idle.set()

    writer.add_done_callback(record)
    return completion


def _line_work_finished_late(
    execution: _SubprocessExecution,
    work_started: float | None = None,
) -> bool:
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
    deadline = _work_deadline(execution, work_started)
    if deadline is None:
        return False
    last = activity.last_completed
    if last is None:
        return False
    return last > deadline


def _writer_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
    work_started: float | None = None,
) -> bool:
    """Return whether the stdin writer was still running at the deadline.

    Returns
    -------
    bool
        ``True`` when the writer is pending, cancelled, or finished late.
    """
    if writer.cancelled:
        return True
    finished_at = writer.finished_at
    if finished_at is None:
        # A done callback has not run yet, but the writer records its own
        # completion in the frame that finishes, so that reading is the truth
        # here. Only a writer that recorded neither is genuinely pending.
        finished_at = _writer_own_completion(writer)
        if finished_at is None:
            return True
    deadline = _work_deadline(execution, work_started)
    if deadline is None:
        return False
    return finished_at > deadline


def _writer_own_completion(writer: _WriterCompletion) -> float | None:
    """Return the completion the writer recorded itself, if it recorded one.

    A cancelled writer's ``finally`` still records a completion, so that
    reading alone would let a writer cancelled before the deadline pass the
    late check and receive the EOF allowance. Cancellation is unfinished work
    wherever it is observed: the drain treats a cancelled writer as late, and
    this reading must not disagree with it.

    Returns
    -------
    float | None
        The recorded completion instant, or ``None`` when the writer is still
        pending or was cancelled.
    """
    tasks = writer.tasks
    if tasks is None:
        return None
    stdin_task = getattr(tasks, "stdin_task", None)
    if stdin_task is None:
        return _recorded_completion(tasks)
    if not stdin_task.done() or stdin_task.cancelled():
        return None
    return _recorded_completion(tasks)


def _io_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
) -> bool:
    """Return whether line or stdin work finished after the work window.

    The window's start travels on *writer*, so both checks read the same
    anchor without the caller restating it.

    Returns
    -------
    bool
        ``True`` when line or stdin work finished past the window.
    """
    return _line_work_finished_late(
        execution,
        writer.work_started,
    ) or _writer_finished_late(execution, writer, writer.work_started)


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


async def _finalize_captures_and_raise_if_io_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
    drains: _DrainPair,
    captures: tuple[CaptureSink | None, CaptureSink | None],
) -> None:
    """Finalize capture handles, then raise the run timeout for late I/O.

    The name states both effects because the order matters: a capture spill
    must be finalized before the timeout leaves this frame, since the normal
    finalization after a completed drain is unreachable once the late-I/O
    check raises.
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


__all__ = [
    "_WriterCompletion",
    "_await_stdin_writer",
    "_finalize_captures_and_raise_if_io_finished_late",
    "_io_finished_late",
    "_late_io_after_drain",
    "_reported_timeout",
    "_settle_owned_group_before_draining",
    "_watch_writer_completion",
]
