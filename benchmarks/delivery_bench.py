"""Measure bounded presentation queues, stranded workers and public run completion.

Run make delivery-bench to compare queue capacities and settlement allowances.
This driver combines delivery_workloads and delivery_adapters into a JSON
report for sizing the _bounded_delivery queue and _delivery_admission pool.
"""

from __future__ import annotations

import argparse
import dataclasses as dc
import itertools
import json
import platform
import sys
import threading
import typing as typ

from benchmarks.delivery_adapters import _adapter_trial
from benchmarks.delivery_workloads import (
    _WATCHDOG_MARGIN_S,
    _command_trial,
    _percentiles,
    _queue_trial,
    _QueueCase,
    _worker_memory,
)
from cuprum._backend import get_stream_backend

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _positive_int(value: str) -> int:
    """Accept only positive benchmark dimensions."""
    result = int(value)
    if result <= 0:
        message = "benchmark dimensions must be positive"
        raise argparse.ArgumentTypeError(message)
    return result


def _parser() -> argparse.ArgumentParser:
    """Build the reproducible workload parameter interface."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=_positive_int, default=3)
    parser.add_argument(
        "--capacities", type=_positive_int, nargs="+", default=[65536, 262144, 1048576]
    )
    parser.add_argument(
        "--chunk-bytes", type=_positive_int, nargs="+", default=[16384, 65536]
    )
    parser.add_argument("--graces", type=float, nargs="+", default=[0.01, 0.05, 0.25])
    parser.add_argument(
        "--workers", type=_positive_int, nargs="+", default=[1, 4, 16, 32]
    )
    return parser


def _measure_queues(args: argparse.Namespace) -> list[dict[str, object]]:
    """Summarize repeated trials for each combination of queue parameters."""
    results: list[dict[str, object]] = []
    cases = itertools.product(
        args.capacities, args.chunk_bytes, args.graces, ("write", "flush")
    )
    for capacity, chunk_bytes, grace, phase in cases:
        case = _QueueCase(capacity, chunk_bytes, 32, grace, phase)
        runs = [_queue_trial(case) for _ in range(args.trials)]
        results.append({
            **dc.asdict(case),
            "runs": runs,
            "settlement_seconds": _percentiles([
                typ.cast("float", run["settlement_seconds"]) for run in runs
            ]),
        })
    return results


def _measure_commands(args: argparse.Namespace) -> list[dict[str, object]]:
    """Compare cold and warm public calls under each presentation mode."""
    return [
        {
            "temperature": "cold" if trial == 0 else "warm",
            **_command_trial(mode, 1048576, capacity, grace),
        }
        for capacity in args.capacities
        for mode in ("capture-only", "inline", "bounded")
        for grace in (args.graces if mode == "bounded" else [0.0])
        for trial in range(args.trials)
    ]


def _validated_args(argv: cabc.Sequence[str] | None) -> argparse.Namespace:
    """Reject impossible combinations before measuring any scenario."""
    args = _parser().parse_args(argv)
    if max(args.chunk_bytes) > min(args.capacities):
        message = "every queue capacity must fit the largest chunk"
        raise ValueError(message)
    maximum = threading.TIMEOUT_MAX - _WATCHDOG_MARGIN_S
    if any(not 0 <= grace <= maximum for grace in args.graces):
        message = f"settlement allowances must be between zero and {maximum}"
        raise ValueError(message)
    return args


def main(argv: cabc.Sequence[str] | None = None) -> None:
    """Write a JSON report for the serial presentation measurement sweep.

    Parameters
    ----------
    argv : Sequence[str] | None, default=None
        Command-line arguments, with ``None`` reading the process arguments.

    Notes
    -----
    Invalid backends, undersized queues and waits beyond platform limits
    raise ``ValueError``.
    Backend selection propagates ``ImportError`` when the requested Rust
    extension is unavailable. Controlled operations propagate ``TimeoutError``
    if the watchdog expires.
    """
    args = _validated_args(argv)
    backend = get_stream_backend()
    memory = [_worker_memory(count) for count in args.workers]
    queue_results = _measure_queues(args)
    command_results = _measure_commands(args)
    report = {
        "schema_version": 1,
        "host": platform.platform(),
        "stream_backend": backend.value,
        "python": sys.version,
        "trials": args.trials,
        "memory": memory,
        "queue": queue_results,
        "commands": command_results,
        "adapters": [
            _adapter_trial(capacity, chunk_bytes, 32)
            for capacity in args.capacities
            for chunk_bytes in args.chunk_bytes
        ],
        "limitations": [
            "Memory is process-local Linux RSS/virtual and traced Python allocations.",
            (
                "Controlled sinks retain no adapter data; "
                "arbitrary caller sink retention is excluded."
            ),
            (
                "Cold means first command per scenario in this interpreter, "
                "not a cold OS cache."
            ),
            "Backend dispatch uses the candidate's installed extension availability.",
        ],
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
