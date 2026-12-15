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

import asyncio
import dataclasses as dc
import enum
import functools
import logging
import os
import typing as typ

from cuprum import _pipeline_stream_cleanup_observation as _pump_obs
from cuprum._backend import StreamBackend, get_stream_backend
from cuprum._pipeline_native_pump_types import (
    _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
    _RustPumpHandoff,
)
from cuprum._pipeline_pipe_tasks import (
    _create_pipe_tasks as _create_pipe_tasks_with_context,
)
from cuprum._pipeline_stream_fds import (
    _extract_stream_fd,
    _pause_reader_transport,
    _ReaderPause,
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
from cuprum._streams import _close_stream_writer, _pump_stream
from cuprum._streams_pump import _current_read_size, _settle_native_hop
from cuprum.pump_events import RustPumpDeclineReason, RustPumpHandoffOutcome
from cuprum.pump_observation import _emit_rust_pump_handoff_outcome

if typ.TYPE_CHECKING:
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


def _pipeline_pump_available() -> bool:
    """Return whether the installed extension can pump a pipeline hop.

    A wheel that predates the pipeline entry point can only drain the source to
    end of input, which is the wrong contract for a hop that must release a
    still-writing producer. Treating that as an unavailable capability keeps
    the decision a routing one, evaluated per hop, instead of a process-wide
    verdict on an otherwise working extension.

    Returns
    -------
    bool
        Whether the pipeline entry point is callable in this installation.
    """
    override = _PUMP_STREAM_DISPATCH_TEST_HOOKS.pipeline_pump_available
    if override is not None:
        return override
    try:
        from cuprum._streams_rs import has_pipeline_pump
    except ImportError:
        return False
    return has_pipeline_pump()


@dc.dataclass(slots=True)
class _PumpStreamDispatchTestHooks:
    """Test-only overrides for stream dispatch."""

    force_fd_extraction_failure: bool = False
    on_rust_fd_path_attempt: cabc.Callable[[], None] | None = None
    raw_fd_extractor: (
        cabc.Callable[[asyncio.StreamReader | asyncio.StreamWriter | None], int | None]
        | None
    ) = None
    python_pump: (
        cabc.Callable[
            [asyncio.StreamReader | None, asyncio.StreamWriter | None],
            cabc.Awaitable[None],
        ]
        | None
    ) = None
    # ``None`` means probe the installed wheel. Tests that drive the native
    # seams set it explicitly, because they patch the submission rather than
    # building a wheel with the pipeline entry point.
    pipeline_pump_available: bool | None = None


_PUMP_STREAM_DISPATCH_TEST_HOOKS = _PumpStreamDispatchTestHooks()


def configure_pump_stream_dispatch_for_testing(
    *,
    force_fd_extraction_failure: bool = False,
    on_rust_fd_path_attempt: cabc.Callable[[], None] | None = None,
    raw_fd_extractor: (
        cabc.Callable[[asyncio.StreamReader | asyncio.StreamWriter | None], int | None]
        | None
    ) = None,
    python_pump: (
        cabc.Callable[
            [asyncio.StreamReader | None, asyncio.StreamWriter | None],
            cabc.Awaitable[None],
        ]
        | None
    ) = None,
) -> None:
    """Configure explicit test hooks for ``_pump_stream_dispatch``."""
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.force_fd_extraction_failure = (
        force_fd_extraction_failure
    )
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.on_rust_fd_path_attempt = on_rust_fd_path_attempt
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.raw_fd_extractor = raw_fd_extractor
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.python_pump = python_pump


def set_pipeline_pump_available_for_testing(*, available: bool | None) -> None:
    """Force the pipeline-capability probe for tests that patch the seams.

    Such a test never builds a wheel with the new entry point, so the real
    probe would decline before the seam it means to exercise. ``None``
    restores probing the installed extension.

    Parameters
    ----------
    available : bool | None
        The forced answer, or ``None`` to probe for real.
    """
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.pipeline_pump_available = available


def reset_pump_stream_dispatch_for_testing() -> None:
    """Reset ``_pump_stream_dispatch`` test hooks to defaults."""
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.force_fd_extraction_failure = False
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.on_rust_fd_path_attempt = None
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.raw_fd_extractor = None
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.python_pump = None
    _PUMP_STREAM_DISPATCH_TEST_HOOKS.pipeline_pump_available = None


async def _run_rust_pump(
    *,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    handoff: _RustPumpHandoff,
) -> _RustHopResult:
    """Run the Rust pump while the executor future owns native cleanup."""
    try:
        handled = await _pump_over_raw_fds(
            reader=reader,
            writer=writer,
            handoff=handoff,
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


def _permit_test_owned_descriptor_handoff(reader_pause: _ReaderPause) -> _ReaderPause:
    """Overrule a closing-reader decline when the test seam supplies descriptors.

    The dispatch seam lends descriptors it owns, so a reader whose transport is
    already closing no longer invalidates this hand-off. A real hand-off derives
    the worker descriptor from the transport's descriptor and keeps the decline.

    Returns
    -------
    _ReaderPause
        A permitted verdict for a closing reader under the seam, or
        ``reader_pause`` unchanged.
    """
    if (
        reader_pause.closing_transport
        and _PUMP_STREAM_DISPATCH_TEST_HOOKS.raw_fd_extractor is not None
    ):
        # Nothing was paused, so the permitted verdict carries no resume.
        return _ReaderPause()
    return reader_pause


async def _pump_over_raw_fds(
    *,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    handoff: _RustPumpHandoff,
) -> _RustHopResult:
    """Transfer a hop after acquiring the reader and descriptor hand-off."""
    reader_pause = _pause_reader_transport(reader)
    reader_pause = _permit_test_owned_descriptor_handoff(reader_pause)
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
    if prefix_closed:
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
    closed = await _run_rust_pump_with_blocking_fds(state=state)
    if closed:
        return _RustHopResult.DOWNSTREAM_CLOSED
    return _RustHopResult.TRANSFERRED


async def _settle_paused_reader_callbacks() -> None:
    """Let callbacks queued before a transport pause finish filling its buffer."""
    loop = asyncio.get_running_loop()
    settled = loop.create_future()
    loop.call_soon(settled.set_result, None)
    await settled


async def _drain_reader_buffer(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
) -> bool:
    """Deliver asyncio-buffered bytes before handing its descriptor to Rust.

    Returns
    -------
    bool
        Whether the write found the downstream already gone. A pipeline hop
        must not submit a worker then: the worker's next read is the
        unbounded one this whole path exists to avoid, so the close has to be
        settled from here instead.
    """
    await _settle_paused_reader_callbacks()
    # The raw descriptor cannot replay bytes the StreamReader already owns.
    # ``getattr`` leaves the native path available on compatible reader types
    # without this CPython implementation detail.
    buffered: bytearray | None = getattr(reader, "_buffer", None)
    if not buffered:
        return False
    downstream_closed = False
    try:
        if writer is not None:
            writer.write(bytes(buffered))
            await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The close is reported, not swallowed: on the pipeline contract the
        # worker would otherwise block on a read nothing will ever satisfy.
        downstream_closed = True
    finally:
        buffered.clear()
    return downstream_closed


async def _run_python_pump(
    reader: asyncio.StreamReader | None,
    writer: asyncio.StreamWriter | None,
    *,
    read_size: int,
) -> None:
    """Run the configured Python pump implementation."""
    python_pump = _PUMP_STREAM_DISPATCH_TEST_HOOKS.python_pump
    if python_pump is not None:
        await python_pump(reader, writer)
        return
    await _pump_stream(reader, writer, read_size=read_size)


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


async def _try_rust_pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter | None,
    *,
    cleanup_grace_s: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
) -> _RustHopResult:
    """Attempt to route the pipe hop through the Rust pump."""
    if not _native_pump_supported_on_platform():
        _log_rust_pump_declined(RustPumpDeclineReason.PLATFORM_UNSUPPORTED)
        return _RustHopResult.DECLINED

    rust_fd_attempt_hook = _PUMP_STREAM_DISPATCH_TEST_HOOKS.on_rust_fd_path_attempt
    if rust_fd_attempt_hook is not None:
        rust_fd_attempt_hook()

    if _PUMP_STREAM_DISPATCH_TEST_HOOKS.force_fd_extraction_failure:
        return _RustHopResult.DECLINED

    # Probe before pausing the reader or acquiring any descriptor. An older
    # wheel exposes only the draining standalone pump, and using it here would
    # keep a still-writing producer alive: exactly the hang this hop must
    # avoid. Falling back to the Python pump costs the fast path for that hop
    # and nothing else.
    if not _pipeline_pump_available():
        _log_rust_pump_declined(RustPumpDeclineReason.PIPELINE_PUMP_UNAVAILABLE)
        return _RustHopResult.DECLINED

    extract_raw_fd = _PUMP_STREAM_DISPATCH_TEST_HOOKS.raw_fd_extractor
    extractor = _extract_stream_fd if extract_raw_fd is None else extract_raw_fd
    reader_fd = extractor(reader)
    writer_fd = extractor(writer)

    if reader_fd is None or writer_fd is None:
        _log_rust_pump_declined(RustPumpDeclineReason.RAW_FD_UNAVAILABLE)
        return _RustHopResult.DECLINED

    return await _run_rust_pump(
        reader=reader,
        writer=writer,
        handoff=_RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=cleanup_grace_s,
        ),
    )


async def _pump_stream_dispatch(
    reader: asyncio.StreamReader | None,
    writer: asyncio.StreamWriter | None,
    *,
    cleanup_grace_s: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
    read_size: int | None = None,
) -> None:
    """Route inter-stage pump to the Rust or Python implementation."""
    active_read_size = _current_read_size() if read_size is None else read_size
    if reader is None:
        await _run_python_pump(reader, writer, read_size=active_read_size)
        return

    backend = get_stream_backend()
    hop_result = (
        await _try_rust_pump(reader, writer, cleanup_grace_s=cleanup_grace_s)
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

    await _run_python_pump(reader, writer, read_size=active_read_size)


def _create_pipe_tasks(
    processes: list[asyncio.subprocess.Process],
    observations: tuple[_StageObservation, ...] = (),
    native_pump_cleanup_grace: float = _DEFAULT_NATIVE_PUMP_CLEANUP_GRACE,
) -> list[asyncio.Task[None]]:
    """Create streaming tasks between adjacent pipeline stages."""
    return _create_pipe_tasks_with_context(
        processes,
        observations,
        functools.partial(
            _pump_stream_dispatch,
            cleanup_grace_s=native_pump_cleanup_grace,
            read_size=_current_read_size(),
        ),
    )
