"""Failure precedence and diagnostics for abandoned stream reconciliation."""

from __future__ import annotations

import asyncio
import gc
import logging
import types
import typing as typ
from unittest import mock

import pytest

from cuprum._subprocess_stream_direct import _start_settle
from cuprum._subprocess_stream_release import _release_abandoned_run
from cuprum._subprocess_stream_run import _await_stream_consumers
from cuprum._subprocess_stream_settlement import _abandon_settlement
from cuprum._subprocess_task_outcomes import _StdinWriterLog
from cuprum._subprocess_wait_types import _CollectionContext
from cuprum.unittests._stream_contract_support import _empty_tasks, _owned_tasks

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair


@pytest.mark.parametrize("consumer_finishes_first", [False, True])
def test_a_published_writer_error_precedes_a_consumer_error(
    consumer_finishes_first: bool,
) -> None:
    """A held writer retains precedence while its failure finalizer parks."""

    async def drive() -> None:
        """Exercise both orders of writer publication and consumer failure."""
        release = asyncio.Event()
        writer_error = ValueError("writer failed")
        log = _StdinWriterLog()

        async def writer() -> None:
            """Publish before parking in the failure finalizer."""
            log.publish(writer_error)
            await release.wait()
            raise writer_error

        async def consumer() -> None:
            """Fail while the writer is still unwinding."""
            await asyncio.sleep(0)
            message = "consumer failed"
            raise TypeError(message)

        writer_task = asyncio.create_task(writer())
        consumer_task = asyncio.create_task(consumer())
        tasks = _owned_tasks(
            (consumer_task, None), stdin_task=writer_task, stdin_log=log
        )
        execution = typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(idle=None, supervises_descendants=True),
        )
        if consumer_finishes_first:
            await asyncio.gather(consumer_task, return_exceptions=True)
        collection = asyncio.create_task(
            _await_stream_consumers(execution, tasks, 4242, unproven=True)
        )
        try:
            done, _ = await asyncio.wait({collection}, timeout=0.01)
            assert collection not in done, (
                "collection must wait for the writer finalizer"
            )
            release.set()
            done, _ = await asyncio.wait({collection}, timeout=2.0)
            assert collection in done, (
                "collection must settle after the writer is released"
            )
            with pytest.raises(ValueError, match="writer failed") as caught:
                collection.result()
            assert caught.value is writer_error, "the published writer error must win"
        finally:
            release.set()
            await asyncio.gather(
                collection, writer_task, consumer_task, return_exceptions=True
            )

    asyncio.run(drive())


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_a_warning_failure_cannot_prevent_abandonment(
    error_type: type[BaseException],
) -> None:
    """A broken handler cannot prevent task cancellation or release."""

    async def drive() -> None:
        """Observe release despite the injected logging failure."""
        tasks = _empty_tasks()
        ctx = _CollectionContext(
            typ.cast("asyncio.subprocess.Process", object()), object(), tasks, 4242
        )
        settle = asyncio.create_task(asyncio.sleep(60))
        released: list[int | None] = []

        async def release(context: _CollectionContext) -> None:
            """Record which abandoned run released its resources."""
            await asyncio.sleep(0)
            released.append(context.pid)

        logger = logging.getLogger("cuprum.review_abandonment")
        try:
            with (
                mock.patch.object(
                    logger, "log", side_effect=error_type("handler failed")
                ),
                mock.patch(
                    "cuprum._subprocess_stream_settlement._release_abandoned_run",
                    release,
                ),
            ):
                await _abandon_settlement(settle, ctx, logger=logger, allowance_s=0.25)
            assert settle.cancelling(), "the settlement must be asked to stop"
            assert released == [4242], (
                "abandonment must release the run after warning failure"
            )
        finally:
            settle.cancel()
            await asyncio.gather(settle, return_exceptions=True)

    asyncio.run(drive())


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_release_attempts_every_step_when_warning_emission_fails(
    error_type: type[BaseException],
) -> None:
    """A failed capture release and logging handler cannot strand stdin or pipes."""

    async def drive() -> None:
        """Track cleanup order across the two injected failures."""
        attempted: list[str] = []
        ctx = _CollectionContext(
            typ.cast("asyncio.subprocess.Process", object()),
            object(),
            _empty_tasks(),
            4242,
        )

        async def captures() -> None:
            """Fail after recording the capture release attempt."""
            attempted.append("captures")
            await asyncio.sleep(0)
            message = "capture failed"
            raise OSError(message)

        async def stdin() -> None:
            """Record the subsequent stdin release."""
            await asyncio.sleep(0)
            attempted.append("stdin")

        async def transports() -> None:
            """Record the final transport release."""
            await asyncio.sleep(0)
            attempted.append("transports")

        with (
            mock.patch(
                "cuprum._subprocess_stream_release._release_steps",
                return_value=(stdin, captures, transports),
            ),
            mock.patch(
                "cuprum._subprocess_stream_release._LOGGER.log",
                side_effect=error_type("handler failed"),
            ),
        ):
            await _release_abandoned_run(ctx)
        assert attempted == ["captures", "stdin", "transports"], (
            "every release must be attempted in ownership order"
        )

    asyncio.run(drive())


def test_an_abandoned_reconciliation_retrieves_its_late_failure() -> None:
    """The loop must never report an unobserved exception from settlement."""

    async def drive() -> None:
        """Collect loop diagnostics after dropping the last task reference."""
        loop = asyncio.get_running_loop()
        reported: list[dict[str, object]] = []
        loop.set_exception_handler(lambda _loop, context: reported.append(context))
        release = asyncio.Event()
        failed = asyncio.Event()
        ctx = _CollectionContext(
            typ.cast("asyncio.subprocess.Process", object()),
            types.SimpleNamespace(capture_bytes=False, observation=None),
            _empty_tasks(),
            4242,
        )

        async def reconcile(*_args: object) -> _DrainPair:
            """Raise only after the owner has abandoned the reconciliation."""
            await release.wait()
            failed.set()
            message = "late reconciliation failure"
            raise ValueError(message)

        async def no_release(*_args: object) -> None:
            """Isolate task retrieval from transport cleanup."""
            await asyncio.sleep(0)

        with mock.patch(
            "cuprum._subprocess_stream_release._release_parked_stdin", no_release
        ):
            settle = _start_settle(ctx, reconcile)
            await asyncio.sleep(0)
            release.set()
            done, _ = await asyncio.wait({settle}, timeout=2.0)
            assert settle in done, "the released reconciliation must have failed"
            assert failed.is_set(), "the injected late failure must have fired"
            done.clear()
            del settle
            gc.collect()
            await asyncio.sleep(0)
        assert not reported, "the settlement must retrieve its own abandoned outcome"

    asyncio.run(drive())


def test_a_completed_writer_does_not_erase_a_published_failure() -> None:
    """An unwinding task's clean result cannot overwrite the published cause."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer

    async def drive() -> None:
        """Settle a writer whose finalizer returned normally."""
        error = ValueError("published writer failure")
        log = _StdinWriterLog(error=error)
        writer = asyncio.create_task(asyncio.sleep(0))
        await writer
        await _hold_stdin_writer(writer, log)
        assert log.error is error, (
            "retrieving a clean result must preserve the published error"
        )

    asyncio.run(drive())
