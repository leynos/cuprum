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
import math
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
    PumpUnsupportedError,
    pump_streams,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

__all__ = [
    "DEFAULT_SAMPLE_TIMEOUT_S",
    "MAX_CHILD_OUTPUT_BYTES",
    "PumpUnsupportedError",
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
#:
#: The root arrives as ``sys.argv[1]`` and is inserted at the front of
#: ``sys.path``, not handed over in ``PYTHONPATH``: that variable is a
#: path-separated list, so a legitimate directory name containing the separator
#: (``/tmp/beta:3``) would split into two different search entries and measure
#: the wrong tree. The insertion happens before the timer starts, so it is not
#: part of the statement time.
_CHILD_TEMPLATE = """\
import sys
import time

sys.path.insert(0, sys.argv[1])
_started = time.perf_counter()
{statement}
_elapsed_ms = (time.perf_counter() - _started) * 1000.0
_modules = sum(
    1 for name in sys.modules if name == "cuprum" or name.startswith("cuprum.")
)
print()
print(f"import={{_elapsed_ms:.6f}} modules={{_modules}}")
"""


@dc.dataclass(slots=True)
class _RunContext:
    """The inputs and observations a child run needs to report itself.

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
    killed_by_terminator : bool
        Whether the terminator itself killed the child, set by
        :func:`_start_terminator`. This is recorded rather than inferred: a
        negative return code means *some* signal ended the child, and combining
        that with a deadline reached during the drain afterwards would report a
        timeout for a child that genuinely failed on its own.
    """

    statement: str
    root: pth.Path
    timeout_s: float
    deadline: float
    killed_by_terminator: bool = False


def _child_env(pycache_dir: pth.Path | None) -> dict[str, str]:
    """Build the child environment for one isolated measurement.

    The environment is cleared rather than inherited, so nothing a developer
    exported can change what the sample measures: no ``PYTHONPATH`` entry can
    shadow the tree, and no startup file can leak in. The import root does not
    travel here at all — it is a child argument, because ``PYTHONPATH`` splits
    on the platform's path separator and a root containing one would be read as
    two directories.

    ``PYTHONPYCACHEPREFIX`` sends bytecode to *pycache_dir* rather than the
    tree, so an unpacked archive is never littered yet the second and later
    samples run warm: the minimum of the samples is then the import time, not
    the source-compilation time the first sample pays. When *pycache_dir* is
    ``None`` the child writes no bytecode at all, which keeps an archive tree
    clean at the cost of recompiling every sample.

    Returns
    -------
    dict[str, str]
        The environment mapping for the child process.
    """
    env = {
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
    context: _RunContext,
) -> None:
    """Kill the child at the deadline or as soon as a stream overflows.

    Runs on a daemon thread so the caller can block on a plain ``wait()`` with no
    poll latency. When the guard acts it records that in *context*, so the
    caller can tell a watchdog kill from a child that died on its own.

    The guard also acts on a pump failure: a pump that died is not draining the
    pipes, so the child would block on a full pipe until the deadline.
    """

    def should_kill() -> bool:
        """Report whether the child must be killed now."""
        return (
            capture.overflow is not None
            or capture.failure is not None
            or time.monotonic() >= context.deadline
        )

    def guard() -> None:
        """Kill the child once the deadline, an overflow, or a pump failure hits."""
        while process.poll() is None:
            if should_kill():
                # Record the decision, then kill; never wait here. The caller is
                # already blocked in ``wait()``, and two threads waiting on one
                # ``Popen`` is unsupported: the guard's re-read of ``returncode``
                # can still see ``None`` after its own ``wait()`` returns, which
                # would drop the record and misreport a watchdog kill as an
                # import failure.
                context.killed_by_terminator = True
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
    PumpUnsupportedError
        If this platform cannot pump the child's pipes.
    ValueError
        If *timeout_s* is not finite and positive, or either stream exceeds
        :data:`MAX_CHILD_OUTPUT_BYTES`; the message names the stream, statement,
        and tree.
    TimeoutExpired
        If the terminator killed the child at the deadline. A child that some
        other signal ended keeps its own failure instead, which is why the
        guard records its decision rather than the caller re-deriving it.
    """  # ruff: ignore[docstring-extraneous-exception] - errors propagate from _interpret and the wait
    _require_finite_timeout(timeout_s)
    code = _CHILD_TEMPLATE.format(statement=statement)
    started = time.perf_counter() * 1000.0
    capture = Capture(sinks={"stdout": [b""], "stderr": [b""]})
    deadline = time.monotonic() + timeout_s
    context = _RunContext(
        statement=statement, root=root, timeout_s=timeout_s, deadline=deadline
    )
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the -c code is built here from the operator's own --statement, which runs only on their machine
        [sys.executable, "-P", "-S", "-c", code, str(root)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=os.sep,
        env=_child_env(pycache_dir),
    ) as process:
        pump = _pump_into(process, capture, deadline)
        _start_terminator(process, capture, context)
        returncode = process.wait()
        # Stamp the total at child exit, before the drain and join below, so it
        # is the process lifetime rather than "exit plus drain".
        total_ms = time.perf_counter() * 1000.0 - started
        # The pump stops on its own at the deadline, so joining until then
        # bounds it without a race: it is still draining only while a pipe is
        # genuinely open, which is the descendant case the deadline exists for.
        # A pump still alive at that point is normal, not a stall, so the join
        # is unbounded only up to the deadline's own margin.
        remaining = max(0.0, context.deadline - time.monotonic())
        pump.join(remaining + 3 * SELECT_INTERVAL_S)
    return _interpret(capture, returncode, context, total_ms)


def _require_finite_timeout(timeout_s: float) -> None:
    """Refuse a timeout that would leave the child unbounded.

    :class:`~benchmarks._import_time_sampling.SampleConfig` validates its own
    timeout, but :func:`~benchmarks._import_time_sampling.measure_once` calls
    here directly and the command line can deliver ``float('inf')``. Validating
    at the launch boundary covers both routes.

    Raises
    ------
    ValueError
        If *timeout_s* is not finite and greater than zero.
    """
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        msg = f"timeout_s must be finite and positive, got {timeout_s!r}"
        raise ValueError(msg)


def _capture_failure(
    capture: Capture,
    context: _RunContext,
) -> BaseException | None:
    """Return the failure the capture records, or ``None`` for a clean run.

    Three conditions are checked in order of precedence, because more than one
    can hold at once: a dead pump explains everything after it, an overflow is
    the reason a stream was cut short, and only then does the watchdog's own
    decision matter.

    Whether the watchdog acted is read from *context* rather than inferred from
    a negative return code: the drain can reach the deadline after a child that
    some other signal ended, and that child's failure would then be misreported
    as a timeout.

    Returns
    -------
    BaseException | None
        The recorded pump failure (re-raised as itself, so a caller can tell an
        unsupported platform from a broken pipe), a ``ValueError`` for an
        overflow, a ``TimeoutExpired`` for a watchdog kill, or ``None``.
    """
    if capture.failure is not None:
        return capture.failure
    if capture.overflow is not None:
        return ValueError(
            f"importing {context.statement!r} from {context.root} {capture.overflow}"
        )
    if context.killed_by_terminator:
        return subprocess.TimeoutExpired(
            f"importing {context.statement!r} from {context.root} did not "
            f"finish within {context.timeout_s:.0f}s",
            context.timeout_s,
        )
    return None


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
    """
    failure = _capture_failure(capture, context)
    if failure is not None:
        raise failure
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
