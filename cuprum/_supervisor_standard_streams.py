"""Release the isolated supervisor's inherited standard-stream descriptors."""

from __future__ import annotations

from cuprum._supervisor_fds import _LAST_STANDARD_FD, _close_descriptors


def close_standard_streams(protected: int) -> tuple[OSError, ...]:
    """Release inherited stream copies, preserving the control channel.

    Returns
    -------
    tuple[OSError, ...]
        Unexpected close failures. Never log to inherited stderr here because
        it belongs to the command and may itself have already closed.
    """
    streams = range(_LAST_STANDARD_FD + 1)
    return _close_descriptors(*(fd for fd in streams if fd != protected))
