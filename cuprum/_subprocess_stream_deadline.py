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
import contextlib
import dataclasses as dc
import time
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_stream_post_exit import (
    _INCOMPLETE_WORK_SETTLE_S,
    _io_finished_late,
    _reported_timeout,
    _WriterCompletion,
)
from cuprum._subprocess_timeout import _handle_stream_timeout
from cuprum._subprocess_wait import _drain_context

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import (
        _DrainContext,
        _DrainPair,
        _RunTaskOwnership,
    )


# A run with no configured timeout is unbounded, so settled cleanup bounds its
# wait for a survivor-held pipe; the window keeps a stuck pipe from hanging it.
_INCOMPLETE_CLEANUP_DRAIN_S = 2.0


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
    """The activity record the drain waits on to notice settled work."""

    def idle_event(self) -> asyncio.Event:
        """Return the event set when no callback is running."""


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
    finally:
        timer.cancel()
        with contextlib.suppress(BaseException):
            await timer
    if settle in done:
        return settle.result()
    # A cancelled reader may start a fragment callback while it unwinds;
    # cancel the consumers again so the callback cannot outlive the window.
    settle.cancel()
    for consumer in ctx.tasks.consumers:
        if consumer is not None:
            consumer.cancel()
    await asyncio.gather(settle, return_exceptions=True)
    return None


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
    # would lose output the caller was explicitly promised. Settlement is
    # bounded by the work window so a fragment callback cannot hold the run.
    drains = await _reconcile_bounded(ctx, reconcile)
    if drains is None:
        _handle_stream_timeout(
            exc,
            stdout_text=None,
            stderr_text=None,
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
            state.preserve = True
            bound = state.settled_since + _INCOMPLETE_CLEANUP_DRAIN_S - state.clock()
            return bound, True
        return remaining, False
    if _work_active(execution, tasks):
        state.settled_since = None
        state.preserve = False
        return _work_remaining(execution, state.work_started, state.clock), False
    if state.settled_since is None:
        state.settled_since = state.clock()
    state.preserve = True
    bound = state.settled_since + _INCOMPLETE_CLEANUP_DRAIN_S - state.clock()
    return bound, True


def _continue_after_wait(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    state: _DrainState,
    now: float,
) -> None:
    """Return to the wait, or raise when the current window has expired."""
    if _work_active(execution, tasks):
        remaining = _work_remaining(execution, state.work_started, state.clock)
        if remaining is not None and remaining <= 0:
            raise _CollectionExpiredError(preserve=False)
        return
    if state.settled_since is None:
        # The work window expired and the work is now settled; give the pipe
        # its own short window rather than failing on the old one.
        state.settled_since = now
        return
    if now >= state.settled_since + _INCOMPLETE_CLEANUP_DRAIN_S:
        raise _CollectionExpiredError(preserve=state.preserve)


def _idle_waiters(
    activity: _IdleActivity | None,
    writer: _WriterCompletion,
) -> list[asyncio.Future[typ.Any]]:
    """Return waitables that fire when active line or stdin work settles."""
    waiters: list[asyncio.Future[typ.Any]] = []
    if activity is not None:
        event = activity.idle_event()
        if not event.is_set():
            waiters.append(asyncio.ensure_future(event.wait()))
    if writer.idle is not None and not writer.idle.is_set():
        waiters.append(asyncio.ensure_future(writer.idle.wait()))
    return waiters


# @codescene(disable:"Complex Method") The work/EOF state machine is the
# specified behaviour (active vs settled work, configured vs synthetic window,
# preserve vs raise); splitting its transitions would scatter the ordering the
# cancellation-safety review must read in one place. (2026-12-10)
async def _await_consumers_bounded(
    ctx: _CollectionContext,
    consume: _Consume,
    writer: _WriterCompletion,
    *,
    unproven: bool,
) -> _DrainPair:
    """Await consumers, switching between the work and EOF windows.

    Unproven cleanup has two waits: active callbacks and the stdin writer use
    the work window, and once they settle the survivor-held pipe gets only the
    short EOF window. The decision is re-evaluated whenever a window expires,
    so work that starts during the EOF window returns to its own budget.

    Returns
    -------
    _DrainPair
        The decoded stdout and stderr drains.

    Raises
    ------
    _CollectionExpiredError
        When the work window or the EOF window expires.
    """
    clock = _drain_clock(ctx.execution)
    state = _DrainState(
        unproven=unproven,
        work_started=clock(),
        clock=clock,
        writer=writer,
    )
    consumer = asyncio.ensure_future(consume())
    activity = typ.cast(
        "_IdleActivity | None",
        getattr(ctx.execution, "line_activity", None),
    )
    try:
        while True:
            bound, _ = _drain_bound(ctx.execution, ctx.tasks, state)
            waiters = (
                _idle_waiters(activity, state.writer)
                if state.unproven and _work_active(ctx.execution, ctx.tasks)
                else []
            )
            done, _ = await asyncio.wait({consumer, *waiters}, timeout=bound)
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
            if consumer in done:
                return consumer.result()
            if done:
                continue
            if not state.unproven:
                raise _CollectionExpiredError(preserve=state.preserve)
            _continue_after_wait(ctx.execution, ctx.tasks, state, clock())
    finally:
        if not consumer.done():
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)


__all__ = [
    "_INCOMPLETE_CLEANUP_DRAIN_S",
    "_CollectionContext",
    "_CollectionExpiredError",
    "_CollectionExpiry",
    "_await_consumers_bounded",
    "_reconcile_collection_timeout",
    "_work_active",
    "_work_remaining",
]
