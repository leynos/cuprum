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

from cuprum._supervisor_protocol import _FrameDecoder

if typ.TYPE_CHECKING:
    import socket

_RECV_CHUNK_BYTES = 65536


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


__all__ = ["_AsyncFrameReader"]
