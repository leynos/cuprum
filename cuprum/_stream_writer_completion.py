"""Completion tracking for the stdin writer after the child exits.

The drain judges late work from the instant the writer actually finished, not
from the moment asyncio ran its done callback. A done callback is scheduled for
a later loop pass, so a writer that met its deadline would otherwise look late
by however long the loop took to reach the callback. This unit owns the record
and the watch that fill that instant from the writer's own stamp, once per run.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum._cleanup_windows import _observation_clock

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _RunTaskOwnership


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


def _recorded_completion(
    tasks: _RunTaskOwnership, default: float | None = None
) -> float | None:
    """Return the recorded completion, or *default* if none; ``0.0`` is valid."""
    recorded = getattr(tasks.stdin_log, "completed_at", None)
    return default if recorded is None else recorded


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
        completion.finished_at = _recorded_completion(tasks, default=0.0)
        completion.cancelled = writer.cancelled()
        idle.set()
        return completion
    clock: cabc.Callable[[], float] = _observation_clock(
        getattr(execution, "observation", None)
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


__all__ = [
    "_WriterCompletion",
    "_watch_writer_completion",
]
