"""Route host signal requests through the supervised control channel.

The host protocol can request graceful or forced descendant cleanup. If that
request cannot reach the supervisor, this unit falls back to signalling the
supervisor process itself so the owning teardown can still make progress.
"""

from __future__ import annotations

import contextlib
import signal as signal_module
import typing as typ

from cuprum._supervisor_channel import send_terminate_request

if typ.TYPE_CHECKING:
    import asyncio
    import socket


def _route_supervisor_signal(
    signal: int,
    *,
    control: socket.socket,
    delegate: asyncio.subprocess.Process,
) -> None:
    """Send supported signals through the channel with delegate fallback.

    Raises
    ------
    ValueError
        If *signal* is not one of the two signals represented by the protocol.
    """
    if signal not in {signal_module.SIGTERM, signal_module.SIGKILL}:
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS can deliver only "
            f"SIGTERM and SIGKILL, not signal {signal}"
        )
        raise ValueError(msg)
    force = signal == signal_module.SIGKILL
    try:
        send_terminate_request(control, force=force)
    except OSError:
        with contextlib.suppress(OSError):
            if force:
                delegate.kill()
            else:
                delegate.terminate()


__all__ = ["_route_supervisor_signal"]
