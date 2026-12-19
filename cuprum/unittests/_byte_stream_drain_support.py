"""Shared fixtures for the live-byte drain unit tests.

The drain's delivery and closure contracts, and its refusal, failure, and
cancellation contracts, live in separate test modules so each stays cohesive
and inside the module-length budget. Both need the same payload, the same child
sources, and the same await bound, so those live here.

The payload must exceed the whole unread slack — the live queue, asyncio's
transport buffer, and the operating system's pipe. The supervised sequential
control in ``test_live_byte_drain_scenarios.py`` proves that on the host the
suite runs on, so the constant is never the only evidence.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import typing as typ

from cuprum import StdinStream
from cuprum._byte_stream.claim import _StreamClaim
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import (
        ByteChunk,
        ByteStreamReader,
        ExecutionContext,
        RunningBytesCommand,
    )

__all__ = [
    "AWAIT_TIMEOUT_S",
    "HOLD_AFTER_STDOUT",
    "PAYLOAD",
    "SMALL_BOUND",
    "STDERR_FIRST",
    "STDOUT_FIRST",
    "FailingSink",
    "collect",
    "discard",
    "start",
    "start_held",
    "stop_pending",
    "wait_until_claimed",
]

#: Bytes each child writes to one stream before its four bytes to the other.
PAYLOAD = 8 * 1024 * 1024

#: The child writes far more to stderr than the slack before its four stdout
#: bytes, so a sequential reader cannot complete it.
STDERR_FIRST = (
    "import sys\n"
    f"sys.stderr.write('e' * {PAYLOAD})\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)

#: The symmetric child: stdout exceeds the slack before stderr writes.
STDOUT_FIRST = (
    "import sys\n"
    f"sys.stdout.write('o' * {PAYLOAD})\n"
    "sys.stdout.flush()\n"
    "sys.stderr.write('done')\n"
    "sys.stderr.flush()\n"
)

#: A small bound, so the queue's own share of the slack is negligible.
SMALL_BOUND = 1024

#: A child that writes enough stdout to fill the queue, then waits briefly while
#: a consumer failure or cancellation is observed.
HOLD_AFTER_STDOUT = (
    "import sys, time\n"
    "sys.stdout.buffer.write(b'x' * 4096)\n"
    "sys.stdout.buffer.flush()\n"
    "time.sleep(1.0)\n"
)

#: The bound each test applies to its own await, so a hang is a test failure
#: rather than a suite timeout with no diagnosis.
AWAIT_TIMEOUT_S = 30.0


def collect(sink: bytearray) -> cabc.Callable[[ByteChunk], cabc.Awaitable[None]]:
    """Build a consumer that appends each chunk's payload to *sink*.

    Parameters
    ----------
    sink : bytearray
        The buffer the consumer records into.

    Returns
    -------
    collections.abc.Callable
        An async consumer suitable for ``drain``.
    """

    async def consumer(chunk: ByteChunk) -> None:
        """Append one chunk's bytes, in the order the reader produced them."""
        await asyncio.sleep(0)
        sink.extend(chunk.data)

    return consumer


async def start(code: str, *, bound: int = SMALL_BOUND) -> RunningBytesCommand:
    """Start *code* as a live byte run with *bound* as each queue's capacity.

    Parameters
    ----------
    code : str
        The Python source handed to the interpreter with ``-c``.
    bound : int, default=SMALL_BOUND
        Each stream's live-queue capacity.

    Returns
    -------
    RunningBytesCommand
        The owned handle for the started child.
    """
    return await _PYTHON("-c", code).start_bytes(max_buffered_bytes=bound)


async def discard(_chunk: ByteChunk) -> None:
    """Consume and discard one chunk.

    Parameters
    ----------
    _chunk : ByteChunk
        The chunk to ignore.
    """
    await asyncio.sleep(0)


async def start_held(
    code: str,
    *,
    context: ExecutionContext | None = None,
) -> tuple[RunningBytesCommand, cabc.Callable[[], None]]:
    """Start *code* with stdin held until the returned callback runs.

    Parameters
    ----------
    code : str
        The Python source handed to the interpreter with ``-c``.
    context : ExecutionContext | None, default=None
        Execution settings for the run, such as a shorter cancel grace.

    Returns
    -------
    tuple[RunningBytesCommand, collections.abc.Callable[[], None]]
        The started handle, and the callback that closes the child's stdin.
    """
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Hold the child's stdin open until the test releases it."""
        await released.wait()
        for _ in ():
            yield b""

    handle = await _PYTHON("-c", code).start_bytes(
        stdin=StdinStream(produce()),
        context=context,
    )

    def release() -> None:
        """Let the producer finish, which closes the child's stdin."""
        released.set()

    return handle, release


async def wait_until_claimed(reader: ByteStreamReader) -> None:
    """Wait until *reader* is claimed by a consumer.

    The claim is set synchronously when a drain starts or a manual read begins,
    so observing it replaces a fixed delay with the precondition each contention
    test actually depends on. A runner slow enough to matter makes this wait,
    not fail.

    Parameters
    ----------
    reader : ByteStreamReader
        The reader whose claim is awaited.
    """
    deadline = asyncio.get_running_loop().time() + AWAIT_TIMEOUT_S
    while reader._claim is _StreamClaim.FREE:
        assert asyncio.get_running_loop().time() < deadline, (
            "the holding consumer never claimed its reader"
        )
        await asyncio.sleep(0.01)


class FailingSink(io.StringIO):
    """A text sink whose write always fails, failing the drain that echoes."""

    def write(self, _text: str) -> int:
        """Fail the echo write."""
        message = "sink failed"
        raise ValueError(message)


async def stop_pending(task: asyncio.Future[typ.Any] | None) -> None:
    """Cancel *task* if still pending and await its cleanup.

    Parameters
    ----------
    task : asyncio.Future[typing.Any] | None
        The task to stop, or ``None`` when no task was started.
    """
    if task is None:
        return
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
