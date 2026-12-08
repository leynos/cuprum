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
    """A kernel32 stand-in that records the job and thread API calls."""

    def __init__(
        self,
        *,
        create: int = 7,
        assign: bool = True,
        terminate: bool = True,
        wait: int = 0,
    ) -> None:
        """Configure the results each API call reports."""
        self.create = create
        self.open_process = 11
        self.assign = assign
        self.terminate = terminate
        self.wait = wait
        self.active: list[int] = [0]
        self.query_ok = True
        self.snapshot = 99
        self.threads: list[tuple[int, int]] = []
        self.resume_returns: list[int] = []
        self.calls: list[tuple[object, ...]] = []
        self._thread_index = 0

    def __getattr__(self, name: str) -> object:
        """Resolve a kernel32 API name to its recording method."""
        handlers = {
            "CreateJobObjectW": self._create_job,
            "OpenProcess": self._open_process,
            "AssignProcessToJobObject": self._assign_process,
            "TerminateJobObject": self._terminate_job,
            "QueryInformationJobObject": self._query_job,
            "CreateToolhelp32Snapshot": self._snapshot,
            "Thread32First": self._thread_first,
            "Thread32Next": self._thread_next,
            "OpenThread": self._open_thread,
            "ResumeThread": self._resume_thread,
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

    def _query_job(
        self,
        job: int,
        _information_class: int,
        info_pointer: object,
        _length: int,
        _returned: object,
    ) -> bool:
        """Record the accounting query and report the next active count."""
        self.calls.append(("query", job))
        if not self.query_ok:
            return False
        info = typ.cast("typ.Any", info_pointer)._obj
        info.ActiveProcesses = (
            self.active.pop(0) if len(self.active) > 1 else self.active[0]
        )
        return True

    def _snapshot(self, flags: int, _pid: int) -> int:
        """Record the thread snapshot request."""
        self.calls.append(("snapshot", flags))
        return self.snapshot

    def _thread_first(self, snapshot: int, entry_pointer: object) -> bool:
        """Record the first thread enumeration call."""
        self.calls.append(("thread-first", snapshot))
        self._thread_index = 0
        return self._set_thread(entry_pointer)

    def _thread_next(self, snapshot: int, entry_pointer: object) -> bool:
        """Record the next thread enumeration call."""
        self.calls.append(("thread-next", snapshot))
        self._thread_index += 1
        return self._set_thread(entry_pointer)

    def _set_thread(self, entry_pointer: object) -> bool:
        """Populate the entry with the next fake thread, if any."""
        if self._thread_index >= len(self.threads):
            return False
        owner, thread = self.threads[self._thread_index]
        entry = typ.cast("typ.Any", entry_pointer)._obj
        entry.th32OwnerProcessID = owner
        entry.th32ThreadID = thread
        return True

    def _open_thread(self, access: int, _inherit: bool, thread: int) -> int:
        """Record the thread open and return a distinct handle."""
        self.calls.append(("open-thread", access, thread))
        return thread + 100

    def _resume_thread(self, handle: int) -> int:
        """Record the resume and report the next previous suspend count."""
        self.calls.append(("resume", handle))
        return self.resume_returns.pop(0) if self.resume_returns else 0

    def _wait(self, handle: int, milliseconds: int) -> int:
        """Record a process or job wait and return the configured result."""
        self.calls.append(("wait", handle, milliseconds))
        return self.wait

    def _close(self, handle: int) -> None:
        """Record the handle close."""
        self.calls.append(("close", handle))


def test_windows_job_assigns_terminates_and_drains() -> None:
    """The job owns the process tree and is drained by accounting."""
    api = _FakeKernel32()
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert job.terminate(), "the job must report a completed termination"
    job.close()
    expected = [
        ("create",),
        ("open", 0x101, 4321),
        ("assign", 7, 11),
        ("close", 11),
        ("terminate", 7, 130),
        ("query", 7),
        ("close", 7),
    ]
    assert api.calls == expected, f"the job API calls are unexpected: {api.calls}"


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
    assert not any(call[0] == "query" for call in api.calls), (
        "a failed termination must not drain the job"
    )
    job.close()


def test_windows_job_reports_a_timed_out_drain(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A job that does not drain within the bound selects the fallback."""
    api = _FakeKernel32()
    api.active = [1]
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert not job.terminate(timeout_ms=1), "a timed-out drain must be reported"
    assert ("query", 7) in api.calls, "the drain must read active processes"
    assert "did not empty" in capsys.readouterr().err, (
        "the timeout must be reported on stderr"
    )
    job.close()


def test_windows_job_reports_a_failed_drain_query(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed accounting query is an unconfirmed drain, not success."""
    api = _FakeKernel32()
    api.query_ok = False
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert not job.terminate(timeout_ms=1), "a failed query must be reported"
    assert "did not empty" in capsys.readouterr().err, (
        "the unconfirmed drain must be reported on stderr"
    )
    job.close()


def test_resume_process_resumes_every_thread_of_the_child() -> None:
    """Only threads owned by the guarded child are resumed."""
    api = _FakeKernel32()
    api.threads = [(4321, 111), (999, 222), (4321, 112)]
    assert guard_windows.resume_process(4321, kernel32=api), (
        "the suspended child must be resumed"
    )
    resumed = [call for call in api.calls if call[0] == "resume"]
    assert resumed == [("resume", 211), ("resume", 212)], (
        f"only the child's threads must be resumed: {api.calls}"
    )


def test_resume_process_reports_a_failed_snapshot() -> None:
    """A host that cannot enumerate threads must not report a resume."""
    api = _FakeKernel32()
    api.snapshot = 0
    assert not guard_windows.resume_process(4321, kernel32=api), (
        "a failed snapshot must be reported"
    )


def test_resume_process_accepts_a_child_that_already_exited() -> None:
    """A child that exited before resumption needs no thread operation."""
    api = _FakeKernel32()
    api.wait = 0
    assert guard_windows.resume_process(4321, kernel32=api), (
        "an exited child is not left suspended"
    )


def test_resume_process_reports_a_live_child_without_threads() -> None:
    """A live child with no discoverable thread is a resume failure."""
    api = _FakeKernel32()
    api.wait = 0x102
    assert not guard_windows.resume_process(4321, kernel32=api), (
        "a live but unresumable child must be reported"
    )


def test_resume_process_reports_a_failed_resume() -> None:
    """A ResumeThread failure must not look like a resumed child."""
    api = _FakeKernel32()
    api.threads = [(4321, 111)]
    api.resume_returns = [0xFFFFFFFF]
    assert not guard_windows.resume_process(4321, kernel32=api), (
        "a failed ResumeThread must be reported"
    )
    assert ("close", 211) in api.calls, "the thread handle must be closed"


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
