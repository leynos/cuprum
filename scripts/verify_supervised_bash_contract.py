"""Verify an allowlisted bash coverage command under supervision.

Run from an installed wheel, outside the checkout. The command is the
refined issue's Shared Actions shape: a catalogued ``bash`` script that starts
an independently sessioned worker, writes a coverage-shaped report, and
ignores ``SIGTERM``. The script checks inherited streams, the report, exit
mapping, ordinary-exit descendant cleanup, and timeout cleanup without a
caller-side sweeper.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    from cuprum.sh import SafeCmdBuilder

# Sibling import: the workflow runs this file by path, so `scripts/` is
# sys.path[0] and the package name does not resolve from a wheel install.
from supervised_contract_inherit import run_with_inherited_output

from cuprum import (
    ExecutionContext,
    ProcessGroupPolicy,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    StdioTarget,
    TimeoutExpired,
    sh,
)

if shutil.which("setsid") is None:  # pragma: no cover - wheel jobs run on Linux
    msg = "setsid is required for the bash coverage contract"
    raise SystemExit(msg)

_BASH = "/bin/bash"
_EXPECTED_PERCENT = 87.5
_TOLERANCE = 1e-9
_FAILURE_STATUS = 7

_CHILD = r"""
trap '' TERM
setsid sleep 60 &
echo "$!" > "$WORKER_MARKER"
printf 'coverage: 87.5%%\n'
printf 'coverage-note\n' >&2
printf '{"percent": 87.5}\n' > "$GC_COVERAGE_OUTPUT"
if [ "${CHILD_STATUS:-0}" = "7" ]; then
    exit 7
fi
if [ "${CHILD_SLEEP:-0}" = "1" ]; then
    while :; do sleep 60; done
fi
exit 0
"""


def _require(*, condition: bool, message: str) -> None:
    """Raise ``SystemExit`` unless *condition* holds."""
    if not condition:
        raise SystemExit(message)


def _bash_command() -> SafeCmdBuilder:
    """Return a catalogued command running the system bash."""
    catalogue = ProgramCatalogue.from_programs(_BASH, name="coverage-bash")
    return sh.make(Program(_BASH), catalogue=catalogue)


def _context(*, env: dict[str, str], timeout: float | None = None) -> ExecutionContext:
    """Return a supervised context with the caller-supplied environment."""
    return ExecutionContext(
        process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
        cancel_grace=0.2,
        env=env,
        timeout=timeout,
    )


def _is_running(pid: int) -> bool:
    """Report whether *pid* still names a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _worker_pid(marker: Path) -> int:
    """Return the worker pid the bash script recorded."""
    _require(condition=marker.exists(), message="the bash worker never started")
    return int(marker.read_text(encoding="utf-8"))


def _require_dead(pid: int, context: str) -> None:
    """Fail unless *pid* is already gone."""
    _require(
        condition=not _is_running(pid),
        message=f"{context} must be dead when the run returns",
    )


def _case_dir(root: Path, case: str) -> dict[str, str]:
    """Return a case environment with its own marker and report."""
    return {
        "WORKER_MARKER": str(root / f"{case}.pid"),
        "GC_COVERAGE_OUTPUT": str(root / f"{case}.report"),
    }


def _check_inherited(
    bash: SafeCmdBuilder,
    env: dict[str, str],
    marker: Path,
    report: Path,
) -> None:
    """Run with directly inherited streams and verify output and cleanup."""
    result, data = run_with_inherited_output(
        lambda: bash("-c", _CHILD).run_sync(
            context=_context(env=env),
            output=RunOutputOptions(
                capture=False,
                stdout=StdioTarget.inherit(),
                stderr=StdioTarget.inherit(),
            ),
        )
    )

    _require(condition=result.exit_code == 0, message=f"bash run failed: {result!r}")
    _require(
        condition="coverage: 87.5%" in data and "coverage-note" in data,
        message=f"inherited descriptors lost output: {data!r}",
    )
    report_data = json.loads(report.read_text(encoding="utf-8"))
    _require(
        condition=abs(report_data["percent"] - _EXPECTED_PERCENT) < _TOLERANCE,
        message=f"the report was not preserved: {report_data!r}",
    )
    _require_dead(_worker_pid(marker), "the ordinary-exit worker")


def _check_failure(bash: SafeCmdBuilder, env: dict[str, str], marker: Path) -> None:
    """Run the failure case and verify the exit mapping and cleanup."""
    failing = dict(env)
    failing["CHILD_STATUS"] = "7"
    result = bash("-c", _CHILD).run_sync(
        context=_context(env=failing),
        output=RunOutputOptions(capture=True),
    )
    _require(
        condition=result.exit_code == _FAILURE_STATUS,
        message=f"the status was not mapped: {result!r}",
    )
    _require_dead(_worker_pid(marker), "the failing run's worker")


def _wait_dead(pid: int, timeout: float = 3.0) -> None:
    """Fail unless *pid* disappears within *timeout* seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.02)
    msg = f"worker {pid} was still running after the run returned"
    raise SystemExit(msg)


def _check_timeout(bash: SafeCmdBuilder, env: dict[str, str], marker: Path) -> None:
    """Run the timeout case and verify the worker is gone at return."""
    sleeping = dict(env)
    sleeping["CHILD_SLEEP"] = "1"
    try:
        bash("-c", _CHILD).run_sync(
            context=_context(env=sleeping, timeout=2.0),
            output=RunOutputOptions(capture=True),
        )
    except TimeoutExpired:
        pass
    else:
        msg = "the sleeping bash run did not time out"
        raise SystemExit(msg)
    worker = _worker_pid(marker)
    _require_dead(worker, "the timeout worker")
    _wait_dead(worker)


def main() -> int:
    """Run the inherited, failure, and timeout cases.

    Returns
    -------
    int
        ``0`` once every case has verified; a failing case raises instead, so
        a non-zero status never reaches the caller from here.
    """
    bash = _bash_command()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        success = _case_dir(root, "success")
        _check_inherited(
            bash,
            success,
            Path(success["WORKER_MARKER"]),
            Path(success["GC_COVERAGE_OUTPUT"]),
        )
        failure = _case_dir(root, "failure")
        _check_failure(bash, failure, Path(failure["WORKER_MARKER"]))
        timeout = _case_dir(root, "timeout")
        _check_timeout(bash, timeout, Path(timeout["WORKER_MARKER"]))

    print("supervised bash coverage contract verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
