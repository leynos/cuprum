"""The owned-handle lifetime-budget recipe, shared by its tests.

The users' guide publishes one composition for bounding a held handle's
lifetime: sample an absolute monotonic deadline before ``start()``, arm one
named watchdog that awaits ``handle.wait(timeout=remaining)``, race the
interaction against it, leave the ownership context, then join the watchdog
through cancellation before applying the documented precedence. This module is
that composition in executable form, so the real-child, controlled-clock, and
compatibility cases all exercise the published recipe rather than a
reinterpretation of it.

The recipe adds no runtime API. Its only dependencies are the handle
guarantees stated in ADR-032: one shared settlement, per-caller deadlines,
settlement surviving a cancelled waiter, and a recorded result that stays
readable after expiry.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum.sh import TimeoutExpired

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import CommandResult, SafeCmd
    from cuprum.sh.execution import ExecutionContext

__all__ = [
    "_Budget",
    "_Launch",
    "_LifetimeRun",
    "_bounded",
    "_join_task",
    "_reap_task",
    "_remaining_budget",
    "_run_bounded",
    "_start_launch",
]

#: The name the published recipe gives the watchdog task.
_WATCHDOG_NAME = "owned-handle-lifetime-watchdog"


@dc.dataclass(frozen=True, slots=True)
class _LifetimeRun[T]:
    """What one bounded run produced.

    ``expiry`` is the watchdog's own ``TimeoutExpired`` when the budget ended
    the run, and ``None`` when the interaction completed first. ``result`` is
    the handle's recorded outcome either way, so a case can assert what the
    stop produced as well as that it happened. A block error or any other
    watchdog failure is raised by the composition, not returned here, because
    the documented precedence decides which exception the caller is owed.
    """

    interaction: T | None
    result: CommandResult | None
    expiry: TimeoutExpired | None
    handle: RunningCommand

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


async def _absorb_shielded[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
) -> asyncio.CancelledError | None:
    """Wait for *task* through cancellation without abandoning it.

    The loop re-enters ``asyncio.shield`` after every cancellation, so a second
    request cannot leave the task unobserved while it is still unwinding. A
    failure the task itself raised ends the loop; the caller reads it from the
    task rather than receiving it here, because the documented precedence has
    to weigh it against the block's error.

    Returns
    -------
    asyncio.CancelledError | None
        The first caller cancellation absorbed.
    """
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                break
            cancellation = cancellation or exc
        except BaseException:  # ruff: ignore[blind-except] - the task's own outcome is read by the caller
            break
    return cancellation


async def _join_task[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
) -> tuple[asyncio.CancelledError | None, BaseException | None]:
    """Wait for *task* through cancellation and report its own outcome.

    A failure the task itself raised is returned rather than raised, because
    the caller has to weigh it against the block's error.

    Returns
    -------
    tuple[asyncio.CancelledError | None, BaseException | None]
        The first caller cancellation absorbed, and the task's own failure, if
        it had one. A cancelled task reports a fresh ``CancelledError`` rather
        than raising from ``exception()``.
    """
    cancellation = await _absorb_shielded(task, cancellation)
    if task.cancelled():
        return cancellation, asyncio.CancelledError()
    return cancellation, task.exception()


async def _reap_task[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
) -> tuple[asyncio.CancelledError | None, BaseException | None]:
    """Cancel *task* and wait for it, absorbing further cancellations.

    Cancellation is the right reclaim for the interaction: it owns no child,
    and the handle's context exit is what stops the child. The shield-retry
    loop keeps a second cancellation from abandoning the task while it is still
    unwinding.

    A failure raised while the task unwinds is returned rather than discarded.
    A ``finally`` block that raises during cancellation ends the task with that
    failure, and the documented precedence has to rank it as the block's error.

    Returns
    -------
    tuple[asyncio.CancelledError | None, BaseException | None]
        The first caller cancellation absorbed, and the failure the task raised
        while unwinding, if any. A task that was merely cancelled reports no
        failure.
    """
    if not task.done():
        task.cancel()
    cancellation = await _absorb_shielded(task, cancellation)
    if task.cancelled():
        return cancellation, None
    return cancellation, task.exception()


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
    watchdog = asyncio.create_task(
        handle.wait(timeout=_remaining_budget(deadline, clock)),
        name=_WATCHDOG_NAME,
    )
    cancellation: asyncio.CancelledError | None = None
    block_error: BaseException | None = None
    interaction: asyncio.Task[T] | None = None
    value: T | None = None
    try:
        async with handle:
            interaction = asyncio.create_task(interact())
            try:
                done, _ = await asyncio.wait(
                    {interaction, watchdog},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if interaction in done:
                    value = interaction.result()
            finally:
                cancellation, reaped = await _reap_task(interaction, cancellation)
                if block_error is None and reaped is not None:
                    block_error = reaped
    except asyncio.CancelledError as exc:
        cancellation = cancellation or exc
    except BaseException as exc:  # ruff: ignore[blind-except] - ranked below, not handled
        block_error = exc
    cancellation, expiry = await _join_task(watchdog, cancellation)
    _raise_for_outcome(cancellation, block_error, expiry)
    return typ.cast("T", value)


def _raise_for_outcome(
    cancellation: asyncio.CancelledError | None,
    block_error: BaseException | None,
    watchdog_failure: BaseException | None,
) -> None:
    """Apply ADR-032's precedence to a finished bounded run.

    A cancellation always wins because it is a request that the task stop, not
    a result to report. The lifetime expiry outranks the block's own error so a
    caller is told the child's budget ended, with that block error chained as
    the cause. A non-expiry watchdog failure is last, because it describes the
    observer rather than the interaction.

    Raises
    ------
    asyncio.CancelledError
        If a caller cancellation was absorbed.
    BaseException
        The expiry, block error, or other watchdog failure the precedence
        selects.
    """  # ruff: ignore[docstring-extraneous-exception] - every branch raises one of the three
    if cancellation is not None:
        raise cancellation
    if isinstance(watchdog_failure, TimeoutExpired):
        _raise_expiry(watchdog_failure, block_error)
    if block_error is not None:
        raise block_error
    if watchdog_failure is not None:
        raise watchdog_failure


def _raise_expiry(
    expiry: TimeoutExpired,
    block_error: BaseException | None,
) -> typ.NoReturn:
    """Raise the lifetime expiry, chaining a concurrent block error.

    Raises
    ------
    TimeoutExpired
        Always, with *block_error* as its cause when one exists.
    """  # ruff: ignore[docstring-extraneous-exception] - the instance is the expiry this helper raises
    if block_error is not None:
        raise expiry from block_error
    raise expiry


@dc.dataclass(frozen=True, slots=True)
class _Launch:
    """What a bounded run needs to start a child and observe its PID.

    ``on_started`` is called as soon as ``start()`` returns, before any wait.
    An external watchdog can then record the child immediately, so a recipe
    that wedges before the first wait is still externally bound.
    """

    command: SafeCmd
    context: ExecutionContext
    on_started: cabc.Callable[[RunningCommand], None] | None = None


async def _start_launch(launch: _Launch) -> RunningCommand:
    """Start *launch*'s command and announce the handle to its observer.

    Returns
    -------
    RunningCommand
        The owned handle, before any wait begins.
    """
    handle = await launch.command.start(context=launch.context)
    if launch.on_started is not None:
        launch.on_started(handle)
    return handle


async def _run_bounded[T](
    launch: _Launch,
    interact: cabc.Callable[[RunningCommand], cabc.Coroutine[typ.Any, typ.Any, T]],
    *,
    budget: _Budget,
) -> _LifetimeRun[T]:
    """Sample the deadline before ``start()``, then run ``_bounded``.

    The sampling order is the contract: the budget includes admission, spawn,
    the ``start`` event, and task attachment. A ``start()`` slower than the
    budget leaves a zero remaining budget, and the composition expires
    deterministically rather than granting a fresh window.

    Returns
    -------
    _LifetimeRun[T]
        The interaction's value and the recorded outcome, plus the expiry when
        the watchdog ended the run. Block errors and non-expiry watchdog
        failures propagate, because ``_bounded`` has already ranked them.
    """
    deadline = budget.deadline()
    handle = await _start_launch(launch)
    try:
        value = await _bounded(
            handle,
            deadline,
            lambda: interact(handle),
            clock=budget.clock,
        )
    except TimeoutExpired as expiry:
        return _LifetimeRun(
            interaction=None,
            result=handle.result,
            expiry=expiry,
            handle=handle,
        )
    return _LifetimeRun(
        interaction=value,
        result=handle.result,
        expiry=None,
        handle=handle,
    )
