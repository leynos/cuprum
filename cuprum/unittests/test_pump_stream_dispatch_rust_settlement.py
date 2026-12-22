"""Regression tests for native-pump executor settlement cleanup."""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import dataclasses
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import (
    _pipeline_native_pump_runtime,
    _pipeline_stream_fds,
    _pipeline_stream_native_completion,
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum.unittests._pipeline_pump_test_doubles import pipeline_pump_backend
from cuprum.unittests._pump_stream_dispatch_support import (
    SETTLED_READER,
    _nonblocking_pipe_pair,
    _run_with_inline_executor_returning,
    clear_backend_caches,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


class _HeldNativePump:
    """Executor double that keeps submitted native work pending."""

    def __init__(self) -> None:
        """Create a pending future controlled by the test."""
        self.future: cf.Future[tuple[int, bool]] = cf.Future()
        self.submitted = asyncio.Event()
        self.received_fds: list[int] = []

    def retain_writer(self, reader_fd: int, writer_fd: int) -> int:
        """Record the native duplicate without closing it."""
        del reader_fd
        self.received_fds.append(writer_fd)
        return 0

    def close_received_writer(self) -> None:
        """Model Rust consuming its duplicate before worker completion."""
        os.close(self.received_fds[0])

    def submit(
        self,
        function: object,
        *args: object,
    ) -> cf.Future[tuple[int, bool]]:
        """Start native work and defer publication of its completion."""
        typ.cast("cabc.Callable[..., object]", function)(*args)
        self.submitted.set()
        return self.future


class _CleanupOrder:
    """Record reader cleanup performed at native-worker settlement."""

    def __init__(self) -> None:
        """Capture the unpatched restoration function and event log."""
        self.finished = asyncio.Event()
        self.order: list[str] = []
        self._restore = _pipeline_stream_fds._restore_stream_fd_blocking

    def pause(self, reader: asyncio.StreamReader) -> _pipeline_stream_fds._ReaderPause:
        """Record pausing and return a completion-owned resume callback."""
        del reader
        self.order.append("pause")
        return _pipeline_stream_fds._ReaderPause(
            resume=self.resume,
        )

    def resume(self) -> None:
        """Record reader resumption after descriptor restoration."""
        self.order.append("resume")
        self.finished.set()

    async def drain(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Record draining before yielding to executor submission."""
        del reader, writer
        self.order.append("drain")
        await asyncio.sleep(0)

    def restore(
        self,
        *,
        reader_fd: int,
        writer_fd: int,
        reader_was_blocking: bool,
        writer_was_blocking: bool,
    ) -> None:
        """Record and perform descriptor-mode restoration."""
        self.order.append("restore")
        self._restore(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            reader_was_blocking=reader_was_blocking,
            writer_was_blocking=writer_was_blocking,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class _CancelledPumpSettlement:
    """Values shared by one cancelled native-pump settlement."""

    native_pump: _HeldNativePump
    cleanup: _CleanupOrder
    close_native_reader: mock.Mock
    close_state_fd: mock.Mock
    write_fd: int
    task: asyncio.Task[_pipeline_streams._RustHopResult]


class TestRustPumpSettlement:
    """Regression tests for completion-owned native-pump cleanup."""

    def test_run_rust_pump_defers_cleanup_until_worker_settles(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Cancellation should defer restoration and resumption to completion."""
        asyncio.run(_cancel_before_native_worker_settles(monkeypatch))

    def test_run_rust_pump_suppresses_writer_close_oserror(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A successful native pump should suppress writer-close I/O failures."""
        close_writer = mock.AsyncMock(side_effect=OSError("writer closed"))

        def close_duplicate(reader_fd: int, writer_fd: int) -> int:
            """Model native ownership by closing the supplied duplicate."""
            del reader_fd
            os.close(writer_fd)
            return 0

        backend = pipeline_pump_backend(close_duplicate)
        dependencies = _PumpStreamDispatchDependencies()
        monkeypatch.setattr(_pipeline_streams, "_close_stream_writer", close_writer)

        with _nonblocking_pipe_pair() as (
            read_fd,
            read_write_fd,
            write_read_fd,
            write_fd,
        ):
            del read_write_fd, write_read_fd
            result = asyncio.run(
                _run_with_inline_executor_returning(
                    _pipeline_streams._run_rust_pump(
                        reader=SETTLED_READER,
                        writer=None,
                        handoff=_pipeline_streams._RustPumpHandoff(
                            reader_fd=read_fd,
                            writer_fd=write_fd,
                            cleanup_grace_s=0.5,
                        ),
                        dispatch=make_pump_dispatch_plan(
                            pipeline_backend=backend, dependencies=dependencies
                        ),
                    )
                )
            )

        assert result is _pipeline_streams._RustHopResult.TRANSFERRED, (
            "expected a clean native pump to report a completed transfer"
        )
        close_writer.assert_awaited_once_with(None)


async def _settle_cancelled_native_pump_and_verify_descriptor_ownership(
    settlement: _CancelledPumpSettlement,
) -> None:
    """Settle native work and verify it never closes asyncio's writer."""
    settlement.native_pump.close_received_writer()
    os.fstat(settlement.write_fd)
    reused_writer_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        assert reused_writer_fd == settlement.native_pump.received_fds[0], (
            "the native duplicate's numeric slot should be available for reuse"
        )
        settlement.native_pump.future.set_result((0, False))
        await asyncio.wait_for(settlement.cleanup.finished.wait(), timeout=0.5)

        assert settlement.cleanup.order == ["pause", "drain", "restore", "resume"], (
            "expected settlement to restore descriptors before resuming reader"
        )
        os.fstat(settlement.write_fd)
        os.fstat(reused_writer_fd)
        received_writer_fd = settlement.native_pump.received_fds[0]
        assert all(
            call.args[0] != received_writer_fd
            for call in settlement.close_native_reader.call_args_list
        ), "Python cleanup must not close Rust's submitted writer"
        assert all(
            call.args[0] != received_writer_fd
            for call in settlement.close_state_fd.call_args_list
        ), "state cleanup must not receive Rust's submitted writer"
        with pytest.raises(asyncio.CancelledError):
            await settlement.task
    finally:
        os.close(reused_writer_fd)


async def _cancel_native_pump_and_verify_deferred_cleanup(
    *,
    native_pump: _HeldNativePump,
    cleanup: _CleanupOrder,
    task: asyncio.Task[_pipeline_streams._RustHopResult],
) -> None:
    """Cancel native pumping and verify cleanup waits for worker settlement."""
    await asyncio.wait_for(native_pump.submitted.wait(), timeout=0.5)
    task.cancel()
    await asyncio.sleep(0)

    assert cleanup.order == ["pause", "drain"], (
        "expected FD restoration and reader resumption to wait for native "
        "worker settlement"
    )
    assert not task.done(), (
        "expected cancellation to await the native worker's cleanup callback"
    )
    assert native_pump.received_fds, (
        "expected native work to receive a writer duplicate"
    )
    os.fstat(native_pump.received_fds[0])


def _patch_settlement_cleanup_seams(
    monkeypatch: pytest.MonkeyPatch,
    cleanup: _CleanupOrder,
) -> tuple[mock.Mock, mock.Mock]:
    """Install cleanup spies and record the hand-off ordering."""
    close_native_reader = mock.Mock(
        wraps=_pipeline_stream_native_completion._close_rust_reader_fd
    )
    close_state_fd = mock.Mock(
        wraps=_pipeline_stream_native_completion._close_rust_state_fd
    )
    monkeypatch.setattr(_pipeline_streams, "_pause_reader_transport", cleanup.pause)
    monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", cleanup.drain)
    monkeypatch.setattr(
        _pipeline_stream_native_completion,
        "_close_rust_reader_fd",
        close_native_reader,
    )
    monkeypatch.setattr(
        _pipeline_stream_native_completion,
        "_close_rust_state_fd",
        close_state_fd,
    )
    monkeypatch.setattr(
        _pipeline_stream_fds, "_restore_stream_fd_blocking", cleanup.restore
    )
    return close_native_reader, close_state_fd


async def _cancel_before_native_worker_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel a pump task and verify completion-owned cleanup ordering."""
    native_pump = _HeldNativePump()
    cleanup = _CleanupOrder()
    close_native_reader, close_state_fd = _patch_settlement_cleanup_seams(
        monkeypatch, cleanup
    )
    backend = pipeline_pump_backend(native_pump.retain_writer)
    dependencies = _PumpStreamDispatchDependencies()

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        with mock.patch.object(
            _pipeline_native_pump_runtime._DEFAULT_NATIVE_PUMP_RUNTIME,
            "executor",
            native_pump,
        ):
            task = asyncio.create_task(
                _pipeline_streams._run_rust_pump(
                    reader=SETTLED_READER,
                    writer=None,
                    handoff=_pipeline_streams._RustPumpHandoff(
                        reader_fd=read_fd,
                        writer_fd=write_fd,
                        cleanup_grace_s=0.5,
                    ),
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend, dependencies=dependencies
                    ),
                )
            )
            await _cancel_native_pump_and_verify_deferred_cleanup(
                native_pump=native_pump,
                cleanup=cleanup,
                task=task,
            )

            await _settle_cancelled_native_pump_and_verify_descriptor_ownership(
                _CancelledPumpSettlement(
                    native_pump=native_pump,
                    cleanup=cleanup,
                    close_native_reader=close_native_reader,
                    close_state_fd=close_state_fd,
                    write_fd=write_fd,
                    task=task,
                )
            )
