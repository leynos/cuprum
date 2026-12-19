"""Pure drain-window and EOF policy for a streamed run's post-exit drain.

Each decision here is a function of the drain state and the run's explicit
execution facts: whether work is active, how much of the work window remains,
when a survivor-held pipe's EOF window ends, and whether a late completion must
raise the run's timeout. Nothing in this module awaits, cancels a task, or
mutates the execution bundle; the drain loop owns those effects and passes its
state in.

Reconciliation of a collection timeout and the choice between the supervised
and legacy joining policy live in ``cuprum._subprocess_stream_reconcile``. This
module is the historical import path for the policy helpers below.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._cleanup_windows import (
    _INCOMPLETE_CLEANUP_DRAIN_S,
    _observation_clock,
)
from cuprum._stream_late_io import (
    _INCOMPLETE_WORK_SETTLE_S,
    _io_finished_late,
    _work_deadline,
)
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_wait_types import _CollectionExpiredError

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

    from cuprum._line_callbacks import _LineActivity
    from cuprum._stream_writer_completion import _WriterCompletion
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _RunTaskOwnership


class _IdleActivity(typ.Protocol):
    """The activity record the drain waits on to notice work change."""

    def idle_event(self) -> asyncio.Event:
        """Return the event set when no callback is running."""

    def started_event(self) -> asyncio.Event:
        """Return an event that fires when the next callback starts."""


def _work_active(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState | None = None,
) -> bool:
    """Return whether line or stdin work is running right now.

    The tracker comes from *state* when the drain has one, so the per-run record
    the callbacks update is the one read; the frozen execution bundle is the
    fallback for a caller outside the drain.

    Returns
    -------
    bool
        Whether line or stdin work is still running.
    """
    if tasks.stdin_task is not None and not tasks.stdin_task.done():
        return True
    if getattr(execution, "on_line", None) is None:
        return False
    tracker = state.activity if state is not None else None
    if tracker is None:
        tracker = getattr(execution, "line_activity", None)
    return tracker is not None and tracker.in_flight > 0


def _work_remaining(
    execution: _SubprocessExecution,
    started: float,
    clock: cabc.Callable[[], float],
) -> float | None:
    """Return seconds left in the work window, or ``None`` when unbounded."""
    if execution.timeout is None:
        return started + _INCOMPLETE_WORK_SETTLE_S - clock()
    return _deadline_for_collection(execution)


def _drain_clock(execution: _SubprocessExecution) -> cabc.Callable[[], float]:
    """Return the clock the drain's work and EOF windows are measured on."""
    return _observation_clock(getattr(execution, "observation", None))


@dc.dataclass(slots=True)
class _DrainState:
    """The per-wait state shared by the work and EOF window decisions."""

    unproven: bool
    work_started: float
    clock: cabc.Callable[[], float]
    writer: _WriterCompletion
    settled_since: float | None = None
    preserve: bool = False
    # The run's mutable line tracker. It lives here, with the other per-wait
    # state, rather than on the frozen execution configuration.
    activity: _LineActivity | None = None
    # Whether the run supervises descendants. The drain-window decision reads
    # this explicit flag rather than probing the execution bundle, so a shared
    # helper cannot silently switch routes for a caller that set it neither way.
    supervises_descendants: bool = False


def _late_completion(
    execution: _SubprocessExecution,
    state: _DrainState,
    completed: float | None,
) -> bool:
    """Return whether recorded line work finished after the work deadline.

    Late work is not a reason to wait longer: ADR-0036 requires it to raise the
    run's timeout. The check belongs here because the pipe window is the last
    place a late completion could otherwise be mistaken for work still in
    budget, and a survivor that writes a line every couple of seconds would
    keep re-anchoring the window for as long as it kept writing.

    Returns
    -------
    bool
        ``True`` when the recorded completion is past the work deadline.
    """
    if completed is None:
        return False
    deadline = _work_deadline_for_drain(execution, state)
    return deadline is not None and completed > deadline


def _work_deadline_for_drain(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> float | None:
    """Return the instant this drain's work window ends, or ``None`` unbounded.

    The boundary is shared with the post-drain checks rather than restated: two
    copies of the same deadline decision are how the drain and the checks after
    it come to disagree about when work was late.

    Returns
    -------
    float | None
        The window's end instant, or ``None`` when the run has no bound.
    """
    return _work_deadline(execution, state.work_started)


def _eof_bound(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> tuple[float, bool]:
    """Return the pipe-window budget and whether it preserves the result.

    The pipe window bounds a survivor-held pipe; it does not time the caller's
    work. A callback that begins during the window and finishes before the
    drain resumes is invisible to `_work_active` — the round only ever sees it
    idle — so the recorded completion is the evidence that the window must
    start again from there. A callback that never ran leaves the window
    untouched, so a pipe held open by a descendant still expires on schedule.

    Only an on-time completion re-anchors the window. A completion after the
    work deadline is late, and ADR-0036 has late work raise the run's timeout
    rather than extend the drain; re-anchoring it would let a survivor that
    writes periodically keep the drain alive past the deadline it already
    overran. A late completion therefore reports a zero bound that does not
    preserve the result, so the caller's next round expires as a timeout.

    Returns
    -------
    tuple[float, bool]
        The seconds left in the pipe window, and whether an expiry now would
        preserve the command's result.
    """
    tracker = state.activity
    if tracker is None:
        tracker = getattr(execution, "line_activity", None)
    completed = getattr(tracker, "last_completed", None)
    started = state.settled_since
    if started is None:
        started = state.clock()
    if _late_completion(execution, state, completed):
        return 0.0, False
    if completed is not None and completed > started:
        state.settled_since = completed
        started = completed
    return started + _INCOMPLETE_CLEANUP_DRAIN_S - state.clock(), True


def _supervised_deadline_expired(
    remaining: float | None,
    *,
    supervises_descendants: bool,
) -> bool:
    """Return whether a supervised run's own deadline has already expired."""
    if not supervises_descendants:
        return False
    if remaining is None:
        return False
    return remaining <= 0


def _pipe_window_bound(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> tuple[float, bool]:
    """Start the pipe window if needed and return its bound.

    Returns
    -------
    tuple[float, bool]
        The seconds left in the pipe window, and whether an expiry now
        preserves the command's result.
    """
    if state.settled_since is None:
        state.settled_since = state.clock()
    bound, preserves = _eof_bound(execution, state)
    state.preserve = preserves
    return bound, preserves


def _drain_bound(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState,
) -> tuple[float | None, bool]:
    """Return one wait's bound and whether it preserves the result.

    Returns
    -------
    tuple[float | None, bool]
        The seconds this wait may run, and whether an expiry now preserves the
        command's result.
    """
    if not state.unproven:
        state.preserve = False
        remaining = _deadline_for_collection(execution)
        if _supervised_deadline_expired(
            remaining,
            supervises_descendants=state.supervises_descendants,
        ):
            if _work_active(execution, tasks, state) or _io_finished_late(
                execution,
                state.writer,
            ):
                return 0.0, False
            return _pipe_window_bound(execution, state)
        return remaining, False
    if _work_active(execution, tasks, state):
        state.settled_since = None
        state.preserve = False
        return _work_remaining(execution, state.work_started, state.clock), False
    return _pipe_window_bound(execution, state)


def _line_work_is_late(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> bool:
    """Return whether the drain's recorded line work finished past its deadline."""
    activity = getattr(execution, "line_activity", None)
    return _late_completion(
        execution,
        state,
        getattr(activity, "last_completed", None),
    )


def _continue_active_work(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> None:
    """Return to the wait for active work, or raise if its window has expired."""
    remaining = _work_remaining(execution, state.work_started, state.clock)
    if remaining is not None and remaining <= 0:
        raise _CollectionExpiredError(preserve=False)


def _continue_after_wait(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState,
    now: float,
) -> None:
    """Return to the wait, or raise when the current window has expired."""
    if _work_active(execution, tasks, state):
        _continue_active_work(execution, state)
        return
    if _line_work_is_late(execution, state):
        # Late work is a timeout, not a reason to keep waiting. The pipe window
        # returns a zero bound for it, so without this the round would spin
        # without ever satisfying the elapsed check.
        raise _CollectionExpiredError(preserve=False)
    if state.settled_since is None:
        # The work window expired and the work is now settled; give the pipe
        # its own short window rather than failing on the old one.
        state.settled_since = now
    # Re-read the recorded completion before judging expiry: an on-time
    # callback that finished during the wait renews the window to its own end,
    # exactly as `_eof_bound` and the proven path already do. No completion
    # leaves the original anchor in place, so a held pipe still expires on
    # schedule.
    bound, preserves = _eof_bound(execution, state)
    state.preserve = preserves
    if bound <= 0:
        raise _CollectionExpiredError(preserve=preserves)


__all__ = [
    "_DrainState",
    "_IdleActivity",
    "_continue_after_wait",
    "_drain_bound",
    "_drain_clock",
    "_work_active",
    "_work_remaining",
]
