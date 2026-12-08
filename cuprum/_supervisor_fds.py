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

import os
import typing as typ

if typ.TYPE_CHECKING:
    import socket

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is POSIX-only
    fcntl = None

_LAST_STANDARD_FD = 2


def above_standard(descriptor: int) -> int:
    """Move *descriptor* above the three standard streams when necessary.

    Returns
    -------
    int
        A descriptor number above 2. The original descriptor is closed when it
        had to be relocated.

    Raises
    ------
    RuntimeError
        If the host lacks ``fcntl``. The supervised policy is Linux-only, so
        this is defensive rather than a supported platform path.
    """
    if descriptor > _LAST_STANDARD_FD:
        return descriptor
    if fcntl is None:  # pragma: no cover - the policy is Linux-only
        msg = "descriptor relocation requires fcntl"
        raise RuntimeError(msg)
    relocated = fcntl.fcntl(
        descriptor,
        fcntl.F_DUPFD_CLOEXEC,
        _LAST_STANDARD_FD + 1,
    )
    os.close(descriptor)
    return relocated


def socket_descriptor(sock: socket.socket) -> int:
    """Detach *sock* and return a descriptor above the standard streams.

    ``detach`` releases the socket object's ownership before the relocation
    runs, so a failed relocation must close the raw descriptor here; the
    caller never receives it.

    Returns
    -------
    int
        The detached descriptor, relocated above 2.

    Raises
    ------
    OSError
        If the descriptor cannot be relocated.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError propagates from above_standard.
    raw = sock.detach()
    try:
        return above_standard(raw)
    except BaseException:
        os.close(raw)
        raise


__all__ = ["above_standard", "socket_descriptor"]
