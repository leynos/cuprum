"""Distinguish supervisor startup errors from expiry of the run's budget."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import errno
import os
import tempfile
import typing as typ

import pytest

from cuprum import TimeoutExpired
from cuprum._supervisor_spawn import _start_with_deadline
from cuprum.unittests._supervisor_review_support import _posix_only, _spawn_config

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _StageObservation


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


class _FailedAttachment:
    """An attachment failure whose raw supervisor still needs settlement."""

    def __init__(self) -> None:
        """Keep the original error and observable settlement coordination."""
        self.error = TimeoutError("pipe attachment failure")
        self.settling = asyncio.Event()
        self.release = asyncio.Event()
        self.settled = False
        self.observation: object = None

    def close_failed_attachment_pipes(self) -> tuple[Exception, ...]:
        """Accept release of the fake's absent attached pipes."""
        return ()

    async def connect_pipes(self) -> None:
        """Fail before the startup budget can expire."""
        raise self.error

    async def settle(self, _process: object, **_kwargs: object) -> None:
        """Retain cleanup until the test permits the raw supervisor's reap."""
        self.observation = _kwargs.get("observation")
        self.settling.set()
        await self.release.wait()
        self.settled = True


@_posix_only
@pytest.mark.parametrize("caller_cancels", [False, True], ids=["deadline", "caller"])
def test_attachment_failure_precedes_cleanup_deadline_but_not_caller_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    caller_cancels: bool,
) -> None:
    """An owned timer cannot replace an attachment error during shielded cleanup."""

    async def run_case() -> None:
        """Cross the original startup deadline while settlement is retained."""
        attachment = _FailedAttachment()

        def request_descriptor() -> int:
            """Supply a seekable descriptor on POSIX hosts without memfd."""
            with tempfile.TemporaryFile() as request:
                return os.dup(request.fileno())

        monkeypatch.setattr(
            "cuprum._supervisor_spawn._request_descriptor", request_descriptor
        )
        monkeypatch.setattr("cuprum._wait4_spawn._spawn_popen", lambda _config: None)
        monkeypatch.setattr(
            "cuprum._wait4_spawn._Wait4Process", lambda *_args: attachment
        )
        monkeypatch.setattr(
            "cuprum._wait4_spawn._settle_raw_supervisor", attachment.settle
        )
        monkeypatch.setattr(
            "cuprum._wait4_spawn.wait4_resource_measurement_available", lambda: True
        )
        config = dc.replace(
            _spawn_config(),
            deadline=100.01,
            configured_timeout=0.01,
            clock=lambda: 100.0,
            observation=typ.cast("_StageObservation", attachment),
        )
        task = asyncio.create_task(
            _start_with_deadline(config, inherited_environment={})
        )
        try:
            await asyncio.wait_for(attachment.settling.wait(), 1.0)
            if caller_cancels:
                task.cancel()
            await asyncio.sleep(0.03)
            assert not task.done(), "startup must wait until attachment cleanup settles"
            attachment.release.set()
            done, _ = await asyncio.wait({task}, timeout=1.0)
            assert task in done, "settled attachment failure must finish promptly"
            if caller_cancels:
                with pytest.raises(asyncio.CancelledError):
                    task.result()
            else:
                with pytest.raises(TimeoutError) as caught:
                    task.result()
                assert caught.value is attachment.error, (
                    "the earlier attachment error must survive its cleanup deadline"
                )
            assert attachment.settled, "the raw supervisor must finish settlement"
            assert attachment.observation is attachment, (
                "raw settlement must receive this run's observation"
            )
        finally:
            attachment.release.set()
            if not task.done():
                task.cancel()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1.0)

    asyncio.run(run_case())
