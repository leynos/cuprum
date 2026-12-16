"""Launching one import into a fresh child interpreter, with bounded I/O.

The child prints a single measurement line on success and, on failure, a
traceback on standard error. That is a few hundred bytes at most, so the parent
reads both streams with a hard byte ceiling while the child runs: a module that
prints in a loop during import is a broken tree, not a large result, and it must
fail the sample rather than accumulate memory past the deadline. A deadline
alone does not bound bytes, which is why the ceiling is enforced on the reader
rather than after the child exits.

Each read happens on its own thread against a pipe, so the two streams cannot
deadlock each other when one fills. When either stream exceeds the ceiling the
child is terminated and reaped before the error is raised.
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
        super().__init__(
            f"wrote {bytes_read} bytes to {stream}, over the "
            f"{MAX_CHILD_OUTPUT_BYTES}-byte bound; the tree is not a "
            "measurement subject"
        )
        self.stream = stream
        self.bytes_read = bytes_read


def _read_bounded(stream: typ.IO[bytes], name: str, sink: list[bytes]) -> None:
    """Read *stream* to EOF, recording an overflow on *sink*.

    The whole stream is still drained so the child cannot block on a full pipe,
    but nothing past the ceiling is retained: once the running total exceeds
    :data:`MAX_CHILD_OUTPUT_BYTES` the read loop keeps draining into a scratch
    buffer and the first overflow is remembered for the caller.

    Raises
    ------
    _StreamOverflowError
        Once the stream is drained, if it exceeded the ceiling.
    """
    total = 0
    overflowed = False
    while True:
        chunk = stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_CHILD_OUTPUT_BYTES:
            overflowed = True
        elif not overflowed:
            sink[0] += chunk
    if overflowed:
        raise _StreamOverflowError(name, total)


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
    """

    sinks: dict[str, list[bytes]]
    overflow: _StreamOverflowError | None = None


def _start_readers(
    process: subprocess.Popen[bytes],
) -> tuple[list[threading.Thread], _Capture]:
    """Start one bounded reader per pipe and return the shared capture.

    Returns
    -------
    tuple[list[threading.Thread], _Capture]
        The reader threads and the capture they fill; the capture's buffers are
        complete only after the threads are joined.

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
        try:
            _read_bounded(stream, name, capture.sinks[name])
        except _StreamOverflowError as exc:
            capture.overflow = capture.overflow or exc

    for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
        thread = threading.Thread(target=drain, args=(stream, name))
        thread.start()
        threads.append(thread)
    return threads, capture


def _reap(process: subprocess.Popen[bytes], threads: list[threading.Thread]) -> None:
    """Kill, wait for, and join a child and its readers."""
    process.kill()
    process.wait()
    for thread in threads:
        thread.join()


def _wait_or_kill(
    process: subprocess.Popen[bytes],
    threads: list[threading.Thread],
    context: _RunContext,
) -> int:
    """Wait for the child, killing and reaping it on timeout.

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
    try:
        return process.wait(timeout=context.timeout_s)
    except subprocess.TimeoutExpired as exc:
        _reap(process, threads)
        msg = (
            f"importing {context.statement!r} from {context.root} did not "
            f"finish within {context.timeout_s:.0f}s"
        )
        raise subprocess.TimeoutExpired(str(msg), context.timeout_s) from exc


def invoke_child(
    root: pth.Path,
    statement: str,
    timeout_s: float,
) -> tuple[float, int, float]:
    """Run one measurement in a fresh interpreter with bounded output.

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
        returncode = _wait_or_kill(process, threads, context)
        for thread in threads:
            thread.join()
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
