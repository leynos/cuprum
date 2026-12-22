"""Regression tests for Rust pump cleanup failures."""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import (
    _pipeline_native_pump_runtime,
    _pipeline_stream_fds,
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
    resolve_pipeline_pump_backend,
)
from cuprum.unittests._pipeline_pump_test_doubles import pipeline_pump_backend
from cuprum.unittests._pump_stream_dispatch_support import (
    SETTLED_READER,
    _assert_fds_closed,
    _nonblocking_pipe_pair,
    _record_acquired_worker_fds,
    _run_with_inline_executor,
    clear_backend_caches,
)
from cuprum.unittests._pump_stream_dispatch_transport_support import _FdTransport

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")

_DRAIN_FAILURE_MESSAGE = "drain failed"
_NATIVE_LOAD_FAILURE_MESSAGE = "native extension unavailable"
_NATIVE_FAILURE_MESSAGE = "native pump failed"


class _DrainBaseException(BaseException):
    """Sentinel error used to verify non-``Exception`` drain cleanup."""


class _TransportBackedReader:
    """Reader double exposing a pause-recording transport."""

    def __init__(self, transport: _FdTransport) -> None:
        """Attach the recording transport."""
        self.transport = transport


def _install_recording_native_failure(
    monkeypatch: pytest.MonkeyPatch,
    call_order: list[str],
    close_writer: mock.AsyncMock,
) -> PipelinePumpBackend:
    """Install native-pump failure doubles and return their backend."""

    def pause_reader(
        reader: asyncio.StreamReader,
    ) -> _pipeline_stream_fds._ReaderPause:
        """Record the pause and provide its matching resume callback."""
        del reader
        call_order.append("pause")
        return _pipeline_stream_fds._ReaderPause(
            resume=lambda: call_order.append("resume"),
        )

    async def drain_reader(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Record buffer draining without writing stream data."""
        del reader, writer
        call_order.append("drain")
        await asyncio.sleep(0)

    def fail_rust_pump(reader_fd: int, writer_fd: int) -> None:
        """Consume the duplicate descriptor before surfacing a pump error."""
        del reader_fd
        os.close(writer_fd)
        raise RuntimeError(_NATIVE_FAILURE_MESSAGE)

    original_restore = _pipeline_stream_fds._restore_stream_fd_blocking

    def restore_stream_fd_blocking(
        *,
        reader_fd: int,
        writer_fd: int,
        reader_was_blocking: bool,
        writer_was_blocking: bool,
    ) -> None:
        """Record restoration while restoring the real descriptor modes."""
        call_order.append("restore")
        original_restore(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            reader_was_blocking=reader_was_blocking,
            writer_was_blocking=writer_was_blocking,
        )

    monkeypatch.setattr(_pipeline_streams, "_pause_reader_transport", pause_reader)
    monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", drain_reader)
    monkeypatch.setattr(
        _pipeline_stream_fds,
        "_restore_stream_fd_blocking",
        restore_stream_fd_blocking,
    )
    monkeypatch.setattr(_pipeline_streams, "_close_stream_writer", close_writer)

    return pipeline_pump_backend(fail_rust_pump)


class _NativeLoadFailureExecutor:
    """Publish import failures through the native-worker future."""

    def submit(
        self,
        function: cabc.Callable[..., object],
        *args: object,
    ) -> cf.Future[object]:
        """Run native loading and settle its concurrent future."""
        future: cf.Future[object] = cf.Future()
        try:
            result = function(*args)
        except ImportError as error:
            future.set_exception(error)
        else:
            future.set_result(result)
        return future


async def _run_with_native_load_failure(
    awaitable: cabc.Awaitable[object],
) -> None:
    """Run an awaitable with native-load failures published by the executor."""
    with mock.patch.object(
        _pipeline_native_pump_runtime._DEFAULT_NATIVE_PUMP_RUNTIME,
        "executor",
        _NativeLoadFailureExecutor(),
    ):
        await awaitable


class TestRustPumpFailures:
    """Regression tests for Rust-pump cleanup paths."""

    def test_run_rust_pump_resumes_reader_when_draining_raises_base_exception(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A drain BaseException should resume the reader and propagate unchanged."""
        call_order: list[str] = []

        def pause_reader(
            reader: asyncio.StreamReader,
        ) -> _pipeline_stream_fds._ReaderPause:
            """Record the pause and provide its matching resume callback."""
            del reader
            call_order.append("pause")
            return _pipeline_stream_fds._ReaderPause(
                resume=lambda: call_order.append("resume"),
            )

        async def fail_drain(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter | None,
        ) -> None:
            """Fail while draining buffered stream data."""
            del reader, writer
            call_order.append("drain")
            await asyncio.sleep(0)
            raise _DrainBaseException(_DRAIN_FAILURE_MESSAGE)

        monkeypatch.setattr(_pipeline_streams, "_pause_reader_transport", pause_reader)
        monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", fail_drain)

        with pytest.raises(_DrainBaseException, match=_DRAIN_FAILURE_MESSAGE):
            asyncio.run(
                _pipeline_streams._run_rust_pump(
                    reader=SETTLED_READER,
                    writer=None,
                    handoff=_pipeline_streams._RustPumpHandoff(
                        reader_fd=1,
                        writer_fd=2,
                        cleanup_grace_s=0.5,
                    ),
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=PipelinePumpBackend(
                            PipelinePumpAvailability.ABSENT
                        ),
                        dependencies=_PumpStreamDispatchDependencies(),
                    ),
                )
            )

        assert call_order == ["pause", "drain", "resume"], (
            "expected the reader to resume after drain failure"
        )

    def test_run_rust_pump_restores_then_resumes_on_native_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A native failure should restore modes, resume, and close the writer.

        The close is part of the contract: a fatal hand-off failure has no
        fallback to carry the hop, so an open writer would leave the downstream
        stage waiting for an EOF that never arrives and the pipeline would
        report its deadline instead of this error.
        """
        call_order: list[str] = []
        close_writer = mock.AsyncMock()
        backend = _install_recording_native_failure(
            monkeypatch, call_order, close_writer
        )

        with _nonblocking_pipe_pair() as (
            read_fd,
            read_write_fd,
            write_read_fd,
            write_fd,
        ):
            del read_write_fd, write_read_fd
            with pytest.raises(RuntimeError, match=_NATIVE_FAILURE_MESSAGE):
                asyncio.run(
                    _run_with_inline_executor(
                        _pipeline_streams._run_rust_pump(
                            reader=SETTLED_READER,
                            writer=None,
                            handoff=_pipeline_streams._RustPumpHandoff(
                                reader_fd=read_fd,
                                writer_fd=write_fd,
                                cleanup_grace_s=0.5,
                            ),
                            dispatch=make_pump_dispatch_plan(
                                pipeline_backend=backend,
                                dependencies=_PumpStreamDispatchDependencies(),
                            ),
                        )
                    )
                )

            assert not os.get_blocking(read_fd), (
                "native failures must restore the reader's original blocking mode"
            )
            assert not os.get_blocking(write_fd), (
                "native failures must restore the writer's original blocking mode"
            )

        assert call_order == ["pause", "drain", "restore", "resume"], (
            "expected native failure cleanup to restore modes before resuming"
        )
        # ``writer`` is None here, so the fatal path still calls the close with
        # the transport it was given; the writer it must release is the real
        # transport, exercised by
        # test_fatal_handoff_failure_closes_the_writer_transport.
        close_writer.assert_awaited_once_with(None)

    def test_run_rust_pump_rolls_back_after_native_load_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A native-load failure must close descriptors and restore state."""
        acquired_fds = _record_acquired_worker_fds(monkeypatch)

        def fail_native_load() -> object:
            """Model an unavailable native extension import."""
            raise ImportError(_NATIVE_LOAD_FAILURE_MESSAGE)

        with _nonblocking_pipe_pair() as (
            read_fd,
            read_write_fd,
            write_read_fd,
            write_fd,
        ):
            del read_write_fd, write_read_fd
            transport = _FdTransport(read_fd)
            reader = typ.cast(
                "asyncio.StreamReader",
                _TransportBackedReader(transport),
            )
            with pytest.raises(ImportError, match=_NATIVE_LOAD_FAILURE_MESSAGE):
                asyncio.run(
                    _run_with_native_load_failure(
                        _pipeline_streams._run_rust_pump(
                            reader=reader,
                            writer=None,
                            handoff=_pipeline_streams._RustPumpHandoff(
                                reader_fd=read_fd,
                                writer_fd=write_fd,
                                cleanup_grace_s=0.5,
                            ),
                            dispatch=make_pump_dispatch_plan(
                                pipeline_backend=resolve_pipeline_pump_backend(
                                    native_loader=fail_native_load
                                ),
                                dependencies=_PumpStreamDispatchDependencies(),
                            ),
                        )
                    )
                )

            assert len(acquired_fds) == 2, (
                "the hand-off must acquire the reader and writer descriptors"
            )
            _assert_fds_closed(acquired_fds)
            assert not os.get_blocking(read_fd), (
                "native-load rollback must restore the reader's blocking mode"
            )
            assert not os.get_blocking(write_fd), (
                "native-load rollback must restore the writer's blocking mode"
            )

        assert transport.pause_calls == 1, "the reader must be paused once"
        assert transport.resume_calls == 1, (
            "native-load rollback must resume the paused reader exactly once"
        )
