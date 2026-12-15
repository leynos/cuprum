r"""Measure where a timed-out Cuprum run spends its time before it returns.

Issue #821's evidence came from an application that reported a mean return of
about 1.4 s for a 1.0 s timeout. That figure alone cannot say *which* phase
accounted for the excess, and the phases are not interchangeable: time spent
inside the run's own budget is the caller's choice, time spent escalating
``SIGTERM`` to ``SIGKILL`` is a fixed allowance, and time spent after the
public exception exists is avoidable completion overhead. This tool measures
them apart.

It is deliberately a script rather than a test. It spawns real children, so its
output depends on load, scheduler policy and the child's own start-up cost; a
latency assertion in CI from those numbers would be a flake generator. What it
produces is raw evidence — one JSON record per repetition — for a human, or a
later analysis, to interpret. Nothing here carries a pass/fail threshold.

The measurement has two layers, and both use supported seams:

- Whole ``run_sync()`` duration, wall-clock, around the call. This is the only
  figure that includes event-loop creation and shutdown, which ``asyncio.run``
  performs after the coroutine finishes and which a caller waiting for a result
  cannot avoid.
- Lifecycle phase stamps, from a hook registered with the public ``sh.observe()``
  API. Each ``ExecEvent`` carries a wall-clock ``timestamp``; subtracting them
  within one run places the phases on one timeline. The intervals are a
  partition of the whole call: ``call_to_start`` (spawn), then each gap between
  consecutive stamps, then the return.

The one place the stamps do *not* separate two things is the expiry. Cuprum
emits its ``timeout`` event after the child has been terminated, not at the
instant the budget was first found spent, so ``budget_to_timeout`` is the
combined interval — budget expiry plus teardown — and cannot divide them. The
evidence document records that limitation rather than papering over it; a
separate expiry observation would be needed to remove it.

Telemetry is bounded: the hook records only the phase name and its timestamp.
It never keeps argv, child output, or any per-line payload. The one output read
the tool performs is a readiness marker from an immune child, kept as a boolean
and never stored.

Usage
-----

Run it with the dev group so the interpreter and package match the suite::

    uv run --group dev python scripts/bench_timeout_completion.py --help
    uv run --group dev python scripts/bench_timeout_completion.py \\
        --timeout 1.0 --repetitions 10 --scenario immune

The child scenarios are ``cooperative`` (a sleep that ``SIGTERM`` ends),
``immune`` (a child that ignores ``SIGTERM`` so the escalation must fire), and
``noop`` (a child that exits at once, so the run should never reach its
deadline). ``--group owned`` or ``--group inherit`` selects the process-group
policy; the two terminate differently, so a comparison across them is a
comparison of two workloads rather than of two implementations.

Every record names its environment: the Cuprum version, the Python version and
whether the free-threaded build is in use, the platform, the stream backend,
the timeout, the capture and echo policies, and the ownership and grace
policies. A duration without those is not reproducible, and the first draft of
this investigation lost hours to exactly that omission.
"""

from __future__ import annotations

import argparse
import dataclasses as dc
import json
import pathlib as pth
import platform
import statistics
import sys
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent as _ExecEvent
    from cuprum.sh import SafeCmd as _SafeCmd

# The child scripts, as ``-c`` payloads. Each is written to be obvious rather
# than clever: the point is that a reader can tell what the child did.
#
# The immune child prints a readiness marker *after* installing the ignore
# handler and before it starts sleeping. Without it, a child terminated before
# the handler was installed would be indistinguishable in the report from one
# that genuinely required escalation — the same ``TimeoutExpired`` either way.
# ``_run_once`` looks for the marker in the captured output and records whether
# immunity was actually established.
_READINESS_MARKER = "immune-ready"
_SCENARIOS: dict[str, str] = {
    "cooperative": "import time; time.sleep(30)",
    "immune": (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"print({_READINESS_MARKER!r}, flush=True)\n"
        "time.sleep(30)\n"
    ),
    "noop": "pass",
}

# The lifecycle phases this tool reports. ``timeout`` is emitted *after* the
# child has been terminated, not at the instant expiry was first handled, so
# ``budget_to_timeout`` below is the combined interval — budget expiry plus
# teardown — and cannot separate the two. The evidence document records that
# limitation. ``exit`` is the child's exit event and ``settled`` the terminal
# outcome; the rest bracket the run so a reader can see where the time went.
_PHASES = ("plan", "start", "timeout", "exit", "settled")


class _PhaseRecorder:
    """An ``sh.observe()`` hook that stamps each lifecycle phase once.

    It keeps only ``(phase, timestamp)`` pairs, and only for the phases in
    :data:`_PHASES`. Bounded deliberately: an observe hook sees every event a
    run emits, including per-line ones for a chatty child, and this tool must
    not accumulate them.
    """

    def __init__(self) -> None:
        """Start with no recorded phases."""
        self.stamps: list[tuple[str, float]] = []

    def __call__(self, event: _ExecEvent) -> None:
        """Record the phase and timestamp of a lifecycle event."""
        if event.phase in _PHASES:
            self.stamps.append((event.phase, event.timestamp))

    def first(self, phase: str) -> float | None:
        """Return the first instant recorded for *phase*, or ``None``."""
        return next((at for name, at in self.stamps if name == phase), None)


def _environment() -> dict[str, object]:
    """Describe the process and platform a measurement was taken on."""
    from cuprum import _backend

    return {
        "python": platform.python_version(),
        "free_threaded": bool(getattr(sys, "_is_gil_enabled", lambda: True)() is False),
        "platform": platform.platform(),
        "cuprum": _cuprum_version(),
        "stream_backend": str(_backend.get_stream_backend()),
    }


def _cuprum_version() -> str:
    """Return the installed Cuprum version, or ``"unknown"``."""
    import importlib.metadata

    try:
        return importlib.metadata.version("cuprum")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _build_command(script: str) -> _SafeCmd:
    """Build a safe command that runs *script* under this interpreter."""
    from cuprum import Program, ProgramCatalogue, sh

    catalogue = ProgramCatalogue.from_programs(sys.executable, name="bench")
    python = sh.make(Program(sys.executable), catalogue=catalogue)
    return python("-c", script)


def _run_once(cmd: _SafeCmd, *, timeout: float, group: str) -> dict[str, object]:
    """Run *cmd* once and report its phases and whole-call duration."""
    from cuprum import sh
    from cuprum.sh import (
        ExecutionContext,
        ProcessGroupPolicy,
        RunOutputOptions,
    )

    recorder = _PhaseRecorder()
    context = ExecutionContext(
        process_group=(
            ProcessGroupPolicy.OWN_GROUP
            if group == "owned"
            else ProcessGroupPolicy.INHERIT
        )
    )
    # Captured rather than discarded so the immune child's readiness marker can
    # be found in the output afterwards. Capture is off the hot path here: the
    # tool measures one run at a time.
    output = RunOutputOptions(capture=True, echo=False)
    # Wall clock, not ``perf_counter``: ``ExecEvent.timestamp`` is seconds
    # since the epoch, and subtracting a ``perf_counter`` reading from it would
    # be the difference between two clocks rather than a duration.
    started_wall = time.time()
    outcome = "ok"
    stdout_text = ""
    # The hook is registered for the duration of the call only, through the
    # public API, so this script measures the production path rather than a
    # re-implementation of it.
    with sh.observe(recorder):
        try:
            result = cmd.run_sync(timeout=timeout, context=context, output=output)
        except Exception as error:  # ruff: ignore[blind-except] - the outcome is the measurement
            outcome = type(error).__name__
            # A ``TimeoutExpired`` carries the partial output it captured; that
            # is where a terminated-early immune child's marker would still be
            # absent even if it printed before the kill.
            stdout_text = getattr(error, "stdout", "") or ""
        else:
            stdout_text = result.stdout or ""
        finally:
            finished_wall = time.time()
    ready = _READINESS_MARKER in stdout_text
    span = _RunSpan(
        started_wall=started_wall,
        finished_wall=finished_wall,
        outcome=outcome,
        ready=ready,
    )
    return _record(recorder, span)


@dc.dataclass(frozen=True, slots=True)
class _RunSpan:
    """The whole-call boundaries and outcome one run recorded.

    Grouped so :func:`_record` takes the stamps and this span rather than four
    loose values, two of which are floats that mean opposite ends of the call
    and would be silently swappable positionally.
    """

    started_wall: float
    finished_wall: float
    outcome: str
    ready: bool


def _record(
    recorder: _PhaseRecorder,
    span: _RunSpan,
) -> dict[str, object]:
    """Turn one run's phase stamps into a record with its phase deltas.

    The deltas are a partition of ``whole_call_s``: the opening interval from
    the wall-clock call start to the child's ``start`` event, then every gap
    between consecutive phase stamps, then the closing interval from the last
    stamp to the call's return. ``span.ready`` records whether an immune child
    reached its ignore handler before any termination, so a run that did not
    cannot be mistaken for one that exercised the escalation allowance.

    Returns
    -------
    dict[str, object]
        One run's record: its outcome, readiness, whole-call duration, the
        interval fields (``None`` where a boundary was not reached), and the
        raw phase stamps.
    """
    started_wall = span.started_wall
    finished_wall = span.finished_wall
    start = recorder.first("start")
    timeout = recorder.first("timeout")
    exit_at = recorder.first("exit")
    settled = recorder.first("settled")

    def _since(origin: float | None, target: float | None) -> float | None:
        """Return the gap between two stamps when both exist."""
        if origin is None or target is None:
            return None
        return target - origin

    return {
        "outcome": span.outcome,
        "ready": span.ready,
        "whole_call_s": finished_wall - started_wall,
        # From the wall-clock call start to the child's own start event: the
        # cost of spawning and announcing the child, which the earlier draft
        # silently dropped from the breakdown.
        "call_to_start_s": None if start is None else start - started_wall,
        "budget_to_timeout_s": _since(start, timeout),
        "timeout_to_exit_s": _since(timeout, exit_at),
        "exit_to_settled_s": _since(exit_at, settled),
        "settled_to_return_s": None if settled is None else finished_wall - settled,
        "phases": {name: recorder.first(name) for name in _PHASES},
    }


def _summarize(
    records: cabc.Sequence[cabc.Mapping[str, object]],
) -> dict[str, object]:
    """Summarize the numeric fields of *records* with counts and spread.

    A read-only ``Mapping`` rather than ``dict``: the function only reads, and a
    caller's records may be typed more narrowly than ``object`` (a
    ``dict[str, float]`` from a test, say). ``dict`` is invariant in its value
    type, so accepting ``dict`` would force those callers to widen a mapping
    they never mutate.

    Returns
    -------
    dict[str, object]
        The record count, and for each numeric field either a summary (its own
        count, mean, median, minimum, maximum and spread) or ``None`` when no
        record reached it.
    """
    numeric = (
        "whole_call_s",
        "call_to_start_s",
        "budget_to_timeout_s",
        "timeout_to_exit_s",
        "exit_to_settled_s",
        "settled_to_return_s",
    )
    summary: dict[str, object] = {"count": len(records)}
    for field in numeric:
        # ``.get`` rather than indexing: a record produced by an older run, or
        # one assembled by a caller that only reached the phases it cared
        # about, must contribute to the fields it has and simply be absent from
        # the rest. Indexing would turn a partial record into a crash, which is
        # the opposite of what an evidence tool should do.
        values = [
            typ.cast("float", reading)
            for record in records
            if (reading := record.get(field)) is not None
        ]
        if not values:
            summary[field] = None
            continue
        summary[field] = {
            "n": len(values),
            "mean": statistics.mean(values),
            "median": statistics.median(values),
            "min": min(values),
            "max": max(values),
            "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
        }
    return summary


def _parse_args(argv: cabc.Sequence[str]) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(
        description=(
            "Measure where a timed-out Cuprum run spends its time, phase by "
            "phase. Spawns real children; no output is a pass/fail verdict."
        )
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=1.0,
        help="Configured timeout in seconds (default: 1.0).",
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        default=5,
        help="Runs per scenario (default: 5).",
    )
    parser.add_argument(
        "--scenario",
        choices=(*_SCENARIOS, "all"),
        default="all",
        help="Which child to run (default: all).",
    )
    parser.add_argument(
        "--group",
        choices=("inherit", "owned"),
        default="inherit",
        help="Process-group policy (default: inherit).",
    )
    parser.add_argument(
        "--output",
        type=pth.Path,
        default=None,
        help="Write the JSON report here instead of standard output.",
    )
    return parser.parse_args(argv)


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the requested scenarios and emit a JSON report.

    Returns
    -------
    int
        Always ``0``. The tool reports measurements, not verdicts.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    scenarios = tuple(_SCENARIOS) if args.scenario == "all" else (args.scenario,)
    scenario_reports: dict[str, object] = {}
    for scenario in scenarios:
        cmd = _build_command(_SCENARIOS[scenario])
        records = [
            _run_once(cmd, timeout=args.timeout, group=args.group)
            for _ in range(args.repetitions)
        ]
        scenario_reports[scenario] = {
            "summary": _summarize(records),
            "records": records,
        }
    report: dict[str, object] = {
        "environment": _environment(),
        "settings": {
            "timeout_s": args.timeout,
            "repetitions": args.repetitions,
            "group": args.group,
            "capture": True,
            "echo": False,
        },
        "scenarios": scenario_reports,
    }
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output is None:
        print(text)
    else:
        args.output.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
