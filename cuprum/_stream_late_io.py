"""Pure late-I/O predicates for a streamed run's post-exit drain.

Each predicate asks whether caller work — a line callback or the stdin writer —
overran the run's work window. They read only the execution configuration and
the recorded completion state; they start no task, signal no process, and
raise nothing. The drain and the post-drain timeout check share one deadline
decision through :func:`_work_deadline`, so a completion cannot be on time for
one and late for the other.
"""

from __future__ import annotations

import typing as typ

from cuprum._stream_writer_completion import (
    _recorded_completion,
    _WriterCompletion,
)

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution

# With no run deadline, active callback or producer work gets this long to
# settle before the EOF window applies. It is deliberately longer than the EOF
# window so a normal callback is not cancelled by the pipe guard.
_INCOMPLETE_WORK_SETTLE_S = 5.0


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


__all__ = [
    "_INCOMPLETE_WORK_SETTLE_S",
    "_io_finished_late",
    "_late_io_after_drain",
    "_reported_timeout",
    "_work_deadline",
]
