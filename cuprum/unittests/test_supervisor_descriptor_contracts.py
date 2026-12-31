"""Descriptor-ownership contracts for supervisor startup and relocation.

The cases pin descriptor relocation, its cleanup on failure, and the retained
ownership of standard streams above the relocation floor.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import socket
import time

import pytest

from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_spawn import (
    _control_socket,
    _start_supervisor,
)
from cuprum._supervisor_spawn_request import _SupervisedSpawnConfig
from cuprum.unittests._supervisor_review_support import _linux_only, _posix_only

pytestmark = _posix_only


@_linux_only
def test_relocation_failure_releases_acquired_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure before the spawn closes the memfd, socket, and duplicate."""
    raw = os.open(os.devnull, os.O_RDONLY)
    calls: list[int] = []

    def above(fd: int) -> int:
        """Leave the memfd in place, then refuse the socket relocation."""
        calls.append(fd)
        if len(calls) > 1:
            os.close(fd)
            raise OSError(errno.EMFILE, "too many open files")
        return fd

    def create_memfd(*_args: object, **_kwargs: object) -> int:
        """Return the descriptor the test owns."""
        return raw

    sockets: list[socket.socket] = []
    real_socketpair = socket.socketpair

    def record_socketpair(
        *_args: object,
        **_kwargs: object,
    ) -> tuple[socket.socket, socket.socket]:
        """Return a real pair while recording both ends."""
        parent, child = real_socketpair()
        sockets.extend((parent, child))
        return parent, child

    config = _SupervisedSpawnConfig(
        argv=("true",),
        stdin=None,
        stdout=None,
        stderr=None,
        pipes=frozenset(),
        env=None,
        cwd=None,
        grace=0.1,
        clock=time.monotonic,
        inherited_environment={},
    )
    # Create the loop before recording socketpairs. asyncio's selector loop
    # makes its own wake-up pair when the loop runs, and recording that pair
    # first would let the assertion below pass on the loop's socket rather than
    # the supervisor's control socket.
    loop = asyncio.new_event_loop()
    monkeypatch.setattr("cuprum._supervisor_spawn.above_standard", above)
    monkeypatch.setattr(
        "cuprum._supervisor_spawn.os.memfd_create",
        create_memfd,
        raising=False,
    )
    monkeypatch.setattr(
        "cuprum._supervisor_spawn.socket.socketpair",
        record_socketpair,
    )
    try:
        with pytest.raises(OSError, match="too many open files"):
            loop.run_until_complete(_start_supervisor(config))
    finally:
        loop.close()

    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(raw)
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(calls[1])
    assert len(sockets) >= 2, (
        f"the supervisor must create a control pair; got {len(sockets)} sockets"
    )
    parent, child = sockets[0], sockets[1]
    assert parent.fileno() == -1, (
        "the parent control socket must be closed on a failed startup"
    )
    assert child.fileno() == -1, (
        "the child control socket must be closed or detached on a failed startup"
    )


def test_above_standard_leaves_high_descriptors_alone() -> None:
    """A descriptor already above the standard streams is not duplicated."""
    read_fd, write_fd = os.pipe()
    try:
        assert above_standard(read_fd) == read_fd, (
            "a high descriptor must keep its number"
        )
    finally:
        os.close(read_fd)
        os.close(write_fd)


@_posix_only
def test_control_socket_closes_the_request_descriptor_before_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing logger must not prevent the request descriptor's closure."""
    read_fd, write_fd = os.pipe()

    def fail_socketpair(*_args: object, **_kwargs: object) -> object:
        """Refuse the control socket pair."""
        raise OSError(errno.EMFILE, "no sockets")

    def fail_warning(*_args: object, **_kwargs: object) -> None:
        """Raise from the warning after the descriptor should be closed."""
        msg = "logger failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(
        "cuprum._supervisor_spawn.socket.socketpair",
        fail_socketpair,
    )
    monkeypatch.setattr(
        "cuprum._supervisor_spawn._LOGGER.warning",
        fail_warning,
    )
    try:
        with pytest.raises(RuntimeError, match="logger failed"):
            _control_socket(read_fd)
        with pytest.raises(OSError, match=r"Bad file descriptor"):
            os.fstat(read_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(read_fd)
        os.close(write_fd)


@_linux_only
def test_relocation_failure_closes_the_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A descriptor whose relocation fails is closed by the relocation rule."""
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr("cuprum._supervisor_fds._LAST_STANDARD_FD", read_fd)

    def fail(*_args: object) -> int:
        """Refuse the relocation."""
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr("cuprum._supervisor_fds.fcntl.fcntl", fail)

    try:
        with pytest.raises(OSError, match="too many open files"):
            above_standard(read_fd)
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(read_fd)
    finally:
        os.close(write_fd)
