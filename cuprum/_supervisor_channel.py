"""Read framed supervisor records from a non-blocking host socket.

The supervisor's control channel carries length-prefixed JSON records. This
module owns the host-side incremental reader, separate from the process wrapper
and from the spawn handshake so neither has to import the other: the wrapper
needs the reader, the spawn needs to construct it, and both would otherwise
pull in the whole spawn path while the teardown layer imports the wrapper.

Only the standard library and the protocol codec are used.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._supervisor_protocol import _FrameDecoder, encode_terminate

if typ.TYPE_CHECKING:
    import socket

_RECV_CHUNK_BYTES = 65536
_REQUEST_SEND_TIMEOUT_S = 0.5
_NON_BLOCKING = False


def send_terminate_request(control: socket.socket, *, force: bool) -> None:
    """Send one terminate request on the supervisor's control channel.

    The timeout bounds a channel whose peer has stopped reading; blocking mode
    is restored either way so the reader keeps its non-blocking contract.

    Parameters
    ----------
    control : socket.socket
        The non-blocking control-channel socket owned by the wrapper.
    force : bool
        Whether to request the forced ``SIGKILL`` phase immediately.

    Raises
    ------
    OSError
        If the request cannot be written.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError propagates from the socket calls.
    frame = encode_terminate(force=force)
    control.settimeout(_REQUEST_SEND_TIMEOUT_S)
    try:
        control.sendall(frame)
    finally:
        control.setblocking(_NON_BLOCKING)


class _AsyncFrameReader:
    """Read length-prefixed records from a non-blocking socket."""

    def __init__(self, control: socket.socket) -> None:
        """Record the socket and start an empty decode buffer."""
        self._control = control
        self._decoder = _FrameDecoder()
        self._pending: list[dict[str, object]] = []

    async def next_message(self) -> dict[str, object] | None:
        """Return the next record, or ``None`` at end of stream.

        Returns
        -------
        dict[str, object] | None
            The next record, or ``None`` once the supervisor has closed its
            end.
        """
        while not self._pending:
            data = await asyncio.get_running_loop().sock_recv(
                self._control,
                _RECV_CHUNK_BYTES,
            )
            if not data:
                return None
            self._pending.extend(self._decoder.feed(data))
        return self._pending.pop(0)


__all__ = ["_AsyncFrameReader", "send_terminate_request"]
