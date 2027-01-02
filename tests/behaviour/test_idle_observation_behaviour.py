"""Public idle observations across real child execution and cleanup."""

from __future__ import annotations

import asyncio
import io
import typing as typ
from unittest import mock

import pytest
from pytest_bdd import scenario, then, when

from cuprum import ScopeConfig, scoped, sh
from cuprum.adapters.idle import IdleMetricsHook, IdleTracingHook
from cuprum.idle_observation import observe_idle
from cuprum.sh import ExecutionContext, RunOutputOptions, StdinStream, TimeoutExpired
from tests.helpers.idle import IdleRecorder, keepalives, pending_tasks

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum.events import ExecEvent, ExecId
    from cuprum.idle_observation import IdleEvent
    from cuprum.sh import CommandResult
    from tests.helpers.catalogue import PythonCatalogue


async def _gated_input(ready: asyncio.Event | None) -> cabc.AsyncIterator[bytes]:
    """Release the child after observation or a quiet negative-control window."""
    if ready is None:
        await asyncio.sleep(0.2)
    else:
        await asyncio.wait_for(ready.wait(), timeout=10)
    yield b"7\n"


@pytest.mark.parametrize("route", ["run", "lines"])
def test_command_observation_survives_broken_adapters(
    python_catalogue_env: PythonCatalogue,
    route: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both adapter backends fail while the command and callback finish normally."""
    collector = mock.Mock()
    collector.inc_counter.side_effect = RuntimeError("metrics")
    span = mock.Mock()
    span.add_event.side_effect = ValueError("tracing")
    idle: list[IdleEvent] = []
    execution: list[ExecEvent] = []
    recorder = IdleRecorder()
    command = python_catalogue_env.builder("-c", "print(input())")
    ready = asyncio.Event()

    def record(event: IdleEvent) -> None:
        """Release stdin after proving a second tick reached a healthy peer."""
        idle.append(event)
        if len(idle) >= 2:
            ready.set()

    async def exercise() -> CommandResult:
        """Drive either command path with the same gated input."""
        output = RunOutputOptions(idle_after=0.05, on_idle=recorder)
        source = StdinStream(_gated_input(ready))
        if route == "run":
            return await command.run(output=output, stdin=source)
        async with command.lines(output=output, stdin=source) as stream:
            lines = [event.text async for event in stream]
            assert lines, "the line iterator must deliver the released output"
            assert stream.result is not None, "the stream must settle"
            return stream.result

    with (
        sh.observe(execution.append),
        observe_idle(IdleMetricsHook(collector)),
        observe_idle(IdleTracingHook(span)),
        observe_idle(record),
    ):
        result = asyncio.run(exercise())

    assert result.ok, "the child must still succeed"
    assert result.stdout == "7\n", "adapters must preserve the result"
    assert collector.inc_counter.call_count == span.add_event.call_count == 1, (
        "each failing backend must be tried once"
    )
    assert len(idle) >= 2, "healthy observers should survive failed peers"
    assert [(e.elapsed_total, e.elapsed_idle) for e in idle] == recorder.seen, (
        "each callback and observation must share one deadline sample"
    )
    starts = [event.exec_id for event in execution if event.phase == "start"]
    assert len(starts) == 1, "expected one start event"
    assert starts[0] is not None, "expected one command start"
    _check_adapter_warnings(caplog, starts[0])
    assert all(e.scope == "command" and e.exec_id == starts[0] for e in idle), (
        "each observation must join to this command"
    )


def _check_adapter_warnings(caplog: pytest.LogCaptureFixture, exec_id: ExecId) -> None:
    """Check that each backend failure can be traced to the command."""
    warnings = [
        record.__dict__
        for record in caplog.records
        if record.__dict__.get("cuprum_action") == "idle_observer_disabled"
    ]
    categories = [w["cuprum_error_type"] for w in warnings]
    assert categories == ["RuntimeError", "ValueError"], (
        "each failing adapter must report its failure category once"
    )
    assert all(w["cuprum_scope"] == "command" for w in warnings), "wrong warning scope"
    assert all(w["cuprum_exec_id"] == str(exec_id) for w in warnings), (
        "observer warnings must join to the command"
    )


def test_pipeline_reports_only_aggregate_observations(
    python_catalogue_env: PythonCatalogue,
    tmp_path: Path,
) -> None:
    """One aggregate observation accompanies each parent stderr notification."""
    python = python_catalogue_env.builder
    # Pipelines have no stdin source. A marker releases the final stage
    # only after the healthy observer has outlived its failing peer.
    marker = tmp_path / "release"
    pipeline = python("-c", "pass") | python(
        "-c",
        "import pathlib, sys, time\n"
        "while not pathlib.Path(sys.argv[1]).exists():\n"
        "    time.sleep(0.01)\n"
        "print(7)",
        str(marker),
    )
    sink = io.StringIO()
    events: list[IdleEvent] = []
    failing = mock.Mock(side_effect=RuntimeError)

    def record(event: IdleEvent) -> None:
        """Release the pipeline on the second tick."""
        events.append(event)
        if len(events) == 2:
            marker.touch()

    with (
        observe_idle(failing),
        scoped(ScopeConfig(allowlist=frozenset([python_catalogue_env.program]))),
        observe_idle(record),
    ):
        result = pipeline.run_sync(
            timeout=10,
            output=RunOutputOptions(idle_after=0.05),
            context=ExecutionContext(stderr_sink=sink),
        )
    assert result.final.stdout == "7\n", "diagnostics must not enter capture"
    assert failing.call_count == 1, "the failed observer must retire"
    assert len(events) >= 2, "a healthy pipeline observer must keep receiving ticks"
    assert len(events) == len(keepalives(sink)), "one event per heartbeat"
    assert all(e.scope == "pipeline" and e.exec_id is None for e in events), (
        "aggregate silence belongs to no individual stage"
    )


@pytest.mark.parametrize("reason", ["timeout", "cancel"])
def test_observed_run_settles_watchdog(
    python_catalogue_env: PythonCatalogue, reason: str
) -> None:
    """Trigger cleanup with a live heartbeat and inspect the still-running loop."""
    command = python_catalogue_env.builder("-c", "import time; time.sleep(10)")

    execution: list[ExecEvent] = []
    idle: list[IdleEvent] = []
    observed = asyncio.Event()

    def record(event: IdleEvent) -> None:
        """Coordinate cleanup with the first real observation."""
        idle.append(event)
        observed.set()

    async def exercise() -> None:
        """Start the deadline or cancel only after the watchdog has fired."""
        output = RunOutputOptions(idle_after=0.05)
        context = ExecutionContext(stderr_sink=io.StringIO())
        with sh.observe(execution.append), observe_idle(record):
            if reason == "cancel":
                async with asyncio.TaskGroup() as group:
                    run = command.run(output=output, context=context)
                    task = group.create_task(run)
                    await asyncio.wait_for(observed.wait(), timeout=5)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            else:
                async with (
                    await command.start(output=output, context=context) as handle,
                    asyncio.TaskGroup() as group,
                ):
                    # The first waiter arms the watchdog. A second waiter can
                    # expire the shared run after the observation is certain.
                    group.create_task(handle.wait())
                    await asyncio.wait_for(observed.wait(), timeout=5)
                    with pytest.raises(TimeoutExpired):
                        await handle.wait(timeout=0)
        assert not pending_tasks(), "cleanup must settle the watcher and consumers"

    asyncio.run(exercise())
    starts = [event.exec_id for event in execution if event.phase == "start"]
    assert starts == [idle[0].exec_id], "idle events must identify the started child"
    assert idle[0].scope == "command", "owned children must retain command scope"


@scenario("../features/idle_observation.feature", "Registration leaves timing opt-in")
def test_idle_observation_requires_an_interval() -> None:
    """An observer alone cannot arm the watchdog."""


@when(
    "a registered observer watches runs with and without an interval",
    target_fixture="observations",
)
def watch_quiet_runs(python_catalogue_env: PythonCatalogue) -> list[list[IdleEvent]]:
    """Run the same quiet child twice under one registration.

    Returns
    -------
    list[list[IdleEvent]]
        Observations from the enabled and disabled runs, in order.
    """
    events: list[IdleEvent] = []
    runs: list[list[IdleEvent]] = []
    command = python_catalogue_env.builder("-c", "print(input())")
    ready = asyncio.Event()

    def record(event: IdleEvent) -> None:
        """Let the enabled run finish once its observation has arrived."""
        events.append(event)
        ready.set()

    with observe_idle(record):
        for interval in (0.05, None):
            events.clear()
            gate = ready if interval is not None else None
            result = command.run_sync(
                output=RunOutputOptions(idle_after=interval),
                context=ExecutionContext(stderr_sink=io.StringIO()),
                stdin=StdinStream(_gated_input(gate)),
            )
            assert result.stdout == "7\n", "both runs must finish normally"
            runs.append(events.copy())
    return runs


@then("only the run with an interval emits idle events")
def check_opt_in(observations: list[list[IdleEvent]]) -> None:
    """Use the enabled run as a positive control for the same registration."""
    enabled, disabled = observations
    assert enabled, "the enabled run must reach its observer"
    assert not disabled, "registration alone must not emit observations"


@pytest.mark.parametrize("failure", ["raise", "return", "sink"])
def test_failed_notification_follows_observation(
    python_catalogue_env: PythonCatalogue, failure: str
) -> None:
    """A due tick counts even when presentation disables future notifications."""
    calls: list[str] = []
    delivered = asyncio.Event()
    command = python_catalogue_env.builder("-c", "print(input())")

    def fail(*_args: object) -> None:
        """Record the attempt before violating the delivery contract."""
        calls.append("notify")
        delivered.set()
        if failure == "return":
            return typ.cast("None", 1)
        raise OSError

    async def release() -> cabc.AsyncIterator[bytes]:
        """Keep the command alive through a further interval after delivery."""
        await asyncio.wait_for(delivered.wait(), timeout=5)
        await asyncio.sleep(0.15)
        yield b"done\n"

    sink = mock.Mock(spec=io.StringIO)
    sink.write.side_effect = fail
    with observe_idle(lambda _: calls.append("observe")):
        result = command.run_sync(
            output=RunOutputOptions(
                delivery=None,
                idle_after=0.05,
                on_idle=None if failure == "sink" else fail,
            ),
            context=ExecutionContext(stderr_sink=sink),
            stdin=StdinStream(release()),
        )
    assert calls == ["observe", "notify"], "count the failed tick before retiring"
    assert result.ok, "notification errors must preserve command success"
    assert result.stdout == "done\n", "notification errors must preserve output"
