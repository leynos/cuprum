"""Rust-pump writer-duplicate setup failure coverage."""

from __future__ import annotations

import asyncio
import logging
import os
import typing as typ
from unittest import mock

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
from cuprum.unittests._pump_backend_test_helpers import (
    close_writer_and_succeed,
    fake_pump_backend,
)
from cuprum.unittests._pump_fd_test_support import owned_fds


class _DuplicateSetupFailure:
    """Fault seam that fails either native duplication or its blocking setup."""

    def __init__(
        self,
        *,
        duplicate_creation_fails: bool,
        fault_error: type[OSError] | type[ValueError],
    ) -> None:
        """Capture the failure stage and error type for one parametrized case."""
        self.duplicate_creation_fails = duplicate_creation_fails
        self.fault_error = fault_error
        self.acquired_fds: list[int] = []
        self.resume_calls = 0
        self.close_reader = mock.Mock(
            wraps=_pipeline_stream_native_cleanup._close_rust_reader_fd
        )
        self.close_writer = mock.Mock(
            wraps=_pipeline_stream_native_cleanup._close_rust_writer_fd
        )
        self._original_open = (
            _pipeline_stream_native_cleanup._open_native_pump_worker_fds
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the seams for this case's failure stage."""
        monkeypatch.setattr(
            _pipeline_streams,
            "_pause_reader_transport",
            self.pause_reader,
        )
        monkeypatch.setattr(
            _pipeline_streams,
            "_drain_reader_buffer",
            self.drain_reader,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_open_native_pump_worker_fds",
            self.record_acquisition,
        )
        if self.duplicate_creation_fails:
            # Fail the native duplication itself rather than ``os.dup``: the
            # worker pair is opened through ``/proc/self/fd`` on Linux and
            # through ``os.dup`` elsewhere, so patching ``os.dup`` would fail
            # acquisition on one platform and the start-time duplication on
            # the other.
            monkeypatch.setattr(
                _pipeline_stream_native_cleanup,
                "_duplicate_native_pump_fds",
                self.fail_native_duplication,
            )
            return
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup._BlockingModeGuard,
            "engage",
            self.engage_blocking_mode,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_close_rust_reader_fd",
            self.close_reader,
        )
        monkeypatch.setattr(
            _pipeline_stream_native_cleanup,
            "_close_rust_writer_fd",
            self.close_writer,
        )

    def record_acquisition(
        self,
        **kwargs: int,
    ) -> _pipeline_stream_fds._NativePumpWorkerFds | None:
        """Record the worker pair acquired before the buffered drain."""
        worker_fds = self._original_open(**kwargs)
        if worker_fds is not None:
            self.acquired_fds.extend([worker_fds.reader_fd, worker_fds.writer_fd])
        return worker_fds

    def pause_reader(
        self,
        reader: asyncio.StreamReader,
    ) -> _pipeline_stream_fds._ReaderPause:
        """Return a reader pause whose resume callback records rollback."""
        del reader
        return _pipeline_stream_fds._ReaderPause(resume=self.resume_reader)

    def resume_reader(self) -> None:
        """Record restoration of the paused asyncio reader."""
        self.resume_calls += 1

    async def drain_reader(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Skip reader draining while keeping the async seam faithful."""
        del reader, writer
        await asyncio.sleep(0)

    def fail_native_duplication(self, state: object) -> typ.NoReturn:
        """Fail while duplicating the native worker descriptors at start."""
        del state
        msg = "cannot duplicate native pump descriptors"
        raise self.fault_error(msg)

    def engage_blocking_mode(
        self,
        *,
        reader_fd: int,
        writer_fd: int,
    ) -> _pipeline_stream_fds._BlockingModeGuard:
        """Fail while configuring the duplicated descriptor state."""
        del reader_fd, writer_fd
        msg = "cannot configure duplicated writer descriptor"
        raise self.fault_error(msg)

    def assert_acquired_pair_closed(self) -> None:
        """Assert the descriptors acquired before the drain were released."""
        assert len(self.acquired_fds) == 2, (
            "acquisition must open both worker descriptors before the drain"
        )
        for fd in self.acquired_fds:
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)

    def assert_rollback(self, reader_fd: int, writer_fd: int) -> None:
        """Assert the pause resumed and the acquired pair was released."""
        assert self.resume_calls == 1, "rollback must resume the reader"
        os.fstat(reader_fd)
        os.fstat(writer_fd)
        self.assert_acquired_pair_closed()

    def assert_close_calls(self) -> None:
        """Assert each acquired descriptor was closed exactly once."""
        self.close_reader.assert_called_once_with(self.acquired_fds[0])
        self.close_writer.assert_called_once_with(self.acquired_fds[1])


def _exercise_handoff(failure: _DuplicateSetupFailure) -> None:
    """Run the pump over a private pipe and assert its rollback."""
    reader = typ.cast("asyncio.StreamReader", object())
    backend = fake_pump_backend(close_writer_and_succeed)
    with owned_fds() as (reader_fd, writer_fd):
        handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=0.5,
        )
        if failure.duplicate_creation_fails:
            with pytest.raises(failure.fault_error):
                asyncio.run(
                    _pipeline_streams._run_rust_pump(
                        reader=reader,
                        writer=None,
                        handoff=handoff,
                        dispatch=make_pump_dispatch_plan(
                            pipeline_backend=backend,
                            dependencies=_PumpStreamDispatchDependencies(),
                        ),
                    )
                )
        else:
            handled = asyncio.run(
                _pipeline_streams._run_rust_pump(
                    reader=reader,
                    writer=None,
                    handoff=handoff,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend,
                        dependencies=_PumpStreamDispatchDependencies(),
                    ),
                )
            )

            assert handled is _pipeline_streams._RustHopResult.DECLINED, (
                "blocking failure must select Python fallback"
            )
        failure.assert_rollback(reader_fd, writer_fd)


def _assert_handoff_diagnostics(
    caplog: pytest.LogCaptureFixture,
    *,
    duplicate_creation_fails: bool,
    fault_error: type[OSError] | type[ValueError],
) -> None:
    """Assert diagnostics distinguish fatal duplication from a blocking decline."""
    handoff_records = [
        record.__dict__
        for record in caplog.records
        if record.__dict__.get("cuprum_action") == "rust_pump_handoff_failed"
    ]
    if duplicate_creation_fails:
        assert len(handoff_records) == 1, (
            "a failed duplicate setup must produce one hand-off diagnostic"
        )
        fields = handoff_records[0]
        assert fields["cuprum_phase"] == "duplicate_writer", (
            "the diagnostic must identify duplicate creation as the failed phase"
        )
        assert fields["cuprum_outcome"] == "failed", (
            "a failed duplicate setup must be recorded as failed"
        )
        assert fields["cuprum_error_type"] == fault_error.__name__, (
            "the diagnostic must preserve the duplicate failure category"
        )
        assert fields["cuprum_errno"] is None, (
            "a duplicate failure without errno must not invent one"
        )
        return
    assert handoff_records == [], "a declined blocking setup is not a fatal hand-off"


@pytest.mark.parametrize(
    ("duplicate_creation_fails", "fault_error"),
    [(True, OSError), (True, ValueError), (False, OSError), (False, ValueError)],
    ids=["dup-oserror", "dup-valueerror", "blocking-oserror", "blocking-valueerror"],
)
def test_rust_pump_rolls_back_duplicate_setup_failures(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    duplicate_creation_fails: bool,
    fault_error: type[OSError] | type[ValueError],
) -> None:
    """Duplicate failures propagate; blocking failures select the Python fallback."""
    caplog.set_level(logging.DEBUG, logger="cuprum._pipeline_streams")
    failure = _DuplicateSetupFailure(
        duplicate_creation_fails=duplicate_creation_fails,
        fault_error=fault_error,
    )
    failure.install(monkeypatch)
    _exercise_handoff(failure)

    if not duplicate_creation_fails:
        failure.assert_close_calls()
    _assert_handoff_diagnostics(
        caplog,
        duplicate_creation_fails=duplicate_creation_fails,
        fault_error=fault_error,
    )


def test_reader_duplication_failure_retains_its_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed worker-descriptor opening has no callback-owned state FDs."""
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_open_native_pump_worker_fds",
        lambda **_kwargs: None,
    )

    with owned_fds() as (reader_fd, writer_fd):
        handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=0.5,
        )
        with pytest.raises(
            _pipeline_stream_native_cleanup._RustPumpStateDuplicationError
        ) as exc_info:
            _pipeline_stream_native_cleanup._duplicate_rust_pump_state_fds(handoff)

    assert (
        str(exc_info.value.error) == "could not create native pump worker descriptors"
    ), "the wrapper must identify failed independent descriptor creation"


def test_writer_duplication_failure_closes_the_reader_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer-open failure rolls back the already-opened reader descriptor."""
    original_open = os.open
    duplicated_readers: list[int] = []
    error = OSError("writer cannot be opened")

    def open_reader_then_fail_writer(path: str, flags: int) -> int:
        """Open the reader worker descriptor and fail opening the writer one."""
        if duplicated_readers:
            raise error
        duplicate = original_open(path, flags)
        duplicated_readers.append(duplicate)
        return duplicate

    monkeypatch.setattr(
        _pipeline_stream_native_cleanup.os,
        "open",
        open_reader_then_fail_writer,
    )
    with owned_fds() as (reader_fd, writer_fd):
        handoff = _pipeline_stream_native_cleanup._RustPumpHandoff(
            reader_fd=reader_fd,
            writer_fd=writer_fd,
            cleanup_grace_s=0.5,
        )
        with pytest.raises(
            _pipeline_stream_native_cleanup._RustPumpStateDuplicationError
        ) as exc_info:
            _pipeline_stream_native_cleanup._duplicate_rust_pump_state_fds(handoff)

    assert (
        str(exc_info.value.error) == "could not create native pump worker descriptors"
    ), "the wrapper must identify failed independent descriptor creation"
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(duplicated_readers[0])


@pytest.mark.parametrize("error", [OSError("unavailable"), ValueError("closed")])
def test_blocking_mode_failure_closes_both_state_duplicates(
    monkeypatch: pytest.MonkeyPatch,
    error: OSError | ValueError,
) -> None:
    """Expected blocking failures wrap their original error after both closes."""
    close_reader = mock.Mock()
    close_writer = mock.Mock()

    def fail_engage(**_kwargs: object) -> typ.NoReturn:
        """Raise the parametrized expected blocking failure."""
        raise error

    monkeypatch.setattr(
        _pipeline_stream_native_cleanup._BlockingModeGuard,
        "engage",
        fail_engage,
    )
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_close_rust_reader_fd",
        close_reader,
    )
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_close_rust_writer_fd",
        close_writer,
    )

    with pytest.raises(
        _pipeline_stream_native_cleanup._RustPumpBlockingModeError
    ) as exc_info:
        _pipeline_stream_native_cleanup._engage_rust_pump_blocking_mode(11, 12)

    assert exc_info.value.error is error, "the wrapper must retain the blocking error"
    close_reader.assert_called_once_with(11)
    close_writer.assert_called_once_with(12)


def test_unexpected_blocking_mode_failure_closes_both_state_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected blocking failures preserve their type after both closes."""
    close_reader = mock.Mock()
    close_writer = mock.Mock()

    class _UnexpectedBlockingFailure(BaseException):
        """Sentinel exception outside the expected blocking failure contract."""

    def fail_engage(**_kwargs: object) -> typ.NoReturn:
        """Raise the unexpected failure without changing its identity."""
        raise _UnexpectedBlockingFailure

    monkeypatch.setattr(
        _pipeline_stream_native_cleanup._BlockingModeGuard,
        "engage",
        fail_engage,
    )
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_close_rust_reader_fd",
        close_reader,
    )
    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_close_rust_writer_fd",
        close_writer,
    )

    with pytest.raises(_UnexpectedBlockingFailure):
        _pipeline_stream_native_cleanup._engage_rust_pump_blocking_mode(11, 12)

    close_reader.assert_called_once_with(11)
    close_writer.assert_called_once_with(12)
