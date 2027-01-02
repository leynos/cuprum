"""Explicit callback ownership and policy at synchronous execution boundaries."""

from __future__ import annotations

import asyncio
import sys
import typing as typ
from unittest import mock

import pytest

from cuprum import Program, ProgramCatalogue, RunOutputOptions, _sync_callbacks, sh
from cuprum import _sync_callback_observation as observation
from cuprum import _sync_callback_shutdown as shutdown
from cuprum._sync_callback_loop import _ShutdownPolicy
from cuprum.sh import _text_run
from cuprum.sh._sync_entry import _run_sync, _SyncRunOptions

if typ.TYPE_CHECKING:
    from cuprum._command_internals import _ExecutionState
    from cuprum._pipeline_config import _PipelineRunConfig
    from cuprum.lines import LineEvent
    from cuprum.sh import SafeCmd


@pytest.mark.parametrize("pipeline", [False, True])
@pytest.mark.parametrize("synchronous", [False, True])
def test_scope_reaches_internal_execution_without_replacing_the_hook(
    pipeline: bool,
    synchronous: bool,
) -> None:
    """The scope is a config field and the public hook retains its identity."""
    program = Program(sys.executable)
    make = sh.make(program, catalogue=ProgramCatalogue.from_programs(program))
    invocation = make("-c", "print('scoped-output')")
    seen: list[str] = []
    scopes: list[_sync_callbacks._CallbackScope | None] = []

    def on_line(event: LineEvent) -> None:
        """Record the actual delivered output."""
        seen.append(event.text)

    output = RunOutputOptions(capture=True, on_line=on_line)
    if pipeline:
        invocation |= make("-c", "import sys; sys.stdout.write(sys.stdin.read())")
        original = _text_run._run_pipeline

        async def run_pipeline(
            parts: tuple[SafeCmd, ...], config: _PipelineRunConfig
        ) -> object:
            """Record the explicit pipeline config before its real execution."""
            scopes.append(config.callback_scope)
            assert config.on_line is on_line, "the config must retain the user's hook"
            return await original(parts, config)

        patch = mock.patch.object(_text_run, "_run_pipeline", run_pipeline)
    else:
        original_command = _text_run._run_prepared_command

        async def run_command(cmd: SafeCmd, state: _ExecutionState) -> object:
            """Record the explicit command state before its real execution."""
            scopes.append(state.callback_scope)
            assert state.output.on_line is on_line, (
                "the state must retain the user's hook"
            )
            return await original_command(cmd, state)

        patch = mock.patch.object(_text_run, "_run_prepared_command", run_command)
    with patch:
        if synchronous:
            result = invocation.run_sync(output=output, timeout=5.0)
        else:
            result = asyncio.run(invocation.run(output=output, timeout=5.0))
    assert result.stdout == "scoped-output\n", (
        f"real command output must survive: {result!r}"
    )
    assert seen == ["scoped-output"], f"the original hook must see the line: {seen!r}"
    assert len(scopes) == 1, "one shared internal execution must own the run"
    assert (scopes[0] is not None) is synchronous, (
        "only the synchronous hook path must own a scope"
    )
    assert output.on_line is on_line, "execution must not rewrite the public options"


def test_late_callback_failure_uses_the_scope_reporter() -> None:
    """An injected reporter observes the original error and completed future."""
    reporter = mock.Mock(spec=observation._CallbackReporter)
    error = ValueError("late hook error")

    async def drive() -> None:
        """Publish a failed callback through its explicit owner."""
        with _sync_callbacks._callback_scope(reporter=reporter) as scope:
            callback = asyncio.get_running_loop().create_future()
            callback.set_exception(error)
            scope.tasks.add(callback)
            _sync_callbacks._retrieve_callback(callback, scope=scope)
            assert not scope.tasks, "retrieval must release the callback reference"
            reporter.report_late_failure.assert_called_once_with(callback, error)
            assert callback.exception() is error, (
                "retrieval must preserve error identity"
            )
        await asyncio.sleep(0)

    asyncio.run(drive())


def test_sync_dispatch_uses_explicit_version_and_reporter() -> None:
    """Policy selection does not sample the interpreter inside dispatch."""
    reporter = mock.Mock(spec=observation._CallbackReporter)
    policy = _ShutdownPolicy((3, 12, 2), reporter=reporter)

    async def unused() -> int:
        """Fail if dispatch selects the plain strategy."""
        await asyncio.sleep(0)
        pytest.fail("the callback strategy must be selected")

    async def scoped(scope: _sync_callbacks._CallbackScope) -> int:
        """Observe the selected sink inside the explicit scope."""
        await asyncio.sleep(0)
        assert scope.reporter is reporter, "dispatch must retain the selected reporter"
        return 81

    with mock.patch.object(
        shutdown,
        "_join_legacy_executor",
        mock.AsyncMock(return_value=shutdown._ExecutorOutcome.SETTLED),
    ) as join:
        result = _run_sync(
            unused, _SyncRunOptions("run_sync()", "run()", policy, scoped)
        )
    assert result == 81, "the selected scoped command result must survive"
    join.assert_awaited_once()
    assert reporter.report_settlement.call_count == 2, (
        "both shutdown phases must use the injected sink"
    )


@pytest.mark.parametrize("pipeline", [False, True])
@pytest.mark.parametrize("bytes_mode", [False, True])
def test_plain_sync_dispatch_preserves_the_public_async_method(
    pipeline: bool,
    bytes_mode: bool,
) -> None:
    """Plain text and byte calls retain public dispatch and real output."""
    program = Program(sys.executable)
    make = sh.make(program, catalogue=ProgramCatalogue.from_programs(program))
    command = make("-c", "print('plain-dispatch')")
    invocation = (
        command
        | make("-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())")
        if pipeline
        else command
    )
    method = invocation.run_bytes if bytes_mode else invocation.run
    observed = mock.AsyncMock(wraps=method)
    with mock.patch.object(
        type(invocation), "run_bytes" if bytes_mode else "run", observed
    ):
        if bytes_mode:
            result = invocation.run_bytes_sync(
                output=RunOutputOptions(capture=True), timeout=5.0
            )
        else:
            result = invocation.run_sync(
                output=RunOutputOptions(capture=True), timeout=5.0
            )
    observed.assert_awaited_once()
    expected = b"plain-dispatch\n" if bytes_mode else "plain-dispatch\n"
    assert result.stdout == expected, (
        f"public dispatch must preserve output representation: {result!r}"
    )
