"""Decode retained worker handoffs and retire descriptor or guardian capabilities."""

from __future__ import annotations

import contextlib
import dataclasses as dc
import os
import select
import signal
import socket
import time
import typing as typ
from pathlib import Path

_MAX_MESSAGE = 64
_ACK = b"done"


class RetainedWorker(typ.Protocol):
    """The cleanup operations shared by a pidfd and an owning guardian."""

    pid: int

    def stop(self, deadline: float) -> None:
        """Retire the retained worker within the remaining operation budget."""
        ...

    def close(self) -> None:
        """Release the retained capability."""
        ...


@dc.dataclass(frozen=True, slots=True)
class _WorkerMessage:
    """One bounded ownership frame and any already-queued completion bytes."""

    mode: bytes
    pid: int
    pending: bytes


def remaining(deadline: float) -> float:
    """Return the unspent ownership budget, raising TimeoutError on expiry."""
    budget = deadline - time.monotonic()
    if budget <= 0:
        msg = "the fixture worker ownership deadline expired"
        raise TimeoutError(msg)
    return budget


def _read_message(channel: socket.socket, first: bytes, deadline: float) -> bytes:
    """Complete one bounded newline-framed ownership message."""
    data = first
    while b"\n" not in data:
        if len(data) >= _MAX_MESSAGE:
            msg = "the fixture worker ownership message is too long"
            raise ValueError(msg)
        channel.settimeout(remaining(deadline))
        chunk = channel.recv(_MAX_MESSAGE - len(data))
        if not chunk:
            msg = "the fixture worker ownership message was incomplete"
            raise ValueError(msg)
        data += chunk
    return data


def _decode_message(data: bytes, flags: int) -> _WorkerMessage:
    """Decode one ownership frame, refusing truncated capabilities."""
    frame, _delimiter, pending = data.partition(b"\n")
    mode, number = frame.split(b" ", 1)
    pid = int(number)
    if pid <= 0 or flags & getattr(socket, "MSG_CTRUNC", 0):
        msg = "the fixture worker ownership handoff is invalid"
        raise ValueError(msg)
    if mode == b"fd" and pending:
        msg = "the fixture sent data after its descriptor handoff"
        raise ValueError(msg)
    return _WorkerMessage(mode=mode, pid=pid, pending=pending)


def _validate_pidfd(descriptor: int, pid: int) -> None:
    """Require a transferred descriptor to pin the reported worker or its exit."""
    target = str(Path(f"/proc/self/fd/{descriptor}").readlink())
    info = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii")
    fields = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
    if target != "anon_inode:[pidfd]" or int(fields.get("Pid", "0")) not in {-1, pid}:
        msg = "the transferred descriptor does not identify the fixture worker"
        raise ValueError(msg)


def _signal_pidfd(descriptor: int, deadline: float) -> None:
    """Stop the pinned worker without consulting its numeric PID."""
    try:
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
    except ProcessLookupError:
        return
    poller = select.poll()
    poller.register(descriptor, select.POLLIN)
    if not poller.poll(max(1, int(remaining(deadline) * 1000))):
        msg = "the retained fixture worker survived SIGKILL"
        raise TimeoutError(msg)


@dc.dataclass(slots=True)
class _PidfdWorker:
    """Own the descriptor transferred while its worker identity was known."""

    pid: int
    descriptor: int

    def stop(self, deadline: float) -> None:
        """Signal this pinned process and observe its exit."""
        _signal_pidfd(self.descriptor, deadline)

    def close(self) -> None:
        """Release the worker descriptor."""
        os.close(self.descriptor)


def _request_guardian_stop(
    channel: socket.socket, reply: bytearray, deadline: float
) -> None:
    """Request cleanup only when the guardian has not already queued completion."""
    channel.settimeout(remaining(deadline))
    ready, _, _ = select.select([channel], [], [], 0)
    if not reply and not ready:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            channel.sendall(b"s")


def _read_guardian_reply(
    channel: socket.socket, reply: bytearray, deadline: float
) -> None:
    """Require cleanup confirmation from the retained owning connection."""
    while len(reply) < len(_ACK):
        channel.settimeout(remaining(deadline))
        chunk = channel.recv(len(_ACK) - len(reply))
        if not chunk:
            break
        reply.extend(chunk)
    if reply != _ACK:
        msg = "the fixture worker guardian did not confirm cleanup"
        raise ValueError(msg)


@dc.dataclass(slots=True)
class _GuardedWorker:
    """Keep the connection to the peer that owns an unreaped direct child."""

    pid: int
    channel: socket.socket
    reply: bytearray

    def stop(self, deadline: float) -> None:
        """Request or consume confirmed cleanup without signalling a PID."""
        _request_guardian_stop(self.channel, self.reply, deadline)
        _read_guardian_reply(self.channel, self.reply, deadline)

    def close(self) -> None:
        """Notify a waiting guardian of abandonment before releasing the socket."""
        with self.channel, contextlib.suppress(OSError):
            self.channel.shutdown(socket.SHUT_WR)


def _retain_capability(
    channel: socket.socket, message: _WorkerMessage, descriptors: list[int]
) -> RetainedWorker:
    """Transfer exactly one validated capability to its concrete owner."""
    if message.mode == b"fd" and len(descriptors) == 1:
        _validate_pidfd(descriptors[0], message.pid)
        inheritable = False
        os.set_inheritable(descriptors[0], inheritable)
        channel.close()
        return _PidfdWorker(message.pid, descriptors.pop())
    if message.mode == b"own" and not descriptors:
        return _GuardedWorker(message.pid, channel, bytearray(message.pending))
    msg = "the fixture did not transfer a retained worker capability"
    raise ValueError(msg)


def receive_worker(listener: socket.socket, deadline: float) -> RetainedWorker:
    """Receive one bounded handoff, closing all received resources on failure."""
    listener.settimeout(remaining(deadline))
    channel, _address = listener.accept()
    descriptors: list[int] = []
    try:
        channel.settimeout(remaining(deadline))
        flags = getattr(socket, "MSG_CMSG_CLOEXEC", 0)
        data, descriptors, received_flags, _ = socket.recv_fds(
            channel, _MAX_MESSAGE, 1, flags
        )
        data = _read_message(channel, data, deadline)
        message = _decode_message(data, received_flags)
        return _retain_capability(channel, message, descriptors)
    except BaseException:
        for descriptor in descriptors:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        channel.close()
        raise
