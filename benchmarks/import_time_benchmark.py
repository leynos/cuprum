r"""Command-line entry point for the import-time harness.

The harness exists so an import-cost claim can be reproduced and re-derived
rather than trusted. It is deliberately separate from ``pipeline_throughput.py``
and the pytest-benchmark suite: those ratchet steady-state throughput, where
import time is amortized away, while this measures the cold start a command shim
or a test collection pays once per process.

Every sample runs in its own interpreter with ``-P``, ``-S`` and a cleared
environment. The fastest sample is reported beside the median, because a loaded
host can only ever make a run slower; when two trees are compared their samples
are interleaved so a drifting load biases each equally. No threshold is
asserted: a measurement establishes a number, and a human decides from it
whether a change is worth its complexity.

Example
-------
Measure the default entry points of the working tree:

.. code-block:: shell

    uv run python benchmarks/import_time_benchmark.py --repeat 20 \
      --output dist/benchmarks/import-time.json

Compare a candidate tree against a baseline tree, interleaving their runs:

.. code-block:: shell

    uv run python benchmarks/import_time_benchmark.py --repeat 30 \
      --compare /tmp/trees/beta2 --compare /tmp/trees/beta3

The ``--compare`` values are import roots: a directory that *contains* the
``cuprum`` package, not the package itself.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib as pth
import sys
import tempfile
import typing as typ

from benchmarks._import_time_models import ImportMeasurement, ImportSample
from benchmarks._import_time_reporting import measurement_to_json, summarize
from benchmarks._import_time_sampling import (
    DEFAULT_SAMPLE_TIMEOUT_S,
    DEFAULT_STATEMENTS,
    SampleConfig,
    benchmark_tree,
    compare_trees,
    measure_once,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = [
    "DEFAULT_SAMPLE_TIMEOUT_S",
    "DEFAULT_STATEMENTS",
    "ImportMeasurement",
    "ImportSample",
    "benchmark_tree",
    "compare_trees",
    "main",
    "measure_once",
    "summarize",
]


def _resolve_roots(
    compare: cabc.Sequence[str] | None,
    root: str | None,
) -> list[pth.Path]:
    """Resolve the import roots to measure.

    Returns
    -------
    list[pathlib.Path]
        The roots named by ``--compare``, or the single ``--root``.

    Raises
    ------
    ValueError
        If a named root holds no ``cuprum`` package.
    """
    candidates = list(compare) if compare else [root or str(pth.Path.cwd())]
    roots = [pth.Path(candidate).resolve() for candidate in candidates]
    for resolved in roots:
        if not (resolved / "cuprum" / "__init__.py").is_file():
            msg = f"{resolved} does not contain a cuprum package"
            raise ValueError(msg)
    return roots


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    Returns
    -------
    argparse.ArgumentParser
        The parser for this command.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--statement",
        action="append",
        dest="statements",
        metavar="STATEMENT",
        help="an import statement to measure; may be repeated",
    )
    # ``--root`` and ``--compare`` are alternative ways to name the trees; a
    # caller that passes both would silently lose ``--root``, so argparse is
    # asked to refuse the combination rather than drop it.
    roots = parser.add_mutually_exclusive_group()
    roots.add_argument(
        "--root",
        metavar="DIR",
        help="import root that contains the cuprum package; defaults to the cwd",
    )
    roots.add_argument(
        "--compare",
        action="append",
        metavar="DIR",
        help=(
            "an import root to compare; may be repeated. All roots are measured"
            " with interleaved samples so host load biases each equally"
        ),
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=20,
        metavar="N",
        help="fresh processes per statement (default: 20)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_SAMPLE_TIMEOUT_S,
        metavar="SECONDS",
        help=(
            "how long any one child may run before it is killed (default: "
            f"{DEFAULT_SAMPLE_TIMEOUT_S:.0f})"
        ),
    )
    parser.add_argument(
        "--output",
        metavar="PATH",
        help="write the full samples as JSON to this path",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="write the JSON document to stdout instead of the table",
    )
    return parser


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the command-line entry point.

    Parameters
    ----------
    argv : collections.abc.Sequence[str] | None, default=None
        The arguments to parse, excluding the program name; ``None`` reads
        :data:`sys.argv`, which is what running the module does.

    Returns
    -------
    int
        ``0`` when every measurement succeeded.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    statements = tuple(args.statements or DEFAULT_STATEMENTS)
    # Report a bad root or sample configuration as a usage error, not a
    # traceback, and do so before any temporary directory or child exists.
    try:
        roots = _resolve_roots(args.compare, args.root)
        config = SampleConfig(repeat=args.repeat, timeout_s=args.timeout)
    except ValueError as exc:
        parser.error(str(exc))
    # A run-scoped bytecode cache keeps the trees clean while letting samples
    # after the first run warm, so the minimum measures the import rather than
    # each sample's source compilation.
    with tempfile.TemporaryDirectory(prefix="cuprum-import-bench-") as pycache:
        config = dataclasses.replace(config, pycache_prefix=pth.Path(pycache))
        measurements = (
            compare_trees(roots, statements, config)
            if len(roots) > 1
            else benchmark_tree(roots[0], statements, config)
        )
    document = {
        "repeat": args.repeat,
        "timeout_s": args.timeout,
        "statements": list(statements),
        "interpreter": sys.version,
        "measurements": [measurement_to_json(m) for m in measurements],
    }
    if args.output:
        output_path = pth.Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(document, indent=2))
    else:
        print(summarize(measurements))
    return _report_unstable(measurements)


def _report_unstable(measurements: cabc.Sequence[ImportMeasurement]) -> int:
    """Report unstable module counts after the results have been written.

    The document is written before this runs, so the raw samples survive for a
    reader who wants to see why a count varied.

    Returns
    -------
    int
        ``0`` when every measurement's count was stable, else ``1``.
    """
    unstable = [m for m in measurements if _unstable_reason(m) is not None]
    if not unstable:
        return 0
    print(
        "unstable module count: the tree is not deterministic and cannot be compared",
        file=sys.stderr,
    )
    for measurement in unstable:
        print(
            f"  {measurement.label} {measurement.statement!r}: "
            f"{_unstable_reason(measurement)}",
            file=sys.stderr,
        )
    return 1


def _unstable_reason(measurement: ImportMeasurement) -> str | None:
    """Return why *measurement*'s module count varied, or ``None`` if it did not.

    Returns
    -------
    str | None
        The instability description when the samples disagree, else ``None``.
    """
    try:
        _ = measurement.modules
    except ValueError as exc:
        return str(exc)
    return None


if __name__ == "__main__":
    raise SystemExit(main())
