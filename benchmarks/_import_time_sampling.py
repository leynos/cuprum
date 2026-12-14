"""Fresh-process sampling for the import-time harness.

Each sample is a child interpreter started with ``-P`` (no current-directory
path entry), ``-S`` (no ``site``, so a developer's editable install cannot
shadow the tree under test) and a cleared environment. The child measures the
statement with :func:`time.perf_counter` and reports the ``cuprum.*`` module
count it left in :data:`sys.modules`; the parent times the whole process.

The minimum is the figure to quote on a loaded host, because contention can
only make a run slower. When two trees are compared, their samples are
interleaved round by round so a drifting load biases each equally.
"""

from __future__ import annotations

import dataclasses as dc
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the child runs argv-built, locally generated code
import sys
import time
import typing as typ

from benchmarks._import_time_models import ImportMeasurement, ImportSample

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

__all__ = [
    "DEFAULT_SAMPLE_TIMEOUT_S",
    "DEFAULT_STATEMENTS",
    "SampleConfig",
    "benchmark_tree",
    "compare_trees",
    "measure_once",
]

#: The import statements a caller is likely to write. The first is a bare
#: package import; the second is the README's minimal one-shot shape; the third
#: adds a command run's classes; the fourth reaches only the command facade.
DEFAULT_STATEMENTS: tuple[str, ...] = (
    "import cuprum",
    "from cuprum import Program",
    "from cuprum import Program, ProgramCatalogue, sh",
    "import cuprum.sh",
)

#: The number of whitespace-separated fields on the child's measurement line.
_MEASUREMENT_FIELD_COUNT = 2

#: How long any one child may run before it is killed. A correct import finishes
#: in well under a second; this is a backstop against a module that blocks in
#: its own initialisation, which would otherwise hang the whole measurement.
DEFAULT_SAMPLE_TIMEOUT_S: float = 120.0

#: The most child output retained per stream. The parser needs only the final
#: measurement line and the child writes at most a traceback, so an import that
#: prints continuously is a broken tree, not a large one; bounding this means a
#: runaway child cannot exhaust memory before the deadline fires.
_MAX_CHILD_OUTPUT_BYTES = 256 * 1024


@dc.dataclass(frozen=True, slots=True)
class SampleConfig:
    """How many samples to take and how long each child may run.

    Attributes
    ----------
    repeat : int
        How many fresh processes to run per statement.
    timeout_s : float
        How long any one child may run before it is killed.
    """

    repeat: int = 20
    timeout_s: float = DEFAULT_SAMPLE_TIMEOUT_S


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


def _resolve_root(root: pth.Path) -> pth.Path:
    """Resolve *root* to an absolute path before it reaches the child.

    The child runs with its working directory at ``/``, so a relative root
    would name a different directory there. Resolving at the sampling boundary
    keeps :func:`measure_once`, :func:`benchmark_tree` and :func:`compare_trees`
    consistent whether they are handed a relative or an absolute path.

    Returns
    -------
    pathlib.Path
        The absolute, symlink-resolved import root.
    """
    return root.expanduser().resolve()


def _child_env(root: pth.Path) -> dict[str, str]:
    """Build the child environment: just the import root and a minimal PATH.

    An editable install on the developer's machine would otherwise win over the
    tree under test whenever the tree is a copy rather than the working copy.
    ``PYTHONNOUSERSITE`` keeps a user ``site-packages`` out of the picture, and
    ``PYTHONDONTWRITEBYTECODE`` stops the measurement from littering the tree it
    measures.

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


def _invoke_child(
    root: pth.Path,
    statement: str,
    timeout_s: float,
) -> tuple[float, int, float]:
    """Run one measurement in a fresh interpreter.

    Returns
    -------
    tuple[float, int, float]
        The statement time in milliseconds, the module count, and the whole
        child-process wall time in milliseconds.

    Raises
    ------
    ImportError
        If the statement fails; the child's stderr is included so a broken
        tree reports its own traceback rather than a parse failure here.
    TimeoutExpired
        If the child outlives *timeout_s*; the message names the root and
        statement. ``subprocess.run`` kills and reaps the child.
    """
    code = _CHILD_TEMPLATE.format(statement=statement)
    started = time.perf_counter() * 1000.0
    try:
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the child code is generated here, not caller input
            [sys.executable, "-P", "-S", "-c", code],
            capture_output=True,
            text=True,
            check=False,
            cwd=os.sep,
            env=_child_env(root),
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        # Re-raise with the tree and statement named, keeping the original as
        # the cause so a caller can see what timed out and for how long.
        msg = (
            f"importing {statement!r} from {root} did not finish within "
            f"{timeout_s:.0f}s"
        )
        raise subprocess.TimeoutExpired(str(msg), timeout_s) from exc
    total_ms = time.perf_counter() * 1000.0 - started
    if completed.returncode != 0:
        msg = f"importing {statement!r} from {root} failed:\n{completed.stderr.strip()}"
        raise ImportError(msg)
    stdout = _bounded(completed.stdout, "stdout", statement)
    return _parse_child_stdout(statement, stdout, total_ms)


def _bounded(text: str, stream: str, statement: str) -> str:
    """Refuse child output larger than :data:`_MAX_CHILD_OUTPUT_BYTES`.

    ``capture_output`` accumulates until the child exits, so a deadline alone
    does not bound the allocation. The child's only job is to print one line, so
    an oversized stream is a broken tree rather than a large result, and it is
    reported instead of silently truncated: the measurement line the parser
    needs could be in the part that was dropped.

    Returns
    -------
    str
        *text* unchanged when it is within the bound.

    Raises
    ------
    ValueError
        If *text* exceeds the bound; the message names the stream and statement.
    """
    size = len(text.encode("utf-8", errors="replace"))
    if size > _MAX_CHILD_OUTPUT_BYTES:
        msg = (
            f"importing {statement!r} wrote {size} bytes to {stream}, over the "
            f"{_MAX_CHILD_OUTPUT_BYTES}-byte bound; the tree is not a "
            "measurement subject"
        )
        raise ValueError(msg)
    return text


def _parse_child_stdout(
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


def measure_once(
    root: pth.Path,
    statement: str,
    timeout_s: float = DEFAULT_SAMPLE_TIMEOUT_S,
) -> ImportSample:
    """Take one fresh-process sample of *statement* against *root*.

    Parameters
    ----------
    root : pathlib.Path
        A directory that contains a ``cuprum`` package; a relative path is
        resolved before it reaches the child.
    statement : str
        The import statement to measure.
    timeout_s : float, default=120.0
        How long the child may run before it is killed and the sample fails.

    Returns
    -------
    ImportSample
        The single measurement.
    """
    resolved = _resolve_root(root)
    import_ms, modules, total_ms = _invoke_child(resolved, statement, timeout_s)
    return ImportSample(
        statement=statement,
        import_ms=import_ms,
        total_ms=total_ms,
        modules=modules,
    )


def _require_positive(repeat: int) -> None:
    """Refuse a non-positive repeat count.

    Raises
    ------
    ValueError
        If *repeat* is not positive.
    """
    if repeat < 1:
        msg = f"repeat must be at least 1, got {repeat}"
        raise ValueError(msg)


def benchmark_tree(
    root: pth.Path,
    statements: cabc.Sequence[str],
    config: SampleConfig,
    label: str | None = None,
) -> tuple[ImportMeasurement, ...]:
    """Collect *repeat* samples for every statement against one import root.

    Parameters
    ----------
    root : pathlib.Path
        A directory that contains a ``cuprum`` package.
    statements : collections.abc.Sequence[str]
        The import statements to measure.
    config : SampleConfig
        How many samples to take and how long each child may run.
    label : str | None, default=None
        The name to report for this root; the directory name by default.

    Returns
    -------
    tuple[ImportMeasurement, ...]
        One measurement per statement, in the order requested.
    """
    _require_positive(config.repeat)
    resolved = _resolve_root(root)
    report_label = label or resolved.name
    return tuple(
        ImportMeasurement(
            label=report_label,
            root=str(resolved),
            statement=statement,
            samples=tuple(
                measure_once(resolved, statement, config.timeout_s)
                for _ in range(config.repeat)
            ),
        )
        for statement in statements
    )


def compare_trees(
    roots: cabc.Sequence[pth.Path],
    statements: cabc.Sequence[str],
    config: SampleConfig,
) -> tuple[ImportMeasurement, ...]:
    """Interleave samples across *roots* so a drifting host biases each equally.

    A single round runs every combination of root and statement once, then the
    next round repeats it. That ordering is what makes the comparison fair on a
    loaded machine: the machine cannot be fast for one variant and slow for the
    other for a sustained stretch, because their runs are adjacent.

    Parameters
    ----------
    roots : collections.abc.Sequence[pathlib.Path]
        The import roots; relative paths are resolved before sampling.
    statements : collections.abc.Sequence[str]
        The import statements to measure.
    config : SampleConfig
        How many samples to take and how long each child may run.

    Returns
    -------
    tuple[ImportMeasurement, ...]
        One measurement per root and statement occurrence, with the samples
        already interleaved.
    """
    _require_positive(config.repeat)
    resolved_roots = [_resolve_root(root) for root in roots]
    samples = _interleaved_samples(resolved_roots, statements, config)
    return tuple(
        ImportMeasurement(
            label=root.name,
            root=str(root),
            statement=statements[statement_index],
            samples=tuple(samples[root_index, statement_index]),
        )
        for root_index, root in enumerate(resolved_roots)
        for statement_index in range(len(statements))
    )


def _interleaved_samples(
    roots: cabc.Sequence[pth.Path],
    statements: cabc.Sequence[str],
    config: SampleConfig,
) -> dict[tuple[int, int], list[ImportSample]]:
    """Collect samples round by round across *roots* and *statements*.

    Keyed by position, not by ``(root, statement)`` value, so two identical
    ``--statement`` arguments stay two measurements rather than sharing one
    sample sequence.

    Returns
    -------
    dict[tuple[int, int], list[ImportSample]]
        The samples for each ``(root_index, statement_index)`` pair.
    """
    samples: dict[tuple[int, int], list[ImportSample]] = {
        (root_index, statement_index): []
        for root_index in range(len(roots))
        for statement_index in range(len(statements))
    }
    for _ in range(config.repeat):
        for root_index, root in enumerate(roots):
            for statement_index, statement in enumerate(statements):
                samples[root_index, statement_index].append(
                    measure_once(root, statement, config.timeout_s)
                )
    return samples
