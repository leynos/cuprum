"""Prove the real Windows job-object and launcher supervision paths.

The fake-kernel32 contracts live in
`test_ci_environment_lock_windows_job_contract.py`; this module runs only on
Windows because it starts real processes and inspects their exit state.
"""

from __future__ import annotations

import ctypes
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import time
import typing as typ

import pytest

from scripts import environment_lock_windows as guard_windows
from tests.helpers.environment_lock_fixture import (
    base_environment,
    make_guard_worktree,
)
from tests.helpers.environment_lock_support import (
    run_guard,
    terminate_process,
    wait_process,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def _wait_for_file(
    path: pth.Path,
    process: subprocess.Popen[bytes],
    label: str,
) -> None:
    """Wait for a fixture child to create its next handshake file."""
    deadline = time.monotonic() + 60.0
    while not path.exists():
        status = process.poll()
        if status is not None:
            _status, _stdout, stderr = wait_process(process)
            message = f"the child exited with {status} before {label}: {stderr}"
            raise AssertionError(message)
        if time.monotonic() >= deadline:
            message = f"the child did not reach {label} within 60s"
            raise AssertionError(message)
        time.sleep(0.02)


def _wait_for_exit(pid: int, *, timeout: float = 10.0) -> bool:
    """Wait up to *timeout* for a Windows process to exit.

    The job accounting can reach zero before the process object's signalled
    state is observable, so the assertion must tolerate a short teardown
    delay without accepting a process that keeps running.

    Returns
    -------
    bool
        Whether the process exited within the bound.
    """
    deadline = time.monotonic() + timeout
    while not _process_has_exited(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _process_has_exited(pid: int) -> bool:
    """Return whether a Windows process has exited."""
    win_dll = getattr(ctypes, "WinDLL", None)
    assert win_dll is not None, "the real Windows job test requires ctypes.WinDLL"
    kernel32 = win_dll("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    # ruff: ignore[boolean-positional-value-in-call] - WIN32 inherit flag.
    handle = kernel32.OpenProcess(0x00100000, False, pid)
    if not handle:
        return True
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="the real Windows job path")
def test_windows_job_terminates_a_descendant(tmp_path: pth.Path) -> None:
    """The real job wait kills a grandchild spawned by the guarded child."""
    started = tmp_path / "started"
    spawn = tmp_path / "spawn"
    pid_file = tmp_path / "grandchild.pid"
    holder_code = (
        "import pathlib, subprocess, sys, time\n"
        "started, spawn, pid_file = map(pathlib.Path, sys.argv[1:4])\n"
        "started.write_text('ready', encoding='utf-8')\n"
        "deadline = time.monotonic() + 60\n"
        "while not spawn.exists():\n"
        "    if time.monotonic() > deadline:\n"
        "        raise SystemExit(9)\n"
        "    time.sleep(0.02)\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)'])\n"
        "pid_file.write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    with subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        [sys.executable, "-c", holder_code, str(started), str(spawn), str(pid_file)],
        env=dict(base_environment()),
    ) as holder:
        job = guard_windows.WindowsJob.attach(holder)
        assert job is not None, "the real job API must own the child"
        try:
            _wait_for_file(started, holder, "readiness")
            spawn.write_text("go", encoding="utf-8")
            _wait_for_file(pid_file, holder, "the grandchild pid")
            grandchild = int(pid_file.read_text(encoding="utf-8").strip())
            assert job.terminate(), "the job must terminate and empty"
            holder.wait(timeout=10)
            assert _wait_for_exit(grandchild), (
                "the grandchild must be terminated with the job"
            )
        finally:
            job.close()
            terminate_process(holder)


@pytest.mark.skipif(os.name != "nt", reason="the real Windows launcher path")
def test_the_launcher_drains_a_descendant_after_the_foreground_exits(
    tmp_path: pth.Path,
) -> None:
    """The suspended launcher keeps the lock until a job descendant stops."""
    root = make_guard_worktree(tmp_path)
    pid_file = tmp_path / "grandchild.pid"
    started = tmp_path / "started"
    holder_code = (
        "import pathlib, subprocess, sys\n"
        "pid_file, started = map(pathlib.Path, sys.argv[1:3])\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(10)'])\n"
        "pid_file.write_text(str(child.pid), encoding='utf-8')\n"
        "started.write_text('ok', encoding='utf-8')\n"
    )
    completed = run_guard(
        root,
        [sys.executable, "-c", holder_code, str(pid_file), str(started)],
    )
    assert completed.returncode == 0, (
        f"the launcher must run the child: {completed.stderr}"
    )
    assert started.exists(), "the foreground child must have run"
    grandchild = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_for_exit(grandchild), (
        "the launcher must drain the job before releasing the lock"
    )
