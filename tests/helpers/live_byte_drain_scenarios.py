"""Scripted real-child scenarios for the concurrent live-byte drain helper.

The failure these cover is the one Ishiban reported: a child that writes more
than the queue bound to stderr before it writes stdout, read in the guide's old
order, blocks forever because nobody is servicing stderr. A small
``max_buffered_bytes`` makes the child's progress causally dependent on both
streams being read, so a sequential reader cannot pass by luck or timing.

Each scenario runs in its own interpreter under
:mod:`tests.helpers.supervised_scenario`, so the sequential-reader negative
control is killed at a hard deadline rather than abandoned. A scenario proves
success by returning; :func:`sequential_reader_blocks` is the exception, and the
calling test asserts that the supervisor had to kill it.
"""

from __future__ import annotations

import asyncio
import sys
import typing as typ

from cuprum import StreamClosure
from tests.helpers.live_byte_support import (
    HANDLE_DEADLINE_S as _HANDLE_DEADLINE_S,
)
from tests.helpers.live_byte_support import (
    PYTHON as _PYTHON,
)
from tests.helpers.live_byte_support import (
    require as _require,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.byte_streams import ByteChunk

#: Child shared by deadline and BDD tests of EOF before process exit.
CLOSED_OUTPUT_CHILD = (
    "import os, sys\n"
    "sys.stdout.buffer.write(b'out')\n"
    "sys.stdout.buffer.flush()\n"
    "sys.stderr.buffer.write(b'err')\n"
    "sys.stderr.buffer.flush()\n"
    "originals = []\n"
    "if os.name == 'nt':\n"
    "    import _winapi, msvcrt\n"
    "    slots = (_winapi.STD_OUTPUT_HANDLE, _winapi.STD_ERROR_HANDLE)\n"
    "    for fd, slot in enumerate(slots, 1):\n"
    "        originals.append((_winapi.GetStdHandle(slot), msvcrt.get_osfhandle(fd)))\n"
    "null = os.open(os.devnull, os.O_WRONLY)\n"
    "os.dup2(null, 1)\n"
    "os.dup2(null, 2)\n"
    "if os.name == 'nt':\n"
    "    for original, crt in originals:\n"
    "        if original not in (0, -1) and original != crt:\n"
    "            _winapi.CloseHandle(original)\n"
    "os.close(null)\n"
    "sys.stdin.buffer.read()\n"
)

__all__ = [
    "BOUND",
    "CLOSED_OUTPUT_CHILD",
    "PAYLOAD",
    "STDERR_FIRST",
    "collector",
    "drain_both_consumers",
    "drain_large_simultaneous",
    "drain_omitted_consumers",
    "drain_one_consumer",
    "drain_stdout_first_child",
    "drain_with_full_capture",
    "sequential_reader_blocks",
]

# The live queue's bound. The child's progress does *not* depend on it alone:
# a blocked live queue stops the drain, and the unread slack that remains is the
# asyncio transport buffer plus the operating system's pipe.
BOUND = 1024

# The payload must exceed that whole chain, not just the queue. Measured on this
# host: a 128 KiB stderr payload still completes a sequential read (the slack
# absorbs it), while 8 MiB provably does not. The payload is an axiom of *this
# host*, so the sequential-reader control below is what proves it for the host
# the suite runs on, rather than trusting the number.
PAYLOAD = 8 * 1024 * 1024

#: The shared child that fills stderr, then writes four bytes to stdout. The
#: BDD scenarios and this module's supervised control both run it, so neither
#: can drift into a payload the other no longer proves.
STDERR_FIRST = (
    "import sys\n"
    f"sys.stderr.write('e' * {PAYLOAD})\n"
    "sys.stderr.flush()\n"
    "sys.stdout.write('done')\n"
    "sys.stdout.flush()\n"
)

# The mirror image: fill stdout, then write four bytes to stderr.
_STDOUT_FIRST = (
    "import sys\n"
    f"sys.stdout.write('o' * {PAYLOAD})\n"
    "sys.stdout.flush()\n"
    "sys.stderr.write('done')\n"
    "sys.stderr.flush()\n"
)


def _require_clean(stdout: StreamClosure, stderr: StreamClosure) -> None:
    """Fail unless both streams reached a clean end."""
    _require(stdout is StreamClosure.EOF, f"stdout ended as {stdout!r}")
    _require(stderr is StreamClosure.EOF, f"stderr ended as {stderr!r}")


def collector(sink: bytearray) -> cabc.Callable[[ByteChunk], cabc.Awaitable[None]]:
    """Build a consumer that appends each chunk's payload to *sink*.

    Parameters
    ----------
    sink : bytearray
        The mutable buffer that receives each chunk's bytes, in order.

    Returns
    -------
    collections.abc.Callable
        An asynchronous consumer suitable for ``drain()``; it yields once per
        chunk so the sibling stream's worker can make progress.
    """

    async def collect(chunk: ByteChunk) -> None:
        """Record one chunk, yielding so the sibling can progress."""
        await asyncio.sleep(0)
        sink.extend(chunk.data)

    return collect


async def _drain(
    code: str,
    *,
    want_stdout: bool,
    want_stderr: bool,
) -> tuple[bytes, int, StreamClosure, StreamClosure]:
    """Drain *code* under the requested consumers and return what was observed."""
    out = bytearray()
    err = bytearray()
    async with await _PYTHON("-c", code).start_bytes(
        max_buffered_bytes=BOUND
    ) as handle:
        closures = await asyncio.wait_for(
            handle.drain(
                stdout=collector(out) if want_stdout else None,
                stderr=collector(err) if want_stderr else None,
            ),
            _HANDLE_DEADLINE_S,
        )
        result = await handle.wait(timeout=_HANDLE_DEADLINE_S)
    _require(result.ok, f"the child exited {result.exit_code}")
    return bytes(out), len(err), closures.stdout, closures.stderr


async def _drained(
    code: str,
    *,
    want_stdout: bool,
    want_stderr: bool,
) -> tuple[bytes, int]:
    """Drain *code* and require both streams to reach a clean end."""
    out, err_len, out_closure, err_closure = await _drain(
        code,
        want_stdout=want_stdout,
        want_stderr=want_stderr,
    )
    _require_clean(out_closure, err_closure)
    return out, err_len


async def drain_both_consumers() -> None:
    """Drain the stderr-first child into two consumers."""
    out, err_len = await _drained(STDERR_FIRST, want_stdout=True, want_stderr=True)
    _require(out == b"done", f"stdout consumer received {out!r}")
    _require(err_len == PAYLOAD, f"stderr consumer received {err_len} bytes")


async def drain_stdout_first_child() -> None:
    """Drain the symmetric child, which fills stdout before stderr."""
    out, err_len = await _drained(_STDOUT_FIRST, want_stdout=True, want_stderr=True)
    _require(len(out) == PAYLOAD, f"stdout consumer received {len(out)} bytes")
    _require(err_len == len(b"done"), f"stderr consumer received {err_len} bytes")


async def drain_one_consumer() -> None:
    """Deliver stdout to a consumer while stderr is consumed and discarded."""
    out, err_len = await _drained(STDERR_FIRST, want_stdout=True, want_stderr=False)
    _require(out == b"done", f"stdout consumer received {out!r}")
    _require(not err_len, "an omitted stderr consumer must receive nothing")


async def drain_omitted_consumers() -> None:
    """Consume and discard both streams, proving the helper still progresses."""
    out, err_len = await _drained(STDERR_FIRST, want_stdout=False, want_stderr=False)
    _require(not out and not err_len, "omitted consumers must receive nothing")


async def drain_large_simultaneous() -> None:
    """Reconstruct two concurrently written payloads through the drain helper."""
    code = (
        "import sys, threading\n"
        f"out = bytes(range(256)) * {PAYLOAD // 256}\n"
        f"err = bytes(reversed(range(256))) * {PAYLOAD // 256}\n"
        "def write(stream, data):\n"
        "    stream.write(data)\n"
        "    stream.flush()\n"
        "writer = threading.Thread\n"
        "writer(target=write, args=(sys.stdout.buffer, out)).start()\n"
        "writer(target=write, args=(sys.stderr.buffer, err)).start()\n"
    )
    expected_out = bytes(range(256)) * (PAYLOAD // 256)
    expected_err = bytes(reversed(range(256))) * (PAYLOAD // 256)
    out = bytearray()
    err = bytearray()
    async with await _PYTHON("-c", code).start_bytes(
        max_buffered_bytes=BOUND
    ) as handle:
        closures = await asyncio.wait_for(
            handle.drain(stdout=collector(out), stderr=collector(err)),
            _HANDLE_DEADLINE_S,
        )
        result = await handle.wait(timeout=_HANDLE_DEADLINE_S)
    _require_clean(closures.stdout, closures.stderr)
    _require(result.ok, f"the child exited {result.exit_code}")
    _require(
        bytes(out) == expected_out,
        f"live stdout differed: received {len(out)} bytes; "
        f"expected {len(expected_out)} bytes",
    )
    _require(
        bytes(err) == expected_err,
        f"live stderr differed: received {len(err)} bytes; "
        f"expected {len(expected_err)} bytes",
    )
    _require(
        result.stdout == expected_out,
        "capture stdout must equal the concurrently written payload",
    )
    _require(
        result.stderr == expected_err,
        "capture stderr must equal the concurrently written payload",
    )


async def drain_with_full_capture() -> None:
    """Drain with no live consumers while a full capture retains everything.

    The live queue and the capture are independent. Discarding a live chunk by
    omitting a consumer must not shorten the capture, and a full capture must
    not let a stalled consumer hold the child.
    """
    async with await _PYTHON("-c", STDERR_FIRST).start_bytes(
        max_buffered_bytes=BOUND
    ) as handle:
        closures = await asyncio.wait_for(
            handle.drain(),
            _HANDLE_DEADLINE_S,
        )
        result = await handle.wait(timeout=_HANDLE_DEADLINE_S)
    _require_clean(closures.stdout, closures.stderr)
    _require(result.ok, f"the child exited {result.exit_code}")
    _require(
        result.stderr is not None and len(result.stderr) == PAYLOAD,
        "a full capture must retain every byte even with no live consumer",
    )
    _require(
        result.stdout == b"done",
        f"a full capture must retain the stdout bytes, got {result.stdout!r}",
    )


async def sequential_reader_blocks() -> None:
    """Negative control: the guide's old order cannot finish this child.

    This scenario reads stdout to end-of-stream and only then reads stderr,
    exactly as the pre-change example did. It is expected *not* to complete:
    the supervisor's deadline kills it, and the calling test asserts that. It
    is the evidence that the bound and payload really do make the child depend
    on both streams, without which the concurrent scenarios would prove
    nothing.

    Raises
    ------
    RuntimeError
        If the sequential read completed, which would make the control vacuous.
    """
    # No internal bound exists on purpose: the supervisor's deadline is the
    # evidence, so a bound here would hide the control's own result. Before the
    # marker is written, wait until the child has filled stderr's live queue and
    # its producer is parked on capacity. That establishes both child progress
    # and backpressure; a child stalled before writing cannot produce it, so the
    # calling test cannot mistake a slow start for the intended deadlock.
    handle = await _PYTHON("-c", STDERR_FIRST).start_bytes(max_buffered_bytes=BOUND)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _HANDLE_DEADLINE_S / 2
    while not handle.stderr.capacity_waiting:
        if loop.time() >= deadline:
            message = "the child never parked stderr's producer on queue capacity"
            raise RuntimeError(message)
        await asyncio.sleep(0.01)
    _require(
        handle.stderr.buffered_bytes == BOUND,
        f"stderr queue was {handle.stderr.buffered_bytes}, expected {BOUND}",
    )
    sys.stderr.write("SEQUENTIAL-CONTROL-READY\n")
    sys.stderr.flush()
    async for _chunk in handle.stdout:
        pass
    async for _chunk in handle.stderr:
        pass
    await handle.wait(timeout=_HANDLE_DEADLINE_S)
    message = (
        "the sequential reader completed; the bound no longer makes the child "
        "depend on both streams, so the concurrent cases prove nothing"
    )
    raise RuntimeError(message)
