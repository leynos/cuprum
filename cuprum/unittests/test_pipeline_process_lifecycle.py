"""Unit tests for pipeline process spawning and cleanup on failure."""

from __future__ import annotations

import asyncio
import types

import pytest

from cuprum import (
    ECHO,
    ScopeConfig,
    _pipeline_internals,
    _pipeline_observation,
    _pipeline_stage_streams,
    scoped,
    sh,
)
from cuprum._testing import _prepare_pipeline_config, _spawn_pipeline_processes
from cuprum.events import ExecEvent, TerminalOutcome
from cuprum.sh import RunOutputOptions
from cuprum.unittests._start_ownership_support import (
    _BLOCKING_CHILD,
    _assert_strictly_reaped,
    _failing_start_hook,
    _python_catalogue,
    _StartHookError,
)
from cuprum.unittests._wait4_process_support import _abandon, _wait4_only
from tests.helpers.timeouts import (
    pending_tasks,
    started_pids,
    wait_for_process_death,
)


class _StubSpawnProcess:
    """Stub subprocess recording terminate, kill, and wait calls."""

    def __init__(self, pid: int) -> None:
        """Initialize the stub process with the given PID."""
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = None
        self.stderr = None
        self.stdin = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = 0

    def terminate(self) -> None:
        """Record that the process was terminated."""
        self.terminate_calls += 1

    def kill(self) -> None:
        """Record that the process was killed."""
        self.kill_calls += 1

    async def wait(self) -> int:
        """Record the wait and return a default terminated exit code."""
        self.wait_calls += 1
        await asyncio.sleep(0)
        if self.returncode is None:
            self.returncode = -15
        return self.returncode


def test_spawn_pipeline_processes_terminates_started_stages_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spawn failures should terminate any already-started pipeline stages."""
    echo = sh.make(ECHO)
    first = echo("-n", "hello")
    second = echo("-n", "world")
    config = _prepare_pipeline_config(
        output=RunOutputOptions(capture=True, echo=False),
        timeout=None,
        context=None,
    )

    spawned: list[_StubSpawnProcess] = []
    call_count = 0

    async def fake_create_subprocess_exec(
        *_: object,
        **__: object,
    ) -> _StubSpawnProcess:
        """Spawn the first stage, then fail subsequent spawn attempts."""
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0)
        if call_count == 1:
            proc = _StubSpawnProcess(pid=12345)
            spawned.append(proc)
            return proc
        message = "missing"
        raise FileNotFoundError(message)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    events: list[ExecEvent] = []

    def observe(event: ExecEvent) -> None:
        """Collect each stage's lifecycle event."""
        events.append(event)

    async def exercise() -> None:
        """Spawn the pipeline and assert the spawn failure propagates."""
        pending_tasks = []
        observations = _pipeline_internals._build_pipeline_observations(
            (first, second),
            config,
            pending_tasks=pending_tasks,
        )
        _pipeline_internals._emit_plan_events_and_run_before_hooks(observations)
        with pytest.raises(FileNotFoundError, match="missing"):
            await _spawn_pipeline_processes(
                (first, second), config, observations=observations
            )

    with scoped(ScopeConfig(allowlist=frozenset([ECHO]))), sh.observe(observe):
        asyncio.run(exercise())

    assert len(spawned) == 1, (
        "only the first stage should have been spawned before the failure"
    )
    assert spawned[0].terminate_calls == 1, "the spawned stage must be terminated once"
    assert spawned[0].kill_calls == 0, (
        "a cooperative stage must not need escalation to kill"
    )
    assert spawned[0].wait_calls >= 1, "the terminated stage must be awaited"
    planned = [event for event in events if event.phase == "plan"]
    settled = [event for event in events if event.phase == "settled"]
    assert len(planned) == len(settled) == 2, (
        f"partial startup must settle each planned stage once, got "
        f"{[event.phase for event in events]}"
    )
    assert all(event.terminal_outcome is TerminalOutcome.ERROR for event in settled)
    assert [event.exec_id for event in settled] == [event.exec_id for event in planned]
    assert settled[0].pid == 12345
    assert settled[0].exit_code == -15, "the spawned child's status must be retained"
    assert settled[1].pid is None
    assert settled[1].exit_code is None, "an unspawned stage has no child status"


class _StagePreparationError(RuntimeError):
    """A failure raised while preparing a stage's line callbacks."""


def test_stage_preparation_failure_reaps_every_spawned_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after a stage has spawned must not orphan that stage.

    ``_create_stage_capture_tasks`` is the factory the line-event hoist
    changes, and it runs *after* its stage's process exists, so a failure there
    leaves a live child unless the owner reclaims it. Two stages spawn and the
    second stage's factory raises, which exercises both halves of the cleanup:
    the earlier stage's capture task is cancelled, and every spawned process —
    the failing stage's included — is terminated and awaited.

    The two command paths reclaim the child on their own post-spawn setup
    failures through the same startup reclaim;
    ``test_direct_start_ownership.py`` pins that.
    """
    echo = sh.make(ECHO)
    stages = (echo("-n", "first"), echo("-n", "second"))
    config = _prepare_pipeline_config(
        output=RunOutputOptions(capture=True, echo=False),
        timeout=None,
        context=None,
    )

    spawned: list[_StubSpawnProcess] = []
    prepared: list[asyncio.Task[str | None]] = []
    factory_calls = 0

    async def never_completes() -> str | None:
        """Suspend until the cleanup cancels this capture task."""
        await asyncio.sleep(3600)
        return None

    async def fake_create_subprocess_exec(
        *_: object,
        **__: object,
    ) -> _StubSpawnProcess:
        """Spawn every stage, recording each one with its own PID."""
        await asyncio.sleep(0)
        proc = _StubSpawnProcess(pid=12345 + len(spawned))
        spawned.append(proc)
        return proc

    def fake_create_stage_capture_tasks(
        *_: object,
        **__: object,
    ) -> tuple[
        asyncio.Task[str | None] | None,
        asyncio.Task[str | None] | None,
        tuple[None, None],
    ]:
        """Hand the first stage a live capture task; fail the second stage."""
        nonlocal factory_calls
        factory_calls += 1
        if factory_calls > 1:
            raise _StagePreparationError
        task = asyncio.create_task(never_completes())
        prepared.append(task)
        return task, None, (None, None)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(
        _pipeline_stage_streams,
        "_create_stage_capture_tasks",
        fake_create_stage_capture_tasks,
    )

    async def exercise() -> None:
        """Spawn the pipeline and assert the preparation failure propagates."""
        with pytest.raises(_StagePreparationError):
            await _spawn_pipeline_processes(stages, config)

    asyncio.run(exercise())

    # Anti-vacuity: a test that never reached the second stage could assert
    # the same things about one process and read as a pass.
    assert len(spawned) == len(stages), (
        "both stages must spawn before the second stage's factory fails"
    )
    assert [proc.terminate_calls for proc in spawned] == [1, 1], (
        "every spawned stage must be terminated, the failing stage included"
    )
    assert [proc.kill_calls for proc in spawned] == [0, 0], (
        "a cooperative stage must not need escalation to kill"
    )
    assert all(proc.wait_calls >= 1 for proc in spawned), (
        "every terminated stage must be awaited"
    )
    assert len(prepared) == 1, "the first stage must have produced a capture task"
    assert prepared[0].cancelled(), (
        "the earlier stage's capture task must be cancelled by the cleanup"
    )


@_wait4_only
def test_start_hook_failure_reaps_every_started_stage() -> None:
    """A raising start hook cannot orphan a stage the pipeline already spawned.

    The first stage is spawned and recorded before its ``start`` event runs the
    synchronous hook inline, so the observer's failure escapes with a live
    child behind it. The pipeline's own spawn cleanup terminates and reaps that
    stage, and the caller still meets the hook's error.
    """
    program, catalogue = _python_catalogue("pipeline-start-ownership")
    builder = sh.make(program, catalogue=catalogue)
    pipeline = builder("-c", _BLOCKING_CHILD) | builder("-c", _BLOCKING_CHILD)
    events: list[ExecEvent] = []

    async def run_case() -> set[asyncio.Task[object]]:
        """Run the pipeline and report the loop's leftovers."""
        with pytest.raises(_StartHookError):
            await pipeline.run(output=RunOutputOptions(capture=True, echo=False))
        return pending_tasks()

    with (
        scoped(ScopeConfig(allowlist=catalogue.allowlist)),
        sh.observe(_failing_start_hook(events)),
    ):
        still_pending = asyncio.run(run_case())

    pids = started_pids(events)
    try:
        assert len(pids) == 1, (
            f"only the first stage must spawn before its hook fails, got {pids!r}"
        )
        assert not still_pending, (
            f"a failed pipeline start must leave no task pending, got {still_pending!r}"
        )
        _assert_strictly_reaped(pids[0])
        wait_for_process_death(pids[0], context="a failed pipeline start hook")
    finally:
        for pid in pids:
            _abandon(pid)


def test_spawn_pipeline_processes_records_times_before_stage_spawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stage one samples both clocks before presentation and spawn."""
    from cuprum import _bounded_opening

    async def record_opening(*_: object) -> None:
        """Expose the boundary where a sink could delay spawn."""
        events.append("open")
        await asyncio.sleep(0)

    monkeypatch.setattr(_bounded_opening, "_prepare_presentation", record_opening)
    events: list[str] = []

    def monotonic_clock() -> float:
        """Record the monotonic stage-start sample."""
        events.append("monotonic")
        return 10.0

    def wall_clock() -> float:
        """Record the wall-clock stage-start sample."""
        events.append("wall")
        return 20.0

    async def fake_create_subprocess_exec(
        *_: object,
        **__: object,
    ) -> _StubSpawnProcess:
        """Assert that both start-time samples precede stage spawning."""
        events.append("spawn")
        assert events == ["monotonic", "wall", "open", "spawn"], (
            "stage start clocks must be sampled before subprocess spawn"
        )
        await asyncio.sleep(0)
        return _StubSpawnProcess(pid=12345)

    def fake_create_stage_capture_tasks(
        *_: object,
        **__: object,
    ) -> tuple[None, None, tuple[None, None]]:
        """Avoid stream-task and relay-collector setup in this spawn-boundary test."""
        return None, None, (None, None)

    config = _prepare_pipeline_config(
        output=RunOutputOptions(capture=False, echo=False),
        timeout=None,
        context=None,
    )
    # Both stage start references are read from the stage observation's own
    # callables. The observation builder installs them from this module, so
    # replace this module's ``time`` binding rather than attributes on the
    # standard-library module: patching the shared module would hand the
    # injected readings to every caller in the process, and any of them that
    # reads a clock would append to a sequence this test asserts exactly.
    # Patching ``_pipeline_spawn`` would no longer reach the sample, which is
    # the point of the change.
    monkeypatch.setattr(
        _pipeline_observation,
        "time",
        types.SimpleNamespace(perf_counter=monotonic_clock, time=wall_clock),
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(
        _pipeline_stage_streams,
        "_create_stage_capture_tasks",
        fake_create_stage_capture_tasks,
    )

    spawned = asyncio.run(
        _spawn_pipeline_processes((sh.make(ECHO)("quiet"),), config),
    )
    # Read the clock lists by field rather than by position. The result is a
    # dataclass precisely so a new field cannot slide these bindings onto the
    # wrong values, as a positional unpack of the same data would.
    started_at = spawned.stages.started_at
    wall_clock_started_at = spawned.stages.wall_clock_started_at

    assert started_at == (10.0,), "pipeline must return each monotonic stage start"
    assert wall_clock_started_at == (20.0,), (
        "pipeline must return each wall-clock stage start"
    )
