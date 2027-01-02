"""Own command creation, supervision and failure recovery in the isolated process."""

from __future__ import annotations

import select
import subprocess  # ruff: ignore[suspicious-subprocess-import] - dedicated supervisor spawns validated argv.
import typing as typ

from cuprum._supervisor_cleanup import _cleanup, _CleanupHooks, _final, _Ledger
from cuprum._supervisor_control import (
    _await_command,
    _Awaiting,
    _force_requested,
    _Received,
)
from cuprum._supervisor_failure_reclaim import reclaim_after_failure
from cuprum._supervisor_messages import _exited_message, _failure, _send, final_message
from cuprum._supervisor_protocol import _Final, _ProtocolError, _SpawnRequest
from cuprum._supervisor_signals import (
    install_signal_handlers,
    restore_signal_handlers,
)
from cuprum._supervisor_standard_streams import close_standard_streams

if typ.TYPE_CHECKING:
    import socket


def _spawn_command(request: _SpawnRequest) -> subprocess.Popen[bytes]:
    """Start the real command as this supervisor's child.

    Returns
    -------
    subprocess.Popen[bytes]
        The running command.
    """
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - argv validated; shell=False.
        request.argv,
        env=None if request.env is None else dict(request.env),
        cwd=request.cwd,
        close_fds=True,
        shell=False,
    )


def _supervise(
    awaiting: _Awaiting,
    request: _SpawnRequest,
    ledger: _Ledger,
) -> _Final:
    """Wait for the command, then clean up its subtree and report the result.

    *ledger* is created once by :func:`_run_command` and shared with its exception
    handler, so a recovery after the command has been reaped can see that reap
    rather than treating the command as still running.

    Returns
    -------
    _Final
        The record describing the command and the cleanup.
    """
    received = _Received()
    _await_command(awaiting, ledger, received)
    if ledger.status is not None:
        # Publish the command's own result before cleanup, so a cleanup grace
        # cannot displace the command's exit from the run's deadline. A
        # termination signal can end the wait before the command exits, and a
        # null exit record would make the host reject the status the final
        # record is about to carry; the final record resolves that wait
        # instead.
        _send(awaiting.control, _exited_message(ledger))
    poller = select.poll()
    poller.register(awaiting.control, select.POLLIN)

    def _force_arrived() -> bool:
        """Report whether a forced request arrived during cleanup."""
        if not poller.poll(0):
            return False
        try:
            data = awaiting.control.recv(65536)
        except OSError:
            return False
        if not data:
            return False
        try:
            messages = received.decoder.feed(data)
        except _ProtocolError:
            return False
        received.messages.extend(messages)
        return _force_requested(messages)

    cleanup = _cleanup(
        ledger,
        grace=request.grace,
        force=_force_requested(received.messages),
        hooks=_CleanupHooks(force_requested=_force_arrived),
    )
    return _final(ledger, cleanup)


def _run_supervised(
    control: socket.socket,
    request: _SpawnRequest,
) -> dict[str, object]:
    """Collect release diagnostics before publishing the terminal message."""
    flags = {"terminate": False}
    try:
        wake_pipe = install_signal_handlers(flags)
    except (OSError, ValueError, RuntimeError) as error:
        return _failure("signals", error)
    errors: list[OSError] = []
    try:
        awaiting = _Awaiting(control, wake_pipe.read_fd, flags)
        message = _run_command(awaiting, request, errors)
    except _SupervisionError as failure:
        message = _failure("supervision", failure.error)
        if not failure.reaped:
            message["message"] = f"{failure.error} (command reaping unconfirmed)"
    finally:
        errors.extend(restore_signal_handlers(wake_pipe))
    if errors:
        message["close_errnos"] = [error.errno or 0 for error in errors]
    return message


def _run_command(
    awaiting: _Awaiting,
    request: _SpawnRequest,
    errors: list[OSError],
) -> dict[str, object]:
    """Start and supervise the command, retaining any stream release errors."""
    command: subprocess.Popen[bytes] | None = None
    ledger: _Ledger | None = None
    try:
        try:
            command = _spawn_command(request)
        except OSError as error:
            return _failure("spawn", error)
        except ValueError as error:
            return _failure("spawn_input", error)
        ledger = _Ledger(command_pid=command.pid)
        _send(awaiting.control, {"type": "started", "pid": command.pid})
        errors.extend(close_standard_streams(awaiting.control.fileno()))
        final = _supervise(awaiting, request, ledger)
    except BaseException as error:
        # Every failure escapes as the report the host is owed. The category is
        # deliberately broad: a permission error, a protocol error, and a
        # cancellation all have to leave a terminal record behind.
        try:
            reaped = reclaim_after_failure(command, ledger, request)
        except Exception as reclaim_error:
            reaped = _reaping_confirmed(command, ledger)
            raise _SupervisionError(error, reaped=reaped) from reclaim_error
        raise _SupervisionError(error, reaped=reaped) from error
    return final_message(final)


def _reaping_confirmed(
    command: subprocess.Popen[bytes] | None,
    ledger: _Ledger | None,
) -> bool:
    """Check both wait4 and the fallback Popen wait after failed reclaim."""
    if command is None or command.returncode is not None:
        return True
    return ledger is not None and ledger.status is not None


class _SupervisionError(Exception):
    """A failure after the command existed, to be reported to the host."""

    def __init__(self, error: BaseException, *, reaped: bool) -> None:
        """Record the error the host is told about."""
        super().__init__("supervision failed")
        self.error = error
        self.reaped = reaped
