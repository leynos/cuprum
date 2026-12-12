"""Property coverage for the lifetime-budget outcome selection helpers.

``_select_teardown_error`` and ``_select_independent_cancellation`` decide
which block error survives a teardown failure and whether an interaction that
ended cancelled supplies its own cancellation. Both are invariants over the
outcome combinations, so this module enumerates them with Hypothesis.
"""

from __future__ import annotations

import asyncio

from hypothesis import given
from hypothesis import strategies as st

from cuprum import TimeoutExpired
from cuprum.unittests._lifetime_budget_precedence import (
    _select_independent_cancellation,
    _select_teardown_error,
)

_BLOCK_CASES = st.sampled_from((
    None,
    ValueError("block failed"),
    TimeoutExpired(cmd=("block",), timeout=1.0),
))
_TEARDOWN_CASES = st.sampled_from((
    ValueError("teardown failed"),
    asyncio.CancelledError("teardown"),
))


@given(
    block_error=_BLOCK_CASES,
    teardown_error=_TEARDOWN_CASES,
    ended_cancelled=st.booleans(),
)
def test_a_teardown_failure_is_ranked_against_the_interaction_error(
    *,
    block_error: BaseException | None,
    teardown_error: BaseException,
    ended_cancelled: bool,
) -> None:
    """A teardown failure replaces only a missing or cancellation block error."""
    selected = _select_teardown_error(
        block_error,
        teardown_error,
        interaction_ended_cancelled=ended_cancelled,
    )
    if block_error is None or ended_cancelled:
        assert selected is teardown_error, (
            "the teardown failure must supply the block error when nothing "
            "else did, or when the interaction only ended cancelled"
        )
    else:
        assert selected is block_error, (
            "a real block failure must keep its place over the teardown failure"
        )


@given(
    block_error=_BLOCK_CASES,
    kept=st.booleans(),
    cancelled_by_composition=st.booleans(),
    ended_cancelled=st.booleans(),
)
def test_an_independent_cancellation_is_ranked_only_when_kept(
    *,
    block_error: BaseException | None,
    kept: bool,
    cancelled_by_composition: bool,
    ended_cancelled: bool,
) -> None:
    """Only a kept, non-composition interaction supplies its own cancellation."""
    selected = _select_independent_cancellation(
        block_error,
        kept=kept,
        cancelled_by_composition=cancelled_by_composition,
        ended_cancelled=ended_cancelled,
    )
    independent = kept and not cancelled_by_composition
    if block_error is not None:
        assert selected is block_error, "an existing block error must keep its place"
    elif independent and ended_cancelled:
        assert isinstance(selected, asyncio.CancelledError), (
            "an independent cancellation must become the block error"
        )
    else:
        assert selected is None, "no independent cancellation may be supplied otherwise"
