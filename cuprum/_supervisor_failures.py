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
    if failure.stage in {"subreaper", "proc", "descriptor"}:
        _LOGGER.warning(
            "cuprum.supervisor_unavailable stage=%s errno=%r message=%s",
            failure.stage,
            failure.errno,
            failure.message,
        )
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


__all__ = ["_raise_failure"]
