"""Stateful checks for the lifetime-budget composition's orderings.

``_bounded`` arms one watchdog, races the interaction against it, leaves the
ownership context, and joins before ranking the outcome. The rules draw when
the interaction completes, fails, or cancels itself, and when the caller
cancels. Expiry is drawn at arm time with a deadline already in the past, so
the machine needs no wall-clock sleeps and its preconditions depend only on
state the rules themselves recorded. The invariants check a single ranked
outcome, at most one composition cancellation, a joined watchdog, a settled
child, and no pending tasks.
"""

from __future__ import annotations

import asyncio
import time
import typing as typ

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from cuprum import TimeoutExpired
from cuprum.unittests._lifetime_budget_support import _bounded
from cuprum.unittests._running_command_support import (
    _handle,
    _StubProcess,
    _StubRunConfig,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_handle.state import RunningCommand

_STEP_PATIENCE = 5.0
_LIVE_DEADLINE_S = 3600.0
_EXPIRED_DEADLINE_S = -1.0
_SETTLE_STEPS = 50


class _CompositionMachine(RuleBasedStateMachine):
    """Draw the orderings the composition's race and join must survive."""

    def __init__(self) -> None:
        """Install a fresh loop, one live double, and the drawn state."""
        super().__init__()
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.process = _StubProcess()
        self.handle: RunningCommand = _handle(
            self.process,
            _StubRunConfig(grace=0.05),
        )
        self.release = asyncio.Event()
        self.cleanup = asyncio.Event()
        self.task: asyncio.Task[object] | None = None
        self.armed = False
        self.completed = False
        self.caller_cancelled = False
        self.lifetime = "live"
        self.interaction_kind = "return"
        self.interaction_returns = 0
        self.interaction_failed = False
        self.interaction_self_cancelled = False
        self.composition_cancellations = 0
        self.max_interaction_cancelling = 0
        self.outcome: BaseException | None = None

    def teardown(self) -> None:
        """Cancel an unfinished composition, then close the loop."""
        try:
            self.cleanup.set()
            if self.task is not None and not self.task.done():
                self.task.cancel()
                self._drive(asyncio.gather(self.task, return_exceptions=True))
            self._drive(asyncio.sleep(0))
            pending = [task for task in asyncio.all_tasks(self.loop) if not task.done()]
            assert not pending, f"the composition left tasks pending: {pending!r}"
        finally:
            asyncio.set_event_loop(None)
            self.loop.close()

    def _drive[T](self, awaitable: cabc.Awaitable[T]) -> T:
        """Run one awaitable to completion on this machine's own loop."""
        bounded = asyncio.wait_for(awaitable, _STEP_PATIENCE)
        return self.loop.run_until_complete(
            typ.cast("cabc.Coroutine[object, object, T]", bounded)
        )

    def _settle(self) -> None:
        """Drive a bounded number of zero-delay steps and fold completion."""
        if self.task is None or self.completed:
            return
        for _ in range(_SETTLE_STEPS):
            self._drive(asyncio.sleep(0))
            if self.task.done():
                break
        if not self.task.done():
            return
        self.completed = True
        if self.task.cancelled():
            self.outcome = asyncio.CancelledError()
        else:
            self.outcome = self.task.exception()

    def _record_composition_cancellation(self) -> None:
        """Record accepted cancellation requests, not handler entries."""
        current = asyncio.current_task()
        if current is None:
            return
        requests = current.cancelling()
        if requests <= 0:
            return
        self.composition_cancellations += 1
        self.max_interaction_cancelling = max(
            self.max_interaction_cancelling,
            requests,
        )

    def _draw_interaction_outcome(self) -> str:
        """Raise or return the outcome this step drew for the interaction."""
        if self.interaction_kind == "cancel":
            self.interaction_self_cancelled = True
            raise asyncio.CancelledError
        if self.interaction_kind == "fail":
            self.interaction_failed = True
            message = "the interaction failed"
            raise RuntimeError(message)
        self.interaction_returns += 1
        return "interaction"

    async def _hold_cleanup(self) -> None:
        """Hold cleanup at an await so a second request becomes observable."""
        while True:
            self._record_composition_cancellation()
            try:
                await asyncio.shield(self.cleanup.wait())
            except asyncio.CancelledError:
                continue
            return

    async def _interact(self) -> str:
        """Wait for the drawn outcome and record how this interaction ended."""
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self._hold_cleanup()
            raise
        return self._draw_interaction_outcome()

    @rule(lifetime=st.sampled_from(("live", "expired")))
    def arm_the_composition(self, lifetime: str) -> None:
        """Arm one watchdog whose deadline is live or already elapsed."""
        if self.armed:
            return
        deadline = time.monotonic() + (
            _LIVE_DEADLINE_S if lifetime == "live" else _EXPIRED_DEADLINE_S
        )
        self.lifetime = lifetime
        self.task = self.loop.create_task(
            _bounded(self.handle, deadline, self._interact)
        )
        self.armed = True
        self._settle()

    @rule(kind=st.sampled_from(("return", "fail", "cancel")))
    def finish_the_interaction(self, kind: str) -> None:
        """Complete, fail, or self-cancel the interaction, then let it settle."""
        if not self.armed or self.completed:
            return
        self.interaction_kind = kind
        self.release.set()
        self._settle()

    @rule()
    def cancel_the_caller(self) -> None:
        """Cancel the caller and join the composition's own cancellation."""
        if not self.armed or self.completed:
            return
        self.caller_cancelled = True
        assert self.task is not None, "the composition must be armed"
        self.task.cancel()
        self._drive(asyncio.sleep(0))
        self._settle()

    @rule()
    def release_cleanup(self) -> None:
        """Release a cancelled interaction's cleanup barrier."""
        self.cleanup.set()
        self._settle()
        expired_without_caller = (
            self.armed and self.lifetime == "expired" and not self.caller_cancelled
        )
        if expired_without_caller:
            assert self.completed, "a released cleanup must let the expiry finish"
            assert isinstance(self.outcome, TimeoutExpired), (
                "an elapsed deadline must deliver TimeoutExpired"
            )

    @rule()
    def acknowledge_completion(self) -> None:
        """Offer a no-op step while the machine is between orderings."""

    @invariant()
    def the_ranked_outcome_matches_the_orderings(self) -> None:
        """Check ADR-033's precedence over the outcomes this run drew."""
        if not self.completed:
            return
        if self.caller_cancelled:
            assert isinstance(self.outcome, asyncio.CancelledError), (
                "a caller cancellation must outrank every other outcome"
            )
            return
        if isinstance(self.outcome, TimeoutExpired):
            return
        if self.interaction_self_cancelled:
            assert isinstance(self.outcome, asyncio.CancelledError), (
                "an interaction that ended cancelled is the block error"
            )
        elif self.interaction_failed:
            assert isinstance(self.outcome, RuntimeError), (
                "an interaction failure is the block error without an expiry"
            )
        elif self.interaction_returns:
            assert self.outcome is None, (
                "a completed interaction is the successful outcome"
            )

    @invariant()
    def a_composition_cancellation_is_requested_at_most_once(self) -> None:
        """Check the composition never interrupts interaction cleanup twice."""
        assert self.composition_cancellations <= 1, (
            "the composition must request interaction cancellation at most once"
        )
        assert self.max_interaction_cancelling <= 1, (
            "the interaction must never accept a second cancellation request"
        )

    @invariant()
    def a_finished_run_joins_its_tasks(self) -> None:
        """Check a completed composition leaves no task live."""
        if not self.completed:
            return
        pending = [task for task in asyncio.all_tasks(self.loop) if not task.done()]
        assert not pending, f"a completed composition left tasks pending: {pending!r}"

    @invariant()
    def a_finished_run_settles_the_child(self) -> None:
        """Check the ownership context stops the child on every path."""
        if self.completed:
            assert self.process.returncode is not None, (
                "a completed composition must have settled the child"
            )


TestRunningCommandLifetimeBudgetComposition = _CompositionMachine.TestCase
TestRunningCommandLifetimeBudgetComposition.settings = settings(
    max_examples=25,
    stateful_step_count=12,
    deadline=None,
)
