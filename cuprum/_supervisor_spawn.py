"""Spawn the per-run Linux supervisor and wait for its command to start.

One supervised run has two processes. The host's direct child is a dedicated
Linux supervisor; the command the caller asked for is that supervisor's child.
The supervisor inherits the run's stdio and receives the command's argv,
environment, working directory, and cleanup grace through a memfd, so the
command reaches exactly the descriptors and inputs an ordinary spawn would have
given it.

A startup that fails before the command exists must leave nothing behind: the
supervisor is stopped and reaped, the control socket is closed, and the caller
receives a clear error. A command that the supervisor could not create keeps
its ordinary errno, so a missing executable is still ``FileNotFoundError``.
"""

from __future__ import annotations

import dataclasses as dc
import json
import os
import socket
import sys
import time
import typing as typ
from pathlib import Path

from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._supervisor_channel import _AsyncFrameReader
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_handshake import _read_started, _reclaim_supervisor
from cuprum._supervisor_protocol import (
    _MAX_SPAWN_REQUEST_BYTES,
    _PROTOCOL_VERSION,
)
from cuprum._wait4_spawn import DirectProcessConfig, spawn_direct_process

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

    from cuprum._constants import PipeStream
    from cuprum._supervisor_process import _SupervisedProcess

# The supervisor is a fresh interpreter that imports two small stdlib-only
# modules. Ten seconds admits a loaded host without hanging a broken one.
# Give a supervisor that already created the command time to read the forced
# request and clean the subtree before an attachment failure settles it.
_FAILURE_GRACE_S = 2.0
_NON_BLOCKING = False


@dc.dataclass(frozen=True, slots=True)
class _SupervisedSpawnConfig:
    """Everything the supervisor needs to reproduce an ordinary spawn."""

    argv: tuple[str, ...]
    stdin: int | None
    stdout: int | None
    stderr: int | None
    pipes: frozenset[PipeStream]
    env: cabc.Mapping[str, str] | None
    cwd: str | None
    grace: float
    deadline: float | None = None
    clock: cabc.Callable[[], float] = time.monotonic
    configured_timeout: float | None = None


def _spawn_request_payload(config: _SupervisedSpawnConfig) -> bytes:
    """Encode the unframed spawn request written into the supervisor's memfd.

    Returns
    -------
    bytes
        The JSON payload the supervisor decodes.

    Raises
    ------
    ValueError
        If the encoded request exceeds the protocol's request-size limit.
    """
    payload = json.dumps(
        {
            "version": _PROTOCOL_VERSION,
            "argv": list(config.argv),
            "env": (
                None
                if config.env is None
                else [list(item) for item in config.env.items()]
            ),
            "cwd": config.cwd,
            "grace": config.grace,
        },
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    if len(payload) > _MAX_SPAWN_REQUEST_BYTES:
        msg = f"the supervised spawn request exceeds {_MAX_SPAWN_REQUEST_BYTES} bytes"
        raise ValueError(msg)
    return payload


def _write_all(descriptor: int, data: bytes) -> None:
    """Write *data* completely to *descriptor*."""
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        view = view[written:]


def _supervisor_argv(descriptor_fd: int, control_fd: int) -> tuple[str, ...]:
    """Return the argv that starts the supervisor for one run."""
    script = Path(__file__).with_name("_supervise.py")
    return (
        sys.executable,
        # Isolated and without site: startup hooks and PYTHON* settings must
        # not print into the command's inherited stdio before it starts.
        "-I",
        "-S",
        str(script),
        f"--descriptor-fd={descriptor_fd}",
        f"--control-fd={control_fd}",
    )


async def _start_supervisor(
    config: _SupervisedSpawnConfig,
) -> tuple[asyncio.subprocess.Process, socket.socket]:
    """Create the supervisor process and its control channel.

    Returns
    -------
    tuple[asyncio.subprocess.Process, socket.socket]
        The supervisor process and the host's end of the control socket.

    Raises
    ------
    OSError
        If the supervisor could not be created.
    RuntimeError
        If the supervisor could not establish child subreaping.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError and RuntimeError propagate from the spawn and reclaim.
    descriptor_fd = above_standard(
        os.memfd_create(
            "cuprum-supervise",
            flags=os.MFD_CLOEXEC,
        )
    )
    try:
        parent_sock, child_sock = socket.socketpair(
            socket.AF_UNIX,
            socket.SOCK_STREAM,
        )
    except BaseException:
        os.close(descriptor_fd)
        raise
    try:
        child_fd = above_standard(child_sock.detach())
    except BaseException:
        parent_sock.close()
        os.close(descriptor_fd)
        raise
    delegate: asyncio.subprocess.Process | None = None
    try:
        _write_all(descriptor_fd, _spawn_request_payload(config))
        os.lseek(descriptor_fd, 0, os.SEEK_SET)
        delegate = await spawn_direct_process(
            DirectProcessConfig(
                argv=_supervisor_argv(descriptor_fd, child_fd),
                stdin=config.stdin,
                stdout=config.stdout,
                stderr=config.stderr,
                env=None,
                cwd=None,
                pipes=config.pipes,
                pass_fds=(descriptor_fd, child_fd),
                cleanup_control_fd=parent_sock.fileno(),
                failure_grace_s=_FAILURE_GRACE_S,
            )
        )
    except BaseException:
        if delegate is not None:
            await _reclaim_supervisor(delegate, parent_sock)
        parent_sock.close()
        raise
    finally:
        os.close(child_fd)
        os.close(descriptor_fd)
    return delegate, parent_sock


async def spawn_supervised_process(
    config: _SupervisedSpawnConfig,
) -> _SupervisedProcess:
    """Spawn a supervisor for *config* and wait for its command to start.

    Parameters
    ----------
    config:
        The command, stdio, environment, and grace an ordinary spawn would use.

    Returns
    -------
    _SupervisedProcess
        The process handle reporting the command's identity and result.

    Raises
    ------
    OSError
        If the command could not be created.
    RuntimeError
        If the supervisor could not establish child subreaping or did not
        report a started command.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError and RuntimeError propagate from the spawn and handshake.
    # Imported here to avoid a cycle with the process module.
    from cuprum._supervisor_pipes import _release_failed_startup
    from cuprum._supervisor_process import _SupervisedProcess

    delegate, parent_sock = await _start_supervisor(config)
    parent_sock.setblocking(_NON_BLOCKING)
    reader = _AsyncFrameReader(parent_sock)
    completed = False
    try:
        startup_timeout = None
        if config.deadline is not None:
            startup_timeout = config.deadline - config.clock()
        started = await _read_started(
            reader,
            config.argv,
            startup_timeout=startup_timeout,
            configured_timeout=config.configured_timeout,
        )
        completed = True
        process = _SupervisedProcess(
            delegate,
            parent_sock,
            reader,
            started.pid,
        )
        process.set_cleanup_grace(config.grace)
        return process
    finally:
        if not completed:
            # Release abandoned stdio before waiting: asyncio's wait is also
            # pipe completion, and a descendant holding stdout open would keep
            # the reclaim wait pending past the supervisor's exit.
            _release_failed_startup(delegate)
            try:
                await _shielded_cleanup(_reclaim_supervisor(delegate, parent_sock))
            finally:
                parent_sock.close()


__all__ = ["_SupervisedSpawnConfig", "spawn_supervised_process"]
