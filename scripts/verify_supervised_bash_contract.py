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
import shutil
import tempfile
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    from cuprum.sh import SafeCmdBuilder

# Sibling import: the workflow runs this file by path, so `scripts/` is
# sys.path[0] and the package name does not resolve from a wheel install.
from supervised_contract_inherit import (
    require as _require,
)
from supervised_contract_inherit import (
    require_dead as _require_dead,
)
from supervised_contract_inherit import (
    require_inherited_output,
    run_with_inherited_output,
)
from supervised_contract_inherit import supervised_context as _context

from cuprum import (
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
exec {worker_stdout_fd}>&1
guardian_code=$(cat <<'PY'
import contextlib
import os
import signal
import socket
import sys

marker = sys.argv[1]
worker_pid = os.fork()
if worker_pid == 0:
    command = ["sh", "-c", 'echo "$$" > "$1"; exec sleep 60', "sh", marker]
    if os.environ.get("FAKE_SETSID_PID"):
        os.execvp("setsid", ["setsid", *command])
    os.setsid()
    os.execvp("sh", command)
owner_address = os.environ.get("CUPRUM_TEST_WORKER_OWNER")

def retire_worker():
    # Reap the direct child before its PID can be reused.
    with contextlib.suppress(ProcessLookupError):
        os.kill(worker_pid, signal.SIGKILL)
    while True:
        try:
            os.waitpid(worker_pid, 0)
            return
        except InterruptedError:
            continue
        except ChildProcessError:
            return

if owner_address:
    channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        channel.connect(owner_address)
        channel.sendall(f"own {worker_pid}\n".encode("ascii"))
    except OSError:
        channel.close()
        retire_worker()
        sys.stdin.buffer.read(1)
        raise SystemExit(1)
    request = sys.stdin.buffer.read(1)
    if request != b"r":
        retire_worker()
        channel.sendall(b"done")
        channel.close()
        raise SystemExit(0)
    request = channel.recv(1)
    retire_worker()
    if request == b"s":
        channel.sendall(b"done")
    channel.close()
else:
    request = sys.stdin.buffer.read(1)
    if request != b"r":
        retire_worker()
PY
)
coproc WORKER_GUARDIAN {
    python3 -I -S -c "$guardian_code" "$WORKER_MARKER" 1>&"$worker_stdout_fd"
}
guardian_pid=$WORKER_GUARDIAN_PID
guardian_input=${WORKER_GUARDIAN[1]}
polls=${READINESS_POLLS:-100}
interval=${READINESS_POLL_INTERVAL:-0.05}
while [ ! -s "$WORKER_MARKER" ]; do
    if [ "$polls" -le 0 ]; then
        printf 'the bash worker did not signal readiness within its bound\n' >&2
        printf 's' >&"$guardian_input"
        wait "$guardian_pid" 2>/dev/null || true
        exit 1
    fi
    polls=$((polls - 1))
    sleep "$interval"
done
printf 'r' >&"$guardian_input"
if [ -z "${CUPRUM_TEST_WORKER_OWNER:-}" ]; then
    wait "$guardian_pid" 2>/dev/null || true
fi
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


def _bash_command() -> SafeCmdBuilder:
    """Return a catalogued command running the system bash."""
    catalogue = ProgramCatalogue.from_programs(_BASH, name="coverage-bash")
    return sh.make(Program(_BASH), catalogue=catalogue)


def _worker_pid(marker: Path) -> int:
    """Return the worker pid the bash script recorded."""
    _require(condition=marker.exists(), message="the bash worker never started")
    return int(marker.read_text(encoding="utf-8"))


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
    result, stdout, stderr = run_with_inherited_output(
        lambda: bash("-c", _CHILD).run_sync(
            context=_context(env=env),
            output=RunOutputOptions(
                capture=False,
                stdout=StdioTarget.inherit(),
                stderr=StdioTarget.inherit(),
            ),
        )
    )

    _require(
        condition=result.exit_code == 0,
        message=f"bash run failed: {result!r} stdout={stdout!r} stderr={stderr!r}",
    )
    require_inherited_output(stdout, stderr)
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


def _check_timeout(bash: SafeCmdBuilder, env: dict[str, str], marker: Path) -> None:
    """Verify inherited streams, a fresh report, and cleanup at timeout return."""
    sleeping = dict(env)
    sleeping["CHILD_SLEEP"] = "1"
    report = Path(sleeping["GC_COVERAGE_OUTPUT"])
    _require(
        condition=not marker.exists() and not report.exists(),
        message="the timeout case requires fresh worker and report paths",
    )

    def run_until_timeout() -> None:
        """Catch the deadline inside the descriptor redirection scope."""
        try:
            bash("-c", _CHILD).run_sync(
                context=_context(env=sleeping, timeout=2.0),
                output=RunOutputOptions(
                    capture=False,
                    stdout=StdioTarget.inherit(),
                    stderr=StdioTarget.inherit(),
                ),
            )
        except TimeoutExpired:
            return
        msg = "the sleeping bash run did not time out"
        raise SystemExit(msg)

    _, stdout, stderr = run_with_inherited_output(run_until_timeout)
    worker = _worker_pid(marker)
    _require_dead(worker, "the timeout worker")
    require_inherited_output(stdout, stderr)
    _require(condition=report.exists(), message="the timeout report is missing")
    data = json.loads(report.read_text(encoding="utf-8"))
    _require(
        condition=abs(data["percent"] - _EXPECTED_PERCENT) < _TOLERANCE,
        message=f"the timeout report was not preserved: {data!r}",
    )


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
