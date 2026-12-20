"""Pipeline stream pumping, capture collection, and backend dispatch.

This module handles data movement after ``cuprum._pipeline_spawn`` has
spawned each subprocess with the canonical stdio handles from
``cuprum._pipeline_stage_streams``. It creates the tasks that capture final
stdout and per-stage stderr, pumps stdout from one stage into the next stage's
stdin, and chooses between the Python and Rust stream backends for that pump.

The module intentionally consumes the canonical stage stream policy instead of
recomputing it. That keeps spawning code responsible for process ownership,
``_pipeline_stage_streams`` responsible for stdio shape, and this module
responsible for moving and collecting bytes once those streams exist.

For the native backend this module is the hand-off coordinator: it pauses the
reader, acquires the worker descriptor pair synchronously before the first
await, drains the buffered prefix, and submits the worker. The two failure
paths differ. A failed acquisition resumes the reader and falls back to the
Python pump with the buffered prefix intact; a drain failure or cancellation
closes the unactivated pair, resumes the reader, and re-raises the original
error — unless a pump observer raises a shutdown signal while that outcome is
emitted, which takes precedence because shutdown signals must still travel.
"""

from __future__ import annotations

import enum
import functools
import logging
import os
import typing as typ

from cuprum import _pipeline_stream_cleanup_observation as _pump_obs
from cuprum._backend import StreamBackend, get_stream_backend
from cuprum._pipeline_dispatch_hooks import (
    _permit_test_owned_descriptor_handoff as _permit_test_owned_descriptor_handoff,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchPlan,
    _resolve_dispatch_backend,
    _with_pipeline_backend,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_native_pump_types import (
    _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
    _RustPumpHandoff,
)
from cuprum._pipeline_pipe_tasks import (
    _create_pipe_tasks as _create_pipe_tasks_with_context,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum._pipeline_stream_fds import (
    _pause_reader_transport,
    _resume_reader_transport,
    _suppressed_teardown_failure,
)
from cuprum._pipeline_stream_native_cleanup import (
    _acquire_rust_pump_worker_fds,
    _activate_rust_pump_state_or_release,
    _release_activated_rust_pump_hold,
    _run_rust_pump_with_blocking_fds,
)
from cuprum._pipeline_stream_native_drain import (
    _drain_before_rust_pump_submission,
    _release_unactivated_pair,
)
from cuprum._pipeline_stream_native_drain import (
    _drain_reader_buffer as _drain_reader_buffer,
)
from cuprum._pipeline_stream_native_drain import (
    _settle_paused_reader_callbacks as _settle_paused_reader_callbacks,
)
from cuprum._streams import _close_stream_writer
from cuprum._streams_pump import _current_read_size, _settle_native_hop
from cuprum.pump_events import RustPumpDeclineReason, RustPumpHandoffOutcome
from cuprum.pump_observation import _emit_rust_pump_handoff_outcome

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation


_LOGGER = logging.getLogger(__name__)


def _log_rust_pump_declined(reason: RustPumpDeclineReason) -> None:
    """Record the reason an inter-stage hop falls back to Python pumping."""
    _pump_obs._log_native_pump_declined(_LOGGER, reason)


def _native_pump_supported_on_platform() -> bool:
    """Return whether the native Rust pump is safe for this platform.

    Windows ``ProactorEventLoop`` subprocess pipes use overlapped handles, but
    the Rust extension's ``SynchronousBorrowedStream`` contract permits only
    synchronous ``std::fs::File`` I/O. Do not give native pumping those
    handles until it implements true overlapped I/O.

    Returns
    -------
    bool
        Whether this operating system can use synchronous native pipe I/O.
    """
    return os.name != "nt"


async def _run_rust_pump(
    *,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    handoff: _RustPumpHandoff,
    dispatch: _PumpStreamDispatchPlan,
) -> _RustHopResult:
    """Run the Rust pump while the executor future owns native cleanup."""
    try:
        handled = await _pump_over_raw_fds(
            reader=reader,
            writer=writer,
            handoff=handoff,
            dispatch=dispatch,
        )
    except BaseException:
        # A fatal hand-off failure has no fallback to carry the hop, so the
        # writer transport is the only thing left to release. Left open, the
        # downstream stage waits for an EOF that never arrives and the
        # pipeline reports its deadline instead of the real error; closing it
        # lets that stage exit and the failure surface promptly. Declines
        # return normally above and keep the writer, because the Python pump
        # still has to write through it.
        with _suppressed_teardown_failure(_LOGGER, "writer_close", OSError):
            await _close_stream_writer(writer)
        raise
    if handled is _RustHopResult.DECLINED:
        return _RustHopResult.DECLINED
    # Rust closed only its duplicate, so the transport descriptor is still
    # valid: close it through asyncio to signal EOF downstream.
    with _suppressed_teardown_failure(_LOGGER, "writer_close", OSError):
        await _close_stream_writer(writer)
    return handled


async def _pump_over_raw_fds(
    *,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    handoff: _RustPumpHandoff,
    dispatch: _PumpStreamDispatchPlan,
) -> _RustHopResult:
    """Transfer a hop after acquiring the reader and descriptor hand-off."""
    # Resolve before pausing or acquiring anything, so a deferred loader
    # failure cannot strand descriptors, changed modes, or a paused reader.
    pipeline_backend = _resolve_dispatch_backend(dispatch)
    reader_pause = _pause_reader_transport(reader)
    reader_pause = _permit_test_owned_descriptor_handoff(
        reader_pause,
        permit_closing_reader=dispatch.dependencies.permit_closing_reader,
    )
    if not reader_pause.may_hand_off:
        _log_rust_pump_declined(
            reader_pause.decline_reason or RustPumpDeclineReason.READER_PAUSE_FAILED,
        )
        return _RustHopResult.DECLINED
    # Acquire the worker descriptors before the first await. The hand-off
    # carries descriptor numbers, so opening them after the buffered drain
    # would let a transport that closed during that await release its number
    # for another pipeline to reuse, attaching the worker to the wrong pipe.
    worker_fds = _acquire_rust_pump_worker_fds(handoff)
    if worker_fds is None:
        # Duplication is best-effort, and declining is the only safe response.
        # Nothing was transferred and no state outlived the attempt, so the
        # Python pump carries the hop exactly as it does when blocking mode is
        # unavailable.
        _resume_reader_transport(reader_pause.resume)
        failure = OSError("could not create native pump worker descriptors")
        _pump_obs._log_native_pump_handoff_failed(
            _LOGGER,
            "duplicate_writer",
            failure,
        )
        _log_rust_pump_declined(RustPumpDeclineReason.DUPLICATE_FDS_UNAVAILABLE)
        _emit_rust_pump_handoff_outcome(RustPumpHandoffOutcome.DUPLICATE_WRITER_FAILED)
        return _RustHopResult.DECLINED
        # The pair is held across the drain, and released on every failing path.
    prefix_closed = await _drain_before_rust_pump_submission(
        worker_fds,
        reader_pause,
        lambda: _drain_reader_buffer(reader, writer),
    )
    if prefix_closed is True:
        # The close is already known, so submitting a worker would only make
        # it block on a read nothing will satisfy. Release the pair we just
        # acquired and let the dispatcher run the bounded settle instead.
        _release_unactivated_pair(
            worker_fds,
            reader_pause,
            RustPumpHandoffOutcome.PREFIX_DOWNSTREAM_CLOSED,
        )
        return _RustHopResult.DOWNSTREAM_CLOSED
    # These duplicates outlive the caller-facing task: only the completion
    # callback may restore their blocking mode, after native I/O stops.
    state = _activate_rust_pump_state_or_release(worker_fds, reader_pause, handoff)
    if state is None:
        _log_rust_pump_declined(RustPumpDeclineReason.BLOCKING_MODE_UNAVAILABLE)
        _emit_rust_pump_handoff_outcome(RustPumpHandoffOutcome.BLOCKING_SETUP_FAILED)
        return _RustHopResult.DECLINED

    # Activation owns the pair now; the release rolls it back if interrupted.
    _release_activated_rust_pump_hold(state)
    closed = await _run_rust_pump_with_blocking_fds(
        state=state,
        pipeline_backend=pipeline_backend,
    )
    if closed:
        return _RustHopResult.DOWNSTREAM_CLOSED
    return _RustHopResult.TRANSFERRED


async def _run_python_pump(
    reader: asyncio.StreamReader | None,
    writer: asyncio.StreamWriter | None,
    *,
    read_size: int,
    python_pump: cabc.Callable[..., cabc.Awaitable[None]],
) -> None:
    """Run the configured Python pump implementation."""
    await python_pump(reader, writer, read_size=read_size)


class _RustHopResult(enum.StrEnum):
    """What a Rust pump attempt did to the hop.

    A closed set rather than a pair of booleans: "handled" and "ended on a
    downstream close" are not independent, because a declined hop was never
    the worker's to settle. Encoding them separately would let a caller reach
    a state that cannot occur.
    """

    DECLINED = "declined"
    TRANSFERRED = "transferred"
    DOWNSTREAM_CLOSED = "downstream_closed"


def _pipeline_backend_can_pump(pipeline_backend: PipelinePumpBackend) -> bool:
    """Report a declined pipeline backend and return whether it can pump."""
    if pipeline_backend.availability is PipelinePumpAvailability.LOAD_FAILED:
        _pump_obs._log_native_pump_handoff_failed(
            _LOGGER,
            "native_load",
            pipeline_backend.load_error or ImportError("native load failed"),
        )
        _log_rust_pump_declined(RustPumpDeclineReason.NATIVE_LOAD_FAILED)
        _emit_rust_pump_handoff_outcome(RustPumpHandoffOutcome.NATIVE_LOAD_FAILED)
        return False
    if pipeline_backend.availability is not PipelinePumpAvailability.AVAILABLE:
        _log_rust_pump_declined(RustPumpDeclineReason.PIPELINE_PUMP_UNAVAILABLE)
        return False
    return True


async def _try_rust_pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    *,
    dispatch: _PumpStreamDispatchPlan,
) -> _RustHopResult:
    """Attempt to route the pipe hop through the Rust pump."""
    if not _native_pump_supported_on_platform():
        _log_rust_pump_declined(RustPumpDeclineReason.PLATFORM_UNSUPPORTED)
        return _RustHopResult.DECLINED

    dependencies = dispatch.dependencies
    if dependencies.on_rust_fd_path_attempt is not None:
        dependencies.on_rust_fd_path_attempt()

    if dependencies.force_fd_extraction_failure:
        return _RustHopResult.DECLINED

    extractor = dependencies.raw_fd_extractor
    reader_fd = extractor(reader)
    writer_fd = extractor(writer)

    if reader_fd is None or writer_fd is None:
        _log_rust_pump_declined(RustPumpDeclineReason.RAW_FD_UNAVAILABLE)
        return _RustHopResult.DECLINED

    # Probe after extraction, so a hop that has no descriptors reports that
    # rather than the capability, and before pausing or duplicating anything,
    # so an older wheel's draining pump never takes ownership of this hop.
    # Resolution stays here so Python-selected dispatch never loads the native
    # extension.
    pipeline_backend = _resolve_dispatch_backend(dispatch)
    if not _pipeline_backend_can_pump(pipeline_backend):
        return _RustHopResult.DECLINED

    return await _run_rust_pump(
        reader=reader,
        writer=writer,
        handoff=_RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=dispatch.cleanup_grace_s,
        ),
        dispatch=_with_pipeline_backend(dispatch, pipeline_backend),
    )


async def _pump_stream_dispatch(
    reader: asyncio.StreamReader | None,
    writer: asyncio.StreamWriter | None,
    *,
    dispatch: _PumpStreamDispatchPlan,
) -> None:
    """Route inter-stage pump to the Rust or Python implementation."""
    active_read_size = (
        _current_read_size() if dispatch.read_size is None else dispatch.read_size
    )
    if reader is None:
        await _run_python_pump(
            reader,
            writer,
            read_size=active_read_size,
            python_pump=dispatch.dependencies.python_pump,
        )
        return

    backend = get_stream_backend()
    hop_result = (
        await _try_rust_pump(reader, writer, dispatch=dispatch)
        if backend is StreamBackend.RUST
        else _RustHopResult.DECLINED
    )
    if hop_result is not _RustHopResult.DECLINED:
        # The native worker has settled, so its reader duplicates are gone and
        # only this transport's descriptor is left. A clean transfer already
        # reached end of input, so there is nothing to drain and no reader to
        # release: skipping the window keeps the reported outcome truthful
        # rather than calling an ordinary EOF a downstream close. A hop the
        # worker stopped short of spends the window and then closes the
        # reader, so a still-writing producer meets a broken pipe exactly as
        # it does after a Python hop.
        if hop_result is _RustHopResult.DOWNSTREAM_CLOSED:
            await _settle_native_hop(reader, read_size=active_read_size)
        return

    await _run_python_pump(
        reader,
        writer,
        read_size=active_read_size,
        python_pump=dispatch.dependencies.python_pump,
    )


def _create_pipe_tasks(
    processes: list[asyncio.subprocess.Process],
    observations: tuple[_StageObservation, ...] = (),
    native_pump_cleanup_grace: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
    *,
    dispatch: _PumpStreamDispatchPlan | None = None,
) -> list[asyncio.Task[None]]:
    """Create streaming tasks between adjacent pipeline stages."""
    plan = (
        make_pump_dispatch_plan(
            cleanup_grace_s=native_pump_cleanup_grace,
            read_size=_current_read_size(),
        )
        if dispatch is None
        else _with_active_read_size(dispatch)
    )
    return _create_pipe_tasks_with_context(
        processes,
        observations,
        functools.partial(_pump_stream_dispatch, dispatch=plan),
    )


def _with_active_read_size(
    dispatch: _PumpStreamDispatchPlan,
) -> _PumpStreamDispatchPlan:
    """Fill an unspecified read size from the task-local active size."""
    if dispatch.read_size is not None:
        return dispatch
    return _PumpStreamDispatchPlan(
        pipeline_backend=dispatch.pipeline_backend,
        dependencies=dispatch.dependencies,
        cleanup_grace_s=dispatch.cleanup_grace_s,
        read_size=_current_read_size(),
    )
