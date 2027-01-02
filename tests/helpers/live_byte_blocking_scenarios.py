"""Cancellation and stall scenarios for owned live byte streams.

Each story here parks a real child against a bound it cannot pass without the
parent: a full live queue blocks the drain, a full stdin pipe blocks the
writer, or a small queue stalls delivery until the caller resumes reading. The
scenario then cancels, resumes, or settles through the owning handle and
checks that teardown leaves no task, descriptor, or unreaped child behind.

They live apart from the portable exchange stories so every helper module stays
inside the repository's 400-line ceiling. The supervisor runs them under the
same external watchdog as every other scenario.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
import typing as typ
from pathlib import Path

from cuprum import ExecutionContext, StdinStream, StreamClosure
from cuprum._process_handle.base import _OwnedCommandHandle
from tests.helpers.live_byte_support import (
    PYTHON as _PYTHON,
)
from tests.helpers.live_byte_support import (
    open_fd_count as _open_fd_count,
)
from tests.helpers.live_byte_support import (
    read_all as _read_all,
)
from tests.helpers.live_byte_support import (
    require as _require,
)
from tests.helpers.live_byte_support import (
    require_clean_teardown as _require_clean_teardown,
)
from tests.helpers.live_byte_support import (
    wait_until as _wait_until,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._process_lifecycle import _TerminationOutcome
    from cuprum.sh import BytesCommandResult

__all__ = [
    "cancel_context_while_output_blocked",
    "cancel_waiter_while_stdin_blocked",
    "repeated_cancellation_during_teardown",
    "stalled_then_resumed",
    "terminate_before_prefix_flush",
    "terminate_during_prefix_flush",
    "terminate_releases_a_blocked_trailer",
]

_QUEUE_BOUND = 1024
_STALL_BOUND = 8
_STALL_PREFIX = b"0123456789abcdef"


async def cancel_context_while_output_blocked() -> None:
    """Cancel a context-held run while its live queue blocks the child."""
    code = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'x' * 131072)\n"
        "sys.stdout.buffer.flush()\n"
        "time.sleep(30)\n"
    )
    before = _open_fd_count()
    handle = await _PYTHON("-c", code).start_bytes(max_buffered_bytes=_QUEUE_BOUND)

    async def hold() -> None:
        """Own the handle until cancellation tears the block down."""
        async with handle:
            await asyncio.sleep(30)

    holder = asyncio.create_task(hold())
    # Establish the precondition rather than assume it: a full queue means the
    # drain is parked in put and the child is parked in write, so the only way
    # out is teardown releasing the queue.
    await _wait_until(
        lambda: handle.stdout.capacity_waiting,
        timeout=10.0,
        description="the drain to park on the full live queue",
    )
    holder.cancel()
    try:
        await holder
    except asyncio.CancelledError:
        pass
    else:
        message = "the holder should have been cancelled"
        raise RuntimeError(message)
    _require(handle.result is not None, "teardown must settle the handle")
    _require(
        handle.stdout.closure
        in {StreamClosure.EOF, StreamClosure.TRUNCATED_BY_SETTLEMENT},
        f"the reader settled as {handle.stdout.closure!r}",
    )
    _require_clean_teardown(before)


async def cancel_waiter_while_stdin_blocked() -> None:
    """Cancel a waiter while the stdin writer is blocked on a full pipe."""
    finalized = asyncio.Event()
    pulled = asyncio.Event()
    resumed = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Offer more than the pipe can take, so the writer blocks in drain."""
        await asyncio.sleep(0)
        pulled.set()
        try:
            yield b"x" * (4 * 1024 * 1024)
            resumed.set()
            yield b"y"
        finally:
            finalized.set()

    before = _open_fd_count()
    handle = await _PYTHON("-c", "import time; time.sleep(30)").start_bytes(
        stdin=StdinStream(produce()),
        context=ExecutionContext(cancel_grace=0.2),
    )
    waiter = asyncio.create_task(handle.wait())
    # The first 4 MiB chunk cannot fit any pipe buffer, and the child never
    # reads it, so once the writer has pulled that chunk it cannot complete it:
    # the producer is not resumed for its second yield. Observing that absence
    # for a bounded window establishes the writer is parked in drain().
    await _wait_until(
        pulled.is_set,
        timeout=10.0,
        description="the writer to pull the oversized chunk",
    )
    await asyncio.sleep(0.5)
    _require(
        not resumed.is_set(),
        "the writer must still be blocked in the oversized chunk's write",
    )
    waiter.cancel()
    try:
        await waiter
    except asyncio.CancelledError:
        pass
    else:
        message = "the waiter should have been cancelled"
        raise RuntimeError(message)
    result = await handle.terminate(grace=0.2)
    await asyncio.wait_for(finalized.wait(), timeout=5.0)
    if os.name == "posix":
        _require(
            result.exit_code in {-15, -9},
            f"the child ended as {result.exit_code}",
        )
    else:
        _require(
            result.exit_code != 0,
            f"a terminated child must not report success, got {result.exit_code}",
        )
    _require_clean_teardown(before)


async def repeated_cancellation_during_teardown() -> None:
    """Cancel the owning context again while its teardown is already running."""
    marker = Path(tempfile.mkdtemp(prefix="cuprum-live-ready-")) / "ready"
    code = (
        "import pathlib, signal, sys, time\n"
        "try:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "except (AttributeError, ValueError):\n"
        "    pass\n"
        "pathlib.Path(sys.argv[1]).write_text('ready')\n"
        "time.sleep(30)\n"
    )
    before = _open_fd_count()
    started = asyncio.Event()
    original_stop = vars(_OwnedCommandHandle)["_stop"]

    async def marked_stop(
        self: _OwnedCommandHandle[BytesCommandResult],
        grace: float | None,
    ) -> _TerminationOutcome:
        """Mark teardown as started, then run the real stop."""
        started.set()
        return await original_stop(self, grace)

    _OwnedCommandHandle._stop = marked_stop
    handle = await _PYTHON("-c", code, str(marker)).start_bytes(
        context=ExecutionContext(cancel_grace=0.5),
    )
    try:
        # The marker is the child-ready handshake: the SIGTERM handler is
        # installed before it is written, so a cancellation after this point
        # cannot race the handler's installation.
        await asyncio.wait_for(
            asyncio.to_thread(_wait_for_marker, marker),
            timeout=10.0,
        )

        async def hold() -> None:
            """Own the handle until cancellation tears the block down."""
            async with handle:
                await asyncio.sleep(30)

        holder = asyncio.create_task(hold())
        await asyncio.sleep(0.05)
        holder.cancel()
        # Wait for teardown's own first step rather than a fixed offset, so
        # the repeats land while teardown is running on every platform.
        await asyncio.wait_for(started.wait(), timeout=10.0)
        _require(not holder.done(), "teardown must still be running")
        for _ in range(2):
            holder.cancel()
            await asyncio.sleep(0)
        try:
            await asyncio.wait_for(holder, timeout=10.0)
        except asyncio.CancelledError:
            pass
        else:
            message = "the holder should have been cancelled"
            raise RuntimeError(message)
        _require(handle.result is not None, "teardown must settle the handle")
        _require_clean_teardown(before)
    finally:
        _OwnedCommandHandle._stop = original_stop
        shutil.rmtree(marker.parent, ignore_errors=True)


def _wait_for_marker(marker: Path, timeout: float = 10.0) -> None:
    """Block until *marker* exists, failing after *timeout* seconds."""
    deadline = time.monotonic() + timeout
    while not marker.exists():
        if time.monotonic() >= deadline:
            message = f"the child did not create {marker} within {timeout}s"
            raise RuntimeError(message)
        time.sleep(0.01)


async def terminate_releases_a_blocked_trailer() -> None:
    """Stop a child after the prefix flush with its live queue blocked."""
    await _terminate_with_trailer("flushed")


async def terminate_before_prefix_flush() -> None:
    """Stop a child with the end of the prefix still buffered."""
    await _terminate_with_trailer("buffered")


async def terminate_during_prefix_flush() -> None:
    """Stop a child after a partial raw write inside the initial flush."""
    await _terminate_with_trailer("flushing")


_TRAILER_CHILD = """
import io, os, signal, sys, time

phase = sys.argv[1]
stop = {signal.SIGTERM}
signal.pthread_sigmask(signal.SIG_BLOCK, stop)
signal.signal(signal.SIGTERM, signal.SIG_DFL)

class PrefixWriter(io.FileIO):
    def write(self, data):
        if phase != "flushing" or self.started:
            return super().write(data)
        self.started = True
        written = super().write(data[:-1])
        # Return a short write only after SIGTERM is pending. BufferedWriter
        # must then finish the same flush before sigwait consumes the signal.
        os.write(2, b"R")
        deadline = time.monotonic() + 10
        while signal.SIGTERM not in signal.sigpending():
            if time.monotonic() >= deadline:
                raise TimeoutError("no SIGTERM during prefix flush")
            time.sleep(0.001)
        os.write(2, b"P")
        return written

raw = PrefixWriter(1, "wb", closefd=False)
raw.started = False
out = io.BufferedWriter(raw, buffer_size=16384)
if phase == "flushing":
    out.write(b"x" * 8192)
    out.flush()
else:
    out.write(b"x" * 8191)
    out.flush()
    out.write(b"x")
    if phase == "flushed":
        out.flush()
    os.write(2, b"R")
signal.sigwait(stop)
os.write(2, b"S")
out.flush()
os.write(2, b"F")
out.write(b"trailer" * int(sys.argv[2]))
out.flush()
os.write(2, b"T")
"""


async def _terminate_with_trailer(
    phase: typ.Literal["buffered", "flushing", "flushed"],
) -> None:
    """Accept a masked SIGTERM synchronously, outside buffered stream operations."""
    # Exceed the pipe and asyncio reader buffers even on hosts where the
    # original 140,000 bytes fit without a queue release.
    repeats = 2**21 // len(b"trailer") + 1
    markers = b"RPSFT" if phase == "flushing" else b"RSFT"
    before = _open_fd_count()
    handle = await _PYTHON("-c", _TRAILER_CHILD, phase, str(repeats)).start_bytes(
        max_buffered_bytes=_QUEUE_BOUND
    )
    async with handle:
        ready = await asyncio.wait_for(anext(handle.stderr), timeout=10.0)
        _require(ready.data == b"R", f"expected {phase} readiness, got {ready.data!r}")
        await _wait_until(
            lambda: handle.stdout.capacity_waiting,
            timeout=10.0,
            description="the drain to park on the full live queue",
        )
        result = await handle.terminate(grace=10.0)
    _require(
        result.exit_code == 0 and result.stderr == markers,
        f"{phase} prefix: expected exit 0 and markers {markers!r}, "
        f"got {result.exit_code}, stderr tail {(result.stderr or b'')[-1024:]!r}",
    )
    captured = result.stdout or b""
    _require(
        captured == b"x" * 8192 + b"trailer" * repeats,
        f"capture must retain the prefix and trailer, got {len(captured)} bytes",
    )
    _require_clean_teardown(before)


async def stalled_then_resumed() -> None:
    """Resume lossless live delivery after the queue stalled the drain."""
    released = asyncio.Event()

    async def produce() -> cabc.AsyncIterator[bytes]:
        """Release the child's suffix only after the stalled prefix is read."""
        await released.wait()
        yield b"token\n"

    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'0123456789abcdef')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stdin.buffer.readline()\n"
        "sys.stdout.buffer.write(b'-suffix')\n"
        "sys.stdout.buffer.flush()\n"
    )
    before = _open_fd_count()
    handle = await _PYTHON("-c", code).start_bytes(
        stdin=StdinStream(produce()),
        max_buffered_bytes=_STALL_BOUND,
    )
    # The 16-byte prefix cannot fit the 8-byte queue, so a full queue proves
    # the drain is parked in put until this reader consumes the head.
    await _wait_until(
        lambda: handle.stdout.capacity_waiting,
        timeout=10.0,
        description="the drain to park on the full live queue",
    )
    head = bytearray()
    async for chunk in handle.stdout:
        head.extend(chunk.data)
        if len(head) >= len(_STALL_PREFIX):
            break
    _require(
        bytes(head[: len(_STALL_PREFIX)]) == _STALL_PREFIX,
        f"the stalled prefix was {bytes(head)!r}",
    )
    released.set()
    rest = bytearray(await _read_all(handle.stdout))
    result = await handle.wait()
    live = bytes(head[: len(_STALL_PREFIX)]) + bytes(rest)
    _require(
        live == _STALL_PREFIX + b"-suffix",
        f"live bytes were {live!r}",
    )
    _require(result.stdout == live, "capture must equal the live bytes")
    _require_clean_teardown(before)
