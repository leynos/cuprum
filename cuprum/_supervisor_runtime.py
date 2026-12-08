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
import dataclasses as dc
import fcntl
import os
import select
import signal
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import] - argv is validated; shell=False is passed explicitly.
import sys
import typing as typ

from cuprum._supervisor_cleanup import _cleanup, _final, _Ledger, _reap
from cuprum._supervisor_protocol import (
    _Final,
    _FrameDecoder,
    _ProtocolError,
    _SpawnRequest,
    decode_spawn_request,
    encode_frame,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# From ``linux/prctl.h``; stable across kernel versions.
_PR_SET_CHILD_SUBREAPER = 36
_DRAIN_INTERVAL_S = 0.1
# The three descriptors every child inherits.
_LAST_STANDARD_FD = 2


def _set_subreaper() -> None:
    """Make this dedicated supervisor a child subreaper.

    Raises
    ------
    OSError
        If the kernel refuses the request.
    """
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


def _above_standard(descriptor: int) -> int:
    """Move *descriptor* above the three standard streams when necessary.

    A host that has closed one of its own standard descriptors can make the
    control socket the next free number. The command inherits descriptors 0, 1,
    and 2, so a control socket numbered there would leak into the command; a
    descriptor above 2 is closed by the command spawn's ``close_fds``.

    Returns
    -------
    int
        A descriptor number above 2.
    """
    if descriptor > _LAST_STANDARD_FD:
        return descriptor
    relocated = fcntl.fcntl(
        descriptor,
        fcntl.F_DUPFD_CLOEXEC,
        _LAST_STANDARD_FD + 1,
    )
    os.close(descriptor)
    return relocated


def _read_spawn_request(descriptor_fd: int) -> _SpawnRequest:
    """Read and validate the spawn request from its memfd.

    Returns
    -------
    _SpawnRequest
        The validated request.
    """
    chunks: list[bytes] = []
    while chunk := os.read(descriptor_fd, 65536):
        chunks.append(chunk)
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


@dc.dataclass(frozen=True, slots=True)
class _Awaiting:
    """The control channel and signal state used while the command runs."""

    control: socket.socket
    wake_fd: int
    flags: dict[str, bool]


@dc.dataclass(slots=True)
class _Received:
    """The requests decoded so far and the decoder that produced them."""

    decoder: _FrameDecoder = dc.field(default_factory=_FrameDecoder)
    messages: list[dict[str, object]] = dc.field(default_factory=list)


def _read_control(awaiting: _Awaiting, received: _Received) -> None:
    """Read one available control batch and record its requests.

    End of stream and a ``terminate`` request both set the termination flag;
    the requests themselves are retained so the forced phase can be chosen.
    """
    try:
        data = awaiting.control.recv(65536)
    except OSError:
        data = b""
    if not data:
        awaiting.flags["terminate"] = True
        return
    try:
        messages = received.decoder.feed(data)
    except _ProtocolError:
        # A corrupt frame cannot be interpreted, but the command still exists.
        # Treat it like a host that disappeared so cleanup runs rather than
        # leaving the subtree behind.
        awaiting.flags["terminate"] = True
        return
    received.messages.extend(messages)
    if any(message.get("type") == "terminate" for message in messages):
        awaiting.flags["terminate"] = True


def _await_command(
    awaiting: _Awaiting,
    ledger: _Ledger,
    received: _Received,
) -> None:
    """Observe control traffic and child exits until the command ends."""
    while ledger.status is None and not awaiting.flags["terminate"]:
        readable, _, _ = select.select(
            [awaiting.control, awaiting.wake_fd],
            [],
            [],
            _DRAIN_INTERVAL_S,
        )
        if awaiting.control in readable:
            _read_control(awaiting, received)
        if awaiting.wake_fd in readable:
            with contextlib.suppress(OSError):
                os.read(awaiting.wake_fd, 4096)
        with contextlib.suppress(OSError):
            _reap(ledger)


def _is_forced_terminate(message: cabc.Mapping[str, object]) -> bool:
    """Report whether one request asks for an immediate forced cleanup."""
    return message.get("type") == "terminate" and bool(message.get("force", False))


def _force_requested(messages: cabc.Iterable[cabc.Mapping[str, object]]) -> bool:
    """Report whether any received request asks for immediate cleanup."""
    return any(_is_forced_terminate(message) for message in messages)


def _supervise(
    awaiting: _Awaiting,
    request: _SpawnRequest,
    command: subprocess.Popen[bytes],
) -> _Final:
    """Wait for the command, then clean up its subtree and report the result.

    Returns
    -------
    _Final
        The record describing the command and the cleanup.
    """
    ledger = _Ledger(command_pid=command.pid)
    received = _Received()
    _await_command(awaiting, ledger, received)
    cleanup = _cleanup(
        ledger,
        grace=request.grace,
        force=_force_requested(received.messages),
    )
    return _final(ledger, cleanup)


def final_message(record: _Final) -> dict[str, object]:
    """Render a final record as its wire message.

    Returns
    -------
    dict[str, object]
        The wire message the host decodes.
    """
    usage = record.usage
    return {
        "type": "final",
        "status": record.status,
        "exit_code": record.exit_code,
        "usage": None if usage is None else dc.asdict(usage),
        "survivors": list(record.survivors),
        "signals_failed": list(record.signals_failed),
        "reap_failures": list(record.reap_failures),
        "budget_expired": record.budget_expired,
        "elapsed_s": record.elapsed_s,
    }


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
    }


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
    control = socket.socket(fileno=_above_standard(control_fd))
    try:
        _set_subreaper()
    except OSError as error:
        _send(control, _failure("subreaper", error))
        return 70
    try:
        request = _read_spawn_request(descriptor_fd)
    except (OSError, _ProtocolError) as error:
        _send(control, _failure("descriptor", error))
        return 70
    flags = {"terminate": False}
    wake_fd = _install_signal_handlers(flags)
    try:
        try:
            command = _spawn_command(request)
        except OSError as error:
            _send(control, _failure("spawn", error))
            return 70
        _send(control, {"type": "started", "pid": command.pid})
        _close_standard_streams(control.fileno())
        final = _supervise(_Awaiting(control, wake_fd, flags), request, command)
    except BaseException as error:  # ruff: ignore[blind-except] - the host must receive a terminal record before this process exits
        _send(control, _failure("supervision", error))
        return 70
    finally:
        _restore_signal_handlers(wake_fd)
    _send(control, final_message(final))
    control.close()
    return 0


__all__ = ["main"]
