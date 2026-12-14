"""Prove the Windows job adapter's ownership and cleanup decisions.

The real descendant and launcher-drain tests live in
`test_ci_environment_lock_windows_end_to_end_contract.py`. This module drives
the job API with a fake kernel32 on any host.
"""

from __future__ import annotations

import ctypes
import typing as typ

from scripts import environment_lock_windows as guard_windows
from scripts.environment_lock_win32 import (
    JOB_OBJECT_BASIC_PROCESS_ID_LIST,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
)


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
        self.process_ids: list[int] = [4321, 4322]
        self.image_names: list[str] = ["mspdbsrv.exe", "python.exe"]
        self.query_ok = True
        self.set_info = True
        self.limit_flags = 0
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
            "SetInformationJobObject": self._set_job_info,
            "QueryInformationJobObject": self._query_job,
            "QueryFullProcessImageNameW": self._image_name,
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

    def _set_job_info(
        self,
        job: int,
        information_class: int,
        info_pointer: object,
        _length: int,
    ) -> bool:
        """Record the limit request and the flags the caller actually set.

        The limit is read back through the pointer the adapter passed, so a
        job created without ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` is
        distinguishable from one that carries it.

        Returns
        -------
        bool
            The configured ``set_info`` result.
        """
        self.calls.append(("set-info", job, information_class))
        # The adapter passes ``ctypes.byref(limits)``; recover the structure it
        # points at so the test asserts the flags the job was configured with.
        limits = ctypes.cast(
            typ.cast("ctypes._CArgObject", info_pointer),
            ctypes.POINTER(guard_windows.ExtendedLimitInformation),
        ).contents
        self.limit_flags = limits.BasicLimitInformation.LimitFlags
        return self.set_info

    def _query_job(
        self,
        job: int,
        information_class: int,
        info_pointer: object,
        *_rest: object,
    ) -> bool:
        """Record the query and answer accounting or process-id requests."""
        self.calls.append(("query", job))
        if not self.query_ok:
            return False
        info = typ.cast("typ.Any", info_pointer)._obj
        if information_class == JOB_OBJECT_BASIC_PROCESS_ID_LIST:
            info.NumberOfAssignedProcesses = len(self.process_ids)
            info.NumberOfProcessIdsInList = len(self.process_ids)
            for index, pid in enumerate(self.process_ids):
                info.ProcessIdList[index] = pid
            return True
        info.ActiveProcesses = (
            self.active.pop(0) if len(self.active) > 1 else self.active[0]
        )
        return True

    def _image_name(
        self,
        _handle: int,
        _flags: int,
        buffer: object,
        _size: object,
    ) -> bool:
        """Write the next configured image name into the caller's buffer."""
        if not self.image_names:
            return False
        name = self.image_names.pop(0)
        typ.cast("typ.Any", buffer).value = f"C:\\tools\\{name}"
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
        ("set-info", 7, 9),
        ("open", 0x101, 4321),
        ("assign", 7, 11),
        ("close", 11),
        ("terminate", 7, 130),
        ("query", 7),
        ("close", 7),
    ]
    assert api.calls == expected, f"the job API calls are unexpected: {api.calls}"


def test_windows_job_sets_the_kill_on_close_limit() -> None:
    """The owning job carries kill-on-close, so a killed launcher ends members."""
    api = _FakeKernel32()
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert api.limit_flags & JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, (
        "the job must be configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; "
        f"flags were {api.limit_flags:#06x}"
    )
    job.close()


def test_windows_job_describes_active_processes() -> None:
    """The drain diagnostic names the members still assigned to the job."""
    api = _FakeKernel32()
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job must attach"
    assert job.describe_processes() == ["mspdbsrv.exe(4321)", "python.exe(4322)"], (
        "the job must describe each assigned process by name and pid"
    )


def test_windows_job_refuses_a_failed_limit() -> None:
    """A job that cannot carry the kill-on-close limit is not used."""
    api = _FakeKernel32()
    api.set_info = False
    assert guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api) is None, (
        "a job without the kill-on-close limit must not own the child"
    )
    assert ("close", 7) in api.calls, "the unconfigured job handle must be closed"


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


def test_windows_job_reports_a_timed_out_drain() -> None:
    """A job that does not drain within the bound selects the fallback."""
    api = _FakeKernel32()
    api.active = [1]
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert not job.terminate(timeout_ms=1), "a timed-out drain must be reported"
    assert ("query", 7) in api.calls, "the drain must read active processes"
    job.close()


def test_windows_job_reports_a_failed_drain_query() -> None:
    """A failed accounting query is an unconfirmed drain, not success."""
    api = _FakeKernel32()
    api.query_ok = False
    job = guard_windows.WindowsJob.attach(_JobProcess(), kernel32=api)
    assert job is not None, "the fake job API must attach the process"
    assert not job.terminate(timeout_ms=1), "a failed query must be reported"
    job.close()


def test_resume_process_resumes_every_thread_of_the_child() -> None:
    """Only threads owned by the guarded child are resumed."""
    api = _FakeKernel32()
    api.threads = [(4321, 111), (999, 222), (4321, 112)]
    api.resume_returns = [1, 1]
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


def test_resume_process_accepts_a_previous_suspend_count_of_one() -> None:
    """A ResumeThread return of one means the thread is now running."""
    api = _FakeKernel32()
    api.threads = [(4321, 111)]
    api.resume_returns = [1]
    assert guard_windows.resume_process(4321, kernel32=api), (
        "a previous suspend count of one is a successful resume"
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
