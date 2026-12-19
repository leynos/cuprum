"""Supply the acquire, activate, and submit steps of the hand-off.

The ordering — pause, acquire before the first await, drain, activate, submit —
belongs to `_pipeline_streams._pump_over_raw_fds`, and the drain window itself
to `_pipeline_stream_native_drain`. This module supplies the steps around it and
keeps each failure shape local: acquisition returns `None` to allow the Python
fallback, and activation declines with `_RustPumpBlockingModeError`. A pair
activation never took over is given back through the drain module, which owns
every release that happens before submission.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import os
import typing as typ

from cuprum._pipeline_native_pump_runtime import (
    _DEFAULT_NATIVE_PUMP_RUNTIME,
    _NativePumpRuntime,
)
from cuprum._pipeline_native_pump_types import (
    _NativePumpFds,
    _RustPumpBlockingModeError,
    _RustPumpCompletion,
    _RustPumpHandoff,
    _RustPumpState,
    _RustPumpStateDuplicationError,
)
from cuprum._pipeline_stream_cleanup_observation import (
    _log_native_pump_handoff_failed,
)
from cuprum._pipeline_stream_fds import (
    _BlockingModeGuard,
    _close_rust_reader_fd,
    _close_rust_writer_fd,
    _NativePumpWorkerFds,
    _open_native_pump_worker_fds,
    _ReaderPause,
    _resume_reader_transport,
)
from cuprum._pipeline_stream_native_completion import (
    _await_native_pump_cleanup,
    _close_rust_pump_state_fds,
    _complete_rust_pump,
    _consume_native_pump_result,
    _restore_rust_pump_state,
)
from cuprum._pipeline_stream_native_drain import (
    _close_unactivated_rust_pump_fds,
)
from cuprum.pump_events import RustPumpHandoffOutcome
from cuprum.pump_observation import (
    _emit_rust_pump_handoff_outcome,
    _emit_rust_pump_hold,
    _release_declined_hold,
)
from cuprum.pump_span_events import (
    NATIVE_PUMP_BUFFER_SIZE,
    PUMP_HOP_BUFFER_SIZE_ATTRIBUTE,
    PUMP_HOP_OPERATION_ATTRIBUTE,
    PumpHopOutcome,
)
from cuprum.pump_span_observation import (
    _EMPTY_PUMP_HOP_SPANS,
    _close_pump_hop_spans,
    _open_pump_hop_spans,
    current_pump_span_tracers,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import concurrent.futures as cf

    from cuprum.pump_span_observation import _PumpHopSpans

_LOGGER = logging.getLogger("cuprum._pipeline_streams")
_PIPELINE_PUMP_RESULT_ARITY = 2


def _duplicate_native_pump_fds(state: _RustPumpState) -> _NativePumpFds:
    """Duplicate callback-owned descriptors for the native worker."""
    reader_fd = os.dup(state.reader_fd)
    try:
        writer_fd = os.dup(state.writer_fd)
    except BaseException:
        _close_rust_reader_fd(reader_fd)
        raise
    return _NativePumpFds(reader_fd=reader_fd, writer_fd=writer_fd)


def _close_native_pump_fds(native_fds: _NativePumpFds | None) -> None:
    """Release the native descriptors when executor submission never began."""
    if native_fds is None:
        return
    try:
        _close_rust_reader_fd(native_fds.reader_fd)
    finally:
        _close_rust_writer_fd(native_fds.writer_fd)


def _rollback_rust_pump_start(
    state: _RustPumpState,
    outcome: RustPumpHandoffOutcome,
    *,
    native_fds: _NativePumpFds | None = None,
    pump_hop_spans: _PumpHopSpans = _EMPTY_PUMP_HOP_SPANS,
) -> None:
    """Restore state and publish failure after a hand-off setup error."""
    with contextlib.ExitStack() as rollback:
        rollback.callback(_emit_rust_pump_handoff_outcome, outcome)
        rollback.callback(_close_rust_pump_state_fds, state)
        rollback.callback(_restore_rust_pump_state, state)
        rollback.callback(_close_native_pump_fds, native_fds)
        _close_pump_hop_spans(
            pump_hop_spans,
            outcome=PumpHopOutcome.FAILED,
            total_bytes=None,
        )


def _release_activated_rust_pump_hold(state: _RustPumpState) -> None:
    """Release the coordinator's hold on an activated but unsubmitted pair.

    The hold precedes the completion callback's ownership, so a shutdown signal
    from a hold observer would otherwise strand the open pair, its blocking
    modes, and the paused reader; rolling back first keeps the signal going.
    """
    try:
        _emit_rust_pump_hold(-1)
    except BaseException:
        _rollback_rust_pump_start(
            state,
            RustPumpHandoffOutcome.SUBMISSION_ABANDONED,
        )
        raise


def _open_rust_pump_hop_spans() -> _PumpHopSpans:
    """Open executor-hop spans only when a tracer is observing this task."""
    if not current_pump_span_tracers():
        return _EMPTY_PUMP_HOP_SPANS
    return _open_pump_hop_spans({
        PUMP_HOP_OPERATION_ATTRIBUTE: "rust_pump",
        PUMP_HOP_BUFFER_SIZE_ATTRIBUTE: NATIVE_PUMP_BUFFER_SIZE,
    })


def _invoke_rust_pump(
    rust_pump_stream: cabc.Callable[[int, int], tuple[int, bool]],
    reader_fd: int,
    writer_fd: int,
) -> tuple[int, bool]:
    """Invoke the pipeline entry point and validate its result shape once."""
    result = rust_pump_stream(reader_fd, writer_fd)
    if not (isinstance(result, tuple) and len(result) == _PIPELINE_PUMP_RESULT_ARITY):
        msg = (
            "the Rust pipeline pump must return a "
            f"(bytes_written, downstream_closed) pair, got {type(result).__name__}"
        )
        raise TypeError(msg)
    bytes_written, downstream_closed = result
    if not isinstance(bytes_written, int) or isinstance(bytes_written, bool):
        msg = (
            "the Rust pipeline pump byte count must be an int, got "
            f"{type(bytes_written).__name__}"
        )
        raise TypeError(msg)
    if not isinstance(downstream_closed, bool):
        msg = (
            "the Rust pipeline pump close verdict must be a bool, got "
            f"{type(downstream_closed).__name__}"
        )
        raise TypeError(msg)
    return bytes_written, downstream_closed


def _submit_rust_pump(
    runtime: _NativePumpRuntime,
    rust_pump_stream: cabc.Callable[[int, int], tuple[int, bool]],
    native_fds: _NativePumpFds,
) -> tuple[cf.Future[tuple[int, bool]], contextvars.Context]:
    """Submit native pumping and retain the callback's trace context."""
    worker_context = contextvars.copy_context()
    completion_context = contextvars.copy_context()

    def submit_worker(reader_fd: int, writer_fd: int) -> tuple[int, bool]:
        """Run the validated pump inside the captured worker context."""
        return worker_context.run(
            _invoke_rust_pump,
            rust_pump_stream,
            reader_fd,
            writer_fd,
        )

    native_pump = runtime.executor.submit(
        submit_worker,
        native_fds.reader_fd,
        native_fds.writer_fd,
    )
    return native_pump, completion_context


def _duplicate_rust_pump_state_fds(
    handoff: _RustPumpHandoff,
) -> tuple[int, int]:
    """Open state descriptors independent from asyncio's transport descriptors."""
    worker_fds = _open_native_pump_worker_fds(
        reader_fd=handoff.reader_fd,
        writer_fd=handoff.writer_fd,
    )
    if worker_fds is None:
        error = OSError("could not create native pump worker descriptors")
        raise _RustPumpStateDuplicationError(error) from error
    return worker_fds.reader_fd, worker_fds.writer_fd


def _engage_rust_pump_blocking_mode(
    reader_fd: int,
    writer_fd: int,
) -> _BlockingModeGuard:
    """Engage blocking mode, rolling back both state duplicates on failure."""
    try:
        return _BlockingModeGuard.engage(reader_fd=reader_fd, writer_fd=writer_fd)
    except (OSError, ValueError) as error:
        _close_rust_reader_fd(reader_fd)
        _close_rust_writer_fd(writer_fd)
        raise _RustPumpBlockingModeError(error) from error
    except BaseException:
        _close_rust_reader_fd(reader_fd)
        _close_rust_writer_fd(writer_fd)
        raise


def _acquire_rust_pump_worker_fds(
    handoff: _RustPumpHandoff,
) -> _NativePumpWorkerFds | None:
    """Open worker descriptors before the hand-off first awaits.

    The hand-off carries descriptor *numbers*. Opening them after the buffered
    drain would let a transport that closed during that await release its
    number, which another concurrent pipeline can then reuse; the worker would
    attach to the wrong pipe. Opening here runs before the first suspension, so
    the numbers still name the pipe the hand-off was authorized to borrow.

    Returns
    -------
    _NativePumpWorkerFds or None
        The owned worker pair, or ``None`` when the descriptors cannot be
        opened and the hop must fall back to the Python pump.
    """
    try:
        reader_fd, writer_fd = _duplicate_rust_pump_state_fds(handoff)
    except _RustPumpStateDuplicationError:
        return None
    return _NativePumpWorkerFds(reader_fd=reader_fd, writer_fd=writer_fd)


def _activate_rust_pump_state_or_release(
    worker_fds: _NativePumpWorkerFds,
    reader_pause: _ReaderPause,
    handoff: _RustPumpHandoff,
) -> _RustPumpState | None:
    """Activate the pair, or release it and return ``None`` on a decline.

    Activation closes the pair when it refuses, so only the reader and the hold
    remain. A refusal is the one error answered with the Python pump; anything
    else is re-raised after the same release, because a shutdown signal must
    not be reported as a routing decision.

    Returns
    -------
    _RustPumpState or None
        The completion-owned state, or ``None`` when the hop must fall back.
    """
    try:
        return _activate_rust_pump_state(worker_fds, reader_pause, handoff)
    except BaseException as error:
        _resume_reader_transport(reader_pause.resume)
        if not isinstance(error, _RustPumpBlockingModeError):
            _emit_rust_pump_hold(-1)
            raise
        _release_declined_hold()
        return None


def _activate_rust_pump_state(
    worker_fds: _NativePumpWorkerFds,
    reader_pause: _ReaderPause,
    handoff: _RustPumpHandoff,
) -> _RustPumpState:
    """Engage blocking mode on acquired descriptors and build completion state.

    Blocking activation stays after the buffered drain because ``os.dup``
    shares the transport's status flags on non-Linux platforms, so an early
    switch would block asyncio's own descriptor during the drain.
    ``_engage_rust_pump_blocking_mode`` closes both descriptors when it fails.

    Returns
    -------
    _RustPumpState
        Completion-owned state carrying the blocking-mode guard and callbacks.
    """
    blocking_mode_guard = _engage_rust_pump_blocking_mode(
        worker_fds.reader_fd,
        worker_fds.writer_fd,
    )
    try:
        return _RustPumpState(
            reader_fd=worker_fds.reader_fd,
            writer_fd=worker_fds.writer_fd,
            blocking_mode_guard=blocking_mode_guard,
            resume_reader=reader_pause.resume,
            release_reader=reader_pause.release,
            cleanup_grace_s=handoff.cleanup_grace_s,
        )
    except BaseException:
        # No completion callback exists yet, so the guard's modes and the pair
        # are released here before the caller sees the construction failure.
        blocking_mode_guard.restore()
        _close_unactivated_rust_pump_fds(worker_fds)
        raise


def _start_rust_pump_with_cleanup(
    state: _RustPumpState,
    *,
    runtime: _NativePumpRuntime = _DEFAULT_NATIVE_PUMP_RUNTIME,
) -> tuple[cf.Future[tuple[int, bool]], asyncio.Future[None]]:
    """Start the native pump and register its completion-owned cleanup."""
    # Resolve the entry point before duplicating anything: a wheel that
    # predates it, or one that cannot be imported at all, must fail with no
    # descriptor to leak. The loop comes after, so an import failure is
    # reported as an import failure rather than as a missing event loop.
    try:
        from cuprum._pipeline_pump_entry import load_pipeline_pump

        rust_pump_stream = load_pipeline_pump()
    except BaseException:
        _rollback_rust_pump_start(
            state,
            RustPumpHandoffOutcome.NATIVE_LOAD_FAILED,
        )
        raise
    loop = asyncio.get_running_loop()
    cleanup_complete = typ.cast("asyncio.Future[None]", loop.create_future())
    try:
        native_fds = _duplicate_native_pump_fds(state)
    except BaseException as error:
        _log_native_pump_handoff_failed(_LOGGER, "duplicate_writer", error)
        _rollback_rust_pump_start(
            state,
            RustPumpHandoffOutcome.DUPLICATE_WRITER_FAILED,
        )
        raise
    pump_hop_spans = _EMPTY_PUMP_HOP_SPANS
    try:
        pump_hop_spans = _open_rust_pump_hop_spans()
        native_pump, completion_context = _submit_rust_pump(
            runtime,
            rust_pump_stream,
            native_fds,
        )
    except BaseException as error:
        _log_native_pump_handoff_failed(_LOGGER, "executor_submission", error)
        _rollback_rust_pump_start(
            state,
            RustPumpHandoffOutcome.EXECUTOR_SUBMISSION_REJECTED,
            native_fds=native_fds,
            pump_hop_spans=pump_hop_spans,
        )
        raise
    runtime.retained_futures.add(native_pump)
    cleanup = _RustPumpCompletion(
        cleanup_complete=cleanup_complete,
        native_fds=native_fds,
        state=state,
        runtime=runtime,
        completion_context=completion_context,
        pump_hop_spans=pump_hop_spans,
    )
    native_pump.add_done_callback(
        functools.partial(_complete_rust_pump, cleanup=cleanup)
    )
    _emit_rust_pump_handoff_outcome(RustPumpHandoffOutcome.SUBMITTED)
    return native_pump, cleanup_complete


async def _run_rust_pump_with_blocking_fds(
    *,
    state: _RustPumpState,
    runtime: _NativePumpRuntime = _DEFAULT_NATIVE_PUMP_RUNTIME,
) -> bool:
    """Run the native pump while its executor future owns cleanup.

    Returns
    -------
    bool
        Whether the worker stopped on a downstream close. ``False`` means the
        transfer reached end of input, which needs no post-close window: the
        reader is already exhausted and releasing it would be a no-op with a
        misleading record.

    Raises
    ------
    asyncio.CancelledError
        When the caller cancels the wait; the worker's cleanup is still awaited
        before the cancellation propagates.
    """
    native_pump, cleanup_complete = _start_rust_pump_with_cleanup(
        state,
        runtime=runtime,
    )
    awaited_native_pump = asyncio.wrap_future(native_pump)
    awaited_native_pump.add_done_callback(_consume_native_pump_result)
    try:
        await asyncio.shield(awaited_native_pump)
    except asyncio.CancelledError:
        state.was_cancelled = True
        await _await_native_pump_cleanup(
            cleanup_complete,
            monotonic_clock=state.monotonic_clock,
            cleanup_grace_s=state.cleanup_grace_s,
            state=state,
        )
        raise
    except BaseException:
        await asyncio.shield(cleanup_complete)
        raise
    await asyncio.shield(cleanup_complete)
    return state.downstream_closed
