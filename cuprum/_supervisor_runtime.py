"""Start, wait for, and clean up a supervised run's command.

The supervisor is a child of Cuprum's host process and the parent of the real
command. Before starting that command it makes itself a child subreaper with
``PR_SET_CHILD_SUBREAPER``, so it adopts an orphaned descendant that has called
``setsid()`` or ``setpgid()`` and left the command's session or process group.
The descendant cleanup itself lives in ``cuprum._supervisor_cleanup``.

Only the standard library is imported: ``cuprum._supervise`` loads this module
in a fresh interpreter that has not run Cuprum's package initializer.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import select
import signal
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
from cuprum._supervisor_fds import _LAST_STANDARD_FD, above_standard
from cuprum._supervisor_messages import _exited_message, final_message
from cuprum._supervisor_protocol import (
    _MAX_SPAWN_REQUEST_BYTES,
    _Final,
    _ProtocolError,
    _SpawnRequest,
    decode_spawn_request,
    encode_frame,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# From ``linux/prctl.h``; stable across kernel versions.
_PR_SET_CHILD_SUBREAPER = 36
# Bound the last-resort wait after SIGKILLing a command whose scan failed.
_COMMAND_REAP_TIMEOUT_S = 1.0
# The three descriptors every child inherits.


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


def _close_standard_streams(protected: int) -> None:
    """Release the supervisor's inherited copies of the command's streams.

    *protected* is the control channel, which must survive even on a host that
    left one of its standard descriptors closed.
    """
    for descriptor in range(_LAST_STANDARD_FD + 1):
        if descriptor == protected:
            continue
        with contextlib.suppress(OSError):
            os.close(descriptor)


def _install_signal_handlers(flags: dict[str, bool]) -> int:
    """Install termination handlers and return the wake-up pipe's read end.

    The handlers only set *flags*. ``set_wakeup_fd`` writes the signal number to
    the pipe, so a signal wakes the supervisor's ``select``. ``SIGCHLD`` is
    included so a command exit wakes the wait promptly.

    Returns
    -------
    int
        The read end of the wake-up pipe.
    """
    read_fd, write_fd = os.pipe()
    # A host that left one of its standard descriptors closed can make the
    # request memfd reuse that number; after it is closed the wake-up pipe
    # would otherwise reuse the same slot and be closed by
    # ``_close_standard_streams``. Keep both ends above the standard streams.
    read_fd = above_standard(read_fd)
    write_fd = above_standard(write_fd)
    os.set_blocking(write_fd, False)

    def _terminate(_number: int, _frame: object) -> None:
        """Record that a termination signal asked for cleanup."""
        flags["terminate"] = True

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, _terminate)
    signal.signal(signal.SIGCHLD, lambda _number, _frame: None)
    signal.set_wakeup_fd(write_fd)
    return read_fd


def _restore_signal_handlers(wake_fd: int) -> None:
    """Restore default dispositions and close the wake-up pipe."""
    signal.set_wakeup_fd(-1)
    for number in (
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGHUP,
        signal.SIGCHLD,
    ):
        signal.signal(number, signal.SIG_DFL)
    os.close(wake_fd)


def _supervise(
    awaiting: _Awaiting,
    request: _SpawnRequest,
    ledger: _Ledger,
) -> _Final:
    """Wait for the command, then clean up its subtree and report the result.

    *ledger* is created once by :func:`main` and shared with its exception
    handler, so a recovery after the command has been reaped can see that
    reap rather than treating the command as still running.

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


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the supervisor process.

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
        request = _prepare_run(descriptor_fd)
    except _StartupError as failure:
        _send(control, _failure(failure.stage, failure.error))
        return 70
    flags = {"terminate": False}
    wake_fd = _install_signal_handlers(flags)
    command: subprocess.Popen[bytes] | None = None
    ledger: _Ledger | None = None
    try:
        try:
            command = _spawn_command(request)
        except OSError as error:
            _send(control, _failure("spawn", error))
            return 70
        ledger = _Ledger(command_pid=command.pid)
        _send(control, {"type": "started", "pid": command.pid})
        _close_standard_streams(control.fileno())
        final = _supervise(_Awaiting(control, wake_fd, flags), request, ledger)
    except BaseException as error:  # ruff: ignore[blind-except] - the host must receive a terminal record before this process exits
        if command is not None and ledger is not None:
            # A supervision failure must not leave a command that was already
            # created running unsupervised. The ledger is the one supervision
            # used, so a command it already reaped is visible here and is
            # neither signalled again nor assumed alive.
            with contextlib.suppress(Exception):
                _cleanup(ledger, grace=request.grace, force=True)
            if ledger.status is None:
                # Cleanup could not reap the command; it is still this
                # supervisor's child, so its pid cannot have been recycled.
                with contextlib.suppress(OSError):
                    command.kill()
                with contextlib.suppress(Exception):
                    command.wait(timeout=_COMMAND_REAP_TIMEOUT_S)
        _send(control, _failure("supervision", error))
        return 70
    finally:
        _restore_signal_handlers(wake_fd)
    _send(control, final_message(final))
    control.close()
    return 0


__all__ = ["main"]
