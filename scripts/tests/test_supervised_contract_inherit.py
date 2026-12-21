"""Shared helpers and fixture readiness contracts for the contract scripts.

The readiness cases run the embedded child fixtures directly, through their
parent-side handshakes, and require a missing, stalled, or prematurely exiting
worker to fail within the bound while releasing any worker it started.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the fixtures and probes are fixed argv with no shell expansion.
import sys
import typing as typ

import pytest

from scripts.tests.supervised_fixture_support import (
    child_env,
    collect_output,
    embedded_child_script,
    fake_setsid_stub,
    is_running,
    release_pid_file,
    start_fixture,
    wait_for_exit,
)
from tests.helpers.timeouts import wait_for_pid_file

if typ.TYPE_CHECKING:
    from pathlib import Path

_BASH_READY = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("setsid") is None,
    reason="the bash fixture needs Linux setsid",
)
_POSIX_SIGNALS = pytest.mark.skipif(
    not hasattr(signal, "SIGKILL"),
    reason="the fixture worker needs POSIX signals",
)


@_BASH_READY
def test_the_bash_fixture_accepts_worker_readiness(tmp_path: Path) -> None:
    """A worker that publishes its pid after setsid satisfies the fixture."""
    marker = tmp_path / "success.pid"
    report = tmp_path / "success.report"
    process = start_fixture(
        [
            "/bin/bash",
            "-c",
            embedded_child_script("verify_supervised_bash_contract.py"),
        ],
        child_env(marker, report),
    )
    try:
        wait_for_exit(process, timeout=10.0)
        assert process.returncode == 0, "a ready worker must let the fixture pass"
        assert marker.exists(), "the fixture must publish its worker pid"
        started = wait_for_pid_file(
            marker,
            seconds=1.0,
            context="the ready bash worker",
        )
        assert is_running(started), (
            "the ready bash worker must be running before owned cleanup"
        )
        assert report.exists(), "the fixture must run its body"
    finally:
        release_pid_file(marker)
    status, stdout, stderr = collect_output(process)
    assert status == 0, f"the ready fixture must exit zero; got {status}"
    assert "coverage: 87.5%" in stdout, f"stdout was lost: {stdout!r}"
    assert "coverage-note" in stderr, f"stderr was lost: {stderr!r}"


@_BASH_READY
@pytest.mark.parametrize(
    ("stub_body", "is_live"),
    [
        ('printf "%s" "$$" > "$FAKE_SETSID_PID"\nexec sleep 60\n', True),
        ('printf "%s" "$$" > "$FAKE_SETSID_PID"\nexit 0\n', False),
    ],
    ids=["stall", "exit"],
)
def test_the_bash_fixture_fails_without_worker_readiness(
    tmp_path: Path,
    stub_body: str,
    is_live: bool,
) -> None:
    """A bash worker that never signals readiness fails the fixture."""
    marker = tmp_path / "unready.pid"
    report = tmp_path / "unready.report"
    worker_pid = tmp_path / "setsid.pid"
    stub = fake_setsid_stub(tmp_path / "bin", stub_body)
    env = child_env(
        marker,
        report,
        FAKE_SETSID_PID=str(worker_pid),
        READINESS_POLLS="100",
        READINESS_POLL_INTERVAL="0.05",
    )
    env["PATH"] = f"{stub.parent}{os.pathsep}{env['PATH']}"
    process = start_fixture(
        [
            "/bin/bash",
            "-c",
            embedded_child_script("verify_supervised_bash_contract.py"),
        ],
        env,
    )
    try:
        started = wait_for_pid_file(
            worker_pid,
            seconds=4.0,
            context="the fake setsid worker",
        )
        if is_live:
            assert is_running(started), (
                "the live fake worker must be running before owned cleanup"
            )
        wait_for_exit(process, timeout=10.0)
        status, _stdout, stderr = collect_output(process)
        assert status != 0, "an unready worker must fail the fixture"
        assert "did not signal readiness" in stderr, (
            f"the failure must name readiness; got {stderr!r}"
        )
    finally:
        release_pid_file(marker)
        release_pid_file(worker_pid)


@_POSIX_SIGNALS
def test_the_python_fixture_accepts_worker_readiness(tmp_path: Path) -> None:
    """A worker that writes the readiness byte lets the Python fixture pass."""
    marker = tmp_path / "python.pid"
    report = tmp_path / "python.report"
    child = embedded_child_script("verify_supervised_coverage_contract.py")
    process = start_fixture(
        [sys.executable, "-I", "-S", "-c", child],
        child_env(marker, report, WORKER_READY_MODE="ready"),
    )
    try:
        wait_for_exit(process, timeout=10.0)
        assert process.returncode == 0, "a ready worker must let the fixture pass"
        assert marker.exists(), "the ready worker must publish its pid"
        started = wait_for_pid_file(
            marker,
            seconds=1.0,
            context="the ready Python worker",
        )
        assert is_running(started), (
            "the ready Python worker must be running before owned cleanup"
        )
    finally:
        release_pid_file(marker)
    status, stdout, stderr = collect_output(process)
    assert status == 0, f"the ready fixture must exit zero; got {status}"
    assert "coverage: 87.5%" in stdout, f"stdout was lost: {stdout!r}"
    assert "coverage-note" in stderr, f"stderr was lost: {stderr!r}"


@_POSIX_SIGNALS
@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("stall", "did not signal readiness"),
        ("exit", "exited before signalling readiness"),
    ],
    ids=["stall", "exit"],
)
def test_the_python_fixture_fails_without_worker_readiness(
    tmp_path: Path,
    mode: str,
    reason: str,
) -> None:
    """A Python worker that stalls or exits early fails the fixture."""
    marker = tmp_path / "python-unready.pid"
    report = tmp_path / "python-unready.report"
    child = embedded_child_script("verify_supervised_coverage_contract.py")
    process = start_fixture(
        [sys.executable, "-I", "-S", "-c", child],
        child_env(
            marker,
            report,
            READINESS_TIMEOUT_S="0.2",
            WORKER_READY_MODE=mode,
        ),
    )
    try:
        started = wait_for_pid_file(
            marker,
            seconds=1.0,
            context="the Python worker",
        )
        if mode == "stall":
            assert is_running(started), (
                "the stalled worker must be running before owned cleanup"
            )
        wait_for_exit(process, timeout=10.0)
        assert process.returncode != 0, "an unready worker must fail the fixture"
        assert marker.exists(), "the unready worker must have published its pid"
        status, _stdout, stderr = collect_output(process)
        assert status != 0, "an unready worker must fail the fixture"
        assert reason in stderr, f"the failure must say {reason!r}; got {stderr!r}"
    finally:
        release_pid_file(marker)


def test_a_reused_marker_pid_is_never_signalled_without_ownership(
    tmp_path: Path,
) -> None:
    """Reject an unowned marker that now names this unrelated process."""
    marker = tmp_path / "reused.pid"
    probe = """
import os
import sys
from pathlib import Path
from scripts.tests.supervised_fixture_support import release_pid_file

marker = Path(sys.argv[1])
marker.write_text(str(os.getpid()), encoding="utf-8")
try:
    release_pid_file(marker)
except AssertionError as error:
    print(f"unowned marker rejected: {error}", flush=True)
else:
    raise SystemExit("cleanup accepted a marker without a retained owner")
print("replacement process survived", flush=True)
"""
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv with no shell.
        [sys.executable, "-c", probe, str(marker)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, (
        "cleanup must reject the reused PID without signalling its process; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "replacement process survived" in result.stdout, (
        "the PID-reuse probe did not reach its post-cleanup assertion: "
        f"{result.stdout!r}"
    )
