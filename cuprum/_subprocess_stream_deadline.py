"""Pure drain-window and EOF policy for a streamed run's post-exit drain.

Each decision here is a function of the drain state and the run's explicit
execution facts: whether work is active, how much of the work window remains,
when a survivor-held pipe's EOF window ends, and whether a late completion must
raise the run's timeout. Nothing in this module awaits, cancels a task, or
mutates the execution bundle; the drain loop owns those effects and passes its
state in. Only the explicit application step in the wait module writes
``settled_since`` and ``preserve`` on that state.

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
    if execution.on_line is None:
        return False
    tracker = state.activity if state is not None else None
    if tracker is None:
        tracker = execution.line_activity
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
    return _observation_clock(execution.observation)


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


@dc.dataclass(frozen=True, slots=True)
class _DrainTransition:
    """One read-only decision and the state values its caller may apply."""

    bound: float | None
    preserve: bool
    settled_since: float | None
    expired: bool = False


def _eof_bound(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> _DrainTransition:
    """Decide the pipe allowance, renewing only from an on-time completion."""
    tracker = state.activity
    completed = None if tracker is None else tracker.last_completed
    started = state.settled_since
    if started is None:
        started = state.clock()
    if _late_completion(execution, state, completed):
        return _DrainTransition(0.0, preserve=False, settled_since=started)
    if completed is not None and completed > started:
        started = completed
    return _DrainTransition(
        started + _INCOMPLETE_CLEANUP_DRAIN_S - state.clock(),
        preserve=True,
        settled_since=started,
    )


def _supervised_deadline_expired(
    remaining: float | None,
    *,
    supervises_descendants: bool,
) -> bool:
    """Return whether a supervised run's own deadline has already expired."""
    return supervises_descendants and remaining is not None and remaining <= 0


def _drain_bound(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState,
) -> _DrainTransition:
    """Decide one wait's bound and its proposed preservation and anchor."""
    if not state.unproven:
        remaining = _deadline_for_collection(execution)
        if _supervised_deadline_expired(
            remaining, supervises_descendants=state.supervises_descendants
        ):
            if _work_active(execution, tasks, state) or _io_finished_late(
                execution, state.writer
            ):
                return _DrainTransition(
                    0.0, preserve=False, settled_since=state.settled_since
                )
            return _eof_bound(execution, state)
        return _DrainTransition(
            remaining, preserve=False, settled_since=state.settled_since
        )
    if _work_active(execution, tasks, state):
        return _DrainTransition(
            _work_remaining(execution, state.work_started, state.clock),
            preserve=False,
            settled_since=None,
        )
    return _eof_bound(execution, state)


def _line_work_is_late(
    execution: _SubprocessExecution,
    state: _DrainState,
) -> bool:
    """Return whether recorded line work finished past its deadline."""
    activity = state.activity
    return _late_completion(
        execution, state, None if activity is None else activity.last_completed
    )


def _continue_after_wait(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState,
    now: float,
) -> _DrainTransition:
    """Decide post-wait expiry and state changes without applying them."""
    if _work_active(execution, tasks, state):
        remaining = _work_remaining(execution, state.work_started, state.clock)
        return _DrainTransition(
            remaining,
            preserve=False,
            settled_since=None,
            expired=remaining is not None and remaining <= 0,
        )
    if _line_work_is_late(execution, state):
        return _DrainTransition(
            0.0, preserve=False, settled_since=state.settled_since, expired=True
        )
    anchored = dc.replace(
        state, settled_since=now if state.settled_since is None else state.settled_since
    )
    decision = _eof_bound(execution, anchored)
    return dc.replace(
        decision, expired=decision.bound is not None and decision.bound <= 0
    )


__all__ = [
    "_DrainState",
    "_DrainTransition",
    "_IdleActivity",
    "_continue_after_wait",
    "_drain_bound",
    "_drain_clock",
    "_work_active",
    "_work_remaining",
]
