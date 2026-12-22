"""Direct contracts for work-window and held-stream helper behaviour."""

from __future__ import annotations

import asyncio
import contextlib
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution


def _execution(timeout: float | None) -> _SubprocessExecution:
    """Return a minimal execution bundle for the work-window helpers."""
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=timeout,
            started_at=100.0,
            observation=types.SimpleNamespace(monotonic_clock=lambda: 103.0),
            on_line=None,
            line_activity=None,
        ),
    )


def test_work_remaining_measures_the_configured_deadline() -> None:
    """With a timeout the remainder is the run deadline, not a fixed window."""
    from cuprum._subprocess_stream_deadline import _work_remaining

    remaining = _work_remaining(_execution(timeout=10.0), 0.0, lambda: 103.0)

    assert remaining == pytest.approx(7.0), (
        f"the work window must end at the run deadline; got {remaining!r}"
    )


def test_work_remaining_falls_back_to_the_settle_window() -> None:
    """With no timeout the window is the fixed settle measured from *started*."""
    from cuprum._subprocess_stream_deadline import _work_remaining

    remaining = _work_remaining(_execution(timeout=None), 100.0, lambda: 103.0)

    assert remaining == pytest.approx(2.0), (
        "an unbounded run must fall back to the fixed settle window, not a "
        f"deadline; got {remaining!r}"
    )


def test_work_active_sees_a_pending_stdin_writer() -> None:
    """A writer task that has not finished counts as active work."""
    from cuprum._subprocess_stream_deadline import _work_active

    pending = types.SimpleNamespace(done=lambda: False)

    assert _work_active(
        _execution(timeout=None),
        typ.cast("typ.Any", types.SimpleNamespace(stdin_task=pending)),
    ), "a pending writer must count as active work"


def test_work_active_ignores_a_finished_writer_without_callbacks() -> None:
    """A finished writer with no line hook leaves no work active."""
    from cuprum._subprocess_stream_deadline import _work_active

    done = types.SimpleNamespace(done=lambda: True)

    assert not _work_active(
        _execution(timeout=None),
        typ.cast("typ.Any", types.SimpleNamespace(stdin_task=done)),
    ), "a finished writer with no line hook must not count as active work"


def test_watch_writer_completion_records_an_already_done_writer() -> None:
    """A writer already finished is stamped from its recorded completion."""
    from cuprum._stream_writer_completion import _watch_writer_completion

    async def run_case() -> object:
        """Watch a writer that has already completed."""
        done = asyncio.ensure_future(asyncio.sleep(0, result=None))
        await done
        tasks = types.SimpleNamespace(
            stdin_task=done,
            stdin_log=types.SimpleNamespace(completed_at=42.0),
        )
        completion = _watch_writer_completion(
            typ.cast("typ.Any", tasks),
            _execution(timeout=None),
        )
        # A done callback runs on the next loop pass.
        await asyncio.sleep(0)
        return completion

    completion = typ.cast("typ.Any", asyncio.run(run_case()))

    assert completion.finished_at == pytest.approx(42.0), (
        "an already-done writer must be stamped from its recorded completion; "
        f"got {completion.finished_at!r}"
    )
    assert completion.cancelled is False, "a finished writer was not cancelled"


def test_hold_stdin_writer_awaits_a_pending_writer() -> None:
    """The hold waits until a still-running writer has finished."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer

    async def run_case() -> bool:
        """Start a writer, hold it, and check it finished inside the hold."""
        release = asyncio.Event()

        async def writer() -> None:
            """Wait for the release before finishing."""
            await release.wait()

        task = asyncio.ensure_future(writer())
        hold = asyncio.ensure_future(_hold_stdin_writer(task))
        await asyncio.sleep(0)
        assert not hold.done(), "the hold must not return while the writer runs"
        release.set()
        await asyncio.wait_for(hold, 5.0)
        return task.done()

    assert asyncio.run(run_case()), "the pending writer must be awaited to completion"


def test_hold_stdin_writer_records_a_finished_writer_failure() -> None:
    """A writer that already failed publishes its exception on the log."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer
    from cuprum._subprocess_task_outcomes import _StdinWriterLog

    error = RuntimeError("writer failed")

    async def failing() -> None:
        """Fail after yielding once."""
        await asyncio.sleep(0)
        raise error

    async def run_case() -> _StdinWriterLog:
        """Run a failing writer to completion, then hold it."""
        task = asyncio.ensure_future(failing())
        with contextlib.suppress(RuntimeError):
            await task
        log = _StdinWriterLog()
        await _hold_stdin_writer(task, log)
        return log

    log = asyncio.run(run_case())

    assert log.error is error, (
        f"the finished writer's failure must be recorded; got {log.error!r}"
    )


def test_hold_stdin_writer_raises_a_consumer_failure_while_writer_pending() -> None:
    """A failing consumer is not hidden behind a still-pending writer."""
    from cuprum._subprocess_stdin_hold import _hold_stdin_writer

    error = ValueError("consumer failed")

    async def failing_consumer() -> None:
        """Fail after yielding once."""
        await asyncio.sleep(0)
        raise error

    async def run_case() -> bool:
        """Hold a pending writer and require the consumer failure to surface."""
        release = asyncio.Event()

        async def writer() -> None:
            """Stay pending until the case releases it."""
            await release.wait()

        writer_task = asyncio.ensure_future(writer())
        consumer_task = asyncio.ensure_future(failing_consumer())
        hold_task = asyncio.ensure_future(
            _hold_stdin_writer(
                writer_task,
                consumers=(consumer_task,),
            )
        )
        try:
            done, _ = await asyncio.wait({hold_task}, timeout=2.0)
            assert hold_task in done, (
                "the hold must surface a consumer failure while the writer is held"
            )
            with pytest.raises(ValueError, match="consumer failed") as caught:
                hold_task.result()
            assert caught.value is error, (
                f"the consumer's own failure must propagate; got {caught.value!r}"
            )
            return not writer_task.done()
        finally:
            release.set()
            await asyncio.gather(
                writer_task,
                consumer_task,
                hold_task,
                return_exceptions=True,
            )

    assert asyncio.run(run_case()), (
        "the consumer failure must surface while the writer is still pending"
    )


def test_stream_collection_surfaces_a_consumer_failure_while_writer_held() -> None:
    """The held-writer route raises a consumer failure instead of a timeout."""
    from cuprum._subprocess_stream_run import _await_stream_consumers
    from cuprum.unittests._stream_contract_support import _owned_tasks

    error = ValueError("stdout reader failed")

    async def run_case() -> bool:
        """Drive the production collection with a parked writer and bad reader."""
        release = asyncio.Event()

        async def writer() -> None:
            """Stay pending until the case releases it."""
            await release.wait()

        async def failing_consumer() -> None:
            """Fail after yielding once."""
            await asyncio.sleep(0)
            raise error

        writer_task = asyncio.ensure_future(writer())
        consumer = asyncio.ensure_future(failing_consumer())
        tasks = _owned_tasks((consumer, None), stdin_task=writer_task)
        execution = typ.cast(
            "_SubprocessExecution",
            types.SimpleNamespace(idle=None, supervises_descendants=True),
        )
        try:
            with pytest.raises(ValueError, match="stdout reader failed") as caught:
                await asyncio.wait_for(
                    _await_stream_consumers(execution, tasks, 4242, unproven=True),
                    2.0,
                )
            assert caught.value is error, (
                f"the consumer's own failure must propagate; got {caught.value!r}"
            )
            return not writer_task.done()
        finally:
            release.set()
            await asyncio.gather(
                writer_task,
                consumer,
                return_exceptions=True,
            )

    assert asyncio.run(run_case()), (
        "the held-writer collection must not absorb the consumer's failure"
    )
