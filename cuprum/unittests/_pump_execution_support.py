"""Runners that drive native pump execution and mid-transfer cancellation."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import os
import threading
import time
import typing as typ

from cuprum import (
    _pipeline_stream_fds,
    _pipeline_stream_native_cleanup,
    _pipeline_streams,
)
from cuprum.unittests._pump_backend_test_helpers import fake_pump_backend
from cuprum.unittests._pump_blocking_mode_test_helpers import NoopGuard, RecordingGuard
from cuprum.unittests._pump_fd_test_support import duplicate_state_fds, owned_fds

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_pump_entry import PipelinePumpBackend

_CANCELLED_HOP_MESSAGE = "the cancelled hop must report the cancellation to its caller"


@dc.dataclass(slots=True)
class PumpTransfer:
    """Synchronization state for a cancellation transfer."""

    events: list[str]
    started: threading.Event
    release: threading.Event


def _build_rust_pump_state(
    reader_fd: int,
    writer_fd: int,
    guard: _pipeline_stream_fds._BlockingModeGuard,
) -> _pipeline_stream_native_cleanup._RustPumpState:
    """Build completion-owned state from duplicates of fixture descriptors."""
    state_reader_fd, state_writer_fd = duplicate_state_fds(reader_fd, writer_fd)
    try:
        return _pipeline_stream_native_cleanup._RustPumpState(
            reader_fd=state_reader_fd,
            writer_fd=state_writer_fd,
            blocking_mode_guard=guard,
            resume_reader=None,
        )
    except BaseException:
        os.close(state_reader_fd)
        os.close(state_writer_fd)
        raise


async def _settle_pump_task(
    task: asyncio.Task[bool],
    release: threading.Event,
) -> None:
    """Release the worker and settle its task before fixture descriptors close."""
    release.set()
    if not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    elif not task.cancelled():
        task.exception()


async def _cancel_started_pump(
    task: asyncio.Task[bool],
    *,
    started: bool,
    release: threading.Event,
    settle_delay_s: float,
) -> None:
    """Cancel a started fake pump and verify it reports cancellation."""
    try:
        assert started, "pump did not start within 5s before cancellation"
        task.cancel()
        await asyncio.sleep(settle_delay_s)
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            return
        raise AssertionError(_CANCELLED_HOP_MESSAGE)
    finally:
        await _settle_pump_task(task, release)


async def run_fake_pump(
    pump: cabc.Callable[[int, int], int],
    *,
    events: list[str],
) -> None:
    """Run a fake Rust pump over descriptors owned by this helper."""
    with owned_fds() as (reader_fd, writer_fd):
        state = _build_rust_pump_state(
            reader_fd,
            writer_fd,
            typ.cast("_pipeline_stream_fds._BlockingModeGuard", RecordingGuard(events)),
        )
        await _pipeline_streams._run_rust_pump_with_blocking_fds(
            state=state,
            pipeline_backend=fake_pump_backend(pump),
        )


async def cancel_fake_pump(
    transfer: PumpTransfer,
    pump: cabc.Callable[[int, int], int],
) -> None:
    """Cancel a live fake worker, then release it for callback cleanup."""
    with owned_fds() as (reader_fd, writer_fd):
        state = _build_rust_pump_state(
            reader_fd,
            writer_fd,
            typ.cast(
                "_pipeline_stream_fds._BlockingModeGuard",
                RecordingGuard(transfer.events),
            ),
        )
        task = asyncio.create_task(
            _pipeline_streams._run_rust_pump_with_blocking_fds(
                state=state,
                pipeline_backend=fake_pump_backend(pump),
            ),
        )
        started = await asyncio.to_thread(transfer.started.wait, 5.0)
        await _cancel_started_pump(
            task,
            started=started,
            release=transfer.release,
            settle_delay_s=0.0,
        )


async def cancel_mid_transfer(
    worker_started: threading.Event,
    release: threading.Event,
    *,
    pipeline_backend: PipelinePumpBackend,
) -> None:
    """Start the pump, cancel it mid-transfer, then release the worker."""
    with owned_fds() as (reader_fd, writer_fd):
        state = _build_rust_pump_state(
            reader_fd,
            writer_fd,
            typ.cast("_pipeline_stream_fds._BlockingModeGuard", NoopGuard()),
        )
        task = asyncio.create_task(
            _pipeline_streams._run_rust_pump_with_blocking_fds(
                state=state,
                pipeline_backend=pipeline_backend,
            ),
        )
        # `Event.wait` reports timeout by returning False rather than raising,
        # so a discarded result would let the cancellation land before the
        # worker ever started — passing without exercising mid-transfer
        # cancellation at all.
        started = await asyncio.to_thread(worker_started.wait, 5.0)
        await _cancel_started_pump(
            task,
            started=started,
            release=release,
            settle_delay_s=0.05,
        )


def run_failing_pump_on_a_cancelled_hop() -> None:
    """Cancel a hop whose Rust worker then fails, so the failure is recovered."""
    release = threading.Event()
    worker_started = threading.Event()

    def failing_pump(reader_fd: int, writer_fd: int) -> int:
        """Fail after the cancellation has been delivered."""
        del reader_fd
        try:
            worker_started.set()
            deadline = time.monotonic() + 5.0
            if not release.wait(timeout=max(0.0, deadline - time.monotonic())):
                msg = "cancelled native worker was not released before its deadline"
                raise TimeoutError(msg)
            msg = "the pump failed while the hop was being cancelled"
            raise OSError(msg)
        finally:
            os.close(writer_fd)

    asyncio.run(
        cancel_mid_transfer(
            worker_started,
            release,
            pipeline_backend=fake_pump_backend(failing_pump),
        )
    )
