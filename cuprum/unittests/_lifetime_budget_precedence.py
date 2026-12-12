"""Outcome ranking for the lifetime-budget recipe.

ADR-033 ranks a caller cancellation, the lifetime expiry, a block error, and
any other watchdog failure. These helpers decide that ranking and classify a
``CancelledError`` that escaped the owned scope, so the race and the published
composition apply one policy.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_join import _is_new_caller_cancellation


def _interaction_error_outranks(
    block_error: BaseException | None,
    cancellation: asyncio.CancelledError | None,
) -> bool:
    """Whether a reaped interaction error should replace the block error.

    Returns
    -------
    bool
        ``True`` when no block error exists, or when the only block error is a
        teardown ``CancelledError`` and no owner cancellation was recorded.
    """
    if block_error is None:
        return True
    return cancellation is None and isinstance(block_error, asyncio.CancelledError)


def _scope_cancellation(
    exc: asyncio.CancelledError,
    baseline: int,
    block_error: BaseException | None,
) -> tuple[asyncio.CancelledError | None, BaseException | None]:
    """Classify a ``CancelledError`` escaping the owned scope.

    Only a cancellation requested after *baseline* is the caller's. A
    ``CancelledError`` raised by the context exit is a teardown outcome, and it
    never displaces an interaction error captured before the exit ran.

    Returns
    -------
    tuple[asyncio.CancelledError | None, BaseException | None]
        The caller cancellation, if this was one, and the block error.
    """
    if _is_new_caller_cancellation(baseline):
        return exc, block_error
    return None, block_error if block_error is not None else exc


def _raise_for_outcome(
    cancellation: asyncio.CancelledError | None,
    block_error: BaseException | None,
    watchdog_failure: BaseException | None,
) -> None:
    """Apply ADR-033's precedence to a finished bounded run.

    A cancellation always wins because it is a request that the task stop, not
    a result to report. The lifetime expiry outranks the block's own error so a
    caller is told the child's budget ended, with that block error chained as
    the cause. A non-expiry watchdog failure is last, because it describes the
    observer rather than the interaction.

    The public API reports a settlement ``after`` hook's ``TimeoutExpired``
    exactly as it reports the watchdog's own deadline. This composition cannot
    tell the two apart, so any ``TimeoutExpired`` from the watchdog receives
    lifetime-expiry precedence; a hook used here that needs its failure read as
    something other than an expiry must raise a distinct error.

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


def _select_teardown_error(
    block_error: BaseException | None,
    teardown_error: BaseException,
    *,
    interaction_ended_cancelled: bool,
) -> BaseException:
    """Select the block error a context-exit failure leaves.

    Returns
    -------
    BaseException
        The teardown failure when no block error exists, or when the block
        error is only the interaction's own cancellation. A real block failure
        keeps its place, because it outranks the teardown failure.
    """
    if block_error is None or interaction_ended_cancelled:
        return teardown_error
    return block_error


def _select_independent_cancellation(
    block_error: BaseException | None,
    *,
    kept: bool,
    cancelled_by_composition: bool,
    ended_cancelled: bool,
) -> BaseException | None:
    """Rank an interaction that ended as cancelled on its own.

    Returns
    -------
    BaseException | None
        A fresh ``CancelledError`` when the interaction was kept, the
        composition did not cancel it, it ended cancelled, and no block error
        exists; otherwise *block_error* unchanged.
    """
    independent = kept and not cancelled_by_composition and ended_cancelled
    if independent and block_error is None:
        return asyncio.CancelledError()
    return block_error
