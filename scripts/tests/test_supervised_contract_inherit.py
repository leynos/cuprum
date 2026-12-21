"""Shared helpers and fixture readiness contracts for the contract scripts.

``run_with_inherited_output`` saves both standard descriptors, redirects them
into one pipe, and reads the pipe back. The setup is several separate
acquisitions, and the interesting failure is a partial one: a run that raises
must not leak the read end, and a save that fails must not leak the pipe it was
about to redirect.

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
    ROOT,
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

_PROBE = """
import os
import sys
from unittest import mock

sys.path.insert(0, str(__import__("pathlib").Path(sys.argv[1]) / "scripts"))
from supervised_contract_inherit import run_with_inherited_output


def count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except FileNotFoundError:
        print("SKIP_NO_PROCFS", flush=True)
        raise SystemExit(77)


class Boom(RuntimeError):
    pass


# The successful path: the run's output is captured and handed back.
def succeeding_run() -> str:
    print("captured-text", flush=True)
    return "result"


returned, data = run_with_inherited_output(succeeding_run)
assert returned == "result", returned
assert data == "captured-text\\n", data

# The failing path: the failure propagates and nothing is left open.
before = count()


def failing_run() -> None:
    print("never returned", flush=True)
    raise Boom("the supervised run failed")


try:
    run_with_inherited_output(failing_run)
except Boom:
    pass
else:
    raise SystemExit("the run's failure must propagate")

after = count()
print(f"before={before} after={after}")
if after > before:
    raise SystemExit(f"the helper leaked {after - before} descriptor(s)")

# A failure during setup, after the first save but before the second: the
# helper must release both the pipe and the first saved descriptor.
calls = [0]
real_dup = os.dup


def failing_second_dup(fd: int) -> int:
    calls[0] += 1
    if calls[0] == 2:
        raise OSError("injected second os.dup failure")
    return real_dup(fd)


setup_before = count()
with mock.patch.object(os, "dup", side_effect=failing_second_dup):
    try:
        run_with_inherited_output(succeeding_run)
    except OSError:
        pass
    else:
        raise SystemExit("the injected setup failure must propagate")
setup_after = count()
print(f"setup_before={setup_before} setup_after={setup_after}")
if setup_after > setup_before:
    raise SystemExit(
        f"the partial setup leaked {setup_after - setup_before} descriptor(s)"
    )
"""


def test_the_helper_releases_every_descriptor_it_acquires(tmp_path: Path) -> None:
    """The captured text survives, and a raising run leaks no descriptor."""
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE, encoding="utf-8")

    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - a fixed argv with no shell.
        [sys.executable, "-I", str(probe), str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode == 77:
        pytest.skip("procfs is unavailable for descriptor counting")
    assert result.returncode == 0, (
        "the helper must capture the run's output, propagate its failure, and "
        "leak no descriptor; "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "before=" in result.stdout, (
        f"the probe must report its descriptor counts; got {result.stdout!r}"
    )
    assert "setup_before=" in result.stdout, (
        f"the probe must report its partial-setup counts; got {result.stdout!r}"
    )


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
        [sys.executable, "-c", child],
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
        [sys.executable, "-c", child],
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
