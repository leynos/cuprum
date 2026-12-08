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

import fcntl
import os

_LAST_STANDARD_FD = 2


def above_standard(descriptor: int) -> int:
    """Move *descriptor* above the three standard streams when necessary.

    Returns
    -------
    int
        A descriptor number above 2. The original descriptor is closed when it
        had to be relocated.
    """
    if descriptor > _LAST_STANDARD_FD:
        return descriptor
    relocated = fcntl.fcntl(
        descriptor,
        fcntl.F_DUPFD_CLOEXEC,
        _LAST_STANDARD_FD + 1,
    )
    os.close(descriptor)
    return relocated


__all__ = ["above_standard"]
