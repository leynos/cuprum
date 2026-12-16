"""Launching one import into a fresh child interpreter, with bounded I/O.

The child prints one measurement line on success and, on failure, a traceback
on standard error: a few hundred bytes at most. The parent therefore reads both
streams with a hard byte ceiling while the child runs, because a module that
prints in a loop during import is a broken tree rather than a large result, and
a deadline alone does not bound accumulated bytes. Each read runs on its own
daemon thread against a pipe, so neither stream can deadlock the other when it
fills; when either exceeds the ceiling the child is killed and reaped before the
error is raised.
"""

from __future__ import annotations

import dataclasses as dc
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the child runs argv-built, locally generated code
import sys
import threading
import time
import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth

__all__ = [
    "DEFAULT_SAMPLE_TIMEOUT_S",
    "MAX_CHILD_OUTPUT_BYTES",
    "invoke_child",
]

#: How long any one child may run before it is killed. A correct import finishes
#: in well under a second; this is a backstop against a module that blocks in
#: its own initialization, which would otherwise hang the whole measurement.
DEFAULT_SAMPLE_TIMEOUT_S: float = 120.0

#: The most child output retained per stream. The parser needs only the final
#: measurement line and the child writes at most a traceback, so an import that
#: prints continuously is a broken tree, not a large one; bounding this means a
#: runaway child cannot exhaust memory before the deadline fires.
MAX_CHILD_OUTPUT_BYTES = 256 * 1024

#: The per-read chunk size. Small enough that the ceiling is approached rather
#: than overshot by a whole buffer when a stream runs away.
_READ_CHUNK_BYTES = 64 * 1024

#: The number of whitespace-separated fields on the child's measurement line.
_MEASUREMENT_FIELD_COUNT = 2

#: How often the parent re-checks for a timeout or an overflow while waiting.
_POLL_INTERVAL_S = 0.05

#: How long cleanup may spend joining readers after the child is killed.
_CLEANUP_BUDGET_S = 5.0

#: The child's own measurement, printed on one line as ``import=<ms>
#: modules=<n>``. Kept minimal so the child does no work the parent would have
#: to subtract.
_CHILD_TEMPLATE = """\
import sys
import time

_started = time.perf_counter()
{statement}
_elapsed_ms = (time.perf_counter() - _started) * 1000.0
_modules = sum(
    1 for name in sys.modules if name == "cuprum" or name.startswith("cuprum.")
)
print(f"import={{_elapsed_ms:.6f}} modules={{_modules}}")
"""


def _child_env(root: pth.Path) -> dict[str, str]:
    """Build the child environment: just the import root and a minimal PATH.

    An editable install on the developer's machine would otherwise win over the
    tree under test, and ``PYTHONDONTWRITEBYTECODE`` stops the measurement from
    littering the tree it measures.

    Returns
    -------
    dict[str, str]
        The environment mapping for the child process.
    """
    return {
        "PYTHONPATH": str(root),
        "PATH": os.defpath,
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


class _StreamOverflowError(Exception):
    """Raised on the reader thread when a stream passes its byte ceiling.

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


def _read_bounded(stream: typ.IO[bytes], name: str, capture: _Capture) -> None:
    """Read *stream* to EOF, signalling an overflow the moment it crosses.

    The stream is drained so the child cannot block on a full pipe, but nothing
    past the ceiling is retained: once the running total exceeds
    :data:`MAX_CHILD_OUTPUT_BYTES` the loop stops appending and keeps draining
    into nothing. *on_overflow* is set as soon as the ceiling is crossed, not at
    end-of-file, so the parent can stop a continuously-writing child without
    waiting out the deadline. A drain that never reaches end-of-file simply
    leaves the capture's overflow recorded and its event set.
    """
    total = 0
    overflowed = False
    while True:
        chunk = stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_CHILD_OUTPUT_BYTES:
            if not overflowed:
                overflowed = True
                if capture.overflow is None:
                    capture.overflow = _StreamOverflowError(name, total)
                capture.overflowed.set()
        else:
            capture.sinks[name][0] += chunk


@dc.dataclass(frozen=True, slots=True)
class _RunContext:
    """The inputs a child run needs to report itself.

    Attributes
    ----------
    statement : str
        The import statement the child runs.
    root : pathlib.Path
        The import root the child measures.
    timeout_s : float
        How long the child may run.
    """

    statement: str
    root: pth.Path
    timeout_s: float


@dc.dataclass(slots=True)
class _Capture:
    """The shared state one bounded child run fills.

    Attributes
    ----------
    sinks : dict[str, list[bytes]]
        Per-stream one-element buffers the reader threads append to.
    overflow : _StreamOverflowError | None
        The first stream overflow, if either stream passed the ceiling.
    overflowed : threading.Event
        Set as soon as a stream passes the ceiling, so the parent can stop the
        child without waiting for it to exit or for the full deadline.
    """

    sinks: dict[str, list[bytes]]
    overflow: _StreamOverflowError | None = None
    overflowed: threading.Event = dc.field(default_factory=threading.Event)


def _start_readers(
    process: subprocess.Popen[bytes],
) -> tuple[list[threading.Thread], _Capture]:
    """Start one daemon reader per pipe and return the shared capture.

    A daemon thread is used deliberately: if a descendant inherits a pipe and
    outlives the direct child, the reader would otherwise block on a pipe that
    never closes at end-of-file, and a non-daemon reader would keep the process
    alive after :func:`invoke_child` returns.

    Returns
    -------
    tuple[list[threading.Thread], _Capture]
        The reader threads and the capture they fill; the capture's buffers are
        complete only after the threads are joined (bounded by the caller).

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
    capture = _Capture(sinks={"stdout": [b""], "stderr": [b""]})
    threads: list[threading.Thread] = []

    def drain(stream: typ.IO[bytes], name: str) -> None:
        """Read one pipe, recording the first overflow for the caller."""
        _read_bounded(stream, name, capture)

    for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        thread = threading.Thread(target=drain, args=(stream, name), daemon=True)
        thread.start()
        threads.append(thread)
    return threads, capture


def _join_bounded(threads: list[threading.Thread], budget_s: float) -> None:
    """Join *threads*, never waiting longer than *budget_s* in total.

    Daemon readers can outlive the direct child when a descendant holds a pipe
    open; this bounds the harness's wait on them so a leaked descriptor cannot
    pin the measurement. Any thread still running at the deadline is abandoned,
    safe because every reader is a daemon.
    """
    deadline = time.monotonic() + max(budget_s, 0.0)
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        thread.join(remaining)


def _kill_and_join(
    process: subprocess.Popen[bytes],
    threads: list[threading.Thread],
    *,
    budget_s: float,
) -> None:
    """Kill, wait for, and boundedly join a child and its readers."""
    process.kill()
    process.wait()
    _join_bounded(threads, budget_s)


def _wait_or_kill(
    process: subprocess.Popen[bytes],
    threads: list[threading.Thread],
    capture: _Capture,
    context: _RunContext,
) -> int:
    """Wait for the child, stopping early on timeout or an output overflow.

    Returns
    -------
    int
        The child's exit status.

    Raises
    ------
    TimeoutExpired
        If the child outlives the context's timeout; the message names the
        root and statement.
    """
    started = time.monotonic()
    while True:
        try:
            return process.wait(timeout=_POLL_INTERVAL_S)
        except subprocess.TimeoutExpired:
            pass
        if capture.overflowed.is_set():
            _kill_and_join(process, threads, budget_s=_CLEANUP_BUDGET_S)
            return process.returncode if process.returncode is not None else -1
        if time.monotonic() - started >= context.timeout_s:
            _kill_and_join(process, threads, budget_s=_CLEANUP_BUDGET_S)
            msg = (
                f"importing {context.statement!r} from {context.root} did not "
                f"finish within {context.timeout_s:.0f}s"
            )
            raise subprocess.TimeoutExpired(str(msg), context.timeout_s)


def invoke_child(
    root: pth.Path,
    statement: str,
    timeout_s: float,
) -> tuple[float, int, float]:
    """Run one measurement in a fresh interpreter with bounded output.

    Parameters
    ----------
    root : pathlib.Path
        The import root, which must be absolute: the child runs with its working
        directory at ``/``, so a relative root would name a different directory.
        :func:`~benchmarks._import_time_sampling.measure_once` resolves it first.
    statement : str
        The import statement the child executes.
    timeout_s : float
        How long the child may run before it is killed, in seconds.

    Returns
    -------
    tuple[float, int, float]
        The statement time in milliseconds, the module count, and the whole
        child-process wall time in milliseconds.

    Raises
    ------
    ImportError
        If the statement fails; the child's (bounded) stderr is included so a
        broken tree reports its own traceback rather than a parse failure here.
    ValueError
        If either stream exceeds :data:`MAX_CHILD_OUTPUT_BYTES`; the message
        names the stream, statement, and tree.
    TimeoutExpired
        If the child outlives *timeout_s*, propagated from the wait.
    """  # ruff: ignore[docstring-extraneous-exception] - errors propagate from _interpret and the wait
    code = _CHILD_TEMPLATE.format(statement=statement)
    started = time.perf_counter() * 1000.0
    context = _RunContext(statement=statement, root=root, timeout_s=timeout_s)
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the child code is generated here, not caller input
        [sys.executable, "-P", "-S", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.sep,
        env=_child_env(root),
    ) as process:
        threads, capture = _start_readers(process)
        returncode = _wait_or_kill(process, threads, capture, context)
        _join_bounded(threads, _CLEANUP_BUDGET_S)
    total_ms = time.perf_counter() * 1000.0 - started
    return _interpret(capture, returncode, context, total_ms)


def _interpret(
    capture: _Capture,
    returncode: int,
    context: _RunContext,
    total_ms: float,
) -> tuple[float, int, float]:
    """Turn a finished capture into a measurement or a typed failure.

    Returns
    -------
    tuple[float, int, float]
        The statement time, module count, and whole-process time.

    Raises
    ------
    ImportError
        If the child exited non-zero; its bounded stderr is included.
    ValueError
        If either stream overflowed the byte ceiling.
    """
    if capture.overflow is not None:
        msg = f"importing {context.statement!r} from {context.root} {capture.overflow}"
        raise ValueError(msg)
    stderr = capture.sinks["stderr"][0].decode("utf-8", "replace")
    if returncode != 0:
        msg = (
            f"importing {context.statement!r} from {context.root} failed:\n"
            f"{stderr.strip()}"
        )
        raise ImportError(msg)
    stdout = capture.sinks["stdout"][0].decode("utf-8", "replace")
    return _parse_stdout(context.statement, stdout, total_ms)


def _parse_stdout(
    statement: str,
    stdout: str,
    total_ms: float,
) -> tuple[float, int, float]:
    """Parse the child's ``import=... modules=...`` line.

    Returns
    -------
    tuple[float, int, float]
        The statement time, module count, and whole-process time.

    Raises
    ------
    ValueError
        If the line is missing or malformed.
    """
    fields: dict[str, str] = {}
    for line in reversed(stdout.splitlines()):
        parts = line.split()
        if len(parts) == _MEASUREMENT_FIELD_COUNT and parts[0].startswith("import="):
            fields = dict(part.split("=", 1) for part in parts)
            break
    if "import" not in fields or "modules" not in fields:
        msg = f"cannot parse measurement for {statement!r} from {stdout!r}"
        raise ValueError(msg)
    return float(fields["import"]), int(fields["modules"]), total_ms
