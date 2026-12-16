"""Launching one import into a fresh child interpreter, with bounded I/O.

The child prints one measurement line on success and, on failure, a traceback
on standard error: a few hundred bytes at most. The parent therefore drains both
streams with a hard byte ceiling and a deadline while the child runs, because a
module that prints in a loop during import is a broken tree rather than a large
result, and a deadline alone does not bound accumulated bytes. The selector pump
that does this lives in :mod:`benchmarks._import_time_readers`; this module
spawns the child, runs the pump and the wait together, and turns the bounded
capture into a measurement or a typed failure.
"""

from __future__ import annotations

import dataclasses as dc
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the child runs argv-built, locally generated code
import sys
import threading
import time
import typing as typ

from benchmarks._import_time_readers import (
    MAX_CHILD_OUTPUT_BYTES,
    SELECT_INTERVAL_S,
    Capture,
    pump_streams,
)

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
    deadline : float
        The ``time.monotonic`` reading at which the terminator kills the child.
    """

    statement: str
    root: pth.Path
    timeout_s: float
    deadline: float


def _child_env(root: pth.Path, pycache_dir: pth.Path | None) -> dict[str, str]:
    """Build the child environment for one isolated measurement.

    An editable install on the developer's machine would otherwise win over the
    tree under test. ``PYTHONPYCACHEPREFIX`` sends bytecode to *pycache_dir*
    rather than the tree, so an unpacked archive is never littered yet the
    second and later samples run warm: the minimum of the samples is then the
    import time, not the source-compilation time the first sample pays.

    When *pycache_dir* is ``None`` the child writes no bytecode at all, which
    keeps an archive tree clean at the cost of recompiling every sample.

    Returns
    -------
    dict[str, str]
        The environment mapping for the child process.
    """
    env = {
        "PYTHONPATH": str(root),
        "PATH": os.defpath,
        "PYTHONNOUSERSITE": "1",
    }
    if pycache_dir is None:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    else:
        env["PYTHONPYCACHEPREFIX"] = str(pycache_dir)
    return env


def _pump_into(
    process: subprocess.Popen[bytes],
    capture: Capture,
    deadline: float,
) -> threading.Thread:
    """Start the selector pump on a daemon thread bounded by *deadline*.

    The pump re-checks the deadline every iteration and exits on its own, so it
    is never parked on a pipe when the child's streams are closed afterwards.

    Returns
    -------
    threading.Thread
        The daemon thread running the pump.
    """
    thread = threading.Thread(
        target=pump_streams,
        kwargs={"process": process, "capture": capture, "deadline": deadline},
        daemon=True,
    )
    thread.start()
    return thread


def _start_terminator(
    process: subprocess.Popen[bytes],
    capture: Capture,
    deadline: float,
) -> None:
    """Kill the child at the deadline or as soon as a stream overflows.

    Runs on a daemon thread so the caller can block on a plain ``wait()`` with no
    poll latency. The child is killed when the deadline passes or the pump
    records an overflow; the caller then sees a plain exit status and decides
    which failure to report from the capture and the deadline it re-checks.
    """

    def guard() -> None:
        """Kill the child once the deadline passes or an overflow is recorded."""
        while process.poll() is None:
            if capture.overflow is not None or time.monotonic() >= deadline:
                process.kill()
                return
            time.sleep(SELECT_INTERVAL_S)

    threading.Thread(target=guard, daemon=True).start()


def invoke_child(
    root: pth.Path,
    statement: str,
    timeout_s: float,
    pycache_dir: pth.Path | None = None,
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
    pycache_dir : pathlib.Path | None, default=None
        Where the child writes bytecode, kept off the tree under test. A stable
        directory across a run's samples lets later samples reuse it; ``None``
        writes none.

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
    capture = Capture(sinks={"stdout": [b""], "stderr": [b""]})
    deadline = time.monotonic() + timeout_s
    context = _RunContext(
        statement=statement, root=root, timeout_s=timeout_s, deadline=deadline
    )
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the child code is generated here, not caller input
        [sys.executable, "-P", "-S", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.sep,
        env=_child_env(root, pycache_dir),
    ) as process:
        pump = _pump_into(process, capture, deadline)
        _start_terminator(process, capture, deadline)
        returncode = process.wait()
        # Stamp the total at child exit, before the drain and join below, so it
        # is the process lifetime rather than "exit plus drain".
        total_ms = time.perf_counter() * 1000.0 - started
        pump.join(timeout_s + SELECT_INTERVAL_S)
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
        If the child exited non-zero for its own reasons; its bounded stderr is
        included.
    TimeoutExpired
        If the terminator killed the child at the deadline rather than for an
        overflow.
    ValueError
        If either stream overflowed the byte ceiling.
    """
    if capture.overflow is not None:
        msg = f"importing {context.statement!r} from {context.root} {capture.overflow}"
        raise ValueError(msg)
    # A kill at the deadline shows up as a signal status; the pump records no
    # overflow in that case, so the timeout is distinguishable from a real exit.
    was_killed_at_deadline = returncode < 0 and time.monotonic() >= context.deadline
    if was_killed_at_deadline:
        msg = (
            f"importing {context.statement!r} from {context.root} did not "
            f"finish within {context.timeout_s:.0f}s"
        )
        raise subprocess.TimeoutExpired(str(msg), context.timeout_s)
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
