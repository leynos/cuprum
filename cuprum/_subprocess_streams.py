"""Wire a spawned subprocess's stdout and stderr to their destinations.

The wiring half of single-command stream handling: this module decides *where*
each mirrored stream goes — a live presentation-sink session's log writer, the
execution context's configured sink, or the parent process's own stream — and
spawns the consumer tasks that drain the child's pipes into those destinations.
``cuprum._streams`` owns the consumption machinery those tasks run; this module
only picks the destination and starts them. ``cuprum._subprocess_stream_run``
drives the run — waiting for exit, reconciling its tasks, and settling the
per-stream relay diagnostics — and is what consumes these helpers, which the
execution module re-exports for the runs it drives.

``_prepare_stream_spawn`` is the shared entry point for that wiring. The direct
run, the line iterator, and the owned handle all wire their consumers through
it, because each documents the same requirement — that its consumers run
exactly the configuration the others run — and three copies of that
construction is how the requirement stops being true.

The stderr config always carries the keepalive cursor, and the stdout config
picks it up only when both resolved sinks are the same object, because that is
the case where a newline-less echo can strand the diagnostic mid-line.

The per-line callback for each stream is composed here — the observe-hook
emission plus the caller's ``on_line``, both via
``cuprum._line_callbacks._compose_observation_line_callback`` — so
``SafeCmd.run()`` and ``SafeCmd.lines()`` share one composition seam, and the
clock every stamp is measured against is bound by that seam rather than by each
caller. Each consumer drains into the collector the run built for it: index
``0`` is stdout's, index ``1`` is stderr's. The spawn helper does not own those
collectors; the run retains the same tuple so its single reconciliation point
settles and reads them exactly once.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import functools
import typing as typ

from cuprum._line_callbacks import (
    _compose_observation_line_callback,
    _StageStreamCallbacks,
)
from cuprum._live_task_outcomes import (
    _publish_consumer_outcome,
    _publish_writer_failure,
)
from cuprum._stream_cancellation import _reader_cancelled
from cuprum._stream_config import (
    # Re-exported under this module's names as well as imported for use: all
    # three once lived here, and callers still reach the sink resolver and the
    # config builder by this path. ``__all__`` below keeps that path open.
    _build_stream_config as _build_stream_config,
)
from cuprum._stream_config import (
    _resolve_stream_configs as _resolve_stream_configs,
)
from cuprum._stream_config import (
    _resolve_stream_sink as _resolve_stream_sink,
)
from cuprum._stream_spawn_types import (
    _NO_SPAWN_OPTIONS,
    _StreamSpawnOptions,
)
from cuprum._stream_spawn_types import (
    _StreamConsumerSpawnContext as _StreamConsumerSpawnContext,
)
from cuprum._stream_spawn_types import _StreamSpawnInputs as _StreamSpawnInputs
from cuprum._streams import _consume_stream, _RelayDiagnostics, _StreamConfig
from cuprum._subprocess_startup_abandon import _record_started
from cuprum._subprocess_stdin import _spawn_run_stdin_writer
from cuprum._subprocess_wait_types import _RunTaskOwnership
from cuprum._sync_callbacks import _scope_for_line_hook

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_rendezvous import _StdinWriterLog
    from cuprum._subprocess_wait_types import _ConsumerPair, _StreamConsumerTask
    from cuprum.lines import LineStreamName, _LineHookOutcome


def _create_stream_callback(
    execution: _SubprocessExecution,
    event_type: LineStreamName,
    pid: int | None,
) -> cabc.Callable[[str], _LineHookOutcome] | None:
    """Create the composed per-line callback for one stream, or ``None``.

    Composed through the observation-taking helper, which binds the stamp's
    clock itself. Building the emission context here would let this path pair
    ``execution.started_at`` with a clock other than the one it was sampled
    from, and every stamp would then be a difference between two clocks.

    Returns
    -------
    collections.abc.Callable[[str], _LineHookOutcome] | None
        The composed callback, or ``None`` when nothing observes this stream.
    """
    return _compose_observation_line_callback(
        execution.observation,
        event_type,
        _StageStreamCallbacks(
            pid=pid,
            on_line=execution.on_line,
            started_at=execution.started_at,
            cancelled=_reader_cancelled,
            activity=execution.line_activity,
        ),
        callback_scope=_scope_for_line_hook(execution.on_line),
    )


def _build_run_task_ownership(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    spawn: _StreamSpawnInputs,
    *,
    recorded: list[asyncio.Task[typ.Any]] | None = None,
) -> _RunTaskOwnership:
    """Start a run's stdin writer and stream consumers as one owned set.

    Every path that owns both comes through here: the streamed run, the line
    iterator, and the owned handle. Each starts the same writer and consumers,
    so one helper assembles their record and the paths cannot drift on capture,
    echo, or sink selection. The direct run is not one of them: it wires no
    consumers and starts its own stdin writer, so it calls neither builder.

    *recorded* receives each task the moment it exists, not after the whole set
    is built: a failure starting a later task must not lose an earlier one,
    since nothing is returned. Every caller passes one for its reclaim route.

    Returns
    -------
    _RunTaskOwnership
        The started tasks, plus the latch and collectors the run retains.
    """
    stdin_task, stdin_log = _spawn_run_stdin_writer(process, execution)
    _record_started(recorded, stdin_task)
    if stdin_task is not None and spawn.live is not None:
        # A producer failure has no reader to publish to, but a held handle
        # still needs its child stopped. The writer publishes the error to its
        # log for settlement; this only requests the stop.
        stdin_task.add_done_callback(
            functools.partial(_publish_writer_failure, spawn.live.stop),
        )
    consumers = _spawn_stream_consumers(
        process,
        execution,
        spawn.spawn_context,
        recorded=recorded,
    )
    return _build_task_ownership(
        stdin_task=stdin_task,
        stdin_log=stdin_log,
        consumers=consumers,
        spawn=spawn,
    )


def _build_task_ownership(
    *,
    stdin_task: asyncio.Task[None] | None,
    stdin_log: _StdinWriterLog,
    consumers: _ConsumerPair,
    spawn: _StreamSpawnInputs,
) -> _RunTaskOwnership:
    """Assemble the tasks one run retains for its reconciliation point.

    Everything but the tasks comes from *spawn*, because the run wired its
    consumers from it: the latch, the diagnostics, the idle monitor, and the
    captures. The writer's failure log travels beside its task, because it is
    the writer that publishes to it.

    Returns
    -------
    _RunTaskOwnership
        The started tasks, plus the latch, collectors, and monitor the run
        retains.
    """
    return _RunTaskOwnership(
        stdin_task=stdin_task,
        stdin_log=stdin_log,
        consumers=consumers,
        discard_on_cancel=spawn.discard_on_cancel,
        relay_diagnostics=spawn.relay_diagnostics,
        idle=spawn.idle,
        captures=spawn.spawn_context.captures,
    )


def _spawn_stream_consumers(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    spawn_context: _StreamConsumerSpawnContext,
    *,
    recorded: list[asyncio.Task[typ.Any]] | None = None,
) -> _ConsumerPair:
    """Spawn a consumer for each stream cuprum holds a pipe for.

    Each consumer drains into its collector from ``spawn_context``:
    index ``0`` is stdout's, index ``1`` is stderr's. The caller retains the
    pair on its ``_RunTaskOwnership`` so its single reconciliation point can
    settle and read them exactly once.

    *recorded*, when supplied, receives each consumer as soon as it is created.
    The two are recorded one at a time rather than as a finished pair, because
    the second can fail to start: a pair built in one expression would lose the
    first consumer entirely, and the startup reclaim would then have no handle
    on it.

    The gate is whether cuprum owns a pipe, not whether anything reads it. A
    stream that is piped but unread still gets its consumer, exactly as it did
    before redirectable streams existed: the task settles immediately against a
    ``None`` reader and reports the empty capture the run's result already
    carries. A stream bound to a file, a borrowed descriptor, or the parent's
    own stream is a different matter — attaching a ``StreamReader`` to a
    descriptor cuprum does not own is the one thing this must never do, so
    those streams get no task at all and a ``None`` in their slot.

    Returns
    -------
    _ConsumerPair
        The stdout and stderr consumer tasks, in that order. A slot is
        ``None`` for a stream cuprum does not pipe.
    """
    relay_diagnostics = spawn_context.relay_diagnostics
    stdout_on_line = _create_stream_callback(execution, "stdout", spawn_context.pid)
    stderr_on_line = _create_stream_callback(execution, "stderr", spawn_context.pid)
    stdout_consumer = _spawn_consumer(
        _ConsumerWiring(
            stream=process.stdout,
            is_pipe=execution.stdio.stdout.is_pipe,
            config=spawn_context.stdout_config,
            on_line=stdout_on_line,
            relay_diagnostics=relay_diagnostics[0],
        )
    )
    _record_started(recorded, stdout_consumer)
    stderr_consumer = _spawn_consumer(
        _ConsumerWiring(
            stream=process.stderr,
            is_pipe=execution.stdio.stderr.is_pipe,
            config=spawn_context.stderr_config,
            on_line=stderr_on_line,
            relay_diagnostics=relay_diagnostics[1],
        )
    )
    _record_started(recorded, stderr_consumer)
    return (stdout_consumer, stderr_consumer)


@dc.dataclass(frozen=True, slots=True)
class _ConsumerWiring:
    """Everything one stream's consumer needs to be constructed.

    Bundled rather than passed as five arguments, and bundled *here* rather
    than in the spawn helper's signature for a reason the ``is_pipe`` field
    makes concrete: whether cuprum owns a pipe is a property of the stream
    being wired, so it belongs beside that stream's reader and that stream's
    config. A bare boolean in a positional list would be a trap; a field named
    ``is_pipe`` on the record it describes is not.

    The values are read from the execution and the spawn context by
    :func:`_spawn_stream_consumers`, which is the only place that knows which
    stream is being wired, so a caller cannot pair a reader with a config
    belonging to the other stream.
    """

    stream: asyncio.StreamReader | None
    is_pipe: bool
    config: _StreamConfig
    on_line: cabc.Callable[[str], _LineHookOutcome] | None
    relay_diagnostics: _RelayDiagnostics


def _spawn_consumer(wiring: _ConsumerWiring) -> _StreamConsumerTask | None:
    """Spawn one stream's consumer, or return ``None`` when there is no pipe.

    Parameters
    ----------
    wiring : _ConsumerWiring
        The reader, pipe flag, drain config, per-line callback, and
        echo-disablement collector for this one stream.

    Returns
    -------
    _StreamConsumerTask | None
        The consumer task, or ``None`` for a stream cuprum does not pipe, since
        the wiring named no library-owned pipe to attach a reader to.
    """
    if not wiring.is_pipe:
        return None
    task = asyncio.create_task(
        _consume_stream(
            wiring.stream,
            wiring.config,
            on_line=wiring.on_line,
            relay_diagnostics=wiring.relay_diagnostics,
        ),
    )
    tap = wiring.config.tap
    if tap is not None and tap.on_failure is not None:
        # A drain can fail while the child is still running. Publishing the
        # task's own failure here is what lets a live reader observe FAILED
        # without waiting for a caller to start settlement.
        task.add_done_callback(functools.partial(_publish_consumer_outcome, tap))
    return task


def _prepare_stream_spawn(
    execution: _SubprocessExecution,
    pid: int | None,
    *,
    options: _StreamSpawnOptions = _NO_SPAWN_OPTIONS,
) -> _StreamSpawnInputs:
    """Build stream inputs, reusing caller latches before any consumer starts.

    The settlement event identifies line-stream teardown; an omitted discard
    latch is created here for routes that do not supply one. The options are
    bundled so this signature stays within the repository's argument limit
    however many run-specific latches later paths need.

    Returns
    -------
    _StreamSpawnInputs
        The latches, diagnostics collectors, idle monitor, resolved stream
        configs, and live tap for the consumers this run starts.
    """
    live = options.live
    discard_on_cancel = options.discard_on_cancel
    if discard_on_cancel is None:
        discard_on_cancel = asyncio.Event()
    # The run's own collectors when it made them, so bounded-delivery loss
    # reaches the same result the bounded echo path writes to; a fresh pair
    # only for the paths that never allocated any.
    relay_diagnostics = execution.relay_diagnostics
    if relay_diagnostics is None:
        relay_diagnostics = (_RelayDiagnostics(), _RelayDiagnostics())
    # Both configs are resolved before the consumers exist and the run keeps
    # the exact pair they drain, so each stream's capture accumulator stays
    # reachable from the run's single reconciliation point. A live tap travels
    # on its stream's config, which is why no consumer signature changes.
    stdout_config, stderr_config = _resolve_stream_configs(
        execution,
        _build_stream_config(
            execution,
            discard_on_cancel,
            options.settlement_started,
            live=live,
        ),
        stderr_tap=None if live is None else live.stderr,
    )
    return _StreamSpawnInputs(
        discard_on_cancel=discard_on_cancel,
        relay_diagnostics=relay_diagnostics,
        idle=execution.idle,
        live=live,
        spawn_context=_StreamConsumerSpawnContext(
            stdout_config=stdout_config,
            stderr_config=stderr_config,
            pid=pid,
            relay_diagnostics=relay_diagnostics,
        ),
    )


__all__ = [
    "_StreamConsumerSpawnContext",
    "_StreamSpawnInputs",
    "_StreamSpawnOptions",
    "_build_run_task_ownership",
    "_build_stream_config",
    "_build_task_ownership",
    "_create_stream_callback",
    "_prepare_stream_spawn",
    "_publish_consumer_outcome",
    "_publish_writer_failure",
    "_resolve_stream_configs",
    "_resolve_stream_sink",
    "_spawn_stream_consumers",
]
