"""Unit contracts for synchronous line callback task ownership."""

from __future__ import annotations

import asyncio
import logging
import time
import typing as typ
from unittest import mock

import pytest

from cuprum import _sync_callback_loop as callback_loop
from cuprum import _sync_callback_observation as observation
from cuprum import _sync_callback_shutdown as policy
from cuprum import _sync_callbacks


def test_retrieve_callback_discards_cancelled_and_successful_tasks() -> None:
    """Successful outcomes are observed and removed without loop reports."""

    async def drive() -> None:
        """Exercise completion retrieval inside an owned event loop."""
        tasks: set[asyncio.Future[None]] = set()
        with _sync_callbacks._callback_scope() as scope:
            tasks = scope.tasks
            reported: list[dict[str, object]] = []
            loop = asyncio.get_running_loop()
            loop.set_exception_handler(lambda _loop, context: reported.append(context))
            await asyncio.sleep(0)
            cancelled = asyncio.get_running_loop().create_future()
            tasks.add(cancelled)
            cancelled.cancel()
            _sync_callbacks._retrieve_callback(cancelled, scope=scope)
            assert cancelled not in tasks, "cancelled callback must leave the owner set"

            successful = asyncio.get_running_loop().create_future()
            tasks.add(successful)
            successful.set_result(None)
            _sync_callbacks._retrieve_callback(successful, scope=scope)
            assert successful not in tasks, (
                "successful callback must leave the owner set"
            )
            assert not reported, "non-failing outcomes must not reach the loop handler"

    asyncio.run(drive())


def test_retrieve_callback_reports_a_failure_once_and_discards_it() -> None:
    """A late callback error uses the loop handler exactly once."""

    async def drive() -> None:
        """Exercise late failure reporting inside an owned event loop."""
        tasks: set[asyncio.Future[None]] = set()
        with _sync_callbacks._callback_scope() as scope:
            tasks = scope.tasks
            reports: list[dict[str, object]] = []
            loop = asyncio.get_running_loop()
            loop.set_exception_handler(lambda _loop, context: reports.append(context))
            error = ValueError("callback failed after reader cancellation")
            await asyncio.sleep(0)
            failed: asyncio.Future[None] = loop.create_future()
            failed.set_exception(error)
            tasks.add(failed)
            _sync_callbacks._retrieve_callback(failed, scope=scope)
            assert failed not in tasks, "failed callback must leave the owner set"
            assert len(reports) == 1, "late failure must be reported once"
            assert (
                reports[0]["message"]
                == "line callback failed after reader cancellation"
            ), (
                "handler context must name the late callback failure; "
                f"got {reports[0]!r}"
            )
            assert reports[0]["exception"] is error, (
                "handler must receive the original error"
            )

    asyncio.run(drive())


def test_shutdown_returns_immediately_when_only_its_caller_is_pending() -> None:
    """No owned or unrelated task means shutdown has no wait to perform."""

    async def drive() -> float:
        """Measure shutdown with only the current task alive."""
        started = time.monotonic()
        result = await callback_loop._settle_callbacks(
            set(),
            deadline=asyncio.get_running_loop().time() + 0.02,
        )
        observation._report_settlement(result, 0.02)
        return time.monotonic() - started

    assert asyncio.run(drive()) < 0.1, "empty shutdown must not consume its allowance"


def test_shutdown_reports_an_unrelated_task_failure() -> None:
    """A failing task's cancellation finalizer reaches the loop exception hook."""

    async def drive() -> None:
        """Arrange a task whose cancellation cleanup raises."""
        loop = asyncio.get_running_loop()
        reports: list[dict[str, object]] = []
        loop.set_exception_handler(lambda _loop, context: reports.append(context))
        started = asyncio.Event()

        async def fail_during_cancel() -> None:
            """Raise from finalization after shutdown requests cancellation."""
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                message = "failure during shutdown"
                raise RuntimeError(message)

        task = asyncio.create_task(fail_during_cancel())
        try:
            await started.wait()
            result = await callback_loop._settle_callbacks(
                set(),
                deadline=asyncio.get_running_loop().time() + 0.02,
            )
            observation._report_settlement(result, 0.02)
            assert task.done(), (
                "shutdown must observe the task's cancellation finalizer"
            )
            assert len(reports) == 1, (
                "shutdown must report the task's finalizer failure"
            )
            assert isinstance(reports[0].get("exception"), RuntimeError), (
                f"the loop handler must receive the task error; got {reports[0]!r}"
            )
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(drive())


def test_shutdown_bounds_a_task_that_suppresses_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A task that ignores cancellation is reported after one shared allowance."""

    async def drive() -> None:
        """Exercise bounded shutdown while retaining deterministic cleanup."""
        release = asyncio.Event()
        started = asyncio.Event()

        async def stubborn() -> None:
            """Keep waiting until the test releases this cancellation-resistant task."""
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue

        task = asyncio.create_task(stubborn())
        try:
            await started.wait()
            before = time.monotonic()
            result = await callback_loop._settle_callbacks(
                set(),
                deadline=asyncio.get_running_loop().time() + 0.02,
            )
            observation._report_settlement(result, 0.02)
            elapsed = time.monotonic() - before
            assert 0.02 <= elapsed < 0.5, (
                f"shutdown should wait one bounded interval, got {elapsed:.3f}s"
            )
            records = [
                record
                for record in caplog.records
                if record.name == observation._LOGGER.name
            ]
            assert len(records) == 1, (
                f"one abandoned-task warning is required, got {records!r}"
            )
            assert records[0].levelno == logging.WARNING, (
                "abandonment must be reported as a warning"
            )
            assert records[0].args == (1,), (
                f"warning must count pending tasks; got {records[0].args!r}"
            )
            assert (
                vars(records[0])["cuprum_action"] == "sync_callback_shutdown_abandoned"
            ), "expected callback abandonment action"
            assert vars(records[0])["cuprum_outcome"] == "abandoned", (
                "expected abandoned outcome"
            )
            assert vars(records[0])["cuprum_pending_tasks"] == 1, (
                "expected one pending callback"
            )
            assert vars(records[0])["cuprum_callback_allowance_s"] == pytest.approx(
                0.02
            ), "expected injected callback allowance"
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    caplog.set_level(logging.WARNING, logger=observation._LOGGER.name)
    asyncio.run(drive())


@pytest.mark.parametrize("verb", ["finishing", "finish"])
def test_shutdown_executor_uses_timeout_and_fails_open_on_log_error(verb: str) -> None:
    """The known timeout diagnostic cannot replace the command outcome."""

    async def drive() -> None:
        """Exercise a promoted timeout warning and failing log boundary."""
        loop = asyncio.get_running_loop()
        message = (
            f"The executor did not {verb} joining its threads "
            f"within {policy._EXECUTOR_SETTLE_S} seconds."
        )
        shutdown = mock.AsyncMock(side_effect=RuntimeWarning(message))
        with (
            mock.patch.object(loop, "shutdown_default_executor", shutdown),
            mock.patch.object(
                observation._LOGGER,
                "log",
                side_effect=RuntimeError("handler failed"),
            ) as emit,
        ):
            outcome = await policy._shutdown_executor(
                typ.cast("asyncio.BaseEventLoop", loop), (3, 12, 3)
            )
            if outcome is policy._ExecutorOutcome.EXPIRED:
                observation._report_executor_expiry(policy._EXECUTOR_SETTLE_S)
        shutdown.assert_awaited_once_with(timeout=policy._EXECUTOR_SETTLE_S)
        emit.assert_called_once()

    asyncio.run(drive())


@pytest.mark.parametrize("patch", [2, 3])
def test_shutdown_executor_propagates_an_unrelated_runtime_warning(patch: int) -> None:
    """Warnings outside the known executor timeout retain normal semantics."""

    async def drive() -> None:
        """Exercise propagation of a distinct executor warning."""
        loop = asyncio.get_running_loop()
        shutdown = mock.AsyncMock(
            side_effect=RuntimeWarning("unrelated executor warning")
        )
        with (
            mock.patch.object(loop, "shutdown_default_executor", shutdown),
            pytest.raises(RuntimeWarning, match="unrelated executor warning"),
        ):
            await policy._shutdown_executor(
                typ.cast("asyncio.BaseEventLoop", loop), (3, 12, patch)
            )
        shutdown.assert_awaited_once()

    asyncio.run(drive())


def test_legacy_executor_bounds_the_wait_before_the_join(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A join timeout alone cannot release a caller waiting on an early loop."""

    async def drive() -> None:
        """Model the pre-3.12.3 executor waiting before its final join."""
        loop = asyncio.get_running_loop()
        release = asyncio.Event()

        async def wait_before_join(**_options: float) -> None:
            """Block until cancellation reaches the executor."""
            await release.wait()

        shutdown = mock.AsyncMock(side_effect=wait_before_join)
        with (
            mock.patch.object(loop, "shutdown_default_executor", shutdown),
        ):
            outcome = await asyncio.wait_for(
                policy._shutdown_executor(
                    typ.cast("asyncio.BaseEventLoop", loop),
                    (3, 12, 2),
                    allowance_s=0.02,
                ),
                timeout=2.0,
            )
        assert outcome is policy._ExecutorOutcome.EXPIRED, "legacy executor must expire"

    asyncio.run(drive())


def test_legacy_executor_join_warning_preserves_command_result() -> None:
    """A completed shutdown can warn before the join thread has exited."""

    async def command(_scope: _sync_callbacks._CallbackScope) -> int:
        """Supply a successful result before the runner closes its loop."""
        return await asyncio.to_thread(int, "42")

    shutdown = mock.AsyncMock(
        side_effect=RuntimeWarning(
            "The executor did not finishing joining its threads within 0 seconds."
        )
    )
    with (
        mock.patch.object(asyncio.BaseEventLoop, "shutdown_default_executor", shutdown),
    ):
        result = callback_loop._run_with_sync_callbacks(
            command, policy=callback_loop._ShutdownPolicy((3, 12, 2))
        )
    assert result == 42, "a promoted join warning must preserve command success"
    shutdown.assert_awaited_once_with(timeout=0)


@pytest.mark.parametrize("verb", ["finishing", "finish"])
@pytest.mark.parametrize("allowance", [0, 0.25])
def test_executor_timeout_warning_classification(verb: str, allowance: float) -> None:
    """Only the two known timeout diagnostics defer to the command outcome."""
    message = (
        f"The executor did not {verb} joining its threads within {allowance} seconds."
    )
    assert policy._is_executor_timeout_warning(RuntimeWarning(message), allowance), (
        f"expected CPython join warning {message!r}"
    )
    assert not policy._is_executor_timeout_warning(
        RuntimeWarning(message + "extra"), allowance
    ), f"must reject trailing text after {message!r}"
    assert not policy._is_executor_timeout_warning(RuntimeWarning(message), 9), (
        f"must reject mismatched allowance for {message!r}"
    )


def test_executor_expiry_has_structured_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Executor expiry is observable even when warnings become exceptions."""
    observation._report_executor_expiry(policy._EXECUTOR_SETTLE_S)
    record = caplog.records[-1]
    assert vars(record)["cuprum_action"] == "sync_executor_shutdown_expired", (
        "expected executor expiry action"
    )
    assert vars(record)["cuprum_outcome"] == "expired", "expected expired outcome"
    assert vars(record)["cuprum_executor_allowance_s"] == policy._EXECUTOR_SETTLE_S, (
        "expected executor allowance"
    )


@pytest.mark.parametrize("failed", [False, True])
def test_private_loop_preserves_an_existing_thread_loop(failed: bool) -> None:
    """Private callback execution must retain the caller's ambient loop."""
    ambient = asyncio.new_event_loop()
    asyncio.set_event_loop(ambient)

    async def command(_scope: _sync_callbacks._CallbackScope) -> int:
        """Return or fail inside the dedicated callback loop."""
        await asyncio.sleep(0)
        assert asyncio.get_running_loop() is not ambient, (
            "command must use a private loop"
        )
        if failed:
            message = "command failed"
            raise LookupError(message)
        return 42

    try:
        if failed:
            with pytest.raises(LookupError, match="command failed"):
                callback_loop._run_with_sync_callbacks(
                    command, policy=callback_loop._ShutdownPolicy((3, 12, 3))
                )
        else:
            result = callback_loop._run_with_sync_callbacks(
                command, policy=callback_loop._ShutdownPolicy((3, 12, 3))
            )
            assert result == 42, "private command result must survive shutdown"
        assert asyncio.get_event_loop() is ambient, (
            "the ambient event loop must remain current"
        )
        assert not ambient.is_closed(), (
            "the private runner must not close the ambient loop"
        )
    finally:
        ambient.close()
        asyncio.set_event_loop(None)
