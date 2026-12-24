"""Pipeline stage spawning and the resources a partial spawn leaves behind.

``_spawn_pipeline_processes`` starts every stage in turn, wiring each one's
stdio handles and capture tasks as it goes, and returns the accumulated
resources to the caller that waits on, collects, and tears down the pipeline.
Spawning is the one moment when a failure can leave *half* a pipeline running,
so the resources are accumulated in ``_SpawnedPipelineStages`` rather than
returned incrementally: ``_spawn_pipeline_processes`` can then hand that
partially-filled accumulator to ``_cleanup_spawned_processes`` before the
failure propagates, losing neither a started process nor a capture task.

The stdio policy and capture-task construction are not decided here.
``cuprum._pipeline_stage_streams`` owns both; this module sequences them.
Termination itself lives in ``cuprum._process_lifecycle``, next to the
cancellation-safe cleanup primitive that the teardown paths share with
single-command execution. Whether a pipeline should stop early is a separate
decision, taken by ``cuprum._pipeline_wait``.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum._capture_cleanup import _cleanup_capture_sinks
from cuprum._capture_types import CaptureSinkRegistry
from cuprum._context_policy import _merge_env
from cuprum._idle_heartbeat import _stop_idle_monitor
from cuprum._pipeline_records import (
    _PipelineSpawnResult,
    _StageWaitContext,
)
from cuprum._pipeline_results import _emit_terminal_events
from cuprum._pipeline_stage_streams import _get_stage_stream_fds
from cuprum._pipeline_types import (
    _EventDetails,
    _StageObservation,
)
from cuprum._process_lifecycle import _shielded_cleanup, _terminate_all_shielded
from cuprum._sink_lifecycle import _outcome_for_error
from cuprum._subprocess_context import (
    _cwd_arg,
    _ownership_spawn_kwargs,
    _owns_process_group,
)
from cuprum._teardown_policy import _TeardownPolicy

if typ.TYPE_CHECKING:
    from cuprum._pipeline_config import _PipelineRunConfig
    from cuprum._streams import _RelayDiagnostics
    from cuprum._subprocess_wait_types import _StreamConsumerTask
    from cuprum.sh import SafeCmd

__all__ = ["_spawn_pipeline_processes"]


def _build_spawn_observations(
    parts: tuple[SafeCmd, ...],
    config: _PipelineRunConfig,
) -> tuple[_StageObservation, ...]:
    """Build per-stage observation state for spawning a pipeline."""
    from cuprum._pipeline_internals import _build_pipeline_observations

    observations = _build_pipeline_observations(parts, config, pending_tasks=[])
    # The pending-task list built here is discarded, so observe hooks (which
    # rely on it) cannot run on the spawn path; callers must supply explicit
    # observations instead.
    if any(obs.hooks.observe_hooks for obs in observations):
        msg = "spawn helpers require explicit observations when observe hooks exist"
        raise RuntimeError(msg)
    return observations


@dc.dataclass(slots=True)
class _SpawnedPipelineStages:
    """Resources accumulated while spawning pipeline stages."""

    presentation_started_at: float | None = None
    processes: list[asyncio.subprocess.Process] = dc.field(default_factory=list)
    stderr_tasks: list[_StreamConsumerTask | None] = dc.field(default_factory=list)
    stdout_task: _StreamConsumerTask | None = None
    started_at: list[float] = dc.field(default_factory=list)
    wall_clock_started_at: list[float] = dc.field(default_factory=list)
    relay_diagnostics_by_stage: list[
        tuple[_RelayDiagnostics | None, _RelayDiagnostics | None]
    ] = dc.field(default_factory=list)
    # One flag per spawned stage, appended in lockstep with ``processes`` so a
    # teardown can signal each stage the way it was spawned. A partial spawn
    # gets a short list, matching the few processes actually recorded.
    owns_group: list[bool] = dc.field(default_factory=list)
    # Filled by the capture-task factory as it creates each consumer, so a
    # teardown can remove the spill file of a drain no result will ever report.
    captures: CaptureSinkRegistry = dc.field(default_factory=CaptureSinkRegistry)

    def to_spawn_result(
        self,
        observations: tuple[_StageObservation, ...],
    ) -> _PipelineSpawnResult:
        """Present the accumulated resources as the run's spawn result.

        The observations travel with the resources because they describe the
        same stages: reconstructing them later would rebuild the run's hooks
        and allowlist state, so the spawn that made them hands them on.

        Returns
        -------
        _PipelineSpawnResult
            The spawned stages, their capture tasks and relay diagnostics, the
            per-stage ownership flags, and the wait context for the run.
        """
        return _PipelineSpawnResult(
            presentation_started_at=self.presentation_started_at,
            processes=self.processes,
            stderr_tasks=self.stderr_tasks,
            stdout_task=self.stdout_task,
            relay_diagnostics_by_stage=tuple(self.relay_diagnostics_by_stage),
            stages=_StageWaitContext(
                started_at=tuple(self.started_at),
                wall_clock_started_at=tuple(self.wall_clock_started_at),
                observations=observations,
            ),
            owns_group=tuple(self.owns_group),
            captures=self.captures,
        )


async def _spawn_pipeline_stages(
    resources: _SpawnedPipelineStages,
    observations: tuple[_StageObservation, ...],
    config: _PipelineRunConfig,
) -> None:
    """Spawn stages and accumulate their runtime resources."""
    from cuprum._pipeline_stage_streams import (
        _create_stage_capture_tasks,
        _StageCaptureRequest,
    )

    policy = config.ctx.resolved_process_group
    owns_group = _owns_process_group(policy)
    ownership_kwargs = _ownership_spawn_kwargs(policy)
    last_idx = len(observations) - 1
    for idx, observation in enumerate(observations):
        # Both clocks are sampled before the spawn await, so a stage's
        # recorded duration includes the time its spawn blocked, matching
        # the direct-command boundary. Sampling after the await would
        # exclude the spawn-await latency instead.
        #
        # The monotonic reading comes from the stage observation rather than
        # from this module's ``time``, because the per-line ``LineEvent.at``
        # stamps subtract this reference from that same callable: a reference
        # taken from a different clock would make each stamp a difference
        # between two clocks rather than an elapsed time.
        if idx or resources.presentation_started_at is None:
            resources.started_at.append(observation.monotonic_clock())
            resources.wall_clock_started_at.append(observation.wall_clock())
        stream_fds = _get_stage_stream_fds(
            idx,
            last_idx,
            consumes_stdout=config.consumes_stdout,
            consumes_stderr=config.consumes_stderr,
        )
        process = await asyncio.create_subprocess_exec(
            observation.argv0,
            *observation.cmd.argv,
            stdin=stream_fds.stdin,
            stdout=stream_fds.stdout,
            stderr=stream_fds.stderr,
            env=_merge_env(config.ctx.env, config.ctx.env_mode),
            cwd=_cwd_arg(config.ctx.cwd),
            # Raises here, at the first stage, when the platform cannot honour
            # the policy; no stage is ever spawned with an ownership claim the
            # teardown could not act on.
            **ownership_kwargs,
        )
        resources.processes.append(process)
        resources.owns_group.append(owns_group)
        observation.emit("start", _EventDetails(pid=process.pid))
        if idx == 0 and config.idle is not None:
            # The aggregate clock starts with the first stage actually
            # running, so the plan events and before hooks that preceded it
            # are not mistaken for pipeline silence.
            config.idle.launch(exec_id=None)

        stage_tasks = _create_stage_capture_tasks(
            _StageCaptureRequest(
                process=process,
                config=config,
                observation=observation,
                is_last_stage=(idx == last_idx),
                started_at=resources.started_at[-1],
                captures=resources.captures,
            ),
        )
        resources.stderr_tasks.append(stage_tasks[0])
        resources.relay_diagnostics_by_stage.append(stage_tasks[2])
        if stage_tasks[1] is not None:
            resources.stdout_task = stage_tasks[1]


async def _cleanup_spawned_processes(
    policy: _TeardownPolicy,
    staged: _SpawnedPipelineStages,
) -> None:
    """Terminate processes and cancel tasks after a spawn failure.

    Terminates all started processes and cancels any capture tasks to prevent
    resource leaks when a pipeline stage fails to spawn.

    *policy* reaches the already-started stages with the ownership they were
    spawned under. A stage that came up owning its group therefore has that
    group signalled even though the failure happened in a later stage: the
    partial spawn is exactly when a descendant left holding an inherited pipe
    would otherwise survive its parent's teardown.

    *staged* is the partial accumulator itself rather than three of its
    members. It was unpacked at the call site until the capture registry made
    a fourth, and reading the same ``_SpawnedPipelineStages`` here that the
    spawn filled is what keeps a teardown from being handed the tasks of one
    spawn and the accumulators of another. Every member is optional: the
    registry holds every accumulator the cancelled consumers were reading
    into, because a cancel is exactly the case their spill files are still
    owned by — the consumer is stopped before it can finalize, so no drain
    result is built and its handle never reaches a caller.
    """
    await _terminate_all_shielded(staged.processes, policy)

    tasks: list[_StreamConsumerTask] = [
        task for task in staged.stderr_tasks if task is not None
    ]
    if staged.stdout_task is not None:
        tasks.append(staged.stdout_task)

    for task in tasks:
        task.cancel()
    await _shielded_cleanup(_cancel_stage_tasks_and_sinks(tasks, staged))


async def _cancel_stage_tasks_and_sinks(
    tasks: list[_StreamConsumerTask],
    staged: _SpawnedPipelineStages,
) -> None:
    """Await the cancelled stage tasks, then release their capture sinks.

    Cancel and cleanup belong to one shielded step. A cancellation arriving
    between two separately shielded calls would leave the accumulators — and
    the spill files they own — unclosed, on a path that is already dealing with
    a failed spawn. The cleanup runs after the gather because a task the cancel
    has not finished unwinding may still be appending to the file it holds.

    The gather passes ``return_exceptions=True``, so it cannot raise; the
    ``finally`` states the ordering as an invariant rather than relying on that
    flag staying as it is.
    """
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await _cleanup_capture_sinks(staged.captures.sinks)


async def _spawn_pipeline_processes(
    parts: tuple[SafeCmd, ...],
    config: _PipelineRunConfig,
    *,
    observations: tuple[_StageObservation, ...] | None = None,
) -> _PipelineSpawnResult:
    """Start subprocesses and wire up their capture tasks."""
    if observations is None:
        observations = _build_spawn_observations(parts, config)

    from cuprum._bounded_opening import _prepare_pipeline_presentation

    resources = _SpawnedPipelineStages()
    if config.sink_bracket.delivery is not None:
        started_at, wall_start = await _prepare_pipeline_presentation(
            parts, config, observations[0]
        )
        resources.presentation_started_at = started_at
        resources.started_at.append(started_at)
        resources.wall_clock_started_at.append(wall_start)
        # Opening supplies the framed routes used by both derived stream configs.
        if config.sink_bracket.session is not None:
            config = dc.replace(config)
    try:
        await _spawn_pipeline_stages(resources, observations, config)
    except BaseException as spawn_error:
        # Teardown begins here, so the heartbeat stops here: it must not narrate
        # a pipeline that is already being torn down.
        await _stop_idle_monitor(config.idle)
        await _cleanup_spawned_processes(
            _TeardownPolicy(
                config.ctx.cancel_grace,
                owns_group=resources.owns_group,
            ),
            resources,
        )
        _emit_terminal_events(
            observations,
            _outcome_for_error(spawn_error).outcome,
            processes=resources.processes,
            started_at=resources.started_at,
        )
        raise

    return resources.to_spawn_result(observations)
