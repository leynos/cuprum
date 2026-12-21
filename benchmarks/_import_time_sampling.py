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

import collections
import dataclasses as dc
import math
import typing as typ

from benchmarks._import_time_child import DEFAULT_SAMPLE_TIMEOUT_S, invoke_child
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


@dc.dataclass(frozen=True, slots=True)
class SampleConfig:
    """How many samples to take and how long each child may run.

    Attributes
    ----------
    repeat : int
        How many fresh processes to run per statement.
    timeout_s : float
        How long any one child may run before it is killed.
    pycache_prefix : pathlib.Path | None
        Where children write bytecode. A stable directory lets the first
        sample compile and later samples run warm, so the minimum measures the
        import rather than source compilation. ``None`` lets children write
        nothing.
    """

    repeat: int = 20
    timeout_s: float = DEFAULT_SAMPLE_TIMEOUT_S
    pycache_prefix: pth.Path | None = None

    def __post_init__(self) -> None:
        """Reject a non-positive repeat or a non-finite, non-positive timeout.

        The timeout bounds every child; ``inf`` (which ``float`` accepts from the
        command line) or a non-positive value would leave a child unbounded or
        instantly killed, so both are refused at construction.

        Raises
        ------
        ValueError
            If *repeat* is not positive, or *timeout_s* is not finite and
            greater than zero.
        """
        if self.repeat < 1:
            msg = f"repeat must be at least 1, got {self.repeat}"
            raise ValueError(msg)
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
            msg = f"timeout_s must be finite and positive, got {self.timeout_s!r}"
            raise ValueError(msg)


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


def measure_once(
    root: pth.Path,
    statement: str,
    timeout_s: float = DEFAULT_SAMPLE_TIMEOUT_S,
    pycache_prefix: pth.Path | None = None,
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
    pycache_prefix : pathlib.Path | None, default=None
        Where the child writes bytecode, or ``None`` to write none.

    Returns
    -------
    ImportSample
        The single measurement.
    """
    resolved = _resolve_root(root)
    import_ms, modules, total_ms = invoke_child(
        resolved, statement, timeout_s, _resolve_pycache(pycache_prefix)
    )
    return ImportSample(
        statement=statement,
        import_ms=import_ms,
        total_ms=total_ms,
        modules=modules,
    )


def _resolve_pycache(prefix: pth.Path | None) -> pth.Path | None:
    """Resolve a bytecode-cache prefix before it reaches the child.

    The child runs from ``/``, so a relative prefix would resolve against ``/``
    rather than the caller's directory. ``None`` stays ``None`` so the child
    writes no bytecode.

    Returns
    -------
    pathlib.Path | None
        The absolute prefix, or ``None``.
    """
    return None if prefix is None else prefix.expanduser().resolve()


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
    resolved = _resolve_root(root)
    report_label = label or resolved.name
    return tuple(
        ImportMeasurement(
            label=report_label,
            root=str(resolved),
            statement=statement,
            samples=tuple(
                measure_once(
                    resolved,
                    statement,
                    config.timeout_s,
                    _resolve_pycache(config.pycache_prefix),
                )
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
    resolved_roots = [_resolve_root(root) for root in roots]
    labels = _distinct_labels(resolved_roots)
    samples = _interleaved_samples(resolved_roots, statements, config)
    return tuple(
        ImportMeasurement(
            label=labels[root_index],
            root=str(root),
            statement=statements[statement_index],
            samples=tuple(samples[root_index, statement_index]),
        )
        for root_index, root in enumerate(resolved_roots)
        for statement_index in range(len(statements))
    )


def _distinct_labels(roots: cabc.Sequence[pth.Path]) -> list[str]:
    """Give each root a table label that is unique within this comparison.

    A root's directory name is the readable default, but two roots can share it
    (two ``git archive`` extractions of ``src``, say), and the summary table
    shows only the label. When names collide, each colliding root is qualified
    by its parent directory so the rows stay tellable apart.

    Returns
    -------
    list[str]
        One label per root, in order, unique within the list.
    """
    names = [root.name for root in roots]
    counts = collections.Counter(names)
    labels = []
    for root, name in zip(roots, names, strict=True):
        if counts[name] > 1:
            labels.append(f"{root.parent.name}/{name}")
        else:
            labels.append(name)
    # A pathological collision of qualified labels falls back to the full path.
    if len(set(labels)) != len(labels):
        labels = [str(root) for root in roots]
    return labels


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
                    measure_once(
                        root,
                        statement,
                        config.timeout_s,
                        _resolve_pycache(config.pycache_prefix),
                    )
                )
    return samples
