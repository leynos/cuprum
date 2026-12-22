"""Regression tests for failed native-pump FD setup."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import functools
import os
import typing as typ

import pytest

from cuprum import (
    _pipeline_stream_fds,
    _pipeline_stream_native_cleanup,
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._pipeline_pump_entry import (
    PipelinePumpAvailability,
    PipelinePumpBackend,
)
from cuprum._testing import set_rust_availability_for_testing
from cuprum.unittests._pump_stream_dispatch_support import (
    PumpCallCounts,
    _fake_python_fallback,
    _nonblocking_pipe_pair,
    clear_backend_caches,
)

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


@dc.dataclass(slots=True)
class _ValueErrorRecoveryScenario:
    """Store inputs for the writer-blocking recovery test doubles."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    read_fd: int
    write_fd: int
    resume_calls: list[str]
    calls: PumpCallCounts


def _install_value_error_recovery_doubles(
    monkeypatch: pytest.MonkeyPatch,
    scenario: _ValueErrorRecoveryScenario,
) -> _PumpStreamDispatchDependencies:
    """Install the test doubles for writer-blocking recovery."""

    def pause_reader(
        paused_reader: asyncio.StreamReader,
    ) -> _pipeline_stream_fds._ReaderPause:
        """Return a callback that records reader transport recovery."""
        del paused_reader

        def resume_reader() -> None:
            """Record reader transport recovery after fallback."""
            scenario.resume_calls.append("resume")

        return _pipeline_stream_fds._ReaderPause(
            resume=resume_reader,
        )

    async def no_drain(
        drain_reader: asyncio.StreamReader,
        drain_writer: asyncio.StreamWriter | None,
    ) -> None:
        """Avoid buffering concerns while exercising descriptor recovery."""
        del drain_reader, drain_writer
        await asyncio.sleep(0)

    monkeypatch.setattr(_pipeline_streams, "_pause_reader_transport", pause_reader)
    monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", no_drain)

    def fail_worker_blocking_mode(**_kwargs: object) -> typ.NoReturn:
        """Fail worker-only mode setup with the regression's ValueError."""
        raise ValueError

    monkeypatch.setattr(
        _pipeline_stream_native_cleanup._BlockingModeGuard,
        "engage",
        fail_worker_blocking_mode,
    )
    return _PumpStreamDispatchDependencies(
        raw_fd_extractor=lambda stream: (
            scenario.read_fd if stream is scenario.reader else scenario.write_fd
        ),
        python_pump=functools.partial(_fake_python_fallback, calls=scenario.calls),
    )


class TestPumpStreamFdRecovery:
    """Regression tests for Python fallback after FD setup failures."""

    def test_dispatch_falls_back_after_value_error_and_resumes_reader(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ValueError during writer setup should roll back and use Python pumping."""
        monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
        set_rust_availability_for_testing(is_available=True)
        resume_calls: list[str] = []
        calls: PumpCallCounts = {"python_pump": 0}

        with _nonblocking_pipe_pair() as (
            read_fd,
            read_write_fd,
            write_read_fd,
            write_fd,
        ):
            del read_write_fd, write_read_fd
            reader = typ.cast("asyncio.StreamReader", object())
            writer = typ.cast("asyncio.StreamWriter", object())
            scenario = _ValueErrorRecoveryScenario(
                reader=reader,
                writer=writer,
                read_fd=read_fd,
                write_fd=write_fd,
                resume_calls=resume_calls,
                calls=calls,
            )
            dependencies = _install_value_error_recovery_doubles(
                monkeypatch,
                scenario,
            )
            backend = PipelinePumpBackend(
                PipelinePumpAvailability.AVAILABLE,
                pump=lambda _reader_fd, _writer_fd: (0, False),
            )

            asyncio.run(
                _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend, dependencies=dependencies
                    ),
                )
            )

            assert calls["python_pump"] == 1, (
                "expected Python fallback after invalid writer blocking mode"
            )
            assert resume_calls == ["resume"], (
                "expected the paused reader transport to resume after fallback"
            )
            assert not os.get_blocking(read_fd), (
                "expected reader blocking mode rollback after setup failure"
            )
            assert not os.get_blocking(write_fd), (
                "expected writer blocking mode to remain unchanged after setup failure"
            )
