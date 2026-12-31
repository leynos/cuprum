"""Direct contracts for cleanup records, spill files and supervisor streams."""

from __future__ import annotations

import asyncio
import errno
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the probe needs an isolated interpreter.
import sys
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._supervisor_protocol import _Final


def _final(
    *,
    survivors: tuple[int, ...] = (),
    signals_failed: tuple[int, ...] = (),
    reap_failures: tuple[int, ...] = (),
    budget_expired: bool = False,
) -> _Final:
    """Return a final record carrying the supplied diagnostic fields."""
    from cuprum._supervisor_protocol import _Final, _Usage

    return _Final(
        status=0,
        exit_code=0,
        usage=_Usage(4096, 0.1, 0.2),
        survivors=survivors,
        signals_failed=signals_failed,
        reap_failures=reap_failures,
        budget_expired=budget_expired,
        elapsed_s=0.5,
    )


def _final_with(field: str, value: object) -> _Final:
    """Return *field* set on an otherwise clean final record."""
    match field:
        case "survivors":
            return _final(survivors=typ.cast("tuple[int, ...]", value))
        case "signals_failed":
            return _final(signals_failed=typ.cast("tuple[int, ...]", value))
        case "reap_failures":
            return _final(reap_failures=typ.cast("tuple[int, ...]", value))
        case _:
            return _final(budget_expired=bool(value))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("survivors", (101,), id="survivors"),
        pytest.param("signals_failed", (102,), id="signals-failed"),
        pytest.param("reap_failures", (103,), id="reap-failures"),
        pytest.param("budget_expired", True, id="budget-expired"),
    ],
)
def test_has_cleanup_diagnostics_is_true_for_each_field_alone(
    field: str,
    value: object,
) -> None:
    """Each cleanup diagnostic on its own makes the final record incomplete."""
    from cuprum._supervisor_diagnostics import _has_cleanup_diagnostics

    final = _final_with(field, value)

    assert _has_cleanup_diagnostics(final), (
        f"a final record with only {field}={value!r} must be incomplete"
    )


def test_has_cleanup_diagnostics_is_false_when_all_clear() -> None:
    """A final record with no diagnostic fact is a clean cleanup."""
    from cuprum._supervisor_diagnostics import _has_cleanup_diagnostics

    assert not _has_cleanup_diagnostics(_final()), (
        "a clean final record must not be classified as incomplete"
    )


def test_close_and_unlink_spill_closes_the_handle_and_removes_the_path(
    tmp_path: Path,
) -> None:
    """The spill cleanup closes the handle and unlinks its path missing-ok."""
    from cuprum._capture_spill_io import _close_and_unlink_spill, _SpillIo

    path = tmp_path / "spill.bin"
    handle = path.open("wb")
    handle.write(b"data")
    handle.flush()
    closed: list[bool] = []

    class _RecordingHandle:
        """Wrap the real handle to observe its close."""

        def __init__(self, inner: typ.IO[bytes]) -> None:
            """Keep the wrapped handle and forward its name."""
            self._inner = inner
            self.name = inner.name

        def close(self) -> None:
            """Close the wrapped handle and record the call."""
            self._inner.close()
            closed.append(True)

    asyncio.run(
        _close_and_unlink_spill(
            _SpillIo(), typ.cast("typ.IO[bytes]", _RecordingHandle(handle))
        )
    )

    assert closed, "the spill handle must be closed"
    assert not path.exists(), "the spill path must be removed"
    # A second close and unlink of an absent name must not raise.
    asyncio.run(
        _close_and_unlink_spill(
            _SpillIo(), typ.cast("typ.IO[bytes]", _RecordingHandle(handle))
        )
    )


def test_reclaim_after_failure_runs_forced_cleanup_with_request_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reclaim applies the spawn request's grace and forces cleanup."""
    from cuprum import _supervisor_failure_reclaim
    from cuprum._supervisor_cleanup import _Ledger
    from cuprum._supervisor_records import _SpawnRequest

    seen: list[tuple[float, bool]] = []

    def fake_cleanup(ledger: _Ledger, *, grace: float, force: bool) -> None:
        """Record the cleanup arguments and mark the command reaped."""
        seen.append((grace, force))
        ledger.status = 0

    class _Command:
        """A command double that must not be killed once reaped."""

        def __init__(self) -> None:
            """Start with no recorded command calls."""
            self.command_calls: list[str] = []

        def kill(self) -> None:
            """Record an unexpected kill."""
            self.command_calls.append("kill")

        def wait(self, _timeout: float | None = None) -> int:
            """Record an unexpected wait and return a clean status."""
            self.command_calls.append("wait")
            return 0

    monkeypatch.setattr(_supervisor_failure_reclaim, "_cleanup", fake_cleanup)
    request = _SpawnRequest(argv=("/bin/true",), env=None, cwd=None, grace=0.7)
    ledger = _Ledger(command_pid=4_000_010)
    command = _Command()

    reaped = _supervisor_failure_reclaim.reclaim_after_failure(
        typ.cast("typ.Any", command),
        ledger,
        request,
    )

    assert reaped, "the ledger must confirm successful command reaping"
    assert seen == [(0.7, True)], (
        f"reclaim must run forced cleanup with the request grace; got {seen!r}"
    )
    assert not command.command_calls, (
        "a command already reaped by cleanup must not be killed or waited on"
    )


def test_close_standard_streams_releases_unprotected_standard_descriptors() -> None:
    """Closing standard streams leaves the protected channel open."""
    probe = (
        "import os\n"
        "from cuprum import _supervisor_standard_streams\n"
        "for fd in (0, 2):\n"
        "    try:\n"
        "        os.close(fd)\n"
        "    except OSError:\n"
        "        pass\n"
        "read_fd, write_fd = os.pipe()\n"
        "if read_fd != 0:\n"
        "    os.dup2(read_fd, 0)\n"
        "    os.close(read_fd)\n"
        "if write_fd != 2:\n"
        "    os.dup2(write_fd, 2)\n"
        "    os.close(write_fd)\n"
        "_supervisor_standard_streams.close_standard_streams(protected=1)\n"
        "def opened(fd):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "    except OSError:\n"
        "        return False\n"
        "    return True\n"
        "assert not opened(0), 'standard input was not released'\n"
        "assert not opened(2), 'standard error was not released'\n"
        "assert opened(1), 'the protected channel must stay open'\n"
    )
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        "closing standard streams must release every unprotected descriptor; "
        f"stderr={result.stderr!r}"
    )


def test_unexpected_descriptor_errors_survive_best_effort_release() -> None:
    """Every close is tried once, with absent slots distinguished from errors."""
    from unittest import mock

    from cuprum import _supervisor_fds as descriptors
    from cuprum import _supervisor_signals as signals
    from cuprum import _supervisor_standard_streams as streams

    failure = OSError(errno.EIO, "close failed")
    with mock.patch.object(descriptors, "os") as system:
        system.close.side_effect = [OSError(errno.EBADF, "absent"), failure]
        errors = streams.close_standard_streams(protected=1)
    assert errors == (failure,), f"only the unexpected error should remain: {errors!r}"
    assert system.close.call_args_list == [mock.call(0), mock.call(2)], (
        "a failed close must not be retried or prevent the next release"
    )

    with (
        mock.patch.object(descriptors, "os") as system,
        mock.patch.object(signals, "signal") as dispositions,
    ):
        dispositions.set_wakeup_fd.return_value = 22
        system.close.side_effect = [failure, None, None]
        errors = signals.restore_signal_handlers(signals._WakeUpPipe(20, 21))
    assert errors == (failure,), f"restoration must retain close errors: {errors!r}"
    assert system.close.call_args_list == [
        mock.call(20),
        mock.call(21),
        mock.call(22),
    ], "the failed read-end close must not prevent release of both writers"


def test_control_reap_failure_reaches_the_final_record() -> None:
    """A later successful wait cannot erase an earlier failed wait4."""
    from unittest import mock

    from cuprum import _supervisor_control as control
    from cuprum._supervisor_cleanup import _cleanup, _CleanupHooks, _final, _Ledger

    ledger = _Ledger(command_pid=123)
    awaiting = control._Awaiting(mock.Mock(), 9, {"terminate": False})

    rounds = iter((False, True))

    def recover_status(state: _Ledger) -> bool:
        """Simulate a later successful reap after one kernel failure."""
        if not next(rounds):
            raise OSError
        state.status = 0
        return False

    with (
        mock.patch.object(control, "selectors") as selectors,
        mock.patch.object(control, "_reap", side_effect=recover_status),
    ):
        selector = selectors.DefaultSelector.return_value.__enter__.return_value
        selector.select.side_effect = [[], []]
        control._await_command(awaiting, ledger, control._Received())

    hooks = _CleanupHooks(wait4=mock.Mock(side_effect=ChildProcessError))
    cleanup = _cleanup(ledger, grace=0.0, force=True, hooks=hooks)
    final = _final(ledger, cleanup)
    assert final.exit_code == 0, "the later command status must survive"
    assert final.reap_failures == (-1,), (
        f"the earlier unidentified wait failure must be reported: {final!r}"
    )


@pytest.mark.parametrize("channel", ["control", "wake"])
def test_failed_control_reads_enter_cleanup(channel: str) -> None:
    """An unreadable control or wake descriptor must end the wait."""
    from unittest import mock

    from cuprum import _supervisor_control as control

    stream = mock.Mock()
    stream.recv.side_effect = OSError("control lost")
    awaiting = control._Awaiting(stream, 9, {"terminate": False})
    ready = stream if channel == "control" else awaiting.wake_fd
    with mock.patch.object(control, "os") as system:
        system.read.side_effect = OSError("wake pipe lost")
        control._handle_event(ready, awaiting, control._Received())
    assert awaiting.flags["terminate"], f"failed {channel} read must start cleanup"


@pytest.mark.parametrize("failed", [False, True], ids=["final", "supervision-error"])
def test_descriptor_failures_reach_the_host_without_replacing_the_result(
    failed: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected close failures survive both terminal protocol routes."""
    from unittest import mock

    from cuprum import _supervisor_runtime as runtime
    from cuprum import _supervisor_startup as startup
    from cuprum import _supervisor_supervision as supervision
    from cuprum._supervised_cleanup_report import (
        deliver_supervised_reports,
        report_supervised_final,
    )
    from cuprum._supervisor_protocol import _Failure, _Final, decode_record
    from cuprum._supervisor_records import _SpawnRequest

    request = _SpawnRequest(argv=("probe",), env=None, cwd=None, grace=0.1)
    command = mock.Mock(pid=123)
    with (
        mock.patch.object(startup, "_prepare_run", return_value=request),
        mock.patch.object(supervision, "install_signal_handlers"),
        mock.patch.object(supervision, "_spawn_command", return_value=command),
        mock.patch.object(
            supervision,
            "close_standard_streams",
            return_value=(OSError(errno.EIO, "stream"),),
        ),
        mock.patch.object(
            supervision,
            "restore_signal_handlers",
            return_value=(OSError(errno.EINTR, "wake"),),
        ),
        mock.patch.object(
            supervision, "_supervise", return_value=_final()
        ) as supervise,
        mock.patch.object(supervision, "reclaim_after_failure", return_value=True),
        mock.patch.object(runtime, "_send") as send,
        socket.socket() as channel,
    ):
        if failed:
            supervise.side_effect = OSError(errno.EPIPE, "primary")
        status = runtime.main([
            "--descriptor-fd=99",
            f"--control-fd={channel.detach()}",
        ])
    record = decode_record(send.call_args.args[1])
    if failed:
        assert status == 70, f"the supervision failure must survive: {status}"
        assert isinstance(record, _Failure), f"expected the primary error: {record!r}"
        assert record.errno == errno.EPIPE, f"primary errno lost: {record!r}"
        assert "primary" in record.message, f"primary error lost: {record!r}"
        diagnostic = record.diagnostic
    else:
        assert status == 0, f"descriptor release displaced success: {status}"
        assert isinstance(record, _Final), f"expected a final record: {record!r}"
        assert record.exit_code == 0, f"command status changed: {record!r}"
        deliver_supervised_reports(
            None, report_supervised_final(command.pid, record, status)
        )
        diagnostic = caplog.text
    assert f"close_errnos=({errno.EIO}, {errno.EINTR})" in diagnostic, (
        f"both stream and wake errors must reach the host: {diagnostic!r}"
    )
