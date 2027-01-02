"""Host-side stdio helpers for a supervised process handle.

Feeding stdin and releasing output descriptors are pipe operations, separate
from the wrapper's status settlement. Keeping them here leaves the wrapper
inside the module-size ceiling and gives ``communicate()`` and the failed
startup release one implementation to share.

Only the standard library is imported.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._process_owner_seams import _OutputTransportOwner
from cuprum._stream_transport import _stream_transport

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


async def _communicate_pipes(
    stdin: asyncio.StreamWriter | None,
    stdout: asyncio.StreamReader | None,
    stderr: asyncio.StreamReader | None,
    data: bytes | bytearray | memoryview | None,
) -> tuple[bytes, bytes]:
    """Feed stdin and join both readers, including on failure.

    Returns
    -------
    tuple[bytes, bytes]
        Captured output, retaining the delegate's absent-stream values.

    Raises
    ------
    ValueError
        If data is supplied without a stdin pipe.
    """
    if data is not None and stdin is None:
        msg = "stdin is not a pipe"
        raise ValueError(msg)
    stdout_task = asyncio.create_task(_read_stream(stdout))
    stderr_task = asyncio.create_task(_read_stream(stderr))
    try:
        if stdin is not None:
            await _feed_stdin(stdin, data)
        stdout_data, stderr_data = await asyncio.gather(stdout_task, stderr_task)
    finally:
        tasks = (stdout_task, stderr_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        # Retrieve both outcomes so a pending reader is joined even when
        # the other one raised; the original error still propagates.
        await asyncio.gather(*tasks, return_exceptions=True)
    return typ.cast("bytes", stdout_data), typ.cast("bytes", stderr_data)


def _close_output_transports(delegate: asyncio.subprocess.Process) -> None:
    """Release outputs through their owner or the underlying stream transports."""
    if isinstance(delegate, _OutputTransportOwner):
        delegate.close_output_transports()
        return
    _close_stream_transports(delegate.stdout, delegate.stderr)


def _release_failed_startup(delegate: asyncio.subprocess.Process) -> None:
    """Close the pipes a failed startup's supervisor delegate still holds."""
    stdin = delegate.stdin
    if stdin is not None and not stdin.is_closing():
        stdin.close()
    _close_output_transports(delegate)


__all__ = [
    "_close_output_transports",
    "_close_stream_transports",
    "_communicate_pipes",
    "_feed_stdin",
    "_read_stream",
    "_release_failed_startup",
]
