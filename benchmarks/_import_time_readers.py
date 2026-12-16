"""Bounded, daemon-backed readers for the import benchmark's child process.

A child prints one measurement line on success and at most a traceback on
failure, so both pipes are read against a hard byte ceiling while the child
runs: a module that prints in a loop during import is a broken tree rather than
a large result, and a deadline alone does not bound accumulated bytes. Each
pipe is read on its own daemon thread so neither stream can deadlock the other
when it fills, and so a descendant that inherits a pipe and keeps it open cannot
pin the harness after the direct child has exited: the joins are bounded and the
threads are daemons.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import io
    import subprocess

__all__ = [
    "MAX_CHILD_OUTPUT_BYTES",
    "Capture",
    "StreamOverflowError",
    "join_bounded",
    "kill_and_join",
    "read_bounded",
    "start_readers",
]

#: The most child output retained per stream. The parser needs only the final
#: measurement line and the child writes at most a traceback, so an import that
#: prints continuously is a broken tree, not a large one; bounding this means a
#: runaway child cannot exhaust memory before the deadline fires.
MAX_CHILD_OUTPUT_BYTES = 256 * 1024

#: The per-read chunk size, small enough that the ceiling is approached rather
#: than overshot by a whole buffer when a stream runs away.
_READ_CHUNK_BYTES = 64 * 1024

#: How long cleanup may spend joining readers after the child is killed.
CLEANUP_BUDGET_S = 5.0


class StreamOverflowError(Exception):
    """Raised when a stream passes its byte ceiling.

    Attributes
    ----------
    stream : str
        The stream that overflowed, ``stdout`` or ``stderr``.
    bytes_read : int
        The number of bytes accumulated when the ceiling was passed.
    """

    def __init__(self, stream: str, bytes_read: int) -> None:
        """Build the error with a message naming the stream and byte count."""
        super().__init__(
            f"wrote {bytes_read} bytes to {stream}, over the "
            f"{MAX_CHILD_OUTPUT_BYTES}-byte bound; the tree is not a "
            "measurement subject"
        )
        self.stream = stream
        self.bytes_read = bytes_read


@dc.dataclass(slots=True)
class Capture:
    """The shared state one bounded child run fills.

    Attributes
    ----------
    sinks : dict[str, list[bytes]]
        Per-stream one-element buffers the reader threads append to.
    overflow : StreamOverflowError | None
        The first stream overflow, if either stream passed the ceiling.
    overflowed : threading.Event
        Set as soon as a stream passes the ceiling, so the parent can stop the
        child without waiting for it to exit or for the full deadline.
    """

    sinks: dict[str, list[bytes]]
    overflow: StreamOverflowError | None = None
    overflowed: threading.Event = dc.field(default_factory=threading.Event)


def _iter_chunks(stream: io.BufferedReader) -> cabc.Iterator[bytes]:
    """Yield non-empty chunks from *stream* until end-of-file.

    ``read1`` is used rather than ``read``: ``BufferedReader.read(n)`` blocks
    until it has ``n`` bytes or reaches end-of-file, so a descendant that keeps
    the pipe open would leave the measurement line stranded in the buffer.
    ``read1`` returns as soon as any data is available, so a line the child
    already wrote is captured even when the pipe never closes, and the ceiling
    is checked without waiting for a full chunk.

    Yields
    ------
    bytes
        Each chunk read, never empty; an empty read ends the iteration.
    """
    while chunk := stream.read1(_READ_CHUNK_BYTES):
        yield chunk


def _record_overflow(capture: Capture, name: str, total: int) -> None:
    """Record the first overflow on *capture* and signal the parent."""
    if capture.overflow is None:
        capture.overflow = StreamOverflowError(name, total)
    capture.overflowed.set()


def read_bounded(stream: io.BufferedReader, name: str, capture: Capture) -> None:
    """Read *stream* to EOF, signalling an overflow the moment it crosses.

    The stream is drained so the child cannot block on a full pipe, but nothing
    past the ceiling is retained: once the running total exceeds
    :data:`MAX_CHILD_OUTPUT_BYTES` the loop stops appending and keeps draining
    into nothing. The capture's event is set as soon as the ceiling is crossed,
    so the parent can stop a continuously-writing child without waiting out the
    deadline.
    """
    total = 0
    for chunk in _iter_chunks(stream):
        total += len(chunk)
        if total > MAX_CHILD_OUTPUT_BYTES:
            _record_overflow(capture, name, total)
        else:
            capture.sinks[name][0] += chunk


def start_readers(
    process: subprocess.Popen[bytes],
) -> tuple[list[threading.Thread], Capture]:
    """Start one daemon reader per pipe and return the shared capture.

    Parameters
    ----------
    process : subprocess.Popen[bytes]
        The child, whose ``stdout`` and ``stderr`` must be pipes.

    Returns
    -------
    tuple[list[threading.Thread], Capture]
        The reader threads and the capture they fill; the buffers are complete
        only after the threads are joined (bounded by the caller).

    Raises
    ------
    RuntimeError
        If a pipe is unexpectedly absent (it cannot be for ``PIPE``).
    """
    if process.stdout is None or process.stderr is None:  # pragma: no cover
        process.kill()
        process.wait()
        msg = "child stdio was not a pipe"
        raise RuntimeError(msg)
    capture = Capture(sinks={"stdout": [b""], "stderr": [b""]})
    threads: list[threading.Thread] = []
    for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        thread = threading.Thread(
            target=read_bounded, args=(stream, name, capture), daemon=True
        )
        thread.start()
        threads.append(thread)
    return threads, capture


def join_bounded(threads: list[threading.Thread], budget_s: float) -> None:
    """Join *threads*, never waiting longer than *budget_s* in total.

    Daemon readers can outlive the direct child when a descendant holds a pipe
    open; this bounds the harness's wait on them so a leaked descriptor cannot
    pin the measurement. Any thread still running at the deadline is abandoned,
    safe because every reader is a daemon.

    Parameters
    ----------
    threads : list[threading.Thread]
        The reader threads to join.
    budget_s : float
        The total time budget for the joins, in seconds.
    """
    import time

    deadline = time.monotonic() + max(budget_s, 0.0)
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        thread.join(remaining)


def kill_and_join(
    process: subprocess.Popen[bytes], threads: list[threading.Thread]
) -> None:
    """Kill, wait for, and boundedly join a child and its readers."""
    process.kill()
    process.wait()
    join_bounded(threads, CLEANUP_BUDGET_S)
