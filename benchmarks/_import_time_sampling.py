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
    "DEFAULT_STATEMENTS",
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


def _invoke_child(root: pth.Path, statement: str) -> tuple[float, int, float]:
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
    """
    code = _CHILD_TEMPLATE.format(statement=statement)
    started = time.perf_counter() * 1000.0
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - argv form; the child code is generated here, not caller input
        [sys.executable, "-P", "-S", "-c", code],
        capture_output=True,
        text=True,
        check=False,
        cwd=os.sep,
        env=_child_env(root),
    )
    total_ms = time.perf_counter() * 1000.0 - started
    if completed.returncode != 0:
        msg = f"importing {statement!r} from {root} failed:\n{completed.stderr.strip()}"
        raise ImportError(msg)
    return _parse_child_stdout(statement, completed.stdout, total_ms)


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


def measure_once(root: pth.Path, statement: str) -> ImportSample:
    """Take one fresh-process sample of *statement* against *root*.

    Returns
    -------
    ImportSample
        The single measurement.
    """
    import_ms, modules, total_ms = _invoke_child(root, statement)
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
    repeat: int,
    label: str | None = None,
) -> tuple[ImportMeasurement, ...]:
    """Collect *repeat* samples for every statement against one import root.

    Parameters
    ----------
    root : pathlib.Path
        A directory that contains a ``cuprum`` package.
    statements : collections.abc.Sequence[str]
        The import statements to measure.
    repeat : int
        How many fresh processes to run per statement.
    label : str | None, default=None
        The name to report for this root; the directory name by default.

    Returns
    -------
    tuple[ImportMeasurement, ...]
        One measurement per statement, in the order requested.
    """
    _require_positive(repeat)
    report_label = label or root.name
    return tuple(
        ImportMeasurement(
            label=report_label,
            root=str(root),
            statement=statement,
            samples=tuple(measure_once(root, statement) for _ in range(repeat)),
        )
        for statement in statements
    )


def compare_trees(
    roots: cabc.Sequence[pth.Path],
    statements: cabc.Sequence[str],
    repeat: int,
) -> tuple[ImportMeasurement, ...]:
    """Interleave samples across *roots* so a drifting host biases each equally.

    A single round runs every combination of root and statement once, then the
    next round repeats it. That ordering is what makes the comparison fair on a
    loaded machine: the machine cannot be fast for one variant and slow for the
    other for a sustained stretch, because their runs are adjacent.

    Returns
    -------
    tuple[ImportMeasurement, ...]
        One measurement per root and statement, with the samples already
        interleaved.
    """
    _require_positive(repeat)
    samples: dict[tuple[int, str], list[ImportSample]] = {
        (index, statement): []
        for index in range(len(roots))
        for statement in statements
    }
    for _ in range(repeat):
        for index, root in enumerate(roots):
            for statement in statements:
                samples[index, statement].append(measure_once(root, statement))
    return tuple(
        ImportMeasurement(
            label=root.name,
            root=str(root),
            statement=statement,
            samples=tuple(samples[index, statement]),
        )
        for index, root in enumerate(roots)
        for statement in statements
    )
