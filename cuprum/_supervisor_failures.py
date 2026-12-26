"""Turn a supervisor failure record into the host's exception.

The spawn handshake and the process wrapper both read supervisor records; the
mapping from a failure record to the exception a caller sees lives here so the
spawn module does not have to carry it.

Only the standard library is used.
"""

from __future__ import annotations

import logging
import os
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._supervisor_records import _Failure

_LOGGER = logging.getLogger(__name__)


def _spawn_error(failure: _Failure, number: int, argv: tuple[str, ...]) -> OSError:
    """Reconstruct the operating system error without losing release diagnostics."""
    filename = failure.filename
    if filename is None and argv:
        filename = argv[0]
    error = OSError(number, os.strerror(number), filename)
    if failure.close_errnos:
        error.add_note(f"supervisor close_errnos={failure.close_errnos}")
    return error


def _raise_failure(failure: _Failure, argv: tuple[str, ...]) -> typ.NoReturn:
    """Raise the error a supervisor failure record describes.

    Spawn failures preserve the command's errno and filename.

    Raises
    ------
    ValueError
        If the command arguments cannot be passed to the operating system.
    RuntimeError
        If supervision fails for any other reason.
    """
    if failure.stage in {"subreaper", "proc", "descriptor", "signals"}:
        _LOGGER.warning(
            "cuprum.supervisor_unavailable stage=%s errno=%r message=%s",
            failure.stage,
            failure.errno,
            failure.diagnostic,
        )
    if failure.stage == "spawn_input":
        raise ValueError(failure.diagnostic)
    if failure.stage == "spawn" and failure.errno is not None:
        error = _spawn_error(failure, failure.errno, argv)
        raise error
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS could not supervise the "
        f"command ({failure.stage}: {failure.diagnostic})"
    )
    raise RuntimeError(msg)


__all__ = ["_raise_failure"]
