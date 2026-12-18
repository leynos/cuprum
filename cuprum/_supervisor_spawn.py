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
import dataclasses as dc
import json
import logging
import os
import socket
import sys
import time
import typing as typ
from pathlib import Path

from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._subprocess_timeout import _raise_timeout_expired, _TimeoutContext
from cuprum._supervisor_channel import _AsyncFrameReader
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_fds import above_standard
from cuprum._supervisor_handshake import _read_started
from cuprum._supervisor_protocol import (
    _MAX_SPAWN_REQUEST_BYTES,
    _PROTOCOL_VERSION,
    _Failure,
)
from cuprum._supervisor_reclaim import (
    _reclaim_supervisor,
    _ReclaimContext,
    report_reclaim,
)
from cuprum._wait4_spawn import DirectProcessConfig, spawn_direct_process

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._constants import PipeStream
    from cuprum._pipeline_types import _StageObservation
    from cuprum._supervisor_process import _SupervisedProcess

# The supervisor is a fresh interpreter that imports two small stdlib-only
# modules. Ten seconds admits a loaded host without hanging a broken one.
# Give a supervisor that already created the command time to read the forced
# request and clean the subtree before an attachment failure settles it.
_FAILURE_GRACE_S = 2.0
_LOGGER = logging.getLogger(__name__)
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
    observation: _StageObservation | None = None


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


def _request_descriptor() -> int:
    """Create the request memfd, logging a host refusal."""
    try:
        return above_standard(
            os.memfd_create(
                "cuprum-supervise",
                flags=os.MFD_CLOEXEC,
            )
        )
    except OSError as error:
        _LOGGER.warning(
            "cuprum.supervisor_unavailable stage=memfd errno=%r",
            error.errno,
        )
        raise


def _control_socket(descriptor_fd: int) -> tuple[socket.socket, socket.socket]:
    """Create the control socket pair, closing the memfd if it fails."""
    try:
        return socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError as error:
        _LOGGER.warning(
            "cuprum.supervisor_unavailable stage=socketpair errno=%r",
            error.errno,
        )
        os.close(descriptor_fd)
        raise
    except BaseException:
        os.close(descriptor_fd)
        raise


def _open_channel() -> tuple[int, socket.socket, int]:
    """Open the request memfd and control socket.

    Returns
    -------
    tuple[int, socket.socket, int]
        The request descriptor, the host control socket, and the child's
        detached descriptor.

    Raises
    ------
    OSError
        If the host cannot create either descriptor.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError propagates from memfd and socketpair.
    descriptor_fd = _request_descriptor()
    parent_sock, child_sock = _control_socket(descriptor_fd)
    try:
        child_fd = above_standard(child_sock.detach())
    except BaseException:
        parent_sock.close()
        os.close(descriptor_fd)
        raise
    return descriptor_fd, parent_sock, child_fd


async def _spawn_attached_supervisor(
    config: _SupervisedSpawnConfig,
    descriptor_fd: int,
    child_fd: int,
    parent_sock: socket.socket,
) -> asyncio.subprocess.Process:
    """Write the request and spawn a supervisor attached to the channel.

    A spawn that fails leaves no process to reclaim: ``spawn_direct_process``
    either returns a started supervisor or reports the failure after its own
    reclamation, so this frame's only cleanup is the channel's.

    Returns
    -------
    asyncio.subprocess.Process
        The started supervisor.
    """
    try:
        _write_all(descriptor_fd, _spawn_request_payload(config))
        os.lseek(descriptor_fd, 0, os.SEEK_SET)
        return await spawn_direct_process(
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
        parent_sock.close()
        raise


async def _start_supervisor(
    config: _SupervisedSpawnConfig,
) -> tuple[asyncio.subprocess.Process, socket.socket]:
    """Create the supervisor process and its control channel.

    Returns
    -------
    tuple[asyncio.subprocess.Process, socket.socket]
        The supervisor process and the host's end of the control socket.
    """
    descriptor_fd, parent_sock, child_fd = _open_channel()
    try:
        delegate = await _spawn_attached_supervisor(
            config,
            descriptor_fd,
            child_fd,
            parent_sock,
        )
    finally:
        os.close(child_fd)
        os.close(descriptor_fd)
    return delegate, parent_sock


async def _start_with_deadline(
    config: _SupervisedSpawnConfig,
) -> tuple[asyncio.subprocess.Process, socket.socket]:
    """Start a supervisor within the remaining run budget.

    Returns
    -------
    tuple[asyncio.subprocess.Process, socket.socket]
        The supervisor process and the host's control socket.

    Raises
    ------
    TimeoutExpired
        If the remaining budget expires during interruptible startup.
    """  # ruff: ignore[docstring-extraneous-exception] - TimeoutExpired is raised by _raise_timeout_expired.
    startup_timeout = None
    if config.deadline is not None:
        startup_timeout = max(0.0, config.deadline - config.clock())
    try:
        return await asyncio.wait_for(
            _start_supervisor(config),
            startup_timeout,
        )
    except TimeoutError as error:
        _raise_timeout_expired(
            _TimeoutContext(
                cmd_argv=config.argv,
                timeout=(
                    config.configured_timeout
                    if config.configured_timeout is not None
                    else max(0.0, startup_timeout or 0.0)
                ),
                stdout=None,
                stderr=None,
            ),
            error,
        )


@dc.dataclass(slots=True)
class _StartupFacts:
    """What the handshake established before a startup failed.

    ``command_existed`` turns true only once the started record is read.
    ``pre_command_failure`` is set when the supervisor reported a failure
    from a stage that precedes any command, which is the only evidence that
    no subtree exists; a silent exit with neither is an unknown outcome.
    """

    command_existed: bool = False
    pre_command_failure: bool = False


@dc.dataclass(slots=True)
class _FailedStartup:
    """The resources and facts one failed-startup reclaim needs."""

    delegate: asyncio.subprocess.Process
    parent_sock: socket.socket
    reader: _AsyncFrameReader
    config: _SupervisedSpawnConfig
    facts: _StartupFacts


async def _reclaim_unstarted_supervisor(failed: _FailedStartup) -> None:
    """Release a failed startup's resources and reclaim its supervisor."""
    from cuprum._supervisor_pipes import _release_failed_startup

    # Release abandoned stdio before waiting: asyncio's wait is also
    # pipe completion, and a descendant holding stdout open would keep
    # the reclaim wait pending past the supervisor's exit.
    _release_failed_startup(failed.delegate)
    try:
        result = await _shielded_cleanup(
            _reclaim_supervisor(
                failed.delegate,
                failed.parent_sock,
                context=_ReclaimContext(
                    observation=failed.config.observation,
                    reader=failed.reader,
                    command_existed=failed.facts.command_existed,
                    pre_command_failure=failed.facts.pre_command_failure,
                ),
            )
        )
        report_reclaim(result)
    finally:
        failed.parent_sock.close()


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
    from cuprum._supervisor_process import _SupervisedProcess

    delegate, parent_sock = await _start_with_deadline(config)
    parent_sock.setblocking(_NON_BLOCKING)
    reader = _AsyncFrameReader(parent_sock)
    completed = False
    facts = _StartupFacts()
    try:
        startup_timeout = None
        if config.deadline is not None:
            startup_timeout = config.deadline - config.clock()
        outcome = await _read_started(
            reader,
            config.argv,
            startup_timeout=startup_timeout,
            configured_timeout=config.configured_timeout,
        )
        if isinstance(outcome, _Failure):
            facts.pre_command_failure = outcome.is_pre_command
            _raise_failure(outcome, config.argv)
        facts.command_existed = True
        completed = True
        process = _SupervisedProcess(
            delegate,
            parent_sock,
            reader,
            outcome.pid,
        )
        process.configure(observation=config.observation, grace=config.grace)
        return process
    finally:
        if not completed:
            await _reclaim_unstarted_supervisor(
                _FailedStartup(delegate, parent_sock, reader, config, facts)
            )


__all__ = ["_SupervisedSpawnConfig", "spawn_supervised_process"]
