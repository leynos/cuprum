"""Prove the Windows job object's ownership and cleanup decisions.

The launcher's supervision and interruption tests live in
`tests/test_ci_environment_lock_windows_contract.py`. This module isolates the
job-object adapter so its API contract, including attach and termination
failures, can be driven with a fake kernel32 on any host.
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
from tests.helpers.environment_lock_fixture import base_environment
from tests.helpers.environment_lock_support import terminate_process, wait_process

if typ.TYPE_CHECKING:
    import pathlib as pth


class _JobProcess:
    """A started process with the identifier the job API needs."""

    pid = 4321


class _FakeKernel32:
    """A kernel32 stand-in that records the job API calls."""

    def __init__(
        self,
        *,
        create: int = 7,
        open_process: int = 11,
        assign: bool = True,
        terminate: bool = True,
        wait: int = 0,
    ) -> None:
        """Configure the results each API call reports."""
        self.create = create
        self.open_process = open_process
        self.assign = assign
        self.terminate = terminate
        self.wait = wait
        self.calls: list[tuple[object, ...]] = []

    def __getattr__(self, name: str) -> object:
        """Resolve a kernel32 API name to its recording method."""
        handlers = {
            "CreateJobObjectW": self._create_job,
            "OpenProcess": self._open_process,
            "AssignProcessToJobObject": self._assign_process,
            "TerminateJobObject": self._terminate_job,
            "WaitForSingleObject": self._wait,
            "CloseHandle": self._close,
        }
        try:
            return handlers[name]
        except KeyError:
            raise AttributeError(name) from None

    def _create_job(self, *_args: object) -> int:
        """Record the job creation and return its handle."""
        self.calls.append(("create",))
        return self.create

    def _open_process(self, access: int, _inherit: bool, pid: int) -> int:
        """Record the process open and return its handle."""
        self.calls.append(("open", access, pid))
        return self.open_process

    def _assign_process(self, job: int, process: int) -> bool:
        """Record the assignment."""
        self.calls.append(("assign", job, process))
        return self.assign

    def _terminate_job(self, job: int, status: int) -> bool:
        """Record the termination request."""
        self.calls.append(("terminate", job, status))
        return self.terminate

    def _wait(self, job: int, milliseconds: int) -> int:
        """Record the wait for the job to empty."""
        self.calls.append(("wait", job, milliseconds))
        return self.wait

    def _close(self, handle: int) -> None:
        """Record the handle close."""
        self.calls.append(("close", handle))


def test_windows_job_assigns_terminates_and_waits() -> None:
    """The job owns the process tree and empty completion is awaited."""
    api = _FakeKernel32()
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert job.terminate(), "the job must report a completed termination"
    job.close()
    assert api.calls[0] == ("create",), f"the job was not created: {api.calls}"
    assert api.calls[1] == ("open", 0x101, 4321), (
        f"the child handle was not opened: {api.calls}"
    )
    assert api.calls[2] == ("assign", 7, 11), f"the child was not assigned: {api.calls}"
    assert api.calls[3] == ("close", 11), (
        f"the child handle must be closed: {api.calls}"
    )
    assert api.calls[4] == ("terminate", 7, 130), (
        f"the job was not terminated: {api.calls}"
    )
    assert api.calls[5] == ("wait", 7, 30_000), (
        f"the empty job was not awaited: {api.calls}"
    )
    assert api.calls[6] == ("close", 7), f"the job handle must close: {api.calls}"
    assert len(api.calls) == 7, f"the job API calls are unexpected: {api.calls}"


def test_windows_job_refuses_a_missing_job_handle() -> None:
    """A job that cannot be created is reported to the caller."""
    api = _FakeKernel32(create=0)
    assert guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api) is None, (
        "a missing job handle must not produce an owning job"
    )
    assert api.calls == [("create",)], f"no other call should run: {api.calls}"


def test_windows_job_refuses_a_failed_assignment() -> None:
    """An unassigned process must not look like an owned tree."""
    api = _FakeKernel32(assign=False)
    assert guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api) is None, (
        "a failed assignment must not produce an owning job"
    )
    assert ("close", 7) in api.calls, "the unassigned job handle must be closed"
    assert ("close", 11) in api.calls, "the process handle must be closed"


def test_windows_job_reports_a_failed_termination() -> None:
    """A failed termination must select the caller's fallback cleanup."""
    api = _FakeKernel32(terminate=False)
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert not job.terminate(), "a failed termination must be reported"
    assert not any(call[0] == "wait" for call in api.calls), (
        "a failed termination must not wait for the job"
    )
    job.close()


def test_windows_job_reports_a_timed_out_wait(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A job that does not empty within the bound selects the fallback."""
    api = _FakeKernel32(wait=0x102)
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert not job.terminate(), "a timed-out wait must be reported"
    assert ("wait", 7, 30_000) in api.calls, "the wait must use the bounded timeout"
    assert "did not empty" in capsys.readouterr().err, (
        "the timeout must be reported on stderr"
    )
    job.close()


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
            assert _process_has_exited(grandchild), (
                "the grandchild must be terminated with the job"
            )
        finally:
            job.close()
            terminate_process(holder)
