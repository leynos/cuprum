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
from cuprum.sh import ExecutionContext, RunOutputOptions, TimeoutExpired
from tests.helpers.idle import IdleRecorder, keepalives, pending_tasks

if typ.TYPE_CHECKING:
    from cuprum.events import ExecEvent
    from cuprum.idle_observation import IdleEvent
    from tests.helpers.catalogue import PythonCatalogue


def test_command_observation_survives_broken_adapters(
    python_catalogue_env: PythonCatalogue,
) -> None:
    """Both adapter backends fail while the command and callback finish normally."""
    collector = mock.Mock()
    collector.inc_counter.side_effect = RuntimeError("metrics")
    span = mock.Mock()
    span.add_event.side_effect = ValueError("tracing")
    idle: list[IdleEvent] = []
    execution: list[ExecEvent] = []
    recorder = IdleRecorder()
    command = python_catalogue_env.builder(
        "-c", "import time; time.sleep(.3); print(7)"
    )
    with (
        sh.observe(execution.append),
        observe_idle(IdleMetricsHook(collector)),
        observe_idle(IdleTracingHook(span)),
        observe_idle(idle.append),
    ):
        result = command.run_sync(
            output=RunOutputOptions(idle_after=0.05, on_idle=recorder),
        )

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
    assert all(e.scope == "command" and e.exec_id == starts[0] for e in idle), (
        "each observation must join to this command"
    )


def test_pipeline_reports_only_aggregate_observations(
    python_catalogue_env: PythonCatalogue,
) -> None:
    """One aggregate observation accompanies each parent stderr notification."""
    python = python_catalogue_env.builder
    pipeline = python("-c", "pass") | python(
        "-c", "import time; time.sleep(.3); print(7)"
    )
    sink = io.StringIO()
    events: list[IdleEvent] = []
    failing = mock.Mock(side_effect=RuntimeError)
    with (
        observe_idle(failing),
        scoped(ScopeConfig(allowlist=frozenset([python_catalogue_env.program]))),
        observe_idle(events.append),
    ):
        result = pipeline.run_sync(
            output=RunOutputOptions(idle_after=0.05),
            context=ExecutionContext(stderr_sink=sink),
        )
    assert result.final.stdout == "7\n", "diagnostics must not enter capture"
    assert failing.call_count == 1, "the failed observer must retire"
    assert events, "a quiet pipeline must emit"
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

    async def exercise() -> None:
        """Wait for a real observation before requesting cancellation."""
        observed = asyncio.Event()
        with observe_idle(lambda _: observed.set()):
            task = asyncio.create_task(
                command.run(
                    output=RunOutputOptions(idle_after=0.05),
                    timeout=0.4 if reason == "timeout" else None,
                    context=ExecutionContext(stderr_sink=io.StringIO()),
                ),
            )
            if reason == "cancel":
                await asyncio.wait_for(observed.wait(), timeout=3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(TimeoutExpired):
                    await task
        assert observed.is_set(), "the watchdog must have emitted before cleanup"
        assert not pending_tasks(), "cleanup must settle the watcher and consumers"

    asyncio.run(exercise())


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
    command = python_catalogue_env.builder("-c", "import time; time.sleep(.2)")
    with observe_idle(events.append):
        for interval in (0.05, None):
            events.clear()
            command.run_sync(
                output=RunOutputOptions(idle_after=interval),
                context=ExecutionContext(stderr_sink=io.StringIO()),
            )
            runs.append(events.copy())
    return runs


@then("only the run with an interval emits idle events")
def check_opt_in(observations: list[list[IdleEvent]]) -> None:
    """Use the enabled run as a positive control for the same registration."""
    enabled, disabled = observations
    assert enabled, "the enabled run must reach its observer"
    assert not disabled, "registration alone must not emit observations"
