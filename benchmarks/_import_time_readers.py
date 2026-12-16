"""Bounded pipe pumping for the import benchmark's child process.

A child prints one measurement line on success and at most a traceback on
failure, so both pipes are drained against a hard byte ceiling while the child
runs: a module that prints in a loop during import is a broken tree rather than
a large result, and a deadline alone does not bound accumulated bytes.

Both pipes are pumped by one selector loop on a dedicated thread rather than a
reader thread per stream. A thread parked in ``read`` cannot be woken when a
descendant inherits a pipe and keeps it open, and closing the pipe underneath it
can then block; a selector loop with a per-iteration timeout re-checks the
deadline and the overflow signal every few tens of milliseconds, so it never
parks indefinitely and the process's own ``close`` never waits on a reader. The
loop ends at end-of-file on both pipes, at the deadline, or as soon as either
stream passes the ceiling.

The selector watches *pipes*, which only a POSIX ``select`` accepts: the
Windows default selector handles sockets and rejects a pipe at registration.
The benchmark is therefore POSIX-only and says so, rather than failing
obscurely inside the pump thread.
"""

from __future__ import annotations

import dataclasses as dc
import os
import selectors
import time
import typing as typ

if typ.TYPE_CHECKING:
    import subprocess

__all__ = [
    "MAX_CHILD_OUTPUT_BYTES",
    "SELECT_INTERVAL_S",
    "Capture",
    "PumpUnsupportedError",
    "StreamOverflowError",
    "pump_streams",
]

#: The most child output retained per stream. The parser needs only the final
#: measurement line and the child writes at most a traceback, so an import that
#: prints continuously is a broken tree, not a large one; bounding this means a
#: runaway child cannot exhaust memory before the deadline fires.
MAX_CHILD_OUTPUT_BYTES = 256 * 1024

#: The per-read chunk size, small enough that the ceiling is approached rather
#: than overshot by a whole buffer when a stream runs away.
_READ_CHUNK_BYTES = 64 * 1024

#: The longest the selector waits before re-checking the deadline and overflow.
SELECT_INTERVAL_S = 0.05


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


class PumpUnsupportedError(RuntimeError):
    """Raised when this platform cannot pump the child's pipes.

    A selector can watch a pipe only where ``select`` accepts one, which is
    POSIX; the Windows default selector handles sockets and rejects a pipe at
    registration. The benchmark therefore reports the platform rather than
    failing obscurely inside the pump thread.
    """


@dc.dataclass(slots=True)
class Capture:
    """The shared state one bounded child run fills.

    Attributes
    ----------
    sinks : dict[str, list[bytes]]
        Per-stream one-element buffers the pump appends to.
    overflow : StreamOverflowError | None
        The first stream overflow, if either stream passed the ceiling.
    totals : dict[str, int]
        Per-stream byte totals for the ceiling check.
    failure : BaseException | None
        Why the pump stopped abnormally, if it did. The pump runs on its own
        thread, so an exception there would otherwise vanish and the caller
        would misreport a dead pump as a parse failure or a timeout.
    """

    sinks: dict[str, list[bytes]]
    overflow: StreamOverflowError | None = None
    totals: dict[str, int] = dc.field(default_factory=dict)
    failure: BaseException | None = None


def _account(capture: Capture, name: str, chunk: bytes) -> None:
    """Add *chunk* to *capture*, recording an overflow past the ceiling."""
    total = capture.totals.get(name, 0) + len(chunk)
    capture.totals[name] = total
    if total > MAX_CHILD_OUTPUT_BYTES:
        if capture.overflow is None:
            capture.overflow = StreamOverflowError(name, total)
    else:
        capture.sinks[name][0] += chunk


def _read_once(fd: int, name: str, capture: Capture) -> bool:
    """Read one ready pipe once, updating *capture*.

    Returns
    -------
    bool
        ``False`` when the stream reached end-of-file and should be unregistered.
    """
    chunk = os.read(fd, _READ_CHUNK_BYTES)
    if not chunk:
        return False
    _account(capture, name, chunk)
    return True


def pump_streams(
    process: subprocess.Popen[bytes],
    capture: Capture,
    *,
    deadline: float,
) -> None:
    """Drain both pipes until end-of-file, the byte ceiling, or *deadline*.

    The loop reads from whichever pipe the selector reports readable and stops
    as soon as both reach end-of-file, either stream overflows, or the monotonic
    *deadline* passes. Because the pump runs on the calling thread, no reader is
    left parked on the pipes; the child's own stream close after this returns
    cannot block on a reader.

    Parameters
    ----------
    process : subprocess.Popen[bytes]
        The child, whose ``stdout`` and ``stderr`` must be pipes.
    capture : Capture
        The sink and overflow record to fill.
    deadline : float
        The ``time.monotonic`` reading after which pumping stops. A descendant
        that inherits a pipe and keeps it open is bounded by this.

    Notes
    -----
    Abnormal failures are recorded in ``capture.failure`` rather than raised.
    The pump runs on its own thread, where a raised exception would only reach
    the thread's excepthook; the caller propagates the recorded failure after
    the join, so the reason survives and nothing is reported against the wrong
    thread.
    """
    if process.stdout is None or process.stderr is None:  # pragma: no cover
        capture.failure = RuntimeError("child stdio was not a pipe")
        process.kill()
        return
    names = {process.stdout.fileno(): "stdout", process.stderr.fileno(): "stderr"}
    try:
        selector = _open_pipe_selector()
    except (PumpUnsupportedError, OSError) as exc:
        # Selector construction itself can raise OSError (CPython allocates a
        # polling descriptor), and an unsupported platform raises the typed
        # error. Either way the child would block forever on a full pipe with
        # nobody draining it, so it is killed here rather than left for the
        # terminator's deadline.
        capture.failure = exc
        process.kill()
        return
    try:
        for fd in names:
            selector.register(fd, selectors.EVENT_READ)
        _pump_loop(selector, names, capture, deadline)
    except Exception as exc:  # ruff: ignore[blind-except] - recorded, then re-raised from the caller's thread
        # Recorded, not raised: the caller re-raises it from its own thread, so
        # the reason reaches the sample's failure instead of a thread excepthook.
        capture.failure = exc
    finally:
        selector.close()


def _open_pipe_selector(os_name: str | None = None) -> selectors.BaseSelector:
    """Open the default selector, refusing a platform that cannot watch pipes.

    The check is on the platform, not on the selector class: CPython defines
    ``SelectSelector`` everywhere, because it wraps ``select.select``, which
    exists on Windows for *sockets*. Only POSIX ``select`` accepts a pipe, so a
    class check would pass on a platform where the pump then fails at
    ``register``.

    Parameters
    ----------
    os_name : str | None, default=None
        The platform to check, defaulting to :data:`os.name`. Taking it as an
        argument lets a test exercise the refusal without mutating the process.

    Returns
    -------
    selectors.BaseSelector
        A selector registered for file descriptors.

    Raises
    ------
    PumpUnsupportedError
        If *os_name* is not ``posix``.
    """
    platform = os.name if os_name is None else os_name
    if platform != "posix":
        msg = (
            "the import benchmark drains child pipes with selectors, which "
            f"watches pipes on POSIX only; {platform!r} is not supported"
        )
        raise PumpUnsupportedError(msg)
    return selectors.DefaultSelector()


def _pump_loop(
    selector: selectors.BaseSelector,
    names: dict[int, str],
    capture: Capture,
    deadline: float,
) -> None:
    """Drain readable pipes until both close, overflow, or *deadline* passes.

    ``names`` maps each open file descriptor to its stream name and is mutated as
    streams reach end-of-file, so the loop ends when it empties.
    """
    while names and capture.overflow is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        _drain_ready(selector, names, capture, min(remaining, SELECT_INTERVAL_S))


def _drain_ready(
    selector: selectors.BaseSelector,
    names: dict[int, str],
    capture: Capture,
    wait_s: float,
) -> None:
    """Read every pipe the selector reports ready within *wait_s*, once each."""
    for key, _ in selector.select(wait_s):
        if _read_once(key.fd, names[key.fd], capture):
            continue
        selector.unregister(key.fd)
        del names[key.fd]
