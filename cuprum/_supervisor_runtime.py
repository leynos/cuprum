"""Start, wait for, and clean up a supervised run's command.

The supervisor is a child of Cuprum's host process and the parent of the real
command. Before starting that command it makes itself a child subreaper with
``PR_SET_CHILD_SUBREAPER``, so it adopts an orphaned descendant that has called
``setsid()`` or ``setpgid()`` and left the command's session or process group.
The descendant cleanup itself lives in ``cuprum._supervisor_cleanup`` and the
process-wide signal dispositions in ``cuprum._supervisor_signals``.

Only the standard library is imported: ``cuprum._supervise`` loads this module
in a fresh interpreter that has not run Cuprum's package initializer.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import select
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - argv is validated; shell=False is passed explicitly.
import sys
import typing as typ

from cuprum._supervisor_cleanup import (
    _cleanup,
    _CleanupHooks,
    _final,
    _Ledger,
    _require_matching_pid_namespace,
    _scan_children,
)
from cuprum._supervisor_control import (
    _await_command,
    _Awaiting,
    _force_requested,
    _Received,
)
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_messages import _exited_message, final_message
from cuprum._supervisor_protocol import (
    _MAX_SPAWN_REQUEST_BYTES,
    _Final,
    _ProtocolError,
    _SpawnRequest,
    decode_spawn_request,
    encode_frame,
)
from cuprum._supervisor_signals import (
    close_standard_streams,
    install_signal_handlers,
    reclaim_after_failure,
    restore_signal_handlers,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# From ``linux/prctl.h``; stable across kernel versions.
_PR_SET_CHILD_SUBREAPER = 36


def _set_subreaper() -> None:
    """Make this dedicated supervisor a child subreaper.

    Raises
    ------
    OSError
        If the kernel refuses the request.
    """
    # The standard library exposes no ``prctl`` binding, and this supervisor is
    # Linux-only, so the foreign call is confined to this helper rather than
    # pulled in through a dependency.
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = (
        ctypes.c_int,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_ulong,
    )
    prctl.restype = ctypes.c_int
    if prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def _parse_fd_argument(argv: cabc.Sequence[str], name: str) -> int:
    """Return the descriptor number given as ``--<name>=N``.

    Returns
    -------
    int
        The descriptor number.

    Raises
    ------
    ValueError
        If the argument is missing or does not name an integer.
    """
    prefix = f"--{name}="
    for argument in argv:
        if argument.startswith(prefix):
            try:
                return int(argument[len(prefix) :])
            except ValueError as exc:
                msg = f"{argument!r} does not name a descriptor"
                raise ValueError(msg) from exc
    msg = f"missing required argument {prefix}N"
    raise ValueError(msg)


def _read_spawn_request(descriptor_fd: int) -> _SpawnRequest:
    """Read and validate the spawn request from its memfd.

    Returns
    -------
    _SpawnRequest
        The validated request.

    Raises
    ------
    _ProtocolError
        If the request exceeds the size limit or fails validation.
    """
    chunks: list[bytes] = []
    total = 0
    try:
        while chunk := os.read(descriptor_fd, 65536):
            total += len(chunk)
            if total > _MAX_SPAWN_REQUEST_BYTES:
                msg = "spawn request exceeds the size limit"
                raise _ProtocolError(msg)
            chunks.append(chunk)
    finally:
        os.close(descriptor_fd)
    return decode_spawn_request(b"".join(chunks))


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

    *ledger* is created once by :func:`main` and shared with its exception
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


def _send(control: socket.socket, message: cabc.Mapping[str, object]) -> None:
    """Send one framed message, ignoring a host that has already gone."""
    with contextlib.suppress(OSError):
        control.sendall(encode_frame(message))


def _failure(stage: str, error: BaseException) -> dict[str, object]:
    """Render a supervisor failure as its wire message.

    Returns
    -------
    dict[str, object]
        The error record the host decodes.
    """
    return {
        "type": "error",
        "stage": stage,
        "errno": getattr(error, "errno", None),
        "message": str(error),
        "filename": getattr(error, "filename", None),
    }


class _StartupError(Exception):
    """A pre-spawn failure with the stage the host reports."""

    def __init__(self, stage: str, error: BaseException) -> None:
        """Record the stage and the error it wraps."""
        super().__init__(stage)
        self.stage = stage
        self.error = error


def _prepare_run(descriptor_fd: int) -> _SpawnRequest:
    """Establish subreaping, read the request, and prove scanning works.

    Returns
    -------
    _SpawnRequest
        The request read from the memfd.

    Raises
    ------
    _StartupError
        If a precondition fails before the command is created.
    """
    try:
        _set_subreaper()
    except OSError as error:
        raise _StartupError("subreaper", error) from error
    try:
        request = _read_spawn_request(descriptor_fd)
    except (OSError, _ProtocolError) as error:
        raise _StartupError("descriptor", error) from error
    try:
        _require_matching_pid_namespace()
        # Prove the subtree can be discovered before a command exists. A
        # kernel without the per-task children list would otherwise fail only
        # during cleanup, after the command and its descendants had started.
        _scan_children()
    except (OSError, RuntimeError) as error:
        raise _StartupError("proc", error) from error
    return request


def _run_supervised(
    control: socket.socket,
    request: _SpawnRequest,
) -> cabc.Mapping[str, object] | None:
    """Run one command with scoped handlers, reporting spawn failure in place."""
    flags = {"terminate": False}
    wake_pipe = install_signal_handlers(flags)
    command: subprocess.Popen[bytes] | None = None
    ledger: _Ledger | None = None
    try:
        try:
            command = _spawn_command(request)
        except OSError as error:
            _send(control, _failure("spawn", error))
            return None
        ledger = _Ledger(command_pid=command.pid)
        _send(control, {"type": "started", "pid": command.pid})
        close_standard_streams(control.fileno())
        final = _supervise(
            _Awaiting(control, wake_pipe.read_fd, flags), request, ledger
        )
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
    finally:
        restore_signal_handlers(wake_pipe)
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


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the supervisor process, reporting each stage's outcome.

    Sequencing only: parse the arguments, open the control channel, prepare the
    run, supervise it, and send what the stages produced. Installing and
    restoring the signal handlers belongs to :func:`_run_supervised`, and every
    report belongs to the helper that learned the fact it carries.

    Parameters
    ----------
    argv : collections.abc.Sequence[str] | None, optional
        Arguments the supervisor was invoked with; ``None`` uses
        ``sys.argv[1:]``.

    Returns
    -------
    int
        ``0`` once the command and its subtree have been dealt with, or a
        non-zero status if the supervisor itself could not start.
    """
    arguments = sys.argv[1:] if argv is None else list(argv)
    try:
        descriptor_fd = _parse_fd_argument(arguments, "descriptor-fd")
        control_fd = _parse_fd_argument(arguments, "control-fd")
    except ValueError as error:
        sys.stderr.write(f"cuprum supervisor: {error}\n")
        return 64
    control = socket.socket(fileno=above_standard(control_fd))
    try:
        try:
            request = _prepare_run(descriptor_fd)
        except _StartupError as failure:
            _send(control, _failure(failure.stage, failure.error))
            return 70
        try:
            final = _run_supervised(control, request)
        except _SupervisionError as failure:
            message = _failure("supervision", failure.error)
            if not failure.reaped:
                message["message"] = f"{failure.error} (command reaping unconfirmed)"
            _send(control, message)
            return 70
        if final is None:
            # The spawn failure was already reported; the process must still
            # exit non-zero so the host sees a supervisor that never supervised.
            return 70
        _send(control, final)
        return 0
    finally:
        # Released on every path, so a caller that owns the descriptor — the
        # spawn handshake in a test, or the host in a real run — is not left
        # holding one the supervisor is done with.
        control.close()


__all__ = ["main"]
