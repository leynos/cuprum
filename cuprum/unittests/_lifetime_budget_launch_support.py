"""Start a child for the lifetime-budget composition and run it bounded.

The launch helpers keep the sampling order that makes the published recipe's
budget spawn-inclusive: the deadline is sampled before ``start()``, the caller
cancellation count before the start observer, and a failure in either the
observer or registration settles the started handle through its ownership
context. The race and precedence machinery stays in
:mod:`cuprum.unittests._lifetime_budget_support`.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_join import (
    _cancellation_count,
    _join_task,
)
from cuprum.unittests._lifetime_budget_support import (
    _Budget,
    _LifetimeRun,
    _run_watchdog,
    _start_watchdog,
    _watchdog_expiry,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_handle.state import RunningCommand
    from cuprum.sh import ExecutionContext, SafeCmd


@dc.dataclass(frozen=True, slots=True)
class _Launch:
    """What a bounded run needs to start a child and observe its PID.

    ``on_started`` is called as soon as ``start()`` returns, before any wait.
    An external watchdog can then record the child immediately, so a recipe
    that wedges before the first wait is still externally bound. A registration
    failure in that observer settles the started handle through the ownership
    context. ``start_timeout`` is the default wait deadline passed to
    ``start()``, never a lifetime bound.
    """

    command: SafeCmd
    context: ExecutionContext
    on_started: cabc.Callable[[RunningCommand], None] | None = None
    start_timeout: float | None = None
    on_failed_start: cabc.Callable[[RunningCommand], cabc.Awaitable[None]] | None = None


async def _settle_observer_failure(
    handle: RunningCommand,
    *,
    baseline: int,
) -> None:
    """Settle *handle* after its observer failed, preserving cancellation.

    Parameters
    ----------
    baseline : int
        The cancellation count sampled before the observer ran. An observer
        that requests its own task's cancellation and then raises would
        otherwise have that request mistaken for history.

    Raises
    ------
    asyncio.CancelledError
        If a caller cancellation arrived while the teardown was unwinding.
        It outranks the observer's earlier failure.
    """  # ruff: ignore[docstring-extraneous-exception] - the instance is the cancellation this helper raises
    teardown = asyncio.ensure_future(handle.__aexit__(None, None, None))
    cancellation, _failure = await _join_task(teardown, None, baseline=baseline)
    if cancellation is not None:
        raise cancellation


async def _settle_failed_start(
    launch: _Launch,
    handle: RunningCommand,
    *,
    baseline: int,
) -> None:
    """Reclaim through the owner, then settle the started handle.

    An unconfirmed reclaim propagates and leaves the child running. A
    confirmed reclaim that re-raises the caller's cancellation still settles
    the handle before the cancellation surfaces.

    Raises
    ------
    asyncio.CancelledError
        If the reclaim re-raised the caller's cancellation after settling.
    """
    if launch.on_failed_start is not None:
        try:
            await launch.on_failed_start(handle)
        except asyncio.CancelledError:
            await _settle_observer_failure(handle, baseline=baseline)
            raise
    await _settle_observer_failure(handle, baseline=baseline)


async def _start_launch_with_baseline(
    launch: _Launch,
) -> tuple[RunningCommand, int]:
    """Start *launch* and sample the caller cancellation count before its observer.

    Returns
    -------
    tuple[RunningCommand, int]
        The owned handle and the cancellation count sampled before
        ``on_started`` ran, for the composition to classify later requests.
    """
    handle = await launch.command.start(
        context=launch.context,
        timeout=launch.start_timeout,
    )
    baseline = _cancellation_count()
    if launch.on_started is not None:
        try:
            launch.on_started(handle)
        except BaseException:
            await _settle_failed_start(launch, handle, baseline=baseline)
            raise
    return handle, baseline


async def _start_launch(launch: _Launch) -> RunningCommand:
    """Start *launch*'s command and announce the handle to its observer.

    Returns
    -------
    RunningCommand
        The owned handle, before any wait begins.
    """
    handle, _baseline = await _start_launch_with_baseline(launch)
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

    A ``TimeoutExpired`` raised by the watchdog is recorded as the expiry
    whatever produced it: the handle API reports a settlement ``after`` hook's
    ``TimeoutExpired`` exactly as it reports the watchdog's deadline, so this
    helper cannot distinguish them either. A hook used here must raise a
    distinct error if the caller has to tell its failure from an expiry. A
    foreground wait's ``TimeoutExpired`` never sets ``expiry``; it is carried
    in ``raised`` instead.

    Returns
    -------
    _LifetimeRun[T]
        The interaction's value and the recorded outcome, plus the expiry when
        the watchdog ended the run. Block errors and non-expiry watchdog
        failures propagate, because ``_bounded`` has already ranked them.
    """
    deadline = budget.deadline()
    handle, baseline = await _start_launch_with_baseline(launch)
    watchdog = _start_watchdog(handle, deadline, budget.clock)
    try:
        value = await _run_watchdog(
            handle,
            watchdog,
            lambda: interact(handle),
            baseline=baseline,
        )
    except TimeoutExpired as raised:
        return _LifetimeRun(
            interaction=None,
            result=handle.result,
            expiry=_watchdog_expiry(watchdog),
            handle=handle,
            raised=raised,
        )
    return _LifetimeRun(
        interaction=value,
        result=handle.result,
        expiry=None,
        handle=handle,
    )
