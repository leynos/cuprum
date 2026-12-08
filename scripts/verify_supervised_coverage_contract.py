"""Verify supervised runs against a coverage-caller-shaped contract.

The script is run from an installed wheel, outside the repository checkout, so
it exercises the packaged ``cuprum`` rather than the working tree. It covers
the parts of the Shared Actions coverage contract that Cuprum owns: inherited
output, a fresh report written by the command, exit-status mapping, and timeout
cleanup of a sessioned worker without a caller-side sweeper.

The report's own semantics remain the caller's, so the child only writes a
small JSON document and the script checks that Cuprum preserved it.

Run with::

    python scripts/verify_supervised_coverage_contract.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import typing as typ
from pathlib import Path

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

if typ.TYPE_CHECKING:
    from cuprum.sh import SafeCmdBuilder

_EXPECTED_PERCENT = 87.5
_TOLERANCE = 1e-9
_FAILURE_STATUS = 7

_CHILD = """
import json
import os
import signal
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
pid = os.fork()
if pid == 0:
    os.setsid()
    with open(os.environ["WORKER_MARKER"], "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    while True:
        time.sleep(60)
if os.environ.get("WRITE_REPORT") == "1":
    with open(os.environ["COVERAGE_FILE"], "w", encoding="utf-8") as handle:
        json.dump({"percent": 87.5, "files": ["sample.py"]}, handle)
print("coverage: 87.5%", flush=True)
print("coverage-note", file=sys.stderr, flush=True)
if os.environ.get("CHILD_STATUS") == "7":
    sys.exit(7)
if os.environ.get("CHILD_SLEEP") == "1":
    while True:
        time.sleep(60)
sys.exit(0)
"""


def _require(*, condition: bool, message: str) -> None:
    """Raise ``SystemExit`` unless *condition* holds."""
    if not condition:
        raise SystemExit(message)


def _python_command() -> SafeCmdBuilder:
    """Return a catalogued command running the current interpreter."""
    catalogue = ProgramCatalogue.from_programs(sys.executable, name="coverage")
    return sh.make(Program(sys.executable), catalogue=catalogue)


def _context(
    *,
    env: dict[str, str],
    timeout: float | None = None,
) -> ExecutionContext:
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


def _check_inherited(python: SafeCmdBuilder, env: dict[str, str]) -> None:
    """Verify direct descriptor inheritance for stdout and stderr."""
    read_fd, write_fd = os.pipe()
    saved_out, saved_err = os.dup(1), os.dup(2)
    os.dup2(write_fd, 1)
    os.dup2(write_fd, 2)
    os.close(write_fd)
    try:
        result = python("-c", _CHILD).run_sync(
            context=_context(env=env),
            output=RunOutputOptions(
                capture=False,
                stdout=StdioTarget.inherit(),
                stderr=StdioTarget.inherit(),
            ),
        )
    finally:
        os.dup2(saved_out, 1)
        os.dup2(saved_err, 2)
        os.close(saved_out)
        os.close(saved_err)
    data = os.read(read_fd, 65536).decode("utf-8", "replace")
    os.close(read_fd)

    _require(condition=result.exit_code == 0, message=f"inherit run failed: {result!r}")
    _require(
        condition="coverage: 87.5%" in data and "coverage-note" in data,
        message=f"inherited descriptors lost output: {data!r}",
    )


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


def _check_success(
    python: SafeCmdBuilder,
    env: dict[str, str],
    report: Path,
) -> None:
    """Run the success case and verify output, status, and report."""
    result = python("-c", _CHILD).run_sync(
        context=_context(env=env),
        output=RunOutputOptions(capture=True),
    )

    _require(
        condition=result.exit_code == 0,
        message=f"the command failed: {result!r}",
    )
    _require(
        condition="coverage: 87.5%" in (result.stdout or ""),
        message=f"stdout was not preserved: {result.stdout!r}",
    )
    _require(
        condition="coverage-note" in (result.stderr or ""),
        message=f"stderr was not preserved: {result.stderr!r}",
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    _require(
        condition=abs(data["percent"] - _EXPECTED_PERCENT) < _TOLERANCE,
        message=f"the report was not preserved: {data!r}",
    )


def _check_echoed(python: SafeCmdBuilder, env: dict[str, str]) -> None:
    """Verify the command's streams reach the caller's output sinks."""
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        result = python("-c", _CHILD).run_sync(
            context=_context(env=env),
            output=RunOutputOptions(capture=True, echo=True),
        )

    _require(condition=result.exit_code == 0, message=f"echo run failed: {result!r}")
    _require(
        condition="coverage: 87.5%" in stdout.getvalue(),
        message=f"stdout was not echoed: {stdout.getvalue()!r}",
    )
    _require(
        condition="coverage-note" in stderr.getvalue(),
        message=f"stderr was not echoed: {stderr.getvalue()!r}",
    )


def _check_failure(python: SafeCmdBuilder, env: dict[str, str]) -> None:
    """Run the failure case and verify the exit mapping."""
    failing = dict(env)
    failing["CHILD_STATUS"] = "7"
    result = python("-c", _CHILD).run_sync(
        context=_context(env=failing),
        output=RunOutputOptions(capture=True),
    )
    _require(
        condition=result.exit_code == _FAILURE_STATUS,
        message=f"the status was not mapped: {result!r}",
    )


def _check_timeout(
    python: SafeCmdBuilder,
    env: dict[str, str],
    marker: Path,
) -> None:
    """Run the timeout case and verify the worker is gone at return."""
    sleeping = dict(env)
    sleeping["CHILD_SLEEP"] = "1"
    try:
        python("-c", _CHILD).run_sync(
            context=_context(env=sleeping, timeout=0.3),
            output=RunOutputOptions(capture=True),
        )
    except TimeoutExpired:
        pass
    else:
        msg = "the sleeping supervised run did not time out"
        raise SystemExit(msg)
    _require(condition=marker.exists(), message="the timeout worker never started")
    worker = int(marker.read_text(encoding="utf-8"))
    _require(
        condition=not _is_running(worker),
        message="the timeout worker must be dead when the run returns",
    )
    _wait_dead(worker)


def main() -> int:
    """Run the success, failure, and timeout cases."""
    python = _python_command()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        report = root / "coverage.json"

        def make_env(case: str) -> dict[str, str]:
            """Return a case environment with its own worker marker."""
            return {
                "COVERAGE_FILE": str(report),
                "WORKER_MARKER": str(root / f"{case}.pid"),
                "WRITE_REPORT": "1",
            }

        _check_success(python, make_env("success"), report)
        _check_echoed(python, make_env("echoed"))
        _check_inherited(python, make_env("inherited"))
        _check_failure(python, make_env("failure"))
        _check_timeout(python, make_env("timeout"), root / "timeout.pid")

    print("supervised coverage contract verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
