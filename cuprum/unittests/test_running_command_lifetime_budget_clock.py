"""Controlled-clock proof of the lifetime budget's deadline origin.

A real ``start()`` takes an amount of time that cannot be scripted, so the
spawn-inclusive rule is proved here with an injected clock and a command whose
``start()`` advances it by a chosen amount. The watchdog must be given the
deadline sampled *before* ``start()`` minus whatever the start consumed; a
composition that sampled after the spawn would hand the watchdog the whole
budget again and fail these cases.

The budget deliberately does not bound ``start()``: a start that consumes more
than the whole budget still returns a handle, which then expires immediately.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_launch_support import (
    _Launch,
    _run_bounded,
)
from cuprum.unittests._lifetime_budget_support import _Budget

if typ.TYPE_CHECKING:
    import types

    from cuprum.sh import CommandResult, SafeCmd
    from cuprum.sh.execution import ExecutionContext


class _ScriptedClock:
    """A monotonic clock that moves only when a case moves it."""

    def __init__(self, now: float = 0.0) -> None:
        """Start at *now* seconds."""
        self.now = now

    def __call__(self) -> float:
        """Report the current scripted instant."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move forward by *seconds*, modelling a blocking operation."""
        self.now += seconds


class _ExpiringHandle:
    """A handle whose watchdog wait raises the timeout it was given."""

    def __init__(
        self,
        recorded: list[float | None],
        *,
        clock: _ScriptedClock | None = None,
        enter_advance: float = 0.0,
    ) -> None:
        """Record every timeout the composition computes in *recorded*."""
        self._recorded = recorded
        self._clock = clock
        self._enter_advance = enter_advance

    async def __aenter__(self) -> _ExpiringHandle:
        """Enter the ownership context, optionally advancing the clock."""
        if self._clock is not None:
            self._clock.advance(self._enter_advance)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        """Leave the context without suppressing anything."""

    async def wait(
        self,
        *,
        timeout: float | None = None,  # ruff: ignore[async-function-with-timeout] - the scripted expiry is the subject
    ) -> CommandResult:
        """Record *timeout* and raise the expiry it denotes.

        Raises
        ------
        TimeoutExpired
            Always, carrying the timeout the composition computed.
        """
        self._recorded.append(timeout)
        await asyncio.sleep(0)
        # The composition always computes a float; the cast states that the
        # scripted handle is only ever driven by this recipe.
        raise TimeoutExpired(
            cmd=("scripted",),
            timeout=typ.cast("float", timeout),
            output="",
            stderr="",
        )

    @property
    def result(self) -> CommandResult | None:
        """Report no recorded result: the scripted handle never settles."""
        return None


class _DelayedStartCommand:
    """A command whose ``start()`` advances the clock before returning."""

    def __init__(
        self,
        clock: _ScriptedClock,
        delay: float,
        recorded: list[float | None],
        *,
        enter_advance: float = 0.0,
    ) -> None:
        """Configure the start delay and the timeout recorder."""
        self._clock = clock
        self._delay = delay
        self._recorded = recorded
        self._enter_advance = enter_advance

    async def start(
        self,
        *,
        context: ExecutionContext,
        timeout: float | None = None,  # ruff: ignore[async-function-with-timeout] - mirrors SafeCmd.start
    ) -> _ExpiringHandle:
        """Charge *delay* to the clock, then return the handle."""
        self._clock.advance(self._delay)
        return _ExpiringHandle(
            self._recorded,
            clock=self._clock,
            enter_advance=self._enter_advance,
        )


async def _blocked() -> None:
    """Block until the composition reaps this interaction."""
    await asyncio.Event().wait()


def test_spawn_time_is_charged_to_the_budget() -> None:
    """The watchdog receives the budget that remains after ``start()``.

    A budget sampled before the spawn and a start that consumes part of it must
    leave only the remainder. Sampling after the spawn would report the whole
    budget, which is the defect this case rejects.
    """
    clock = _ScriptedClock()
    recorded: list[float | None] = []
    command = _DelayedStartCommand(clock, delay=0.2, recorded=recorded)

    async def run_case() -> None:
        """Prove the start delay is subtracted from the watchdog budget."""
        run = await _run_bounded(
            _Launch(
                typ.cast("SafeCmd", command),
                typ.cast("ExecutionContext", None),
            ),
            lambda _handle: _blocked(),
            budget=_Budget(0.5, clock),
        )
        assert run.expired
        assert run.expiry is not None
        assert run.expiry.timeout == pytest.approx(0.3)

    asyncio.run(run_case())
    assert recorded == [pytest.approx(0.3)], (
        f"the watchdog must be given the remaining budget; got {recorded!r}"
    )


def test_the_watchdog_recomputes_the_remaining_budget_when_it_runs() -> None:
    """The watchdog measures the budget when its coroutine starts.

    The clock advances between task creation and the watchdog's first step.
    The timeout it passes to ``wait`` must be the remainder at that point, not
    the remainder captured when the task was created.
    """
    clock = _ScriptedClock()
    recorded: list[float | None] = []
    command = _DelayedStartCommand(
        clock,
        delay=0.0,
        recorded=recorded,
        enter_advance=0.25,
    )

    async def run_case() -> None:
        """Create the watchdog, let the context advance time, then run it."""
        run = await _run_bounded(
            _Launch(
                typ.cast("SafeCmd", command),
                typ.cast("ExecutionContext", None),
            ),
            lambda _handle: _blocked(),
            budget=_Budget(0.5, clock),
        )
        assert run.expired
        assert run.expiry is not None
        assert run.expiry.timeout == pytest.approx(0.25)

    asyncio.run(run_case())
    assert recorded == [pytest.approx(0.25)], (
        f"the watchdog must compute the remainder when it starts; got {recorded!r}"
    )


def test_a_start_that_consumes_the_budget_leaves_zero() -> None:
    """The budget does not bound ``start()``; the handle expires immediately.

    A start slower than the whole budget still returns a handle. Its watchdog
    budget is floored at zero, which ``wait()`` treats as an already-elapsed
    deadline; no fresh window is granted.
    """
    clock = _ScriptedClock()
    recorded: list[float | None] = []
    command = _DelayedStartCommand(clock, delay=0.8, recorded=recorded)

    async def run_case() -> None:
        """Prove a start that overruns the budget leaves a zero remainder."""
        run = await _run_bounded(
            _Launch(
                typ.cast("SafeCmd", command),
                typ.cast("ExecutionContext", None),
            ),
            lambda _handle: _blocked(),
            budget=_Budget(0.5, clock),
        )
        assert run.expired
        assert run.expiry is not None
        assert run.expiry.timeout == pytest.approx(0.0)

    asyncio.run(run_case())
    assert recorded == [pytest.approx(0.0)], (
        f"a consumed budget must floor at zero, not go negative; got {recorded!r}"
    )
