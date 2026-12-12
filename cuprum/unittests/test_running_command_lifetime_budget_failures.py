"""Failure injection for the owned-handle lifetime-budget recipe.

A stop whose delivery fails, a settlement whose reap raises, and a cancellation
that lands inside the expiry's grace cannot be arranged with a real child. The
doubles here script them so the recipe's precedence, recorded result, and task
cleanup are exercised deterministically.

The process doubles extend :mod:`cuprum.unittests._running_command_support`;
the composition comes from :mod:`cuprum.unittests._lifetime_budget_support`.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from cuprum.sh import TimeoutExpired
from cuprum.unittests._lifetime_budget_support import _bounded
from cuprum.unittests._running_command_support import (
    _KILLED,
    _TERMINATED,
    _blocked,
    _handle,
    _SigtermImmuneProcess,
    _StubProcess,
    _StubRunConfig,
)
from tests.helpers.task_cleanup import (
    assert_owned_cleanup,
    loop_task_exception_recorder,
)
from tests.helpers.timeouts import pending_tasks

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
    interaction fails first with its own; ADR-033 ranks the block error above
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
