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

import json

# Runtime, not TYPE_CHECKING: Cyclopts resolves the ``output: pth.Path``
# annotation when it builds the command, so the name must exist at runtime.
import pathlib as pth  # ruff: ignore[typing-only-standard-library-import]
import platform
import sys
import time
import typing as typ

import cyclopts

from scripts.timeout_completion_phase import (
    # Re-exported rather than imported privately: this module's tests and any
    # consumer reach the measurement layer through this entry point, which is
    # the one the CLI documents. The definitions live in the phase module so
    # its pure arithmetic stays separable from process spawning.
    _PHASES as _PHASES,
)
from scripts.timeout_completion_phase import (
    _PhaseRecorder as _PhaseRecorder,
)
from scripts.timeout_completion_phase import (
    _record as _record,
)
from scripts.timeout_completion_phase import (
    _RunSpan as _RunSpan,
)
from scripts.timeout_completion_phase import (
    _summarize as _summarize,
)
from scripts.timeout_completion_phase import (
    applicable_interval_total as applicable_interval_total,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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


def _build_report(
    *,
    timeout: float,
    repetitions: int,
    scenario: str,
    group: str,
) -> dict[str, object]:
    """Run the selected scenarios and assemble the JSON report.

    Separated from the Cyclopts entry point so the measurement is testable
    without invoking the CLI framework, and so the entry point stays a thin
    adapter over typed parameters.

    Returns
    -------
    dict[str, object]
        The full report: environment, settings, and one entry per scenario
        with its summary and raw records.
    """
    scenarios = tuple(_SCENARIOS) if scenario == "all" else (scenario,)
    scenario_reports: dict[str, object] = {}
    for name in scenarios:
        cmd = _build_command(_SCENARIOS[name])
        records = [
            _run_once(cmd, timeout=timeout, group=group) for _ in range(repetitions)
        ]
        scenario_reports[name] = {
            "summary": _summarize(records),
            "records": records,
        }
    return {
        "environment": _environment(),
        "settings": {
            "timeout_s": timeout,
            "repetitions": repetitions,
            "group": group,
            "capture": True,
            "echo": False,
        },
        "scenarios": scenario_reports,
    }


# The CLI is a Cyclopts application, per the repository's scripting standards.
# `Env("INPUT_")` lets a CI caller configure it through `INPUT_*` variables
# without glue, matching the pattern the standards prescribe for new scripts.
_app = cyclopts.App(
    name="bench_timeout_completion",
    help=(
        "Measure where a Cuprum run spends its time, phase by phase. Spawns "
        "real children; the output is measurements, not a pass/fail verdict."
    ),
    config=cyclopts.config.Env("INPUT_", command=False),
)
type _ScenarioChoice = typ.Literal["cooperative", "immune", "noop", "all"]
type _GroupChoice = typ.Literal["inherit", "owned"]


@_app.default
# @codescene(disable:"Excess Number of Function Arguments") The five keyword-only
# inputs are the CLI's published flags; Cyclopts maps one parameter per flag, so
# grouping them would break the flag-to-parameter mapping. Reassess 2027-05.
def _cli(  # ruff: ignore[too-many-arguments] - Cyclopts maps one keyword parameter per CLI flag.
    *,
    timeout: float = 1.0,
    repetitions: int = 5,
    scenario: _ScenarioChoice = "all",
    group: _GroupChoice = "inherit",
    output: pth.Path | None = None,
) -> None:
    """Run the requested scenarios and emit a JSON report.

    The ``scenario`` and ``group`` parameters are ``Literal`` types, so
    Cyclopts rejects an unknown value with its own usage error before this body
    runs; there is no handwritten validation to drift from the accepted set.

    Parameters
    ----------
    timeout:
        Configured timeout in seconds.
    repetitions:
        Runs per scenario.
    scenario:
        Which child to run: ``cooperative``, ``immune``, ``noop`` or ``all``.
    group:
        Process-group policy: ``inherit`` or ``owned``.
    output:
        Write the JSON report here instead of standard output.
    """
    report = _build_report(
        timeout=timeout,
        repetitions=repetitions,
        scenario=scenario,
        group=group,
    )
    text = json.dumps(report, indent=2, sort_keys=True)
    if output is None:
        print(text)
    else:
        output.write_text(text + "\n", encoding="utf-8")


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the CLI on *argv* and return its exit code.

    Cyclopts reports its result by raising ``SystemExit``; catching it here
    turns the application into a function the end-to-end test can call and
    assert on, rather than one that tears down the test process. A usage error
    still surfaces: its non-zero code is returned, and the message Cyclopts
    printed has already reached standard error.

    Returns
    -------
    int
        The exit code the application produced: ``0`` on success, non-zero for
        a usage error.
    """
    try:
        _app(sys.argv[1:] if argv is None else list(argv))
    except SystemExit as exit_signal:
        return typ.cast("int", exit_signal.code or 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
