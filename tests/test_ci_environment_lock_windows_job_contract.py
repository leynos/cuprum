"""Prove the Windows job object's ownership and cleanup decisions.

The launcher's supervision and interruption tests live in
`tests/test_ci_environment_lock_windows_contract.py`. This module isolates the
job-object adapter so its API contract, including attach and termination
failures, can be driven with a fake kernel32 on any host.
"""

from __future__ import annotations

from scripts import environment_lock_windows as guard_windows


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
    ) -> None:
        """Configure the results each API call reports."""
        self.create = create
        self.open_process = open_process
        self.assign = assign
        self.terminate = terminate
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
        return 0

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
    assert api.calls[5] == ("wait", 7, 0xFFFFFFFF), (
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
