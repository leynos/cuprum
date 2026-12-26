"""Distinguish supervisor startup errors from expiry of the run's budget."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import typing as typ

import pytest

from cuprum import TimeoutExpired
from cuprum._supervisor_spawn import _start_with_deadline
from cuprum.unittests._supervisor_review_support import _spawn_config


@pytest.mark.parametrize(
    "configured_timeout", [None, 30.0], ids=["unbounded", "budgeted"]
)
@pytest.mark.parametrize("error_errno", [None, errno.ETIMEDOUT], ids=["plain", "os"])
def test_startup_timeout_errors_keep_their_identity(
    monkeypatch: pytest.MonkeyPatch,
    configured_timeout: float | None,
    error_errno: int | None,
) -> None:
    """An inner TimeoutError remains the startup failure, not a run deadline."""
    error = (
        TimeoutError("startup failure")
        if error_errno is None
        else TimeoutError(error_errno, "startup failure")
    )

    async def failing_start(*_args: object, **_kwargs: object) -> typ.Never:
        """Fail after the startup timer has been entered."""
        await asyncio.sleep(0)
        raise error

    monkeypatch.setattr("cuprum._supervisor_spawn._start_supervisor", failing_start)
    config = dc.replace(
        _spawn_config(),
        deadline=None if configured_timeout is None else 130.0,
        configured_timeout=configured_timeout,
        clock=lambda: 100.0,
    )
    with pytest.raises(TimeoutError, match="startup failure") as caught:
        asyncio.run(_start_with_deadline(config, inherited_environment={}))
    assert caught.value is error, "startup must propagate the original exception object"


@pytest.mark.parametrize("remaining", [0.0, 0.01], ids=["expired", "expires-in-start"])
def test_startup_budget_expiry_keeps_its_timeout_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    remaining: float,
) -> None:
    """A true deadline expiry cancels started work and preserves timeout metadata."""
    entered: list[bool] = []
    cleaned: list[bool] = []

    async def parked_start(*_args: object, **_kwargs: object) -> typ.Never:
        """Keep startup pending, recording whether cancellation releases it."""
        entered.append(True)
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)
        msg = "startup must not finish without cancellation"
        raise AssertionError(msg)

    monkeypatch.setattr("cuprum._supervisor_spawn._start_supervisor", parked_start)
    config = dc.replace(
        _spawn_config(),
        deadline=100.0 + remaining,
        configured_timeout=0.25,
        clock=lambda: 100.0,
    )
    with pytest.raises(TimeoutExpired) as caught:
        asyncio.run(_start_with_deadline(config, inherited_environment={}))
    assert caught.value.timeout == pytest.approx(0.25), (
        "report the configured run budget"
    )
    assert bool(entered) is (remaining > 0), "an expired budget must not enter startup"
    assert cleaned == entered, (
        "every entered startup must finish its cancellation cleanup"
    )


@pytest.mark.parametrize(
    "configured_timeout", [None, 30.0], ids=["unbounded", "budgeted"]
)
def test_caller_cancellation_is_not_translated_to_a_startup_timeout(
    monkeypatch: pytest.MonkeyPatch,
    configured_timeout: float | None,
) -> None:
    """Caller cancellation reaches startup cleanup without becoming TimeoutExpired."""

    async def run_case() -> None:
        """Cancel an active startup and retrieve its original cancellation."""
        entered = asyncio.Event()
        cleaned = asyncio.Event()

        async def parked_start(*_args: object, **_kwargs: object) -> typ.Never:
            """Record startup entry and release after external cancellation."""
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
            msg = "startup must not finish without cancellation"
            raise AssertionError(msg)

        monkeypatch.setattr("cuprum._supervisor_spawn._start_supervisor", parked_start)
        config = dc.replace(
            _spawn_config(),
            deadline=None if configured_timeout is None else 130.0,
            configured_timeout=configured_timeout,
            clock=lambda: 100.0,
        )
        task = asyncio.create_task(
            _start_with_deadline(config, inherited_environment={})
        )
        try:
            await asyncio.wait_for(entered.wait(), 1.0)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=1.0)
            assert task in done, "caller cancellation must finish startup promptly"
            with pytest.raises(asyncio.CancelledError):
                task.result()
            assert cleaned.is_set(), "startup must complete its cancellation cleanup"
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_case())
