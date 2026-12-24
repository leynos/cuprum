"""Routing contracts for the sync callback wrapper and hook boundary."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import sys
from unittest import mock

import pytest

from cuprum import _line_callbacks, _sync_callbacks
from cuprum.sh import _sync_entry


@pytest.mark.parametrize("has_line_callback", [False, True])
def test_sync_entry_routes_by_line_callback_presence(has_line_callback: bool) -> None:
    """Only calls that own line callbacks use bounded callback shutdown."""
    with pytest.raises(RuntimeError, match="no running event loop"):
        asyncio.get_running_loop()

    async def operation() -> str:
        """Provide one coroutine factory for sync entry routing."""
        await asyncio.sleep(0)
        return "ran"

    with (
        mock.patch.object(
            _sync_entry.asyncio, "run", return_value="asyncio-run"
        ) as run,
        mock.patch.object(
            _sync_entry,
            "_run_with_sync_callbacks",
            return_value="callback-runner",
        ) as callback_runner,
    ):
        result = _sync_entry._run_sync(
            operation,
            entry_point="run_sync()",
            async_alternative="run()",
            has_line_callback=has_line_callback,
        )
    expected = "callback-runner" if has_line_callback else "asyncio-run"
    assert result == expected, f"sync routing must select {expected!r}, got {result!r}"
    assert callback_runner.call_count == int(has_line_callback), (
        "callback runner call count must follow the flag, "
        f"got {callback_runner.call_count}"
    )
    assert run.call_count == int(not has_line_callback), (
        f"asyncio.run call count must follow the flag, got {run.call_count}"
    )
    if has_line_callback:
        assert run.call_args is None, "callback route must bypass asyncio.run"
        assert callback_runner.call_args == mock.call(
            operation, policy=_sync_entry._ShutdownPolicy(tuple(sys.version_info[:3]))
        ), "callback runner must receive the factory without constructing a coroutine"
    else:
        assert callback_runner.call_args is None, (
            "plain route must bypass the callback runner"
        )
        assert run.call_count == 1, "plain route must call asyncio.run once"
        coroutine = run.call_args.args[0]
        assert asyncio.iscoroutine(coroutine), (
            "asyncio.run must receive the factory's coroutine"
        )
        coroutine.close()


def test_await_sync_callback_passes_through_without_a_sync_scope() -> None:
    """Async callers retain the original callback awaitable."""

    async def drive() -> None:
        """Exercise the no-scope callback path inside an event loop."""

        async def callback() -> None:
            """Represent ordinary asynchronous hook work."""
            await asyncio.sleep(0)

        outcome = callback()
        assert _sync_callbacks._current_callback_scope() is None, (
            "no sync scope should be active"
        )
        assert (
            _sync_callbacks._scope_line_callback(
                outcome, scope=_sync_callbacks._current_callback_scope()
            )
            is outcome
        ), "async callback outcome must pass through unchanged without sync ownership"
        await outcome

    asyncio.run(drive())


def test_scope_line_callback_uses_sync_owner_when_active() -> None:
    """The active callback scope routes hooks through its tracked task path."""

    async def drive() -> None:
        """Exercise callback ownership in a private loop."""
        tasks: set[asyncio.Future[None]] = set()
        with _sync_callbacks._callback_scope() as scope:
            tasks = scope.tasks
            called = asyncio.Event()

            async def callback() -> None:
                """Mark successful completion of the line hook."""
                await asyncio.sleep(0)
                called.set()

            outcome = _sync_callbacks._scope_line_callback(
                callback(), scope=_sync_callbacks._current_callback_scope()
            )
            assert outcome is not None, "a callback awaitable must be retained"
            await outcome
            assert called.is_set(), "scoped callback must complete normally"
            assert not tasks, f"settled callback must be discarded, got {tasks!r}"

    asyncio.run(drive())


def test_await_sync_callback_tracks_normal_completion_and_discards_it() -> None:
    """A normally completed callback leaves its synchronous owner set."""

    async def drive() -> None:
        """Exercise normal completion through the callback await helper."""
        tasks: set[asyncio.Future[None]] = set()
        with _sync_callbacks._callback_scope() as scope:
            tasks = scope.tasks
            called = asyncio.Event()

            async def callback() -> None:
                """Complete after one event-loop scheduling point."""
                await asyncio.sleep(0)
                called.set()

            await _sync_callbacks._await_sync_callback(callback(), scope=scope)
            assert called.is_set(), "callback must run to normal completion"
            assert not tasks, f"settled callback must be discarded, got {tasks!r}"

    asyncio.run(drive())


def test_await_sync_callback_cancels_and_retrieves_inner_callback() -> None:
    """Cancelling the reader requests callback cancellation and attaches retrieval."""

    async def drive() -> None:
        """Cancel a reader while its scoped callback is still waiting."""
        tasks: set[asyncio.Future[None]] = set()
        with _sync_callbacks._callback_scope() as scope:
            tasks = scope.tasks
            started = asyncio.Event()
            release = asyncio.Event()

            async def callback() -> None:
                """Hold the callback open until cancellation or release."""
                started.set()
                await release.wait()

            async def reader() -> None:
                """Await the callback through the active synchronous scope."""
                outcome = _sync_callbacks._scope_line_callback(
                    callback(), scope=_sync_callbacks._current_callback_scope()
                )
                assert outcome is not None, "scoped callback must be awaitable"
                await outcome

            reader_task = asyncio.create_task(reader())
            try:
                await started.wait()
                assert len(tasks) == 1, (
                    "the callback task must be retained while pending"
                )
                reader_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reader_task
                callbacks = tuple(tasks)
                assert len(callbacks) == 1, (
                    "cancelled callback must remain tracked until settled"
                )
                callback_task = callbacks[0]
                assert callback_task.cancelled(), (
                    "reader cancellation must reach callback"
                )
                await asyncio.sleep(0)
                assert callback_task not in tasks, (
                    "done callback must discard cancelled task"
                )
            finally:
                release.set()
                if not reader_task.done():
                    reader_task.cancel()
                await asyncio.gather(reader_task, *tasks, return_exceptions=True)

    asyncio.run(drive())


def test_invoke_on_line_skips_hook_during_callback_scope_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Finalized capture can return while later user hooks stay uncalled."""
    caplog.set_level(logging.DEBUG, logger="cuprum._sync_callbacks")
    called: list[str] = []
    context = _line_callbacks._LineEmissionContext(
        stream="stdout",
        pid=1,
        on_line=lambda _event: called.append("called"),
        started_at=0.0,
        monotonic_clock=lambda: 1.0,
    )

    async def drive() -> None:
        """Inject and catch cancellation before invoking the line hook."""
        task = asyncio.current_task()
        assert task is not None, "case requires a task cancellation counter"
        with _sync_callbacks._callback_scope() as scope:
            try:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.sleep(0)
                assert task.cancelling(), (
                    "caught cancellation must remain recorded on the task"
                )
                context_with_scope = dc.replace(context, callback_scope=scope)
                outcome = _line_callbacks._invoke_on_line(
                    "second line", context=context_with_scope
                )
                assert outcome is None, "a cancelled reader must skip the next hook"
                _line_callbacks._invoke_on_line(
                    "third line", context=context_with_scope
                )
                records = [
                    r
                    for r in caplog.records
                    if vars(r).get("cuprum_action") == "sync_callback_skipped"
                ]
                assert len(records) == 1, (
                    f"one skip record per scope required: {records!r}"
                )
                assert vars(records[0])["cuprum_outcome"] == "cancelled", (
                    "skip outcome must be bounded"
                )
                assert not called, (
                    "the user callback must not run after reader cancellation"
                )
            finally:
                task.uncancel()

    asyncio.run(drive())
