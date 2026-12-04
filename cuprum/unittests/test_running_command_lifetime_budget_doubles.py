"""Controlled transitions for the owned-handle lifetime-budget recipe.

Real children cannot arrange a child that exits inside the drain, a stop whose
delivery fails, or a settlement that raises. The doubles here script those
transitions deterministically, so the recipe's precedence, its recorded result,
and its task cleanup are exercised rather than raced.

The process doubles come from :mod:`cuprum.unittests._running_command_support`;
the composition comes from :mod:`cuprum.unittests._lifetime_budget_support`,
so every case drives the published recipe and only the child is a double.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from cuprum._process_handle import settlement as settlement_module
from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_support import _bounded
from cuprum.unittests._running_command_support import (
    _EARLY_EXIT,
    _KILLED,
    _TERMINATED,
    _handle,
    _probe_of,
    _SigtermImmuneProcess,
    _StubProcess,
    _StubRunConfig,
)
from tests.helpers.lifetime_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
    pending_tasks,
)

_DEADLINE = 0.05


class _FailingStopProcess(_StubProcess):
    """Process double whose cooperative signal raises after it ends the child.

    The child still ends, so the settlement has a result to record; what fails
    is the delivery. That is the state the expiry path has to survive: a stop
    that reports nothing must not suppress the deadline the caller is owed.
    """

    def terminate(self) -> None:
        """End the child, then fail the delivery that ended it."""
        self.terminate_calls += 1
        self.exit_with(_TERMINATED)
        message = "the stop could not be delivered"
        raise OSError(message)


class _FailingReapProcess(_StubProcess):
    """Process double whose reaping wait raises instead of returning a status."""

    async def wait(self) -> int:
        """Fail the settlement rather than reporting an exit."""
        message = "the child could not be reaped"
        raise RuntimeError(message)


async def _blocked() -> None:
    """Block until the composition reaps this interaction."""
    await asyncio.Event().wait()


def test_a_natural_exit_race_returns_the_child_outcome() -> None:
    """A child that exits while the watchdog waits is not a timeout."""
    process = _StubProcess()

    async def run_case() -> None:
        """Drive the natural-exit race against the double."""
        handle = _handle(process)
        with loop_task_exception_recorder() as loop_messages:

            async def interact() -> str:
                """End the child, then report that the interaction finished first."""
                process.exit_with(_EARLY_EXIT)
                await asyncio.sleep(0)
                return "finished first"

            value = await _bounded(
                handle,
                time.monotonic() + _DEADLINE * 20,
                interact,
            )
            assert value == "finished first"
            assert handle.result is not None
            assert handle.result.exit_code == _EARLY_EXIT
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_deadline_landing_during_the_drain_is_not_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positive deadline after the child exited records the child's own end.

    The drain is held open past the deadline by a slow consumer. The probe
    reports that the child has already exited, so the composition must wait for
    the settlement and return the result instead of publishing a timeout.
    """
    process = _StubProcess()

    async def run_case() -> None:
        """Drive the deadline-during-drain race against the double."""
        handle = _handle(process, _StubRunConfig(drain_delay=0.2))
        with loop_task_exception_recorder() as loop_messages:

            async def interact() -> None:
                """End the child, let the slow drain run, then block."""
                process.exit_with(_EARLY_EXIT)
                process.kernel_exit_code = _EARLY_EXIT
                await asyncio.Event().wait()

            await _bounded(
                handle,
                time.monotonic() + _DEADLINE,
                interact,
            )
            assert handle.result is not None
            assert handle.result.exit_code == _EARLY_EXIT
            assert_owned_cleanup(loop_messages)

    monkeypatch.setattr(
        settlement_module,
        "_observed_exit_code",
        _probe_of(process),
    )
    asyncio.run(run_case())


@pytest.mark.parametrize(
    ("stop_name", "expected"),
    [("terminate", _TERMINATED), ("kill", _KILLED)],
)
def test_an_explicit_stop_racing_the_watchdog_records_its_result(
    stop_name: str,
    expected: int,
) -> None:
    """A caller's stop settles the run before the watchdog can expire."""
    process = _StubProcess()

    async def run_case() -> None:
        """Drive the explicit-stop race against the double."""
        handle = _handle(process)
        with loop_task_exception_recorder() as loop_messages:

            async def interact() -> int:
                """Call the handle stop and return its exit code."""
                stop = getattr(handle, stop_name)
                result = await stop()
                return result.exit_code

            value = await _bounded(
                handle,
                time.monotonic() + _DEADLINE * 20,
                interact,
            )
            # The stop and the watchdog wake from one settlement; a stop that
            # loses the scheduling race is reaped, so the recorded result is
            # the assertion that holds either way.
            if value is not None:
                assert value == expected
            assert handle.result is not None
            assert handle.result.exit_code == expected
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_zero_budget_stops_the_child_once() -> None:
    """An already-elapsed budget expires without waiting for the child."""
    process = _StubProcess()

    async def run_case() -> None:
        """Expire a zero budget against a live double."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)
            with pytest.raises(TimeoutExpired) as raised:
                await _bounded(handle, time.monotonic(), _blocked)
            assert raised.value.timeout == pytest.approx(0.0)
            assert process.terminate_calls == 1, (
                f"the child must be stopped once, got {process.terminate_calls}"
            )
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_stop_failure_does_not_suppress_the_expiry() -> None:
    """A delivery that fails still leaves the caller its deadline.

    The child ends while the signal is being attempted, so the settlement has a
    result. The raising delivery is reported through the existing teardown
    channel; it must not replace the ``TimeoutExpired`` the watchdog owes.
    """
    process = _FailingStopProcess()

    async def run_case() -> None:
        """Expire a run whose graceful delivery raises."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)
            with pytest.raises(TimeoutExpired):
                await _bounded(handle, time.monotonic(), _blocked)
            assert process.terminate_calls == 1
            assert handle.result is not None
            assert handle.result.exit_code == _TERMINATED
            assert not pending_tasks(), "the failing stop must not leave tasks"
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


def test_a_settlement_failure_is_ranked_below_the_block_error() -> None:
    """A non-expiry watchdog failure never displaces the block's own error.

    The settlement's reap raises, so the watchdog fails with that error. The
    interaction fails first with its own; ADR-032 ranks the block error above
    any watchdog failure that is not the lifetime expiry.
    """
    process = _FailingReapProcess()

    async def run_case() -> None:
        """Check that a failed settlement defers to the block error."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process)

            async def failing_interaction() -> None:
                """Fail the interaction before the watchdog settles."""
                await asyncio.sleep(0)
                message = "the interaction failed first"
                raise ValueError(message)

            with pytest.raises(ValueError, match="the interaction failed first"):
                await _bounded(
                    handle,
                    time.monotonic() + _DEADLINE * 20,
                    failing_interaction,
                )
            assert handle.result is None, "a failed settlement records nothing"
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())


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


def test_cancellation_during_the_grace_still_escalates() -> None:
    """Cancelling the owner while the expiry's grace runs keeps the teardown.

    The watchdog has already expired and is inside the graceful stop when the
    caller is cancelled. The shield must finish the escalation, and the caller
    must still see its cancellation.
    """
    process = _SigtermImmuneProcess()

    async def run_case() -> None:
        """Cancel the owner while the expiry grace is running."""
        with loop_task_exception_recorder() as loop_messages:
            handle = _handle(process, _StubRunConfig(grace=0.5))
            task = asyncio.create_task(_bounded(handle, time.monotonic(), _blocked))
            await process.signalled.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert process.terminate_calls == 1, "the child was asked to stop once"
            assert process.kill_calls == 1, "the escalation completed before the cancel"
            assert handle.result is not None
            assert handle.result.exit_code == _KILLED
            assert not pending_tasks(), "the cancelled owner must leave no task behind"
            assert_owned_cleanup(loop_messages)

    asyncio.run(run_case())
