"""Rust-pump writer-duplicate setup failure coverage."""

from __future__ import annotations

import logging
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import _pipeline_stream_native_cleanup
from cuprum.unittests._pipeline_streams_duplicate_setup_support import (
    _DuplicateSetupFailure,
    assert_handoff_diagnostics,
    exercise_handoff,
)
from cuprum.unittests._pump_fd_test_support import owned_fds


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
    exercise_handoff(failure)

    if not duplicate_creation_fails:
        failure.assert_close_calls()
    assert_handoff_diagnostics(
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
