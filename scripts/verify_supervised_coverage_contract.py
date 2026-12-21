"""Verify supervised runs against a coverage-caller-shaped contract.

Run from an installed wheel, outside the checkout, so it exercises packaged
``cuprum``. It covers the parts of the Shared Actions coverage contract that
Cuprum owns: inherited, captured and echoed output; a fresh ``GC_COVERAGE_FORMAT``
report (JSON, lcov, or Cobertura) with the caller's stale and missing checks;
exit-status mapping for normal, non-zero, and signal endings; and timeout
cleanup of a sessioned worker without a caller-side sweeper.
"""

from __future__ import annotations

import contextlib
import io
import json
import signal
import sys
import tempfile
import time
import typing as typ
from pathlib import Path

# Sibling import: the workflow runs this file by path, so `scripts/` is
# sys.path[0] and the package name does not resolve from a wheel install.
from supervised_contract_inherit import (
    is_running as _is_running,
)
from supervised_contract_inherit import (
    require as _require,
)
from supervised_contract_inherit import run_with_inherited_output
from supervised_contract_inherit import supervised_context as _context

from cuprum import (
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
import contextlib
import json
import os
import select
import signal
import sys
import time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready_read, ready_write = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(ready_read)
    os.setsid()
    with open(os.environ["WORKER_MARKER"], "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    ready_mode = os.environ.get("WORKER_READY_MODE", "ready")
    if ready_mode == "ready":
        os.write(ready_write, b"1")
        os.close(ready_write)
    elif ready_mode == "stall":
        time.sleep(60)
    else:
        os._exit(0)
    while True:
        time.sleep(60)
pidfd = os.pidfd_open(pid) if hasattr(os, "pidfd_open") else None
os.close(ready_write)
ready_timeout = float(os.environ.get("READINESS_TIMEOUT_S", "5.0"))
ready, _, _ = select.select([ready_read], [], [], ready_timeout)
ready_byte = os.read(ready_read, 1) if ready else b""
os.close(ready_read)
if ready_byte != b"1":
    if not ready:
        reason = f"worker did not signal readiness within {ready_timeout:g}s"
    elif ready_byte == b"":
        reason = "worker exited before signalling readiness"
    else:
        reason = f"worker signalled unexpected readiness byte {ready_byte!r}"
    with contextlib.suppress(ProcessLookupError):
        if pidfd is None:
            # An unreaped direct child's PID cannot be reused.
            os.kill(pid, signal.SIGKILL)
        else:
            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, 0)
    if pidfd is not None:
        os.close(pidfd)
    print(reason, file=sys.stderr, flush=True)
    raise SystemExit(1)
if pidfd is not None:
    os.close(pidfd)
if os.environ.get("WRITE_REPORT") == "1":
    fmt = os.environ.get("GC_COVERAGE_FORMAT", "json")
    formats = {
        "lcov": "TN:\\nSF:sample.py\\nLF:8\\nLH:7\\nend_of_record\\n",
        "cobertura": '<coverage line-rate="0.875"><packages/></coverage>\\n',
    }
    with open(os.environ["GC_COVERAGE_OUTPUT"], "w", encoding="utf-8") as handle:
        if fmt == "json":
            json.dump({"percent": 87.5, "files": ["sample.py"]}, handle)
        else:
            handle.write(formats[fmt])
print("coverage: 87.5%", flush=True)
print("coverage-note", file=sys.stderr, flush=True)
if os.environ.get("CHILD_STATUS") == "7":
    sys.exit(7)
if os.environ.get("CHILD_SIGNAL") == "1":
    os.kill(os.getpid(), signal.SIGKILL)
if os.environ.get("CHILD_SLEEP") == "1":
    while True:
        time.sleep(60)
sys.exit(0)
"""


def _python_command() -> SafeCmdBuilder:
    """Return a catalogued command running the current interpreter."""
    catalogue = ProgramCatalogue.from_programs(sys.executable, name="coverage")
    return sh.make(Program(sys.executable), catalogue=catalogue)


def _check_inherited(python: SafeCmdBuilder, env: dict[str, str]) -> None:
    """Verify direct descriptor inheritance for stdout and stderr."""
    result, data = run_with_inherited_output(
        lambda: python("-c", _CHILD).run_sync(
            context=_context(env=env),
            output=RunOutputOptions(
                capture=False,
                stdout=StdioTarget.inherit(),
                stderr=StdioTarget.inherit(),
            ),
        )
    )

    _require(condition=result.exit_code == 0, message=f"inherit run failed: {result!r}")
    _require(
        condition="coverage: 87.5%" in data and "coverage-note" in data,
        message=f"inherited descriptors lost output: {data!r}",
    )


def _case_env(root: Path, case: str, fmt: str = "json") -> dict[str, str]:
    """Return a case environment with its own worker marker and report."""
    return {
        "GC_COVERAGE_OUTPUT": str(root / f"{case}.report"),
        "GC_COVERAGE_FORMAT": fmt,
        "WORKER_MARKER": str(root / f"{case}.pid"),
        "WRITE_REPORT": "1",
    }


_REPORT_MARKERS = {
    "json": '"percent": 87.5',
    "lcov": "end_of_record",
    "cobertura": "<coverage",
}


def _check_report_format(python: SafeCmdBuilder, root: Path, fmt: str) -> None:
    """Run one report-format case and verify a fresh report of that format."""
    env = _case_env(root, f"format-{fmt}", fmt)
    report = Path(env["GC_COVERAGE_OUTPUT"])
    started = time.time()
    result = python("-c", _CHILD).run_sync(
        context=_context(env=env),
        output=RunOutputOptions(capture=True),
    )

    _require(condition=result.exit_code == 0, message=f"{fmt} run failed: {result!r}")
    _require(condition=report.exists(), message=f"the {fmt} report is missing")
    text = report.read_text(encoding="utf-8")
    _require(
        condition=_REPORT_MARKERS[fmt] in text,
        message=f"the {fmt} report was not written in its format: {text!r}",
    )
    _require(
        condition=report.stat().st_mtime >= started - 1.0,
        message=f"the {fmt} report is stale: {text!r}",
    )


def _report_rejection(path: Path) -> str | None:
    """Return the caller's rejection for an unusable report, if any."""
    if not path.exists():
        return "missing"
    if not path.read_text(encoding="utf-8").strip():
        return "empty"
    return None


def _check_stale_and_missing(python: SafeCmdBuilder, root: Path) -> None:
    """Verify a caller can detect an untouched stale or missing report."""
    stale = root / "stale.report"
    stale.write_text('{"percent": 1.0}', encoding="utf-8")
    stale_at = stale.stat().st_mtime
    stale_env = _case_env(root, "stale")
    stale_env["GC_COVERAGE_OUTPUT"] = str(stale)
    stale_env["WRITE_REPORT"] = "0"
    result = python("-c", _CHILD).run_sync(
        context=_context(env=stale_env),
        output=RunOutputOptions(capture=True),
    )
    _require(condition=result.exit_code == 0, message=f"stale run failed: {result!r}")
    _require(
        condition=stale.stat().st_mtime == stale_at,
        message="the fixture overwrote the stale report; staleness was not testable",
    )

    # The caller removes stale output, then a writing run must leave a fresh one.
    stale.unlink()
    fresh_env = _case_env(root, "stale-removed")
    fresh_env["GC_COVERAGE_OUTPUT"] = str(stale)
    result = python("-c", _CHILD).run_sync(
        context=_context(env=fresh_env),
        output=RunOutputOptions(capture=True),
    )
    _require(condition=result.exit_code == 0, message=f"fresh run failed: {result!r}")
    _require(
        condition=stale.exists() and _report_rejection(stale) is None,
        message="the caller's stale removal must allow a fresh report",
    )

    missing = root / "missing.report"
    missing_env = _case_env(root, "missing")
    missing_env["GC_COVERAGE_OUTPUT"] = str(missing)
    missing_env["WRITE_REPORT"] = "0"
    result = python("-c", _CHILD).run_sync(
        context=_context(env=missing_env),
        output=RunOutputOptions(capture=True),
    )
    _require(condition=result.exit_code == 0, message=f"missing run failed: {result!r}")
    _require(condition=not missing.exists(), message="the missing report appeared")
    empty = root / "empty.report"
    empty.write_text("", encoding="utf-8")
    _require(
        condition=_report_rejection(missing) == "missing"
        and _report_rejection(empty) == "empty",
        message="the caller must reject missing and empty reports",
    )


def _check_signal_status(python: SafeCmdBuilder, root: Path) -> None:
    """Verify a signal death reaches the caller and maps to 128 plus it."""
    env = _case_env(root, "signal")
    env["CHILD_SIGNAL"] = "1"
    result = python("-c", _CHILD).run_sync(
        context=_context(env=env),
        output=RunOutputOptions(capture=True),
    )

    _require(
        condition=result.exit_code == -signal.SIGKILL,
        message=f"the signal status was not preserved: {result!r}",
    )
    mapped = 128 - result.exit_code if result.exit_code < 0 else result.exit_code
    _require(
        condition=mapped == 128 + signal.SIGKILL,
        message=f"the action mapping was wrong: {result.exit_code}",
    )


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
            context=_context(env=sleeping, timeout=2.0),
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


def main() -> int:
    """Run the caller-shaped coverage-contract cases.

    Returns
    -------
    int
        ``0`` once every case has verified; a failing case raises instead, so
        a non-zero status never reaches the caller from here.
    """
    python = _python_command()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        success_env = _case_env(root, "success")
        _check_success(
            python,
            success_env,
            Path(success_env["GC_COVERAGE_OUTPUT"]),
        )
        _check_echoed(python, _case_env(root, "echoed"))
        _check_inherited(python, _case_env(root, "inherited"))
        _check_failure(python, _case_env(root, "failure"))
        _check_timeout(python, _case_env(root, "timeout"), root / "timeout.pid")
        for fmt in ("json", "lcov", "cobertura"):
            _check_report_format(python, root, fmt)
        _check_stale_and_missing(python, root)
        _check_signal_status(python, root)

    print("supervised coverage contract verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
