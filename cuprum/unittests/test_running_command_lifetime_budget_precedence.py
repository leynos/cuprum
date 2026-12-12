"""Property coverage for ADR-033's lifetime-budget outcome ranking.

``_raise_for_outcome`` ranks a caller cancellation, the lifetime expiry, a
block error, and any other watchdog failure. The ranking is an invariant over
every combination of those outcomes, so this module enumerates the product
with Hypothesis rather than restating the combinations as hand-picked
examples.
"""

from __future__ import annotations

import asyncio

from hypothesis import given
from hypothesis import strategies as st

from cuprum import TimeoutExpired
from cuprum.unittests._lifetime_budget_precedence import (
    _raise_for_outcome,
    _select_teardown_error,
)

_BLOCK_KINDS = ("none", "value", "timeout")
_WATCHDOG_KINDS = ("none", "timeout", "failure")
_TEARDOWN_KINDS = ("none", "value", "cancel")
_BLOCK_CASE = st.tuples(
    st.sampled_from(_BLOCK_KINDS),
    st.sampled_from(_TEARDOWN_KINDS),
    st.booleans(),
)


def _block_error(kind: str) -> BaseException | None:
    """Build the block error named by *kind*."""
    if kind == "none":
        return None
    if kind == "value":
        return ValueError("block failed")
    return TimeoutExpired(cmd=("block",), timeout=1.0)


def _teardown_error(kind: str) -> BaseException | None:
    """Build the teardown failure named by *kind*."""
    if kind == "none":
        return None
    if kind == "value":
        return ValueError("teardown failed")
    return asyncio.CancelledError("teardown")


def _watchdog_failure(kind: str) -> BaseException | None:
    """Build the watchdog failure named by *kind*."""
    if kind == "none":
        return None
    if kind == "timeout":
        return TimeoutExpired(cmd=("watchdog",), timeout=1.0)
    return RuntimeError("watchdog failed")


def _assert_ranking(
    caught: BaseException,
    cancellation: asyncio.CancelledError | None,
    block_error: BaseException | None,
    watchdog_failure: BaseException | None,
) -> None:
    """Assert the raised outcome matches ADR-033's ranking."""
    if cancellation is not None:
        assert caught is cancellation, (
            "a caller cancellation must be raised unchanged, before any result"
        )
        assert caught.__cause__ is None, (
            "a caller cancellation must not acquire a cause from the ranking"
        )
    elif isinstance(watchdog_failure, TimeoutExpired):
        assert caught is watchdog_failure, (
            "a watchdog expiry must be raised unchanged, after cancellation"
        )
        assert caught.__cause__ is block_error, (
            "the expiry must chain the concurrent block error as its cause"
        )
    elif block_error is not None:
        assert caught is block_error, (
            "a block error must outrank a non-expiry watchdog failure"
        )
        assert caught.__cause__ is None, (
            "a block error must not acquire the watchdog failure as its cause"
        )
    else:
        assert caught is watchdog_failure, (
            "a non-expiry watchdog failure is raised when nothing outranks it"
        )


@given(
    cancelled=st.booleans(),
    block_case=_BLOCK_CASE,
    watchdog_kind=st.sampled_from(_WATCHDOG_KINDS),
)
def test_the_precedence_ranking_holds_for_every_outcome_combination(
    *,
    cancelled: bool,
    block_case: tuple[str, str, bool],
    watchdog_kind: str,
) -> None:
    """The ranking selects the same outcome for every combination."""
    block_kind, teardown_kind, ended_cancelled = block_case
    cancellation = asyncio.CancelledError("caller") if cancelled else None
    block_error = _block_error(block_kind)
    teardown_error = _teardown_error(teardown_kind)
    if teardown_error is not None:
        block_error = _select_teardown_error(
            block_error,
            teardown_error,
            interaction_ended_cancelled=ended_cancelled,
        )
    watchdog_failure = _watchdog_failure(watchdog_kind)

    no_block_outcome = cancellation is None and block_error is None
    if no_block_outcome and watchdog_failure is None:
        assert _raise_for_outcome(None, None, None) is None, (
            "a run with no outcome must return without raising"
        )
        return

    caught: BaseException | None = None
    try:
        _raise_for_outcome(cancellation, block_error, watchdog_failure)
    except BaseException as exc:  # ruff: ignore[blind-except] - every ranked outcome is a BaseException
        caught = exc
    assert caught is not None, "an outcome must be raised"
    _assert_ranking(caught, cancellation, block_error, watchdog_failure)
