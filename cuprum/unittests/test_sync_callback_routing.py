"""Routing contracts for the sync callback wrapper and hook boundary."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import sys
import typing as typ

import pytest

from cuprum import _line_callbacks, _sync_callbacks

if typ.TYPE_CHECKING:
    from cuprum.lines import LineEvent


@pytest.mark.parametrize("has_line_callback", [False, True])
def test_sync_entry_routes_by_line_callback_presence(has_line_callback: bool) -> None:
    """Public synchronous runs retain output and invoke registered line hooks."""
    from cuprum import Program, ProgramCatalogue, RunOutputOptions, sh

    program = Program(sys.executable)
    make = sh.make(program, catalogue=ProgramCatalogue.from_programs(program))
    seen: list[str] = []

    def on_line(event: LineEvent) -> None:
        """Observe the line inside its synchronous callback ownership scope."""
        seen.append(event.text)

    result = make("-c", "print('callback-route')").run_sync(
        timeout=5.0,
        output=RunOutputOptions(
            capture=True, on_line=on_line if has_line_callback else None
        ),
    )
    assert result.stdout == "callback-route\n", (
        f"command output must survive: {result!r}"
    )
    assert seen == (["callback-route"] if has_line_callback else []), (
        f"hook delivery must follow registration: {seen!r}"
    )


def test_await_sync_callback_passes_through_without_a_sync_scope() -> None:
    """Async callers retain the original callback awaitable."""

    async def drive() -> None:
        """Exercise the no-scope callback path inside an event loop."""

        async def callback() -> None:
            """Represent ordinary asynchronous hook work."""
            await asyncio.sleep(0)

        outcome = callback()
        assert _sync_callbacks._scope_line_callback(outcome, scope=None) is outcome, (
            "async callback outcome must pass through unchanged without sync ownership"
        )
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

            outcome = _sync_callbacks._scope_line_callback(callback(), scope=scope)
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
                outcome = _sync_callbacks._scope_line_callback(callback(), scope=scope)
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


@pytest.mark.parametrize("has_hook", [False, True])
def test_invoke_on_line_skips_hook_during_callback_scope_cancellation(
    caplog: pytest.LogCaptureFixture,
    has_hook: bool,
) -> None:
    """Finalized capture can return while later user hooks stay uncalled."""
    caplog.set_level(logging.DEBUG, logger="cuprum._sync_callbacks")
    called: list[str] = []
    context = _line_callbacks._LineEmissionContext(
        stream="stdout",
        pid=1,
        on_line=(lambda _event: called.append("called")) if has_hook else None,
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
                context_with_scope = dc.replace(
                    context, callback_scope=scope, cancelled=lambda: True
                )
                outcome = _line_callbacks._skip_or_invoke_line_hook(
                    "second line", context=context_with_scope
                )
                assert outcome is None, "a cancelled reader must skip the next hook"
                _line_callbacks._skip_or_invoke_line_hook(
                    "third line", context=context_with_scope
                )
                records = [
                    r
                    for r in caplog.records
                    if vars(r).get("cuprum_action") == "sync_callback_skipped"
                ]
                assert len(records) == int(has_hook), (
                    f"one skip record per scope required: {records!r}"
                )
                if has_hook:
                    assert vars(records[0])["cuprum_outcome"] == "cancelled", (
                        "skip outcome must be bounded"
                    )
                assert not called, (
                    "the user callback must not run after reader cancellation"
                )
            finally:
                task.uncancel()

    asyncio.run(drive())


@pytest.mark.parametrize("cancelled", [False, True])
def test_skip_query_uses_explicit_state_without_a_loop(cancelled: bool) -> None:
    """The hook decision uses the supplied state without querying asyncio."""
    with _sync_callbacks._callback_scope() as scope:
        context = _line_callbacks._LineEmissionContext(
            stream="stdout",
            pid=1,
            on_line=lambda _event: None,
            started_at=0.0,
            callback_scope=scope,
            cancelled=lambda: cancelled,
        )
        assert _line_callbacks._skip_line_hook(context) is cancelled, (
            f"explicit cancellation must determine skipping: {cancelled}"
        )


def test_skip_diagnostic_uses_the_injected_sink_once() -> None:
    """A repeated skipped hook is reported once to the supplied reporter."""
    from unittest import mock

    from cuprum._sync_callback_observation import _CallbackReporter

    reporter = mock.Mock(spec=_CallbackReporter)
    with _sync_callbacks._callback_scope() as scope:
        context = _line_callbacks._LineEmissionContext(
            stream="stdout",
            pid=1,
            on_line=lambda _event: None,
            started_at=0.0,
            callback_scope=scope,
            cancelled=lambda: True,
        )
        for line in ("one", "two"):
            _line_callbacks._skip_or_invoke_line_hook(
                line, context=context, reporter=reporter
            )
    reporter.report_skipped.assert_called_once_with()


def test_bound_output_preserves_hook_result_and_explicit_scope() -> None:
    """Binding ownership retains the hook's event and awaitable identity."""
    from cuprum import RunOutputOptions
    from cuprum.lines import LineEvent
    from cuprum.sh._sync_entry import _bind_callback_output

    async def drive() -> None:
        """Use a real future as the original asynchronous callback result."""
        outcome = asyncio.get_running_loop().create_future()
        outcome.set_result(None)
        events: list[LineEvent] = []

        def hook(event: LineEvent) -> None:
            """Record the exact event passed through the wrapper."""
            events.append(event)
            return typ.cast("None", outcome)

        output = RunOutputOptions(on_line=hook)
        event = LineEvent(stream="stdout", at=0.0, text="test")
        with _sync_callbacks._callback_scope() as scope:
            bound = _bind_callback_output(output, scope)
            assert _sync_callbacks._scope_for_line_hook(bound.on_line) is scope, (
                "the bound hook must carry its explicit owner"
            )
            assert bound.on_line is not None, "binding must retain the hook"
            assert bound.on_line(event) is outcome, (
                "binding must preserve awaitable identity"
            )
            assert events == [event], (
                "the original hook must receive the original event"
            )
            no_hook = RunOutputOptions()
            assert _bind_callback_output(no_hook, scope) is no_hook, (
                "unregistered hooks must preserve their options"
            )
        await outcome

    asyncio.run(drive())


def test_private_loop_uses_the_injected_shutdown_reporter() -> None:
    """The loop sends typed settlement evidence to its supplied sink."""
    from unittest import mock

    from cuprum._sync_callback_loop import _run_with_sync_callbacks, _ShutdownPolicy
    from cuprum._sync_callback_observation import _CallbackReporter

    reporter = mock.Mock(spec=_CallbackReporter)

    async def command(scope: _sync_callbacks._CallbackScope) -> int:
        """Observe the shared sink at the explicit scope boundary."""
        await asyncio.sleep(0)
        assert scope.reporter is reporter, (
            "scope and shutdown must share the injected sink"
        )
        return 43

    result = _run_with_sync_callbacks(
        command, policy=_ShutdownPolicy((3, 12, 3), reporter=reporter)
    )
    assert result == 43, "reporting must preserve the command result"
    assert reporter.report_settlement.call_count == 2, (
        "callback and generator outcomes must reach the sink"
    )
    reporter.report_expiry.assert_not_called()
    for call in reporter.report_settlement.call_args_list:
        outcome = call.args[0]
        assert outcome.abandoned_count == 0, (
            "successful shutdown must report no abandoned work"
        )
        assert not outcome.unowned_failures, (
            "successful shutdown must report no unowned failures"
        )
