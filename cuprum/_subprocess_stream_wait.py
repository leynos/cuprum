"""The drain's round wait: auxiliary waiters and one bounded round.

The drain re-evaluates its work and pipe windows after every wait, so each
round has to wake on three things: the consumers finishing, active line or
stdin work settling, and — while the pipe window runs — a callback starting,
which returns the round to its work budget. This module owns those waiters and
the bounded wait that cancels and settles them, so the state machine in
``cuprum._subprocess_stream_deadline`` reads as the decision it is.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._subprocess_stream_deadline import (
    _continue_after_wait,
    _drain_bound,
    _drain_clock,
    _DrainState,
    _DrainTransition,
    _IdleActivity,
    _work_active,
)
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._stream_writer_completion import _WriterCompletion
    from cuprum._subprocess_wait_types import _DrainPair

type _Consume = cabc.Callable[[], cabc.Awaitable[_DrainPair]]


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


def _round_waiters(
    activity: _IdleActivity | None,
    state: _DrainState,
    ctx: _CollectionContext,
) -> list[asyncio.Future[typ.Any]]:
    """Return the auxiliary waits one round of the drain needs.

    While work is active the idle events are the ones that wake the round when
    it settles. During an idle pipe window the started event
    wakes the round as soon as a callback begins, so the drain can switch
    back to the work budget.

    Returns
    -------
    list[asyncio.Future[typ.Any]]
        The waitables that should wake this round, empty when nothing is
        outstanding to wake on.
    """
    if not state.unproven:
        return []
    if _work_active(ctx.execution, ctx.tasks, state):
        return _idle_waiters(activity, state.writer)
    if activity is None:
        return []
    # Wait for the *start* of work, not for idle: an idle event that is already
    # set would not wake us again, and a cleared one only fires once the work is
    # over. ``started_event`` fires at the transition the round needs.
    return [asyncio.ensure_future(activity.started_event().wait())]


async def _wait_one_round(
    consumer: asyncio.Task[_DrainPair],
    waiters: list[asyncio.Future[typ.Any]],
    *,
    bound: float | None,
) -> set[asyncio.Future[typ.Any]]:
    """Wait one bound on the consumer and its auxiliary waits.

    The round's waiters are cancelled and settled in a ``finally`` so none is
    left pending when the collection wait is cancelled; a waiter that outlived
    the cancellation would keep an event-wait task behind the ended run.

    Returns
    -------
    set[asyncio.Future[typ.Any]]
        The waitables that were done when this round returned.
    """
    try:
        done, _ = await asyncio.wait(
            {consumer, *waiters},
            timeout=bound,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
        if waiters:
            await asyncio.gather(*waiters, return_exceptions=True)
    return done


async def _abandon_suppressed(consumer: asyncio.Task[_DrainPair]) -> None:
    """Cancel a consumer and give it the cleanup window to finish.

    A callback that suppresses cancellation would otherwise hold the caller's
    gather for ever. The run must report its timeout rather than wait out a
    reader that was asked to stop and will not, so a consumer still pending
    after the window is abandoned to the loop.
    """
    if consumer.done():
        return
    consumer.cancel()
    await asyncio.wait({consumer}, timeout=_INCOMPLETE_CLEANUP_DRAIN_S)
    if consumer.done():
        await asyncio.gather(consumer, return_exceptions=True)


def _apply_drain_transition(state: _DrainState, transition: _DrainTransition) -> None:
    """Apply one policy decision, then report its expiry if required."""
    state.settled_since = transition.settled_since
    state.preserve = transition.preserve
    if transition.expired:
        raise _CollectionExpiredError(preserve=transition.preserve)


def _renew_proven_window(
    ctx: _CollectionContext,
    state: _DrainState,
) -> bool:
    """Renew a proven drain's bound while its consumer is pending.

    The round chose its bound before waiting, so a deadline that expired
    *during* the wait would otherwise raise with the pre-wait classification —
    a different outcome from the same state arriving at the next round already
    expired, and one that skips the pipe window a survivor-held pipe is owed.
    A callback that finished during the wait is the same problem: re-deciding
    re-anchors the EOF window from its recorded completion, so output arriving
    in the rest of that renewed window is still collected rather than lost to
    the stale anchor.

    Returns
    -------
    bool
        ``True`` when a renewed window means the drain should keep waiting.
    """
    bound = _apply_next_bound(ctx, state)
    return bound is None or bound > 0


def _apply_next_bound(
    ctx: _CollectionContext,
    state: _DrainState,
) -> float | None:
    """Apply the next window and return its bound for the wait."""
    transition = _drain_bound(ctx.execution, ctx.tasks, state)
    _apply_drain_transition(state, transition)
    return transition.bound


def _apply_post_round_transition(
    ctx: _CollectionContext,
    state: _DrainState,
    now: float,
) -> bool:
    """Apply expiry rules after a notification or an empty round.

    An unproven drain re-arms its windows and continues; a proven one stops
    once its deadline has expired and no renewed window replaces it.

    Returns
    -------
    bool
        ``True`` when another round should run.
    """
    if state.unproven:
        _apply_drain_transition(
            state, _continue_after_wait(ctx.execution, ctx.tasks, state, now)
        )
        return True
    return _renew_proven_window(ctx, state)


async def _drain_consumer_rounds(
    ctx: _CollectionContext,
    consumer: asyncio.Task[_DrainPair],
    state: _DrainState,
) -> _DrainPair:
    """Drive the bounded rounds, cancelling and reclaiming the consumer on exit.

    The cancellation and bounded-reclaim steps live here with the round loop
    that owns the consumer: every exit — a result, an expiry, or a caller's
    cancellation — stops the consumer and gives it the cleanup window before
    this frame returns.

    Returns
    -------
    _DrainPair
        The decoded stdout and stderr drains.

    Raises
    ------
    _CollectionExpiredError
        When the work window or the EOF window expires.
    """
    activity = state.activity
    try:
        while True:
            done = await _wait_one_round(
                consumer,
                _round_waiters(activity, state, ctx),
                bound=_apply_next_bound(ctx, state),
            )
            if consumer in done:
                return consumer.result()
            if not _apply_post_round_transition(ctx, state, state.clock()):
                raise _CollectionExpiredError(preserve=state.preserve)
    finally:
        await _abandon_suppressed(consumer)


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
    """
    clock = _drain_clock(ctx.execution)
    started = clock()
    # The run's tracker is the context's, so the drain state and the round
    # waiters observe the same record the callbacks update. The execution
    # bundle is consulted only for a context built without one.
    activity = ctx.activity if ctx.activity is not None else ctx.execution.line_activity
    state = _DrainState(
        unproven=unproven,
        work_started=started,
        clock=clock,
        writer=writer,
        activity=activity,
        supervises_descendants=ctx.execution.supervises_descendants,
    )
    # The fixed settle window belongs to an unproven cleanup: it exists because
    # a survivor may still hold the pipe, not because every run has a budget.
    # A proven drain therefore stamps nothing, so work in a run with
    # ``timeout=None`` stays unbounded and is not judged late against a window
    # the drain never applied. The post-drain checks need the instant itself:
    # the drain names it locally and they run after this frame has gone.
    writer.work_started = started if unproven else None
    return await _drain_consumer_rounds(ctx, asyncio.ensure_future(consume()), state)


__all__ = [
    "_await_consumers_bounded",
    "_idle_waiters",
    "_round_waiters",
    "_wait_one_round",
]
