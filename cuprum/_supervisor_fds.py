"""Keep supervisor-internal descriptors out of the standard-stream slots.

A host that leaves one of its standard descriptors closed can make a memfd,
control socket, or wake-up pipe reuse that number. The command inherits the
run's stdio through descriptors 0, 1, and 2, so an internal descriptor there
would be replaced at the spawn or closed by the supervisor's stdio release.
This leaf keeps the relocation rule in one place for the host spawn and the
supervisor runtime.

Only the standard library is imported.
"""

from __future__ import annotations

import errno
import os

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is POSIX-only
    fcntl = None

_LAST_STANDARD_FD = 2


def above_standard(descriptor: int) -> int:
    """Move *descriptor* above the three standard streams when necessary.

    The function consumes the input descriptor and returns the descriptor the
    caller now owns and must close. When the input is already above 2 it is
    returned unchanged; otherwise it is duplicated above 2 and the input is
    closed. If relocation fails, the input is closed and the error propagates.

    Parameters
    ----------
    descriptor : int
        The open descriptor to keep out of the standard-stream slots. The
        function consumes it.

    Returns
    -------
    int
        A descriptor number above 2, which the caller must close. It may be
        the unchanged input descriptor.

    Raises
    ------
    RuntimeError
        If the host lacks ``fcntl``. The supervised policy is Linux-only, so
        this is defensive rather than a supported platform path.
    """
    if descriptor > _LAST_STANDARD_FD:
        return descriptor
    if fcntl is None:  # pragma: no cover - the policy is Linux-only
        os.close(descriptor)
        msg = "descriptor relocation requires fcntl"
        raise RuntimeError(msg)
    try:
        relocated = fcntl.fcntl(
            descriptor,
            fcntl.F_DUPFD_CLOEXEC,
            _LAST_STANDARD_FD + 1,
        )
    except BaseException:
        os.close(descriptor)
        raise
    os.close(descriptor)
    return relocated


def _close_descriptors(*descriptors: int) -> tuple[OSError, ...]:
    """Attempt each close once and retain unexpected failures in order."""
    failures: list[OSError] = []
    for descriptor in descriptors:
        if descriptor < 0:
            continue
        try:
            os.close(descriptor)
        except OSError as error:
            # Closed slots are normal on entry and during partial rollback.
            # Retrying a failed close could release a reused descriptor.
            if error.errno != errno.EBADF:
                failures.append(error)
    return tuple(failures)


__all__ = ["above_standard"]
