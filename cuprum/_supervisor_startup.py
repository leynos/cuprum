"""Validate the isolated supervisor startup before command creation."""

from __future__ import annotations

import ctypes
import os
import typing as typ

from cuprum._supervisor_cleanup import _require_matching_pid_namespace, _scan_children
from cuprum._supervisor_protocol import (
    _MAX_SPAWN_REQUEST_BYTES,
    _ProtocolError,
    _SpawnRequest,
    decode_spawn_request,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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
