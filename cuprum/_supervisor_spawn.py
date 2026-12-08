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

import asyncio
import contextlib
import dataclasses as dc
import json
import os
import socket
import sys
import typing as typ
from pathlib import Path

from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._supervisor_channel import _AsyncFrameReader, send_terminate_request
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_protocol import (
    _PROTOCOL_VERSION,
    _Failure,
    _ProtocolError,
    _Started,
    decode_record,
)
from cuprum._wait4_spawn import DirectProcessConfig, spawn_direct_process

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._constants import PipeStream
    from cuprum._supervisor_process import _SupervisedProcess

# The supervisor is a fresh interpreter that imports two small stdlib-only
# modules. Ten seconds admits a loaded host without hanging a broken one.
_START_TIMEOUT_S = 10.0
_RECLAIM_TIMEOUT_S = 2.0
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


def _spawn_request_payload(config: _SupervisedSpawnConfig) -> bytes:
    """Encode the unframed spawn request written into the supervisor's memfd.

    Returns
    -------
    bytes
        The JSON payload the supervisor decodes.
    """
    return json.dumps(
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
        "-P",
        str(script),
        f"--descriptor-fd={descriptor_fd}",
        f"--control-fd={control_fd}",
    )


def _request_termination(control: socket.socket) -> None:
    """Ask a supervisor to clean up, ignoring a channel that is already gone.

    The frame is buffered if the supervisor is still starting, so it is read
    once the supervisor reaches its wait loop and cleans up the command it may
    already have created.
    """
    with contextlib.suppress(OSError):
        send_terminate_request(control, force=True)


async def _reclaim_supervisor(
    delegate: asyncio.subprocess.Process,
    control: socket.socket | None = None,
) -> int | None:
    """Stop and reap a supervisor whose startup did not produce a command.

    A forced terminate request is sent before the wait, so a supervisor that
    already created the command cleans it up instead of being killed with the
    command still running. ``SIGKILL`` remains the last resort for a supervisor
    that does not settle.

    Returns
    -------
    int | None
        The supervisor's status, or ``None`` when it could not be reaped.
    """
    if control is not None:
        _request_termination(control)
    try:
        return await asyncio.wait_for(delegate.wait(), _RECLAIM_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(OSError):
            delegate.kill()
        try:
            return await asyncio.wait_for(delegate.wait(), _RECLAIM_TIMEOUT_S)
        except TimeoutError:
            return None


def _raise_failure(failure: _Failure, argv: tuple[str, ...]) -> typ.NoReturn:
    """Raise the error a supervisor failure record describes.

    Raises
    ------
    OSError
        If the supervisor could not create the command; the errno is the
        command's own, so a missing executable is ``FileNotFoundError``.
    RuntimeError
        If the supervisor could not establish child subreaping, read its
        request, or supervise for any other reason.
    """
    if failure.stage == "spawn" and failure.errno is not None:
        filename = failure.filename
        if filename is None:
            filename = argv[0] if argv else None
        raise OSError(
            failure.errno,
            os.strerror(failure.errno),
            filename,
        )
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS could not supervise the "
        f"command ({failure.stage}: {failure.message})"
    )
    raise RuntimeError(msg)


async def _read_first_message(
    reader: _AsyncFrameReader,
) -> dict[str, object] | None:
    """Read the supervisor's first framed record.

    Returns
    -------
    dict[str, object] | None
        The record, or ``None`` at end of stream.

    Raises
    ------
    RuntimeError
        If the handshake times out or the control channel fails.
    """
    try:
        return await asyncio.wait_for(reader.next_message(), _START_TIMEOUT_S)
    except TimeoutError as error:
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor did not "
            "report a started command"
        )
        raise RuntimeError(msg) from error
    except (_ProtocolError, OSError) as error:
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor control "
            f"channel failed: {error}"
        )
        raise RuntimeError(msg) from error


def _require_started(
    message: dict[str, object] | None,
    argv: tuple[str, ...],
) -> _Started:
    """Decode the first record and require a started announcement.

    Returns
    -------
    _Started
        The started record naming the command.

    Raises
    ------
    OSError
        If the supervisor could not create the command.
    RuntimeError
        If the supervisor exited early or the record is not a started
        announcement.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError is raised by _raise_failure.
    if message is None:
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor exited "
            "before reporting a started command"
        )
        raise RuntimeError(msg)
    try:
        record = decode_record(message)
    except _ProtocolError as error:
        msg = "ProcessGroupPolicy.SUPERVISE_DESCENDANTS sent an invalid control record"
        raise RuntimeError(msg) from error
    if isinstance(record, _Started):
        return record
    if isinstance(record, _Failure):
        _raise_failure(record, argv)
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor reported a "
        "terminal record before starting a command"
    )
    raise RuntimeError(msg)


async def _read_started(
    reader: _AsyncFrameReader,
    argv: tuple[str, ...],
) -> _Started:
    """Read the supervisor's first record and require a started command.

    Returns
    -------
    _Started
        The started record naming the command.

    Raises
    ------
    OSError
        If the supervisor could not create the command.
    RuntimeError
        If the channel failed, the supervisor exited early, or the record is
        not a started announcement.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError and RuntimeError propagate from the readers.
    message = await _read_first_message(reader)
    return _require_started(message, argv)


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


def _release_failed_startup(delegate: asyncio.subprocess.Process) -> None:
    """Close the pipes attached to a supervisor that never handed back."""
    stdin = delegate.stdin
    if stdin is not None and not stdin.is_closing():
        stdin.close()
    close_outputs = getattr(delegate, "close_output_transports", None)
    if callable(close_outputs):
        close_outputs()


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
    from cuprum._supervisor_process import _SupervisedProcess

    delegate, parent_sock = await _start_supervisor(config)
    parent_sock.setblocking(_NON_BLOCKING)
    reader = _AsyncFrameReader(parent_sock)
    completed = False
    try:
        started = await _read_started(reader, config.argv)
        completed = True
        return _SupervisedProcess(delegate, parent_sock, reader, started.pid)
    finally:
        if not completed:
            try:
                await _shielded_cleanup(_reclaim_supervisor(delegate, parent_sock))
            finally:
                parent_sock.close()
                _release_failed_startup(delegate)


__all__ = ["_SupervisedSpawnConfig", "spawn_supervised_process"]
