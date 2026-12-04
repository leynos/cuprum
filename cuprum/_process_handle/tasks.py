"""The record a handle owns a child through, and the spawn it starts from.

``_HandleRun`` groups what a running command needs held together: the process,
the execution bundle it was spawned from, the tracking that owns its sink
bracket and observe-hook tasks, and the task ownership that reconciles its
stdin writer and stream consumers.

Every handle owns a :class:`_RunTaskOwnership`, including one whose streams
were wired to ``DEVNULL``. That is a deliberate flattening: a consumer over an
absent stream completes immediately, so keeping the field non-optional means
the handle has one reconciliation path, one wait path, and one teardown path
instead of a capture-dependent fork in all three. The cost is two tasks that
finish before they are ever awaited.

``_build_handle_execution`` strips the deadline from the bundle a handle
spawns from, because no deadline is enforced while the handle is merely held:
the clock a timeout is measured against starts at the wait that asks for one,
and a bundle carrying a deadline would be one the spawn path could act on.
The resolved value is not discarded, though — it travels on the record as
``default_timeout``, so ``RunningCommand.wait(timeout=...)`` can fall back to
the deadline ``start()`` resolved when its caller supplies none.

The idle monitor is *not* detached here, and that is load-bearing in the other
direction: the monitor's presence is what decides whether the child's streams
are piped at all, so detaching it would change how the child is wired. The
handle arms it when it starts waiting rather than at spawn, because a caller
who holds a handle without waiting has not asked the child to be narrated.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum._pipeline_types import _EventDetails
from cuprum._stream_spawn_types import _StreamSpawnOptions
from cuprum._subprocess_spawn import (
    _spawn_subprocess,
    _SubprocessExecution,
)
from cuprum._subprocess_streams import (
    _build_run_task_ownership,
    _prepare_stream_spawn,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._execution_tracking import _ExecutionTracking
    from cuprum._stream_live import _LiveStreamSinks
    from cuprum._subprocess_wait_types import _RunTaskOwnership

__all__ = [
    "_HandleRun",
    "_attach_handle_tasks",
    "_attach_run_tasks",
    "_build_handle_execution",
    "_detach_run_tasks",
    "_launch_idle_monitor",
    "_reclaim_failed_start",
    "_sample_handle_start",
    "_start_handle_run",
]


@dc.dataclass(frozen=True, slots=True)
class _HandleRun:
    """Everything one owned child needs to be driven and settled.

    ``tracking`` is held even though the handle seldom consults it: the sink
    bracket it carries has to be closed exactly once and the observe-hook
    tasks a plan observer scheduled have to be drained, and both of those
    happen at settlement rather than at spawn.

    ``started_at`` is the monotonic reference the run's durations are measured
    against; ``wall_clock_started_at`` is the separate instant the published
    result reports, so a consumer correlating a result with a log line is not
    asked to convert between clock bases.

    ``default_timeout`` is the deadline ``start()`` resolved from its own
    argument, the execution context, and the scoped default, held here because
    the bundle cannot hold it without the spawn path acting on it. Every
    ``wait()`` that supplies no deadline of its own uses it.

    ``stop_lock`` serializes the stops, which the settlement does not: that
    shares the *outcome*, while this shares the *escalation* that produces it.
    It lives on the child's own record because every route that escalates must
    take the same lock for any of them to be excluded — a handle's
    ``terminate``, a teardown, and the settlement's own ``_expire`` are three
    routes to one child, so a lock each of them held a different copy of would
    exclude nothing. Two concurrent escalations of one child are what must not
    happen: a child with its own ``SIGTERM`` handler that is slow to die is
    escalated to ``SIGKILL`` by the first stop, and a second stop racing that
    grace period would deliver the forced signals a second time.

    It is off by default so a hand-built record — a test double that holds no
    child — needs no event loop at construction.
    """

    process: asyncio.subprocess.Process
    execution: _SubprocessExecution
    started_at: float
    wall_clock_started_at: float
    tracking: _ExecutionTracking
    ownership: _RunTaskOwnership
    default_timeout: float | None = None
    stop_lock: asyncio.Lock = dc.field(default_factory=asyncio.Lock)


def _build_handle_execution(execution: _SubprocessExecution) -> _SubprocessExecution:
    """Return the bundle a handle spawns from, with no standing deadline.

    Returns
    -------
    _SubprocessExecution
        The bundle with its timeout cleared, so only the deadline a caller
        supplies to :meth:`RunningCommand.wait` is ever enforced.
    """
    # Rebuilt rather than mutated, because the bundle is a frozen dataclass.
    # The cleared value is not lost: it travels on the record as
    # ``default_timeout``, and the deadline a caller supplies to ``wait`` is
    # applied by the settlement around that caller's own await of the shared
    # task — no bundle carrying a timeout is ever spawned from.
    return dc.replace(execution, timeout=None)


@dc.dataclass(frozen=True, slots=True)
class _HandleStart:
    """The pre-spawn readings one handle start takes, and the stamped bundle."""

    started_at: float
    wall_clock_started_at: float
    execution: _SubprocessExecution


def _sample_handle_start(execution: _SubprocessExecution) -> _HandleStart:
    """Take the pre-spawn clocks and stamp the bundle with their reference.

    Both readings come from the observation rather than this module's clock:
    the bundle's line callbacks subtract that same callable when stamping each
    ``LineEvent``, so a reference from a different clock would turn every stamp
    into a difference between two clocks under injection. The monotonic reading
    travels on the bundle because the line callbacks read it to timestamp each
    line; left at its zero default, every ``LineEvent.at`` would report the
    machine's monotonic uptime instead of seconds since the command started.

    Returns
    -------
    _HandleStart
        The two clocks and the bundle stamped with the monotonic reference.
    """
    started_at = execution.observation.monotonic_clock()
    wall_clock_started_at = execution.observation.wall_clock()
    return _HandleStart(
        started_at=started_at,
        wall_clock_started_at=wall_clock_started_at,
        execution=dc.replace(execution, started_at=started_at),
    )


async def _attach_handle_tasks(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    live: _LiveStreamSinks | None,
) -> _RunTaskOwnership:
    """Attach the run's tasks, preserving the text path's call shape.

    Returns
    -------
    _RunTaskOwnership
        The writer and consumers, with their reconciliation record.
    """
    if live is None:
        return await _attach_run_tasks(process, execution)
    return await _attach_run_tasks(process, execution, live=live)


async def _reclaim_failed_start(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    startup_error: BaseException,
) -> None:
    """Terminate and reap a child whose announcement or attachment failed.

    The imports are local so this module and the control and abandon modules
    do not import each other at module scope. Termination is transactional with
    attachment: whatever it managed to start before failing has already
    reclaimed itself, so the child is the only thing left to own here. Its
    output transports are released in a ``finally`` because a descendant that
    inherited a pipe could otherwise keep the parent's read descriptor open
    for the life of the process; no handle exists to settle that run.

    The whole sequence is shielded, so a cancellation arrives only after the
    child is stopped and the pipes are released. An ordinary reclaim failure is
    attached to *startup_error* rather than replacing it; a cancellation still
    propagates.
    """
    from cuprum._process_handle.control import _terminate_shielded
    from cuprum._process_lifecycle import _shielded_cleanup
    from cuprum._subprocess_startup_abandon import _release_output_transports

    async def reclaim() -> None:
        try:
            await _terminate_shielded(
                process,
                execution.ctx.cancel_grace,
                owns_group=execution.owns_process_group,
                observation=execution.observation,
            )
        finally:
            await _release_output_transports(process, execution)

    try:
        await _shielded_cleanup(reclaim())
    except Exception as reclaim_error:  # ruff: ignore[blind-except] - any cleanup failure is noted; the startup error is the outcome
        startup_error.add_note(f"failed-start reclaim raised {reclaim_error!r}")


async def _start_handle_run(
    execution: _SubprocessExecution,
    tracking: _ExecutionTracking,
    default_timeout: float | None = None,
    *,
    live: _LiveStreamSinks | None = None,
) -> _HandleRun:
    """Spawn the child, announce it, and take ownership of its tasks.

    The record is built by rebuilding rather than mutating, because the
    readings it carries have to be taken at their stated points. Both clocks
    are sampled *before* the spawn — the monotonic reference so the child's
    recorded duration includes the time its spawn blocked, the wall-clock
    instant so a result's ``started_at`` is never later than the child it
    describes — and the monotonic reading is stamped onto the bundle the child
    is spawned with, because the stream callbacks read the start instant from
    there rather than from the record this returns.

    Everything after the spawn is emission-free until the ``start`` event, so
    the child is never running without a stamped record and an announced PID to
    match it. The two steps that can fail once the child exists — emitting that
    event, and attaching the tasks that drive its streams — are both inside the
    guard, and the termination path in ``cuprum._process_handle.control``
    reclaims the child before either failure propagates. A child nobody has
    been told about is still a child nobody would reap, and a child whose
    streams nobody attached is in the same position: this function is the only
    place that holds both facts at once, so this is where they are owned.

    Parameters
    ----------
    execution : _SubprocessExecution
        The bundle to spawn from, already stripped of any standing deadline.
    tracking : _ExecutionTracking
        The sink bracket and hook tasks the record takes ownership of.
    default_timeout : float | None, default=None
        The deadline every wait on the handle falls back to, already resolved
        from ``start()``'s argument, the context, and the scoped default.
    live : _LiveStreamSinks | None, default=None
        The per-stream byte taps a ``start_bytes()`` handle attaches to its
        consumers. ``None`` keeps the ordinary text wiring.

    Returns
    -------
    _HandleRun
        The owned record, once the child is running and its ``start`` event has
        been emitted.

    Raises
    ------
    BaseException
        Whatever the ``start`` emission or the task attachment raised, once the
        child has been terminated and reaped.
    """  # ruff: ignore[docstring-extraneous-exception] - the guard re-raises whatever the emission or the attachment raised
    start = _sample_handle_start(execution)
    process = await _spawn_subprocess(start.execution)
    try:
        start.execution.observation.emit(
            "start",
            _EventDetails(pid=process.pid),
        )
        ownership = await _attach_handle_tasks(process, start.execution, live)
    except BaseException as startup_error:
        # Attaching is inside the guard for the same reason the emission is:
        # a child nobody is driving — no writer started, or consumers nobody
        # has been told about — is still a child nobody would reap.
        await _reclaim_failed_start(process, start.execution, startup_error)
        raise
    return _HandleRun(
        process=process,
        execution=start.execution,
        started_at=start.started_at,
        wall_clock_started_at=start.wall_clock_started_at,
        tracking=tracking,
        ownership=ownership,
        default_timeout=default_timeout,
    )


def _launch_idle_monitor(execution: _SubprocessExecution) -> None:
    """Arm the run's watchdog when it has one; idempotent.

    Called once the handle is settling or being stopped, never at spawn, so
    the time a caller spends holding a handle without waiting is not counted
    as the child's silence.
    """
    if execution.idle is not None:
        execution.idle.launch()


async def _attach_run_tasks(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    *,
    live: _LiveStreamSinks | None = None,
) -> _RunTaskOwnership:
    """Start the stdin writer and the stream consumers for an owned child.

    The tasks are wired exactly as the streamed ``run()`` path wires them —
    same config, same spawn context, same stdin writer — because the handle is
    a second way to own a ``run()``, not a second implementation of one.

    Attaching is all-or-nothing. The configuration is built before anything is
    started, because it can fail and a task started ahead of that failure would
    have nobody holding it. What follows is the record the streamed ``run()``
    path builds too, through the same helper: the tasks are recorded one at a
    time as each is created, so the second consumer's failure cannot hide the
    first, and anything recorded is reclaimed by :func:`_detach_run_tasks`
    before the failure propagates. A caller that is told attaching failed is
    therefore not also handed a writer still draining into a pipe.

    Returns
    -------
    _RunTaskOwnership
        The writer and consumers, with the discard latch and diagnostics
        collectors their single reconciliation point needs.

    Raises
    ------
    BaseException
        Whatever building or starting the tasks raised, once any task already
        started has been reclaimed.
    """  # ruff: ignore[docstring-extraneous-exception] - the guard re-raises whatever building the tasks raised
    # Built first: this is the step that can fail without having started
    # anything, so failure here needs no cleanup. The preparation helper
    # resolves both stream configs, which is what keeps each stream's capture
    # accumulator reachable from reconciliation.
    spawn = _prepare_stream_spawn(
        execution,
        process.pid,
        options=_StreamSpawnOptions(live=live),
    )
    started: list[asyncio.Task[typ.Any]] = []
    try:
        ownership = _build_run_task_ownership(
            process,
            execution,
            spawn,
            recorded=started,
        )
    except BaseException:
        await _detach_run_tasks(started)
        raise
    return ownership


async def _detach_run_tasks(tasks: cabc.Sequence[asyncio.Task[typ.Any]]) -> None:
    """Cancel and drain the tasks attaching had already started.

    Cancellation is the right reclaim here, unlike the reconciliation a
    settled run performs: nothing has read the child's streams yet, the run
    has no outcome to capture, and the child itself is stopped by the caller
    that owns it. The tasks are gathered with exceptions tolerated so one
    cancelled reader cannot stop the others from being reclaimed.
    """
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
