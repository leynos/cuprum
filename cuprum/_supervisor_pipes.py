"""Host-side stdio helpers for a supervised process handle.

Feeding stdin and releasing output descriptors are pipe operations, separate
from the wrapper's status settlement. Keeping them here leaves the wrapper
inside the module-size ceiling and gives ``communicate()`` and the failed
startup release one implementation to share.

Only the standard library is imported.
"""

from __future__ import annotations

import logging
import typing as typ

from cuprum._process_owner_seams import _OutputTransportOwner
from cuprum._stream_transport import _stream_transport

if typ.TYPE_CHECKING:
    import asyncio

_LOGGER = logging.getLogger(__name__)


async def _read_stream(
    stream: asyncio.StreamReader | None,
) -> bytes | None:
    """Return every byte from *stream*, or ``None`` when it is absent."""
    if stream is None:
        return None
    return await stream.read()


async def _feed_stdin(
    stdin: asyncio.StreamWriter,
    data: bytes | bytearray | memoryview | None,
) -> None:
    """Write *data*, close *stdin*, and report an early close."""
    try:
        if data is not None:
            stdin.write(data)
            await stdin.drain()
    except (BrokenPipeError, ConnectionResetError) as error:
        _LOGGER.warning(
            "cuprum.supervised_stdin_closed error=%r; the command closed "
            "stdin before the write completed",
            error,
        )
    finally:
        stdin.close()


def _close_stream_transports(
    stdout: asyncio.StreamReader | None,
    stderr: asyncio.StreamReader | None,
) -> None:
    """Close the asyncio transports behind two output streams."""
    for stream in (stdout, stderr):
        if stream is None:
            continue
        transport = _stream_transport(stream)
        close_transport = getattr(transport, "close", None)
        if callable(close_transport):
            close_transport()


def _release_failed_startup(delegate: asyncio.subprocess.Process) -> None:
    """Close the pipes a failed startup's supervisor delegate still holds."""
    stdin = delegate.stdin
    if stdin is not None and not stdin.is_closing():
        stdin.close()
    if isinstance(delegate, _OutputTransportOwner):
        delegate.close_output_transports()
        return
    _close_stream_transports(delegate.stdout, delegate.stderr)


__all__ = [
    "_close_stream_transports",
    "_feed_stdin",
    "_read_stream",
    "_release_failed_startup",
]
