"""The post-exit drain bounds, decided from the run's own deadline.

The drain that follows a supervised command has two waits, and they are bounded
differently. Normal work — line callbacks and the stdin writer — gets the
run's remaining deadline, or a fixed work window when no timeout is configured.
Once that work has settled, a survivor-held pipe gets only a short EOF window.
The distinction matters: a callback must not be cancelled by the pipe guard,
and a settled callback must not hold the run for the rest of its budget.

The wait is re-evaluated as work starts and finishes, so a callback that begins
during the EOF window switches back to the work budget. A cancelled callback or
writer counts as unfinished work, and the activity is rechecked after the drain
so a callback for an unterminated line cannot finish late unnoticed.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_drain import _decode_consumer_drains
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_stream_direct import _reconcile_within_allowance
from cuprum._subprocess_stream_post_exit import (
    _INCOMPLETE_CLEANUP_DRAIN_S,
    _INCOMPLETE_WORK_SETTLE_S,
    _io_finished_late,
    _reported_timeout,
    _WriterCompletion,
)
from cuprum._subprocess_stream_settlement import _reconcile_bounded
from cuprum._subprocess_timeout import _handle_stream_timeout
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import (
        _Consumer,
        _ConsumerPair,
        _DrainContext,
        _DrainPair,
        _RunTaskOwnership,
    )


@dc.dataclass(frozen=True, slots=True)
class _CollectionContext:
    """The run state one streamed post-exit collection reconciles."""

    process: asyncio.subprocess.Process
    execution: _SubprocessExecution
    tasks: _RunTaskOwnership
    pid: int | None


class _CollectionExpiredError(TimeoutError):
    """The post-exit collection's own bound expired."""

    def __init__(self, *, preserve: bool) -> None:
        """Record whether expiry preserves the command's result."""
        super().__init__("the post-exit collection bound expired")
        self.preserve = preserve


@dc.dataclass(frozen=True, slots=True)
class _CollectionExpiry:
    """The expiry facts the collection timeout handler decides from."""

    preserve: bool


class _IdleActivity(typ.Protocol):
    """The activity record the drain waits on to notice work change."""

    def idle_event(self) -> asyncio.Event:
        """Return the event set when no callback is running."""

    def started_event(self) -> asyncio.Event:
        """Return an event that fires when the next callback starts."""


type _Consume = cabc.Callable[[], cabc.Awaitable[_DrainPair]]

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
    """Reconcile a collection expiry, returning only a preserving drain."""
    if not isinstance(exc, _CollectionExpiredError):
        # Not this scope's expiry, so an ordinary failure wearing a
        # ``TimeoutError``. Reconcile without capturing, then re-raise it
        # unchanged for the same reason every other failure route does. The
        # reconciliation is bounded for a supervised run: a consumer that
        # suppresses cancellation must not replace the task's own error with an
        # endless wait.
        await _reconcile_within_allowance(ctx, reconcile)
        raise exc
    # Capture-aware, matching the exit-wait route: a capturing run's text is
    # what the resulting ``TimeoutExpired`` reports, so discarding it here
    # would lose output the caller was explicitly promised. Settlement is
    # bounded by the work window so a fragment callback cannot hold the run.
    drains = await _reconcile_bounded(ctx, reconcile)
    if drains is None:
        # The reconciliation window expired, but a stream that already
        # settled still holds text the caller was promised: report it from
        # the settled consumers instead of discarding the completed capture.
        stdout_text, stderr_text = await _settled_consumer_payloads(ctx)
        _handle_stream_timeout(
            exc,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            timeout=_reported_timeout(ctx.execution),
        )
    stdout_drain, stderr_drain = drains
    if expiry.preserve:
        return stdout_drain, stderr_drain
    await _shielded_cleanup(
        _finalize_capture_handles(
            (stdout_drain, stderr_drain),
            ctx.tasks.captures,
        )
    )
    _handle_stream_timeout(
        exc,
        stdout_text=stdout_drain.payload,
        stderr_text=stderr_drain.payload,
        timeout=_reported_timeout(ctx.execution),
    )
    return None


async def _settled_consumer_payloads(
    ctx: _CollectionContext,
) -> tuple[str | bytes | None, str | bytes | None]:
    """Return the payloads of streams whose consumers already settled.

    A consumer that was cancelled while its callback parked contributes the
    empty capture its stream's policy owed, so its neighbour's completed text
    keeps its own position in the reported timeout. Each stream settles
    independently: a reader that suppresses cancellation must not hold the run
    past the timeout it is being reported for, and must not discard the other
    stream's completed capture either.

    Returns
    -------
    tuple[str | bytes | None, str | bytes | None]
        The settled stdout and stderr payloads, in stream order.
    """
    await _cancel_and_bound_consumers(ctx.tasks.consumers)
    results = _settled_consumer_results(ctx.tasks.consumers)
    drains = _decode_consumer_drains(
        results,
        context=_drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
    )
    return drains[0].payload, drains[1].payload


async def _cancel_and_bound_consumers(consumers: _ConsumerPair) -> None:
    """Cancel unfinished consumers and observe them for the cleanup window."""
    for consumer in consumers:
        if consumer is not None and not consumer.done():
            consumer.cancel()
    pending = {consumer for consumer in consumers if consumer is not None}
    if pending:
        await asyncio.wait(pending, timeout=_INCOMPLETE_CLEANUP_DRAIN_S)


def _settled_consumer_results(
    consumers: _ConsumerPair,
) -> tuple[_CapturedDrain | None, _CapturedDrain | None]:
    """Return each consumer's capture, or ``None`` where it did not settle.

    The bound and the read are separate so a stream parked past the cleanup
    window reads as unsettled without hiding the neighbour that did finish.

    Returns
    -------
    tuple[_CapturedDrain | None, _CapturedDrain | None]
        The stdout and stderr captures, in stream order.
    """
    stdout, stderr = consumers
    return _settled_result(stdout), _settled_result(stderr)


def _settled_result(consumer: _Consumer) -> _CapturedDrain | None:
    """Return one consumer's capture, or ``None`` when it did not settle."""
    if consumer is None or not consumer.done():
        return None
    if consumer.cancelled():
        # A cancelled reader contributes no capture; the decode step supplies
        # the empty capture its stream's policy owed.
        return None
    if consumer.exception() is not None:
        # A reader that failed contributes no capture either. Its failure is
        # already reported on the run's own path; this route exists to report
        # the timeout the caller is owed.
        return None
    return consumer.result()


def _work_active(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
) -> bool:
    """Return whether line or stdin work is running right now."""
    if tasks.stdin_task is not None and not tasks.stdin_task.done():
        return True
    if getattr(execution, "on_line", None) is None:
        return False
    activity = getattr(execution, "line_activity", None)
    return activity is not None and activity.in_flight > 0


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
    return getattr(
        getattr(execution, "observation", None),
        "monotonic_clock",
        time.monotonic,
    )


@dc.dataclass(slots=True)
class _DrainState:
    """The per-wait state shared by the work and EOF window decisions."""

    unproven: bool
    work_started: float
    clock: cabc.Callable[[], float]
    writer: _WriterCompletion
    settled_since: float | None = None
    preserve: bool = False


def _late_completion(
    execution: _SubprocessExecution,
    state: _DrainState,
    completed: float | None,
) -> bool:
    """Return whether recorded line work finished after the work deadline.

    Late work is not a reason to wait longer: ADR-0034 requires it to raise the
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

    Reached only from an unproven drain, where ``work_started`` is always set;
    with a configured timeout the run's own deadline governs instead.

    Returns
    -------
    float | None
        The window's end instant, or ``None`` when the run has no bound.
    """
    if execution.timeout is not None:
        return execution.started_at + execution.timeout
    return state.work_started + _INCOMPLETE_WORK_SETTLE_S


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
    work deadline is late, and ADR-0034 has late work raise the run's timeout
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
    activity = getattr(execution, "line_activity", None)
    completed = getattr(activity, "last_completed", None)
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
    execution: _SubprocessExecution,
    remaining: float | None,
) -> bool:
    """Return whether a supervised run's own deadline has already expired."""
    if not getattr(execution, "supervises_descendants", False):
        return False
    if remaining is None:
        return False
    return remaining <= 0


def _drain_bound(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState,
) -> tuple[float | None, bool]:
    """Return one wait's bound and whether it preserves the result."""
    if not state.unproven:
        state.preserve = False
        remaining = _deadline_for_collection(execution)
        if _supervised_deadline_expired(execution, remaining):
            if _work_active(execution, tasks) or _io_finished_late(
                execution,
                state.writer,
            ):
                return 0.0, False
            if state.settled_since is None:
                state.settled_since = state.clock()
            bound, preserves = _eof_bound(execution, state)
            state.preserve = preserves
            return bound, preserves
        return remaining, False
    if _work_active(execution, tasks):
        state.settled_since = None
        state.preserve = False
        return _work_remaining(execution, state.work_started, state.clock), False
    if state.settled_since is None:
        state.settled_since = state.clock()
    bound, preserves = _eof_bound(execution, state)
    state.preserve = preserves
    return bound, preserves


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
    if _work_active(execution, tasks):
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
        return
    if now >= state.settled_since + _INCOMPLETE_CLEANUP_DRAIN_S:
        raise _CollectionExpiredError(preserve=state.preserve)


__all__ = [
    "_INCOMPLETE_CLEANUP_DRAIN_S",
    "_CollectionContext",
    "_CollectionExpiredError",
    "_CollectionExpiry",
    "_reconcile_collection_timeout",
    "_work_active",
    "_work_remaining",
]
