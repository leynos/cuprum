"""Direct contracts for the live-byte drain worker supervisor.

Drain-level tests cannot make two workers fail in the same event-loop turn,
because a finished worker cancels its sibling. These cases therefore drive the
supervisor itself so its tie-breaking, containment, and cancellation-marking
rules are each rejected by a faulty implementation rather than passing
vacuously.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

from cuprum._byte_stream.supervisor import (
    _contained,
    _Supervisor,
)
from cuprum._stream_consumer_errors import ConsumerCancelledError
from cuprum.echo_events import EchoStream

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _raising(error: BaseException) -> cabc.Coroutine[object, object, None]:
    """Build a worker coroutine that raises *error* without yielding."""

    async def worker() -> None:
        """Yield once, then fail before any done callback can cancel a sibling."""
        await asyncio.sleep(0)
        raise error

    return worker()


def _preferring_supervisor(
    stdout_error: BaseException,
    stderr_error: BaseException,
) -> _Supervisor:
    """Register two immediately failing workers and return their supervisor."""
    supervisor = _Supervisor()
    supervisor.register(EchoStream.STDOUT, _raising(stdout_error))
    supervisor.register(EchoStream.STDERR, _raising(stderr_error))
    return supervisor


def test_two_ordinary_failures_in_one_pass_prefer_stdout() -> None:
    """When both workers fail before callbacks run, stdout is reported."""

    async def scenario() -> None:
        """Run two immediate failures and inspect the selected cause."""
        stdout_error = ValueError("stdout failed")
        stderr_error = RuntimeError("stderr failed")
        supervisor = _preferring_supervisor(stdout_error, stderr_error)
        await asyncio.gather(*supervisor.tasks, return_exceptions=True)
        failure = supervisor.failure()
        assert failure is stdout_error, (
            f"stdout must win the tie between ordinary failures, got {failure!r}"
        )

    asyncio.run(scenario())


def test_two_converted_cancellations_in_one_pass_prefer_stdout() -> None:
    """When both workers end with converted cancellations, stdout is reported."""

    async def scenario() -> None:
        """Run two immediate consumer cancellations and inspect the selection."""
        stdout_error = ConsumerCancelledError("stdout")
        stderr_error = ConsumerCancelledError("stderr")
        supervisor = _preferring_supervisor(stdout_error, stderr_error)
        await asyncio.gather(*supervisor.tasks, return_exceptions=True)
        failure = supervisor.failure()
        assert failure is stdout_error, (
            f"stdout must win the tie between converted cancellations, got {failure!r}"
        )

    asyncio.run(scenario())


def test_a_contained_keyboard_interrupt_is_unwrapped() -> None:
    """A consumer's keyboard interrupt reaches the caller as the same object."""

    async def scenario() -> None:
        """Raise a keyboard interrupt through the containment boundary."""
        interrupt = KeyboardInterrupt("stop")
        supervisor = _Supervisor()

        async def worker() -> None:
            """Raise the loop-escaping interrupt inside the containment."""
            async with _contained(EchoStream.STDOUT):
                raise interrupt

        supervisor.register(EchoStream.STDOUT, worker())
        await asyncio.gather(*supervisor.tasks, return_exceptions=True)
        failure = supervisor.failure()
        assert failure is interrupt, (
            f"the supervisor must unwrap the escaped interrupt, got {failure!r}"
        )

    asyncio.run(scenario())


def test_an_already_cancelling_sibling_keeps_its_ordinary_failure() -> None:
    """A self-cancelling worker's cleanup error is not hidden as our stop.

    stderr finishes while stdout is alive with a cancellation request of its own
    and unwinding toward an ordinary failure. Marking stdout as supervisor-
    cancelled would drop that failure and report stderr's converted cancellation
    instead.
    """

    async def scenario() -> None:
        """Register the self-cancelling stdout worker and failing stderr peer."""
        armed = asyncio.Event()
        release = asyncio.Event()
        failure = ValueError("stdout cleanup failed")

        async def stdout_worker() -> None:
            """Cancel this task, then fail while still counted as cancelling."""
            task = asyncio.current_task()
            assert task is not None, "a worker must run inside a task"
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0)
            assert task.cancelling() > 0, "the worker must still be cancelling"
            armed.set()
            await release.wait()
            raise failure

        async def stderr_worker() -> None:
            """Finish once stdout is alive and cancelling."""
            await armed.wait()
            raise ConsumerCancelledError("stderr")

        supervisor = _Supervisor()
        supervisor.register(EchoStream.STDOUT, stdout_worker())
        supervisor.register(EchoStream.STDERR, stderr_worker())
        stderr_task, stdout_task = supervisor.tasks[1], supervisor.tasks[0]
        await asyncio.gather(stderr_task, return_exceptions=True)
        # Let stderr's done callback observe the still-cancelling stdout task
        # before stdout is allowed to finish.
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(stdout_task, return_exceptions=True)
        selected = supervisor.failure()
        assert selected is failure, (
            "stdout's ordinary failure must outrank stderr's converted "
            f"cancellation, got {selected!r}"
        )

    asyncio.run(scenario())
