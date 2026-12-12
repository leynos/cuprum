"""The owned-handle lifetime-budget recipe, shared by its tests.

The users' guide publishes one composition for bounding a held handle's
lifetime: sample an absolute monotonic deadline before ``start()``, arm one
named watchdog that awaits ``handle.wait(timeout=remaining)``, race the
interaction against it, leave the ownership context, then join the watchdog
through cancellation before applying the documented precedence. This module is
that composition in executable form, so the real-child, controlled-clock, and
compatibility cases all exercise the published recipe rather than a
reinterpretation of it.

Join accounting lives in :mod:`cuprum.unittests._lifetime_budget_join`, the
race in :mod:`cuprum.unittests._lifetime_budget_race`, and the outcome ranking
in :mod:`cuprum.unittests._lifetime_budget_precedence`. The façade re-exports
the helpers the recipe's cases import.

The recipe adds no runtime API. Its only dependencies are the handle
guarantees stated in ADR-033: one shared settlement, per-caller deadlines,
settlement surviving a cancelled waiter, and a recorded result that stays
readable after expiry.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_join import (
    _cancellation_count as _cancellation_count,
)
from cuprum.unittests._lifetime_budget_join import (
    _is_new_caller_cancellation as _is_new_caller_cancellation,
)
from cuprum.unittests._lifetime_budget_join import (
    _join_task,
)
from cuprum.unittests._lifetime_budget_join import (
    _reap_task as _reap_task,
)
from cuprum.unittests._lifetime_budget_precedence import _raise_for_outcome
from cuprum.unittests._lifetime_budget_race import _race_interaction

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import CommandResult

__all__ = [
    "_Budget",
    "_LifetimeRun",
    "_bounded",
    "_join_task",
    "_reap_task",
    "_remaining_budget",
]

#: The name the published recipe gives the watchdog task.
_WATCHDOG_NAME = "owned-handle-lifetime-watchdog"


@dc.dataclass(frozen=True, slots=True)
class _LifetimeRun[T]:
    """What one bounded run produced.

    ``expiry`` is the watchdog's own ``TimeoutExpired`` when the budget ended
    the run, and ``None`` otherwise. A foreground wait's expiry is not the
    watchdog's, so it is carried in ``raised`` instead. ``result`` is the
    handle's recorded outcome either way, so a case can assert what the stop
    produced as well as that it happened. A block error or any other watchdog
    failure is raised by the composition, not returned here, because the
    documented precedence decides which exception the caller is owed.
    """

    interaction: T | None
    result: CommandResult | None
    expiry: TimeoutExpired | None
    handle: RunningCommand
    raised: BaseException | None = None

    @property
    def expired(self) -> bool:
        """Whether the lifetime budget, rather than the interaction, ended it."""
        return self.expiry is not None


@dc.dataclass(frozen=True, slots=True)
class _Budget:
    """A spawn-inclusive budget and the clock it is measured against.

    Sampling the deadline from one object keeps the origin and the remaining
    arithmetic on the same clock. The clock is injectable so a controlled case
    can charge spawn time without racing the wall clock.
    """

    seconds: float
    clock: cabc.Callable[[], float] = time.monotonic

    def deadline(self) -> float:
        """Return the absolute deadline sampled at this instant.

        Returns
        -------
        float
            ``clock()`` plus the budget, before ``start()`` is awaited.
        """
        return self.clock() + self.seconds


def _remaining_budget(
    deadline: float,
    clock: cabc.Callable[[], float],
) -> float:
    """Return the watchdog's share of *deadline*, floored at zero.

    A non-positive value is meaningful rather than invalid: ``wait()`` treats it
    as an already-elapsed deadline, which is what makes a spawn that consumed
    the whole budget expire deterministically.

    Returns
    -------
    float
        The non-negative seconds left before *deadline*.
    """
    return max(0.0, deadline - clock())


async def _wait_within_budget(
    handle: RunningCommand,
    deadline: float,
    clock: cabc.Callable[[], float],
) -> CommandResult:
    """Wait with the budget that remains when the watchdog coroutine starts.

    Returns
    -------
    CommandResult
        The handle's recorded outcome.
    """
    return await handle.wait(timeout=_remaining_budget(deadline, clock))


def _start_watchdog(
    handle: RunningCommand,
    deadline: float,
    clock: cabc.Callable[[], float],
) -> asyncio.Task[CommandResult]:
    """Arm the one named watchdog wait for *handle*.

    Returns
    -------
    asyncio.Task[CommandResult]
        The watchdog task, already scheduled.
    """
    return asyncio.create_task(
        _wait_within_budget(handle, deadline, clock),
        name=_WATCHDOG_NAME,
    )


async def _run_watchdog[T](
    handle: RunningCommand,
    watchdog: asyncio.Task[CommandResult],
    interact: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    baseline: int | None = None,
) -> T:
    """Run the race, join the watchdog, and apply the documented precedence."""
    outcome = await _race_interaction(handle, watchdog, interact, baseline=baseline)
    cancellation, expiry = await _join_task(watchdog, outcome.cancellation)
    _raise_for_outcome(cancellation, outcome.block_error, expiry)
    return typ.cast("T", outcome.value)


def _watchdog_expiry(
    watchdog: asyncio.Task[CommandResult],
) -> TimeoutExpired | None:
    """Return the watchdog's own expiry, when it failed with one.

    The handle API reports a settlement ``after`` hook's ``TimeoutExpired``
    exactly as it reports the watchdog's own deadline, so callers that record
    an expiry cannot tell the two apart either.

    Returns
    -------
    TimeoutExpired | None
        The watchdog's failure when it is a ``TimeoutExpired``; ``None`` when
        the watchdog is still running, was cancelled, succeeded, or failed
        with another error.
    """
    if not watchdog.done() or watchdog.cancelled():
        return None
    failure = watchdog.exception()
    return failure if isinstance(failure, TimeoutExpired) else None


async def _bounded[T](
    handle: RunningCommand,
    deadline: float,
    interact: cabc.Callable[[], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    clock: cabc.Callable[[], float] = time.monotonic,
) -> T:
    """Run *interact* under the lifetime budget ending at *deadline*.

    The composition is the one the users' guide publishes. The watchdog owns
    the expiry; the interaction owns the caller's work. Leaving the handle
    context settles a child that is still live, so an interaction that finishes
    first still ends the child rather than leaving it to the watchdog.

    The interaction is cancelled before the context is left when the watchdog
    expires or the caller cancels, and joined after it. Neither the context exit
    nor the outer cancellation handler cancels it a second time. A cleanup that awaits
    the child's settlement therefore cannot keep the child alive until the
    deadline. When the watchdog completes successfully, the child has already
    settled, so the interaction is joined instead of cancelled; its own outcome
    is delivered to the caller.

    Parameters
    ----------
    handle : RunningCommand
        The owned handle. Its context is entered here and left on every path.
    deadline : float
        The absolute monotonic deadline, sampled before ``start()``.
    interact : cabc.Callable[[], cabc.Coroutine]
        A factory for the interaction coroutine. It is created as a task only
        after the watchdog exists.
    clock : cabc.Callable[[], float], default=time.monotonic
        The clock the remaining budget is measured against. Injectable so a
        case can script spawn time without racing the wall clock.

    Returns
    -------
    T
        The interaction's own result when it completed first.

    Raises
    ------
    asyncio.CancelledError
        If the caller was cancelled; the watchdog is joined first.
    TimeoutExpired
        If the watchdog's budget expired, chaining a concurrent block error.
    BaseException
        The block's error, or a non-expiry watchdog failure, in the documented
        precedence order.
    """  # ruff: ignore[docstring-extraneous-exception] - the precedence is the contract
    watchdog = _start_watchdog(handle, deadline, clock)
    return await _run_watchdog(handle, watchdog, interact)
