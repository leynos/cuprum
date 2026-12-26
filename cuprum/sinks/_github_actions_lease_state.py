"""Track annotation leases and eventual settlement on GitHub Actions.

The lease adapter uses this state to serialize writes and notify session close
when in-flight annotations finish.
"""

from __future__ import annotations

import threading
import typing as typ

type _FrameBlock = tuple[str, ...]


class _DestinationLease:
    """The shared lease state for one output destination object."""

    __slots__ = (
        "deferred",
        "destination",
        "holders",
        "lock",
        "retired",
        "settled",
        "state_lock",
        "token",
    )

    def __init__(self, destination: typ.IO[str]) -> None:
        """Record the destination and start an unheld lease."""
        self.destination = destination
        # Serializes frame publication for this destination.
        self.lock = threading.Lock()
        # Guards the deferred queue and the retired flag; held only briefly.
        self.state_lock = threading.Lock()
        self.token = ""
        self.holders = 0
        self.deferred: list[_FrameBlock] = []
        self.retired = False
        self.settled = threading.Event()
