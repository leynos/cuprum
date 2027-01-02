"""Internal subprocess execution machinery for ``SafeCmd.run()``.

Orchestration for ``SafeCmd.run()``: spawning the subprocess, wiring its
stream consumers, and assembling the ``CommandResult``. The rules for ending a
run — applying the deadline, terminating the process, and draining the stream
consumers exactly once — live in ``cuprum._subprocess_wait``. The streamed
run loop that waits for exit and reconciles the consumer tasks lives in
``cuprum._subprocess_stream_run``, the consumer construction those two drive
lives in ``cuprum._subprocess_streams``, and the spawn seam itself lives in
``cuprum._subprocess_spawn``. All three are re-exported here so importers of
this module keep working unchanged. Timing and child resource usage are
measured here, with ``cuprum._wait4_spawn`` owning the direct child's
``wait4`` reap and the aggregate fallback; ``_DirectRunStart`` keeps the three
pre-spawn readings together so their shared ordering cannot drift.

What a settled run is — :class:`~cuprum._subprocess_outcome._DirectCompletion`
— and the result class it becomes are assembled in
``cuprum._subprocess_outcome``: this module owns *when* a run settles, that one
owns *what* it reports. Its relay-fallback flattening and its completion record
are re-exported here, because two reporting paths and the tests that replace
them have always named this module.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import typing as typ

from cuprum import _wait4_spawn
from cuprum._fail_open_logging import _log_guarded, _LogOptions
from cuprum._idle_heartbeat import _stop_idle_monitor
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._result_assembly import _RunMeasurements
from cuprum._subprocess_direct_run import (
    # Imported, not merely re-exported: the direct run path below is the caller.
    _run_subprocess_without_streams,
)
from cuprum._subprocess_outcome import (
    _build_command_result,
    _DirectCompletion,
)

# Re-exported so the two importers that have always reached for this under
# this module's name, and the tests that patch it here, keep resolving. The
# construction itself lives in the outcome module.
from cuprum._subprocess_outcome import (
    _relay_fallbacks_for_result as _relay_fallbacks_for_result,
)
from cuprum._subprocess_spawn import _start_owned_process, _SubprocessExecution
from cuprum._subprocess_stream_run import (
    _run_subprocess_with_streams,
)
from cuprum._subprocess_streams import (
    _build_stream_config as _build_stream_config,
)
from cuprum._subprocess_streams import (
    _create_stream_callback as _create_stream_callback,
)
from cuprum._subprocess_streams import (
    _spawn_stream_consumers as _spawn_stream_consumers,
)
from cuprum._subprocess_streams import (
    _StreamConsumerSpawnContext as _StreamConsumerSpawnContext,
)
from cuprum._subprocess_timeout import (
    _emit_run_exit_event,
    _SubprocessTimeoutError,
    _translate_run_timeout,
)
from cuprum._subprocess_wait import (
    _wait_for_exit_code_within_timeout as _wait_for_exit_code_within_timeout,
)
from cuprum._supervisor_teardown import settle_cleanup

_LOGGER = logging.getLogger("cuprum._subprocess_execution")

if typ.TYPE_CHECKING:
    import asyncio

    from cuprum._pipeline_types import _StageObservation
    from cuprum._result_types import _AnyCommandResult
    from cuprum._rusage import _ChildRusageSnapshot
    from cuprum._streams import _RelayDiagnostics
    from cuprum._subprocess_wait_types import _StreamPayload, _StreamPayloadPair
    from cuprum.capture_policy import CapturedStream


@dc.dataclass(frozen=True, slots=True)
class _DirectRunStart:
    """The three readings every direct run takes before its child exists.

    They are captured as one record because they share a single ordering
    invariant rather than merely happening to sit together: all three are read
    *before* the spawn await, so a run's recorded duration includes the time
    its spawn blocked, and the rusage bracket spans the child's whole life.
    Sampling any of them after the await would silently change what the
    published figures mean, so the type keeps the readings from being taken
    apart and reordered.
    """

    rusage_before: _ChildRusageSnapshot | None
    monotonic_started_at: float
    wall_clock_started_at: float


def _sample_run_start(observation: _StageObservation) -> _DirectRunStart:
    """Take the pre-spawn readings, in the order the timing tests pin."""
    return _DirectRunStart(
        rusage_before=_wait4_spawn.capture_resource_before_spawn(),
        # The deadline is a remainder from this clock, so both come from it.
        monotonic_started_at=observation.monotonic_clock(),
        wall_clock_started_at=observation.wall_clock(),
    )


async def _settle_run_watchdogs(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> None:
    """Stop the idle monitor and settle a supervised wrapper's cleanup.

    The two are composed into one coroutine so a single shield covers both: a
    cancellation arriving during the watchdog stop must not skip the
    settlement that stops and reaps a supervised command's descendants.
    """
    await _stop_idle_monitor(execution.idle)
    # A process that is not a supervised wrapper owes no settlement, so the
    # explicit narrowing inside `settle_cleanup` is the only check needed.
    await settle_cleanup(process, clock=execution.observation.monotonic_clock)


type _StreamedRun = tuple[
    int,
    float,
    _StreamPayload | None,
    _StreamPayload | None,
    tuple[_RelayDiagnostics, _RelayDiagnostics] | None,
    tuple[CapturedStream | None, CapturedStream | None],
]


async def _streamed_run(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    *,
    pid: int | None,
) -> _StreamedRun:
    """Run a child whose output is consumed and return what it settled with.

    Returns
    -------
    tuple
        Exit code, exit clock, both payloads, relay diagnostics, and captures.
    """
    (
        exit_code,
        exited_at,
        stdout_drain,
        stderr_drain,
        relay_diagnostics,
    ) = await _run_subprocess_with_streams(process, execution, pid=pid)
    return (
        exit_code,
        exited_at,
        stdout_drain.payload,
        stderr_drain.payload,
        relay_diagnostics,
        (stdout_drain.capture, stderr_drain.capture),
    )


@dc.dataclass(frozen=True, slots=True)
class _BareTimeoutTarget:
    """Which run a bare ``TimeoutError`` escaped from, and how it was run.

    ``has_consumers`` is the same fact that chose the run shape, read once
    beside it: the two must not be re-derived from the execution separately,
    or a run could be classified by a fact that changed underneath it.
    """

    has_consumers: bool
    execution: _SubprocessExecution
    process: asyncio.subprocess.Process


def _bare_timeout_is_the_runs_own(
    target: _BareTimeoutTarget,
    payloads: _StreamPayloadPair,
    exc: TimeoutError,
) -> typ.NoReturn:
    """Translate a bare timeout on the direct path; re-raise it on the streamed one.

    The streamed path translates every expiry of its own before the caller's
    frame sees it, so a bare ``TimeoutError`` escaping it is a reader's own
    failure — an ``on_line`` hook using ``asyncio.timeout`` internally, say —
    and must reach the caller unchanged. Only the direct path can still raise
    one here: its exit wait re-raises the bare ``TimeoutError`` on both the
    non-positive and the elapsed positive deadline routes.
    """
    if target.has_consumers:
        raise exc
    _translate_run_timeout(target.execution, target.process, payloads, exc)


async def _settle_after_run(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> None:
    """Settle the watchdogs on every exit path, including conversion and cancel.

    Called from a ``finally``: every exit path settles the watchdog and a
    supervised wrapper's cleanup, including the failures converted by the
    caller, a cancellation delivered after the command exited, and any failure
    that bypasses the stream helpers entirely; repeats are no-ops.

    A settlement failure must not replace the outcome this run already decided.
    The caller is owed the timeout, or the cancellation, that ended the run;
    cleanup is a side effect of leaving, so a failure in it is recorded rather
    than raised over that.
    """
    try:
        await _shielded_cleanup(_settle_run_watchdogs(process, execution))
    except Exception:  # ruff: ignore[blind-except] - cleanup must not replace the run outcome
        pid = getattr(process, "pid", None)
        _log_guarded(
            _LOGGER,
            logging.WARNING,
            ("cuprum.cleanup_settlement_failed pid=%s", (pid,)),
            _LogOptions(extra={"cuprum_pid": pid}, exc_info=True),
        )


async def _await_direct_completion(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    *,
    pid: int | None,
) -> _DirectCompletion:
    """Wait for the child to settle and report how it ended as one record."""
    # The direct path captures nothing; the stream path overwrites these values.
    stdout_text: _StreamPayload | None = None
    stderr_text: _StreamPayload | None = None
    relay_diagnostics: tuple[_RelayDiagnostics, _RelayDiagnostics] | None = None
    captures: tuple[CapturedStream | None, CapturedStream | None] = (None, None)
    # Read once: the same fact chooses the run shape and decides, below, whether
    # a bare ``TimeoutError`` is the run's expiry or a reader's own failure.
    has_consumers = execution.consumes_stdout or execution.consumes_stderr
    try:
        if has_consumers:
            (
                exit_code,
                exited_at,
                stdout_text,
                stderr_text,
                relay_diagnostics,
                captures,
            ) = await _streamed_run(process, execution, pid=pid)
        else:
            exit_code, exited_at = await _run_subprocess_without_streams(
                process,
                execution,
            )
    except _SubprocessTimeoutError as exc:
        _translate_run_timeout(execution, process, (stdout_text, stderr_text), exc)
    except TimeoutError as exc:
        _bare_timeout_is_the_runs_own(
            _BareTimeoutTarget(has_consumers, execution, process),
            (stdout_text, stderr_text),
            exc,
        )
    finally:
        await _settle_after_run(process, execution)

    return _DirectCompletion(
        exit_code=exit_code,
        exited_at=exited_at,
        stdout_text=stdout_text,
        stderr_text=stderr_text,
        relay_diagnostics=relay_diagnostics,
        captures=captures,
    )


async def _execute_subprocess(execution: _SubprocessExecution) -> _AnyCommandResult:
    """Execute a subprocess and return the command result."""
    # All three pre-spawn readings are taken here, before the spawn await, so a
    # run's recorded duration includes the time its spawn blocked and the rusage
    # bracket spans the child's whole life. ``started_at`` is the monotonic
    # reference the duration and every line stamp are measured against;
    # ``wall_clock_started_at`` is the separate wall-clock instant the result
    # reports to callers.
    run_start = _sample_run_start(execution.observation)
    started_at = run_start.monotonic_started_at
    started = await _start_owned_process(execution, started_at)
    process = started.process
    execution = started.execution
    pid = process.pid
    completion = await _await_direct_completion(
        process,
        execution,
        pid=pid,
    )

    rusage = _wait4_spawn.resource_usage_for(process, run_start.rusage_before)
    # The same measurement the returned result carries, so a consumer reading
    # the event stream sees the figures the caller sees rather than having to
    # correlate an event with a result object.
    _emit_run_exit_event(
        execution,
        completion,
        pid=pid,
        resource_usage=rusage,
    )
    return _build_command_result(
        execution,
        completion,
        _RunMeasurements(
            pid=pid if pid is not None else -1,
            started_at=run_start.wall_clock_started_at,
            duration=max(0.0, completion.exited_at - started_at),
            rusage=rusage,
            resolved_path=execution.observation.resolved_path,
            relay_fallbacks=_relay_fallbacks_for_result(completion.relay_diagnostics),
        ),
    )


# The execution bundle, its spawn start, the spawn seam itself, and the
# stream-consumer trio are re-exported from ``cuprum._subprocess_spawn`` and
# ``cuprum._subprocess_streams``. They stay in this module's namespace because
# the single-command run, the line-stream coordinator, the owned-handle start,
# and the test modules that replace them all reach for the orchestration
# module's own name.
__all__ = [
    "_DirectCompletion",
    "_DirectRunStart",
    "_StreamConsumerSpawnContext",
    "_SubprocessExecution",
    "_build_stream_config",
    "_create_stream_callback",
    "_execute_subprocess",
    # Re-exported from ``cuprum._subprocess_outcome`` so the process-handle
    # and line-stream reporting paths keep importing it by this name; the
    # direct path above calls it from here.
    "_relay_fallbacks_for_result",
    "_run_subprocess_with_streams",
    # Re-exported so the tests that neutralize the direct path can keep
    # patching it where they always have.
    "_run_subprocess_without_streams",
    "_spawn_stream_consumers",
    # Re-exported so existing imports resolve: the deadline wait moved to
    # ``cuprum._subprocess_wait``. It supports imports only, so a test must
    # patch ``_subprocess_stream_run`` or ``_line_stream.coordinator``.
    "_wait_for_exit_code_within_timeout",
]
