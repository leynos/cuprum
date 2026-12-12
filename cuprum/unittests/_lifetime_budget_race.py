"""Race orchestration for the lifetime-budget recipe.

The interaction runs inside the owned handle's context and races the watchdog.
These helpers decide when to cancel or keep the interaction, classify what the
race produced, and leave the context exactly once. Join accounting lives in
:mod:`cuprum.unittests._lifetime_budget_join`, outcome ranking in
:mod:`cuprum.unittests._lifetime_budget_precedence`, and the published
composition in :mod:`cuprum.unittests._lifetime_budget_support`.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum.unittests._lifetime_budget_cancellation import (
    _cancel_unless_already,
    _ended_cancelled,
    _should_cancel,
)
from cuprum.unittests._lifetime_budget_join import (
    _cancellation_count,
    _reap_task,
)
from cuprum.unittests._lifetime_budget_precedence import (
    _interaction_error_outranks,
    _scope_cancellation,
    _select_independent_cancellation,
    _select_teardown_error,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import CommandResult


@dc.dataclass(frozen=True, slots=True)
class _RaceOutcome[T]:
    """What racing one interaction against its watchdog produced."""

    value: T | None
    cancellation: asyncio.CancelledError | None
    block_error: BaseException | None


async def _reap_interaction[T](
    interaction: asyncio.Task[T] | None,
    cancellation: asyncio.CancelledError | None,
    block_error: BaseException | None,
) -> tuple[asyncio.CancelledError | None, BaseException | None, T | None]:
    """Join the interaction and rank any failure it raised.

    Returns
    -------
    tuple[asyncio.CancelledError | None, BaseException | None, T | None]
        The first cancellation absorbed, the block error (which the
        interaction's unwinding failure supplies only when nothing else did),
        and the interaction's successful value when it produced one.
    """
    if interaction is None:
        return cancellation, block_error, None
    cancellation, reaped = await _reap_task(interaction, cancellation)
    if reaped is not None and _interaction_error_outranks(block_error, cancellation):
        # An interaction error outranks a teardown ``CancelledError`` that the
        # context exit reported in its place. A recorded owner cancellation is
        # untouched and still takes precedence.
        block_error = reaped
    return cancellation, block_error, _completed_value(interaction)


def _watchdog_completed(watchdog: asyncio.Task[CommandResult]) -> bool:
    """Whether *watchdog* completed with a result rather than an expiry.

    Returns
    -------
    bool
        ``True`` when the watchdog is done, was not cancelled, and raised no
        failure. A lifetime expiry is a failure, so it returns ``False``.
    """
    return watchdog.done() and not watchdog.cancelled() and watchdog.exception() is None


@dc.dataclass(frozen=True, slots=True)
class _ScopeOutcome[T]:
    """What the owned scope produced when its race resolved."""

    value: T | None
    cancellation: asyncio.CancelledError | None
    block_error: BaseException | None
    interaction: asyncio.Task[T] | None
    keep_interaction: bool
    interaction_cancelled: bool


def _interaction_outcome[T](
    interaction: asyncio.Task[T],
    done: set[asyncio.Task[typ.Any]],
) -> tuple[T | None, BaseException | None]:
    """Read a completed interaction's value or its error before the exit runs.

    A context exit that raises can replace the interaction's error, so the
    error is captured while the scope body still holds it.

    Returns
    -------
    tuple[T | None, BaseException | None]
        The interaction's value, or the error it raised.
    """
    if interaction not in done:
        return None, None
    try:
        return interaction.result(), None
    except BaseException as exc:  # ruff: ignore[blind-except] - ranked by the caller
        return None, exc


def _first_completion[T](
    interaction: asyncio.Task[T],
    watchdog: asyncio.Task[CommandResult],
    done: set[asyncio.Task[typ.Any]],
) -> tuple[T | None, BaseException | None, bool]:
    """Fold the first completed task into a value, block error, and keep flag."""
    if interaction in done:
        value, block_error = _interaction_outcome(interaction, done)
        return value, block_error, False
    return None, None, _watchdog_completed(watchdog)


async def _first_completion_race[T](
    interaction: asyncio.Task[T],
    watchdog: asyncio.Task[CommandResult],
) -> tuple[T | None, BaseException | None, bool]:
    """Wait for the first completion and fold its outcome."""
    done, _ = await asyncio.wait(
        {interaction, watchdog},
        return_when=asyncio.FIRST_COMPLETED,
    )
    return _first_completion(interaction, watchdog, done)


async def _race_scope[T](
    handle: RunningCommand,
    watchdog: asyncio.Task[CommandResult],
    interact: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    baseline: int | None = None,
) -> _ScopeOutcome[T]:
    """Run the interaction inside the owned scope and resolve the race.

    The interaction is cancelled before the context is left when the watchdog
    expires or the caller cancels, and joined after it.

    Parameters
    ----------
    baseline : int | None, default=None
        The cancellation count sampled before any start observer ran. ``None``
        samples it here, which is correct only when no earlier callback could
        have requested the caller's cancellation.

    Returns
    -------
    _ScopeOutcome[T]
        The value an interaction delivered first, the cancellation and block
        error the scope absorbed, and whether the interaction was kept or
        cancelled.
    """
    if baseline is None:
        baseline = _cancellation_count()
    cancellation: asyncio.CancelledError | None = None
    block_error: BaseException | None = None
    interaction: asyncio.Task[T] | None = None
    value: T | None = None
    keep_interaction = False
    interaction_cancelled = False
    try:
        async with handle:
            interaction = asyncio.create_task(interact())
            try:
                # When the watchdog settles without expiring, keep the
                # interaction: a foreground wait may be about to raise its own
                # expiry, so it is joined rather than reaped on a fixed window.
                value, block_error, keep_interaction = await _first_completion_race(
                    interaction, watchdog
                )
            finally:
                if _should_cancel(interaction, keep=keep_interaction):
                    interaction.cancel()
                    interaction_cancelled = True
    except asyncio.CancelledError as exc:
        cancellation, block_error = _scope_cancellation(exc, baseline, block_error)
        interaction_cancelled = _cancel_unless_already(
            interaction, cancelled=interaction_cancelled
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - ranked by the caller
        # A teardown failure outranks an interaction that ended as cancelled,
        # in either ordering. A caller cancellation is recorded separately and
        # still takes precedence over both.
        block_error = _select_teardown_error(
            block_error,
            exc,
            interaction_ended_cancelled=_ended_cancelled(interaction),
        )
        interaction_cancelled = _cancel_unless_already(
            interaction, cancelled=interaction_cancelled
        )
    return _ScopeOutcome(
        value,
        cancellation,
        block_error,
        interaction,
        keep_interaction,
        interaction_cancelled,
    )


async def _race_interaction[T](
    handle: RunningCommand,
    watchdog: asyncio.Task[CommandResult],
    interact: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    baseline: int | None = None,
) -> _RaceOutcome[T]:
    """Race the interaction against the watchdog and settle the context.

    Returns
    -------
    _RaceOutcome[T]
        The interaction's value when it completed first, the cancellation the
        composition absorbed, and the block error it ranked.
    """
    scope = await _race_scope(handle, watchdog, interact, baseline=baseline)
    cancellation, block_error, reaped = await _reap_interaction(
        scope.interaction,
        scope.cancellation,
        scope.block_error,
    )
    # The composition did not cancel it: the interaction ended on its own as
    # cancelled. That is an outcome, not a successful value, so it becomes the
    # block error and is ranked by the documented precedence. It never
    # displaces a recorded caller cancellation or a context-exit failure.
    block_error = _select_independent_cancellation(
        block_error,
        kept=scope.keep_interaction,
        cancelled_by_composition=scope.interaction_cancelled,
        ended_cancelled=_ended_cancelled(scope.interaction),
    )
    value = scope.value
    if value is None:
        value = reaped
    return _RaceOutcome(value, cancellation, block_error)


def _completed_value[T](interaction: asyncio.Task[T] | None) -> T | None:
    """Return an interaction's successful value if it has one.

    Returns
    -------
    T | None
        The value when the task completed without cancellation or failure,
        otherwise ``None``. A failure is read by the join, not here.
    """
    if interaction is None or not interaction.done():
        return None
    if interaction.cancelled() or interaction.exception() is not None:
        return None
    return interaction.result()
