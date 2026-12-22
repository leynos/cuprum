"""Ordering invariants the bounded teardown must satisfy for every interleaving.

The named examples in ``test_byte_teardown_bound`` pin one scenario each. What
they cannot do is show that the *ordering* rules hold whatever the interleaving
of a cancellation, the stop's completion, and the bound's expiry happens to be.
That is the shape of the contract: the caller's wait must never exceed the
bound, settlement must run exactly once when the pair completes, and a handoff
must never skip it.

This module states those as properties over generated orderings. Each case is
still driven by real ``asyncio`` primitives — a gate the pair awaits and a turn
count that decides when the cancellation lands — so a failure is a real
interleaving, not a modelled one.

The cases run on a virtual clock: a bound is checked against the loop's own
time, so the load on the machine cannot move the result.
"""

from __future__ import annotations

import asyncio
import contextlib

from hypothesis import given
from hypothesis import strategies as st

from cuprum._process_handle.settle import _settle_teardown_bounded
from cuprum._teardown_supervisor import _TeardownBound
from cuprum.unittests._byte_teardown_support import _stage_observation
from cuprum.unittests._virtual_clock_loop import run_on_virtual_clock
from cuprum.unittests.strategies import PROPERTY_SETTINGS

#: Bounds the generated timings stay under, so no case can hang the suite.
_MAX_TURNS = 6
_MAX_BOUND = 0.05
#: Rounding allowed on top of the bound. The clock is virtual, so there is no
#: scheduling delay to allow for; this only absorbs float addition.
_TOLERANCE_S = 1e-6
#: How long a completed ordering is given to reach settlement, so a broken
#: implementation fails rather than hangs. Generous against the bound and
#: turns, small enough that 50 cases of a broken one stay under a minute.
_SETTLE_BUDGET_S = 0.5
#: Raised when the caller's wait ran past its bound; caught by the case.
_OVER_BOUND = "caller wait exceeded the bound"


async def _await_within(
    task: asyncio.Future[None],
    budget: float,
) -> None:
    """Wait for *task* at most *budget* seconds without cancelling it.

    ``asyncio.wait`` is the right primitive here rather than ``asyncio.wait_for``.
    ``wait_for`` cancels the future and then waits for that cancellation to
    finish, and the teardown task absorbs cancellation by design — so a broken
    implementation would hang the case instead of failing it. ``wait`` returns
    the pending set and leaves the task alone, which lets the case fail on the
    timeout it observed.

    A task that finished is asked for its result, so an unexpected failure —
    an error the store or the registry produced, which the case's own
    assertions would otherwise never see — fails the property rather than
    passing it. The expected ``CancelledError`` still reaches the caller, which
    suppresses it.

    Raises
    ------
    OverflowError
        If *task* is still pending when *budget* expires.
    """
    done, _ = await asyncio.wait((task,), timeout=budget)
    if not done:
        raise OverflowError(_OVER_BOUND)
    task.result()


async def _turn(count: int) -> None:
    """Yield *count* times, so a cancellation lands at a chosen turn."""
    for _ in range(count):
        await asyncio.sleep(0)


@PROPERTY_SETTINGS
@given(
    stop_turns=st.integers(min_value=0, max_value=_MAX_TURNS),
    cancel_turns=st.integers(min_value=0, max_value=_MAX_TURNS),
    bound=st.floats(min_value=0.0, max_value=_MAX_BOUND, allow_nan=False),
    should_cancel=st.booleans(),
)
def test_the_caller_wait_and_settlement_hold_for_every_ordering(
    stop_turns: int,
    cancel_turns: int,
    bound: float,
    should_cancel: bool,
) -> None:
    """The wait is bounded and settlement runs at most once, in any order.

    Three facts are asserted together because an implementation can satisfy any
    one alone by breaking another: bounding the wait by abandoning the pair
    would leave settlement at zero, and always waiting would exceed the bound.
    """
    settled = 0
    settled_once = asyncio.Event()

    async def stop() -> None:
        """Complete after *stop_turns* yields, like a real cooperative stop."""
        await _turn(stop_turns)

    async def settle() -> None:
        """Count each time the second step runs, and signal the first."""
        nonlocal settled
        await asyncio.sleep(0)
        settled += 1
        settled_once.set()

    async def scenario() -> float | None:
        """Run one ordering and report the caller's elapsed wait, if cancelled."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        running = asyncio.ensure_future(
            _settle_teardown_bounded(
                stop(),
                settle,
                None,
                bound=_TeardownBound(
                    timeout=bound,
                    observation=_stage_observation(),
                    pid=None,
                ),
            )
        )
        # Let the pair start before any cancellation: a caller cancels an
        # exit that is already running, and a coroutine that never started
        # would otherwise be left unawaited when the task is cancelled.
        await asyncio.sleep(0)
        if should_cancel:
            await _turn(cancel_turns)
            running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _await_within(running, bound + _TOLERANCE_S)
        # Wait for the shared settlement to report its end rather than for a
        # fixed number of turns. The stop here always finishes, so every
        # ordering reaches settlement; a budget keeps a broken implementation
        # that never settles failing the case instead of hanging it.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(settled_once.wait(), timeout=_SETTLE_BUDGET_S)
        return None if not should_cancel else loop.time() - started

    run_on_virtual_clock(scenario())

    # Settlement runs exactly once per teardown: never twice, which a broken
    # arbitration would cause by resuming the pair after a handoff, and never
    # zero times, which an implementation that skips it would cause. The stop
    # always completes, so zero is a real failure here rather than an ordering
    # that had not finished by the time the case ended.
    assert settled == 1, f"settlement must run exactly once, ran {settled} times"


#: A cancellation delivered this far into the budget leaves a renewed deadline
#: outside the original bound plus the slack, so restarting the clock fails.
_RENEWAL_S = 0.04


@PROPERTY_SETTINGS
@given(
    cancel_turns=st.integers(min_value=0, max_value=_MAX_TURNS),
    bound=st.floats(min_value=0.0, max_value=_MAX_BOUND, allow_nan=False),
    cancel_fraction=st.floats(min_value=0.0, max_value=0.9, allow_nan=False),
)
def test_a_cancellation_never_lets_the_wait_exceed_the_bound(
    cancel_turns: int,
    bound: float,
    cancel_fraction: float,
) -> None:
    """A cancellation arriving at any turn cannot renew the caller's budget.

    The stop never completes here, so the pair is either cancelled or handed
    off. Whichever it is, the caller's own wait is still capped by the bound:
    a second clock reading taken after the cancellation is what would let it
    run past it, and this is the case that catches that.

    The gate is released in a ``finally``: a regression this property has to
    report makes the measured wait exceed its budget, and abandoning a stop
    still parked on a closed gate would then hang the session's shutdown
    instead of failing the case.
    """
    release = asyncio.Event()

    async def stop() -> None:
        """Block until the test releases the pair, after the caller has gone."""
        await release.wait()

    async def settle() -> None:
        """Nothing to do: this case is only about the caller's wait."""

    async def scenario() -> float:
        """Cancel at the chosen point and report the elapsed caller wait."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        running = asyncio.ensure_future(
            _settle_teardown_bounded(
                stop(),
                settle,
                None,
                bound=_TeardownBound(
                    timeout=bound,
                    observation=_stage_observation(),
                    pid=None,
                ),
            )
        )
        try:
            # Let the pair start before the cancellation, as the first property
            # does; see the note there.
            await asyncio.sleep(0)
            await _turn(cancel_turns)
            # Turns take no virtual time, and a deadline renewed at the same
            # instant is the same deadline, so also spend part of the budget.
            await asyncio.sleep(bound * cancel_fraction)
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _await_within(running, bound + _TOLERANCE_S)
            return loop.time() - started
        finally:
            release.set()
            await _turn(_MAX_TURNS)

    elapsed = run_on_virtual_clock(scenario())

    assert elapsed <= bound + _TOLERANCE_S, (
        f"the caller waited {elapsed:.3f}s under a {bound:.3f}s bound"
    )


def test_a_cancellation_partway_through_the_budget_does_not_restart_it() -> None:
    """A late cancellation cannot buy a second full bound.

    The generated cases cancel within a handful of event-loop yields, which can
    all land well inside one bound. This case removes that coincidence: the
    cancellation arrives after a controlled fraction of the budget, so an
    implementation that took a fresh deadline would run for roughly twice the
    bound and land outside what the assertion permits. Its sibling above is the
    early-cancellation control.
    """
    release = asyncio.Event()
    bound = _MAX_BOUND

    async def stop() -> None:
        """Park until the test releases the pair."""
        await release.wait()

    async def settle() -> None:
        """Nothing to do: this case is only about the caller's wait."""

    async def scenario() -> float:
        """Cancel one renewal's worth into the budget and time the wait."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        running = asyncio.ensure_future(
            _settle_teardown_bounded(
                stop(),
                settle,
                None,
                bound=_TeardownBound(
                    timeout=bound,
                    observation=_stage_observation(),
                    pid=None,
                ),
            )
        )
        try:
            await asyncio.sleep(_RENEWAL_S)
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _await_within(running, bound + _TOLERANCE_S)
            return loop.time() - started
        finally:
            release.set()
            await _turn(_MAX_TURNS)

    elapsed = run_on_virtual_clock(scenario())

    assert elapsed <= bound + _TOLERANCE_S, (
        f"a late cancellation waited {elapsed:.3f}s under a {bound:.3f}s bound; "
        "a renewed deadline would land near twice that"
    )
