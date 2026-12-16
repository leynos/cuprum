"""Launching one import into a fresh child interpreter, with bounded I/O.

The child prints one measurement line on success and, on failure, a traceback
on standard error: a few hundred bytes at most. The parent therefore reads both
streams with a hard byte ceiling while the child runs, because a module that
prints in a loop during import is a broken tree rather than a large result, and
a deadline alone does not bound accumulated bytes. The reader threads, the byte
ceiling, and the bounded joins live in :mod:`benchmarks._import_time_readers`;
this module spawns the child, waits for it under the deadline, and turns the
bounded capture into a measurement or a typed failure.
"""

from __future__ import annotations

import dataclasses as dc
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the child runs argv-built, locally generated code
import sys
import time
import typing as typ

from benchmarks._import_time_readers import (
    CLEANUP_BUDGET_S,
    MAX_CHILD_OUTPUT_BYTES,
    Capture,
    kill_and_join,
    start_readers,
)

if typ.TYPE_CHECKING:
    import pathlib as pth
    import threading

__all__ = [
    "DEFAULT_SAMPLE_TIMEOUT_S",
    "MAX_CHILD_OUTPUT_BYTES",
    "invoke_child",
]

#: How long any one child may run before it is killed. A correct import finishes
#: in well under a second; this is a backstop against a module that blocks in
#: its own initialization, which would otherwise hang the whole measurement.
DEFAULT_SAMPLE_TIMEOUT_S: float = 120.0

#: The number of whitespace-separated fields on the child's measurement line.
_MEASUREMENT_FIELD_COUNT = 2

#: How often the parent re-checks for a timeout or an overflow while waiting.
_POLL_INTERVAL_S = 0.05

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


def _wait_or_kill(
    process: subprocess.Popen[bytes],
    threads: list[threading.Thread],
    capture: Capture,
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
            kill_and_join(process, threads)
            return process.returncode if process.returncode is not None else -1
        if time.monotonic() - started >= context.timeout_s:
            kill_and_join(process, threads)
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
        threads, capture = start_readers(process)
        returncode = _wait_or_kill(process, threads, capture, context)
        for thread in threads:
            thread.join(CLEANUP_BUDGET_S / max(len(threads), 1))
    total_ms = time.perf_counter() * 1000.0 - started
    return _interpret(capture, returncode, context, total_ms)


def _interpret(
    capture: Capture,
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
