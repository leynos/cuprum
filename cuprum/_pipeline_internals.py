"""Internal pipeline execution coordination and fail-fast semantics.

This module is the private machinery behind ``cuprum.sh``'s
``Pipeline.run``/``run_sync``. It ties together allowlist enforcement
and hook collection, stage process spawning, inter-stage pipe wiring,
completion waiting with optional timeouts, and per-stage
``CommandResult`` assembly. It exists chiefly to centralize
finalization: when a stage fails or an after-hook raises, pending
observe-hook tasks must still be drained and every independent
failure preserved, grouping after-hook and task failures into a
``BaseExceptionGroup``. It collaborates with ``cuprum._pipeline_spawn``,
``cuprum._pipeline_collect``, ``cuprum._pipeline_sink`` (the pipeline's
result mapping), ``cuprum._pipeline_streams``, ``cuprum._pipeline_types``,
``cuprum._pipeline_wait``, ``cuprum._process_lifecycle``,
``cuprum._sink_lifecycle`` (the sink session it brackets the run with),
``cuprum._observability``, and
``cuprum.context``, and is invoked by ``cuprum.sh`` and
``cuprum._subprocess_execution``.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._backend import get_stream_backend
from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._context_policy import (
    _collect_hooks as _collect_hooks,
)
from cuprum._context_policy import (
    _enforce_allowlist as _enforce_allowlist,
)
from cuprum._delivery_lifecycle import _close_delivery_worker
from cuprum._idle_heartbeat import _stop_idle_monitor
from cuprum._observability import _drain_tasks_during_cleanup
from cuprum._pipeline_collect import (
    _await_pipeline_wait_result,
    _build_timeout_expired_error,
    _collect_pipeline_inputs,
    _sh_module,
)
from cuprum._pipeline_finalize import (
    _PIPELINE_FINALIZATION_ERROR,
    _finalize_pipeline_execution,
    _finalize_pipeline_run_failure,
    _finalize_pipeline_stage_result_failure,
    _finalize_pipeline_timeout,
    _reconcile_pipeline_run_failure,
    _run_pipeline_after_hooks,
)
from cuprum._pipeline_observation import (
    _build_pipeline_observations,
    _emit_plan_events_and_run_before_hooks,
)
from cuprum._pipeline_records import (
    _PipelineObservers,
    _PipelineSpawnResult,
    _StageWaitContext,
)
from cuprum._pipeline_results import (
    _build_pipeline_result,
    _build_pipeline_stage_results,
    _emit_terminal_events,
)
from cuprum._pipeline_settlement import (
    _gather_pipeline_outputs,
    _stage_relay_fallbacks,
)
from cuprum._pipeline_spawn import _spawn_pipeline_processes
from cuprum._pipeline_stream_results import (
    _cancel_stream_tasks as _cancel_stream_tasks,
)
from cuprum._pipeline_types import (
    _EventDetails as _EventDetails,
)
from cuprum._pipeline_types import (
    _ExecutionHooks as _ExecutionHooks,
)

# Re-exported rather than annotation-only: ``cuprum._subprocess_stdin``
# imports this name from here at runtime. Splitting the records out of
# ``_pipeline_types`` left it the sole name in this statement, so the
# annotation use below would otherwise move it into the block and drop
# that consumer.
from cuprum._pipeline_types import (  # ruff: ignore[typing-only-first-party-import] - runtime re-export,
    _StageObservation,
)
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._sink_lifecycle import _outcome_for_error

if typ.TYPE_CHECKING:
    import asyncio

    from cuprum._pipeline_config import _PipelineRunConfig
    from cuprum._pipeline_records import _PipelineStageResultInputs
    from cuprum._result_types import _AnyPipelineResult
    from cuprum.sh import SafeCmd

# Every name the finalization module owns is re-exported here, because this is
# the module ``cuprum.sh`` and the internal callers already import those helpers
# from. Having moved the implementations is a private arrangement; making
# callers follow it would be churn with no behaviour behind it.
__all__ = [
    "_PIPELINE_FINALIZATION_ERROR",
    "_await_pipeline_wait_result",
    "_build_pipeline_result",
    "_build_timeout_expired_error",
    "_collect_pipeline_inputs",
    "_finalize_pipeline_execution",
    "_finalize_pipeline_run_failure",
    "_finalize_pipeline_stage_result_failure",
    "_finalize_pipeline_timeout",
    "_gather_pipeline_outputs",
    "_reconcile_pipeline_run_failure",
    "_run_pipeline_after_hooks",
    "_sh_module",
]

_MIN_PIPELINE_STAGES = 2


async def _run_spawned_pipeline(
    parts: tuple[SafeCmd, ...],
    config: _PipelineRunConfig,
    spawn: _PipelineSpawnResult,
    observers: _PipelineObservers,
) -> _AnyPipelineResult:
    """Drive a spawned pipeline to a result, reconciling whatever ends it.

    Split from :func:`_run_pipeline`, which keeps the pre-spawn half. The
    stages are running by the time this is entered, so every exit path owes
    them teardown; keeping those paths together is what makes the set
    reviewable.

    The two failure branches stay distinct because they owe different debts. A
    deadline has already terminated the stages, so it reports the expiry and
    emits each stage's terminal ``exit`` before draining the observe tasks.
    Anything else — a cancellation, most often — still has live stream tasks,
    which is why it goes through :func:`_reconcile_pipeline_run_failure`.

    Returns
    -------
    PipelineResult | BytesPipelineResult
        The assembled stage results and the index of the first failing stage,
        byte-exact when the pipeline was asked for bytes.
    """
    observations = observers.observations
    sink_bracket = config.sink_bracket
    try:
        inputs = await _collect_and_settle_pipeline_inputs(parts, config, spawn)
    except _sh_module().TimeoutExpired as timeout_error:
        await _finalize_pipeline_timeout(config, spawn, observers, timeout_error)
        raise
    except BaseException as run_error:
        await _finalize_pipeline_run_failure(config, spawn, observers, run_error)
        raise
    try:
        stage_results = _build_pipeline_stage_results(
            observations,
            processes=spawn.processes,
            inputs=inputs,
            capture_bytes=config.capture_bytes,
        )
    except BaseException as result_error:
        await _finalize_pipeline_stage_result_failure(
            spawn,
            observers,
            sink_bracket,
            result_error,
        )
        raise
    try:
        # Finalization owns the close, after the after-hooks have run: a
        # failing after-hook is a terminal run error, so the outcome cannot be
        # committed before the hooks have had their say.
        await _finalize_pipeline_execution(
            parts, observers, stage_results, config.sink_bracket
        )
        result = _build_pipeline_result(
            stage_results,
            failure_index=inputs.wait_result.failure_index,
            capture_bytes=config.capture_bytes,
        )
    finally:
        # Every exit owes the spill files, including a failing after-hook and a
        # cancellation re-raised by the observer drain — neither of which
        # reaches the return below. Last, and after the results are assembled:
        # the drains' payloads have been copied into the stage results by this
        # point, while the records those results carry name a spill file that is
        # now gone, which is the lifetime every other capture path settles on.
        # The accumulators go second so a consumer cancelled mid-drain — one
        # that never finalized, and so contributed no drain here — still has its
        # file removed. Shielded, because the unlink awaits and a cancellation
        # landing inside it would abandon the remaining handles.
        await _shielded_cleanup(
            _finalize_capture_handles(
                (*inputs.stderr_by_stage, inputs.final_stdout),
                spawn.captures.sinks,
            )
        )
    return result


async def _collect_and_settle_pipeline_inputs(
    parts: tuple[SafeCmd, ...],
    config: _PipelineRunConfig,
    spawn: _PipelineSpawnResult,
) -> _PipelineStageResultInputs:
    """Collect outputs, close delivery, and attach final relay diagnostics."""
    inputs = await _collect_pipeline_inputs(parts, spawn, config)
    await _shielded_cleanup(
        _close_delivery_worker(
            config.delivery_worker,
            drain_grace_s=config.delivery_grace_s,
        ),
    )
    relay_fallbacks_by_stage = _stage_relay_fallbacks(spawn)
    idle_diagnostics = config.idle_delivery_diagnostics
    if idle_diagnostics is not None:
        idle_diagnostics.settle()
        relay_fallbacks_by_stage = (
            *relay_fallbacks_by_stage[:-1],
            relay_fallbacks_by_stage[-1] + idle_diagnostics.snapshot(),
        )
    return dc.replace(inputs, relay_fallbacks_by_stage=relay_fallbacks_by_stage)


async def _run_pipeline(
    parts: tuple[SafeCmd, ...],
    config: _PipelineRunConfig,
) -> _AnyPipelineResult:
    """Execute a pipeline and return a structured result.

    A thin wrapper, so that the aggregate idle heartbeat is settled on every
    exit path without threading a ``finally`` through the spawn and drive
    halves below.

    Returns
    -------
    PipelineResult | BytesPipelineResult
        The assembled stage results and the index of the first failing stage,
        byte-exact when the pipeline was asked for bytes.
    """
    try:
        return await _spawn_and_drive_pipeline(parts, config)
    finally:
        # Completion, a deadline, cancellation, or a partial spawn: whichever
        # ended this run, it has stopped producing output. Stopping is
        # idempotent, so the earlier stops are not undone by this one.
        await _shielded_cleanup(_stop_idle_monitor(config.idle))


async def _spawn_and_drive_pipeline(
    parts: tuple[SafeCmd, ...],
    config: _PipelineRunConfig,
) -> _AnyPipelineResult:
    """Spawn every stage, then drive the spawned pipeline to a result."""
    pending_tasks: list[asyncio.Task[None]] = []
    observations: tuple[_StageObservation, ...] = ()
    try:
        # Inside the guard: building the observations enforces the allowlist,
        # so a denied stage must still finalize the run's framing.
        observations = _build_pipeline_observations(
            parts,
            config,
            pending_tasks=pending_tasks,
        )
        _emit_plan_events_and_run_before_hooks(observations)
        stream_backend = get_stream_backend()
        spawned = await _spawn_pipeline_processes(
            parts,
            config,
            observations=observations,
        )
        spawn = dc.replace(
            spawned,
            stream_backend=stream_backend,
            stages=_StageWaitContext(
                started_at=spawned.stages.started_at,
                wall_clock_started_at=spawned.stages.wall_clock_started_at,
                observations=observations,
            ),
            idle=config.idle,
        )
    except BaseException as spawn_error:
        outcome = _outcome_for_error(spawn_error)
        await _shielded_cleanup(
            _close_delivery_worker(
                config.delivery_worker,
                drain_grace_s=config.delivery_grace_s,
            ),
        )
        await _shielded_cleanup(config.sink_bracket.aclose(outcome=outcome))
        _emit_terminal_events(observations, outcome.outcome)
        await _shielded_cleanup(
            _drain_tasks_during_cleanup(
                pending_tasks, spawn_error, message=_PIPELINE_FINALIZATION_ERROR
            )
        )
        raise
    return await _run_spawned_pipeline(
        parts,
        config,
        spawn,
        _PipelineObservers(observations, pending_tasks),
    )
