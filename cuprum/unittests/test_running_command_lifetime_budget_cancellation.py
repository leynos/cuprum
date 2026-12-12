"""Controlled cancellation orderings for the lifetime-budget recipe.

The caller's cancellation, the interaction's own cancellation, and a
cancellation that arrives while a cleanup is unwinding all surface as the same
exception. These doubles script each ordering so the recipe's rule — cancel
once, join afterwards, and raise the caller's cancellation — is exercised
rather than raced.

The process doubles come from :mod:`cuprum.unittests._running_command_support`;
the composition comes from :mod:`cuprum.unittests._lifetime_budget_support`.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import typing as typ

import pytest

from cuprum.sh import ExecutionContext, TimeoutExpired
from cuprum.unittests._lifetime_budget_support import (
    _bounded,
    _cancellation_count,
    _is_new_caller_cancellation,
)
from cuprum.unittests._running_command_support import (
    _TERMINATED,
    _handle,
    _StubProcess,
    _StubRunConfig,
)
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)

if typ.TYPE_CHECKING:
    import types

    from cuprum._process_handle.state import RunningCommand


def test_a_failure_raised_while_reaping_is_chained_to_the_expiry() -> None:
    """A cleanup failure during cancellation is the block error, not a discard.

    The interaction is cancelled by the watchdog. Its ``finally`` raises while
    unwinding, so the task ends with that failure rather than as cancelled. It
    must become the cause the lifetime expiry is raised from.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Expire a run whose interaction raises while being reaped."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)

            async def interact() -> None:
                """Raise from the cancellation cleanup."""
                try:
                    await asyncio.Event().wait()
                finally:
                    message = "interaction cleanup failed"
                    raise RuntimeError(message)

            with pytest.raises(TimeoutExpired) as raised:
                await _bounded(handle, time.monotonic(), interact)
            cause = raised.value.__cause__
            assert isinstance(cause, RuntimeError), (
                f"the cleanup failure must be chained, got {cause!r}"
            )
            assert str(cause) == "interaction cleanup failed"
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_owner_cancellation_does_not_wait_for_a_long_budget() -> None:
    """A cleanup that awaits settlement cannot delay the stop to the deadline.

    The interaction is cancelled by the owner, not by the watchdog. Its
    ``finally`` awaits the child. The context exit must stop the child before
    the cleanup is joined, so a 30-second budget cannot keep the cancellation
    waiting for its deadline.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel an owner whose interaction cleanup awaits settlement."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            interacting = asyncio.Event()
            cleanup_finished = asyncio.Event()

            async def interact() -> None:
                """Block until cancelled, then await the child's settlement."""
                interacting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await handle.wait()
                    cleanup_finished.set()

            task = asyncio.create_task(
                _bounded(handle, time.monotonic() + 30.0, interact)
            )
            await interacting.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            assert cleanup_finished.is_set(), (
                "the context exit must stop the child before the cleanup is joined"
            )
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_caller_cancellation_coinciding_with_the_interaction_is_recorded() -> None:
    """A caller cancellation survives a coincident interaction cancellation.

    The watchdog expires and the composition cancels the interaction. The
    interaction's cleanup then cancels the composition at the instant it
    finishes as cancelled, so both cancellations surface together. The caller's
    cancellation must still be recorded and raised instead of the expiry.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel the caller from the interaction's final cleanup step."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            watched = _WatchedHandle(handle)
            interacting = asyncio.Event()
            release = asyncio.Event()
            owner: list[asyncio.Task[None]] = []

            async def interact() -> None:
                """Block, then cancel the owner as the interaction finishes."""
                interacting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await release.wait()
                    owner[0].cancel()

            task = asyncio.create_task(
                _bounded(
                    typ.cast("RunningCommand", watched),
                    time.monotonic() + 0.01,
                    interact,
                )
            )
            owner.append(task)
            await interacting.wait()
            await watched.context_exited.wait()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_kept_interaction_cancelled_independently_is_not_success() -> None:
    """An interaction that cancels itself after settlement is not a success.

    The watchdog returns the recorded result while the interaction is still
    running, so the composition keeps and joins it. The interaction then ends
    on its own as cancelled. That outcome must reach the caller rather than
    being reported as a ``None`` success.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel the interaction itself after the watchdog completes."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            watched = _WatchedHandle(handle)
            interacting = asyncio.Event()
            release = asyncio.Event()

            interaction_done = asyncio.Event()

            async def interact() -> None:
                """Block until released, then cancel this task."""
                interacting.set()
                await release.wait()
                interaction_done.set()
                current = asyncio.current_task()
                assert current is not None
                current.cancel()
                await asyncio.Event().wait()

            task = asyncio.create_task(
                _bounded(
                    typ.cast("RunningCommand", watched),
                    time.monotonic() + 30.0,
                    interact,
                )
            )
            await interacting.wait()
            await watched.terminate()
            await watched.context_exited.wait()
            assert not interaction_done.is_set(), (
                "the interaction must still be pending when the kept join begins"
            )
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


class _WatchedHandle:
    """Handle wrapper that signals when the watchdog's wait has returned."""

    def __init__(self, handle: RunningCommand) -> None:
        """Wrap *handle* and create the watchdog signal."""
        self._handle = handle
        self.context_exited = asyncio.Event()

    async def __aenter__(self) -> _WatchedHandle:
        """Enter the wrapped scope."""
        await self._handle.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        """Leave the wrapped scope, then signal that the join is next."""
        await self._handle.__aexit__(exc_type, exc, traceback)
        self.context_exited.set()

    async def wait(
        self,
        *,
        timeout: float | None = None,  # ruff: ignore[async-function-with-timeout] - delegated watchdog
    ) -> object:
        """Delegate the wait to the wrapped handle."""
        return await self._handle.wait(timeout=timeout)

    async def terminate(self, *, grace: float | None = None) -> object:
        """Delegate the cooperative stop."""
        return await self._handle.terminate(grace=grace)

    @property
    def result(self) -> object:
        """The wrapped handle's recorded result."""
        return self._handle.result

    @property
    def pid(self) -> int | None:
        """The wrapped handle's PID."""
        return self._handle.pid


class _OrderedHandle:
    """Handle whose watchdog wait completes before the interaction can finish."""

    def __init__(self) -> None:
        """Create the handle with both completion signals unset."""
        self.watchdog_done = asyncio.Event()

    async def __aenter__(self) -> _OrderedHandle:
        """Enter the scope."""
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _traceback: object,
    ) -> None:
        """Leave the scope without suppressing anything."""

    async def wait(
        self,
        *,
        timeout: float | None = None,  # ruff: ignore[async-function-with-timeout] - scripted expiry
    ) -> object:
        """Signal that the watchdog completed, then raise its expiry.

        Raises
        ------
        TimeoutExpired
            Always, with the timeout the composition computed.
        """
        self.watchdog_done.set()
        raise TimeoutExpired(
            cmd=("ordered",),
            timeout=typ.cast("float", timeout),
            output="",
            stderr="",
        )


def test_both_tasks_are_complete_when_the_race_resolves() -> None:
    """The simultaneous-ordering test resolves with both tasks complete.

    The interaction waits for the watchdog's own completion signal, so when the
    race resolves the watchdog has raised its expiry and the interaction has
    ended as cancelled. The watchdog's expiry is still the reported outcome.
    """
    from cuprum.unittests._lifetime_budget_support import _bounded

    async def run_case() -> None:
        """Complete both tasks, then assert the watchdog expiry wins."""
        handle = _OrderedHandle()
        interaction_done = asyncio.Event()

        async def interact() -> None:
            """Wait for the watchdog, then end as cancelled."""
            await handle.watchdog_done.wait()
            interaction_done.set()
            raise asyncio.CancelledError

        with pytest.raises(TimeoutExpired) as raised:
            await _bounded(
                typ.cast("RunningCommand", handle),
                time.monotonic(),
                interact,
            )
        assert handle.watchdog_done.is_set(), "the watchdog must have completed"
        assert interaction_done.is_set(), "the interaction must have completed"
        assert isinstance(raised.value.__cause__, asyncio.CancelledError), (
            "the interaction's cancellation must be the expiry's chained cause"
        )

    asyncio.run(run_case())


def test_a_teardown_failure_outranks_a_kept_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A context-exit failure is not replaced by a kept interaction's cancel.

    The watchdog succeeds and keeps the interaction. The context exit then
    raises a teardown failure and the composition cancels the pending
    interaction. That failure must be ranked before the interaction's own
    cancellation.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Raise from the context exit while a kept interaction is pending."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            interacting = asyncio.Event()
            exit_started = asyncio.Event()
            interaction_finished = asyncio.Event()

            async def interact() -> None:
                """Settle, then cancel itself once the context exit begins."""
                interacting.set()
                await handle.terminate()
                await exit_started.wait()
                current = asyncio.current_task()
                assert current is not None
                current.cancel()
                try:
                    await asyncio.Event().wait()
                finally:
                    interaction_finished.set()

            async def failing_exit(
                _self: object,
                _exc_type: object,
                _exc: object,
                _traceback: object,
            ) -> None:
                """Wait for the interaction, then fail the context exit."""
                exit_started.set()
                await interaction_finished.wait()
                message = "teardown failed"
                raise RuntimeError(message)

            monkeypatch.setattr(type(handle), "__aexit__", failing_exit)
            task = asyncio.create_task(
                _bounded(handle, time.monotonic() + 30.0, interact)
            )
            await interacting.wait()
            await asyncio.sleep(0.05)
            with pytest.raises(RuntimeError, match="teardown failed"):
                await asyncio.wait_for(task, timeout=2.0)
            assert handle.result is not None
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_teardown_cancellation_does_not_replace_the_interaction_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A teardown ``CancelledError`` is not an owner cancellation.

    The interaction raises ``ValueError`` before the exit runs; the exit then
    raises ``CancelledError`` without any owner cancellation request. The
    captured interaction error is the caller's outcome.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Raise ValueError in the body and CancelledError from the exit."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            interacting = asyncio.Event()

            async def interact() -> None:
                """Settle the child, then fail before the context exit runs."""
                interacting.set()
                await handle.terminate()
                message = "interaction failed"
                raise ValueError(message)

            async def cancelling_exit(
                _self: object,
                _exc_type: object,
                _exc: object,
                _traceback: object,
            ) -> None:
                """Raise a cancellation from the context exit."""
                await asyncio.sleep(0)
                raise asyncio.CancelledError

            monkeypatch.setattr(type(handle), "__aexit__", cancelling_exit)
            with pytest.raises(ValueError, match="interaction failed"):
                await _bounded(handle, time.monotonic() + 30.0, interact)
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_caller_cancellation_message_survives_a_kept_self_cancellation() -> None:
    """A kept interaction that cancels itself cannot replace the caller's error.

    The caller cancels during the join with a message, then the kept
    interaction cancels itself. The caller's original ``CancelledError`` — with
    its message — is the outcome, not a fresh cancellation.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Cancel the caller during the join, then let the interaction cancel."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            watched = _WatchedHandle(handle)
            settled = asyncio.Event()
            release = asyncio.Event()
            self_cancelled = asyncio.Event()

            async def interact() -> None:
                """Settle the child, then cancel this task after release."""
                await watched.terminate()
                settled.set()
                await release.wait()
                current = asyncio.current_task()
                assert current is not None
                current.cancel()
                self_cancelled.set()

            task = asyncio.create_task(
                _bounded(
                    typ.cast("RunningCommand", watched),
                    time.monotonic() + 30.0,
                    interact,
                )
            )
            await settled.wait()
            await watched.context_exited.wait()
            task.cancel("caller message")
            release.set()
            with pytest.raises(asyncio.CancelledError) as raised:
                await asyncio.wait_for(task, timeout=2.0)
            assert self_cancelled.is_set(), (
                "the kept interaction must reach its own cancellation after release"
            )
            assert raised.value.args == ("caller message",)
            assert handle.result is not None
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_an_independent_cancellation_does_not_mask_the_watchdog_expiry() -> None:
    """An interaction's own cancellation does not outrank the watchdog's expiry.

    The interaction ends as cancelled while the watchdog's already-elapsed
    budget expires, so both tasks complete together. The interaction's
    cancellation is its block error; the watchdog's ``TimeoutExpired`` ranks
    above it and is the exception the caller receives.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Complete the interaction as cancelled beside the watchdog expiry."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)

            async def interact() -> None:
                """End this task as cancelled without a caller cancellation."""
                await asyncio.sleep(0)
                raise asyncio.CancelledError

            with pytest.raises(TimeoutExpired):
                await _bounded(handle, time.monotonic(), interact)
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_previous_cancellation_count_is_not_a_new_cancellation() -> None:
    """A kept cancellation count is not read as a fresh caller cancellation.

    The rule is the baseline comparison, so it is exercised directly: a count
    that is already at the baseline is history the caller kept, and only a
    count above it is a cancellation delivered during this join.
    """

    async def run_case() -> None:
        """Compare the running count against baselines on either side of it."""
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(0)
        kept = _cancellation_count()
        assert kept > 0, "the test must keep a cancellation count"
        assert not _is_new_caller_cancellation(kept), (
            "a count already at the baseline is kept history, not a new request"
        )
        assert _is_new_caller_cancellation(kept - 1), (
            "a count above the baseline is a cancellation delivered during the join"
        )

    asyncio.run(run_case())


def test_a_caller_cancellation_does_not_cancel_twice() -> None:
    """Cleanup pending after settlement is not interrupted a second time.

    The caller's cancellation makes the composition cancel the interaction once
    before the context exit. The cleanup then awaits the child's settlement and
    a further barrier. The outer cancellation handler must not cancel it again
    while that barrier is held.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Hold cleanup after settlement while the caller's cancel unwinds."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.1))
            interacting = asyncio.Event()
            settled = asyncio.Event()
            release = asyncio.Event()
            finished = asyncio.Event()

            async def interact() -> None:
                """Block, then await settlement and a held cleanup barrier."""
                interacting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await handle.wait()
                    settled.set()
                    await release.wait()
                    finished.set()
                    message = "cleanup failed after settlement"
                    raise RuntimeError(message)

            task = asyncio.create_task(
                _bounded(handle, time.monotonic() + 30.0, interact)
            )
            await interacting.wait()
            task.cancel()
            await settled.wait()
            # Let the composition's outer cancellation handler run and enter
            # the join before the cleanup is released, so a second
            # cancellation would land while the join is waiting.
            await asyncio.sleep(0.05)
            assert not finished.is_set(), (
                "the cleanup must still be held at the barrier"
            )
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2.0)
            assert finished.is_set(), (
                "the caller cancellation must not cancel the cleanup a second time"
            )
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


class _StubCommand:
    """Command double that returns an already-built handle from ``start``."""

    def __init__(self, handle: RunningCommand) -> None:
        """Return *handle* from every start."""
        self._handle = handle

    async def start(
        self,
        *,
        context: ExecutionContext,
        timeout: float | None = None,  # ruff: ignore[async-function-with-timeout] - mirrors SafeCmd.start
    ) -> RunningCommand:
        """Return the prepared handle, ignoring the execution context."""
        return self._handle
