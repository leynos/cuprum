"""Own a Windows job object for one guarded child process tree.

On Windows the launcher supervises the guarded command instead of replacing its
own process. An interrupted command can leave a descendant running after the
direct child exits, so terminating only that child would release the worktree
lock while the descendant still uses ``.venv``.

The child is created suspended and resumed only after it has joined a job
object, so a descendant created immediately after creation cannot escape the
job. Interruption terminates the job and drains it by polling the job's
documented active-process accounting, because a job handle does not signal on
ordinary emptiness. Normal exit also drains the job before the lock is
released, so a descendant that outlives the foreground command keeps the lock
until it stops or the bound expires.

The module imports only the standard library. It is imported on every platform
so the bootstrap import contract covers it, but the job API is used only when
the launcher takes the Windows supervision path.
"""

from __future__ import annotations

import ctypes
import sys
import time
import typing as typ


class _ProcessIdentity(typ.Protocol):
    """The process identifier the job API needs."""

    pid: int


#: Create the guarded child suspended so it cannot spawn before assignment.
CREATE_SUSPENDED = 0x00000004

#: Upper bound for the job to drain after termination or a normal exit.
TERMINATION_TIMEOUT_MS = 30_000

#: Interval between active-process readings, in milliseconds.
_POLL_MS = 50

#: The exit code recorded for the terminated job.
_INTERRUPTED = 130

#: Process access rights required by ``AssignProcessToJobObject``.
_SET_QUOTA = 0x0100
_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000

#: Thread access required by ``ResumeThread``.
_THREAD_SUSPEND_RESUME = 0x0002

#: Snapshot every thread in the system; entries name their owning process.
_TH32CS_SNAPTHREAD = 0x00000004

#: ``QueryInformationJobObject`` class returning active-process accounting.
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1

#: ``ResumeThread`` failure value.
_RESUME_FAILED = 0xFFFFFFFF

#: A ``CreateToolhelp32Snapshot`` failure value.
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _ThreadEntry(ctypes.Structure):
    """One entry from a system thread snapshot (``THREADENTRY32``)."""

    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


class _JobAccounting(ctypes.Structure):
    """The job's accounting record (``JOBOBJECT_BASIC_ACCOUNTING_INFORMATION``)."""

    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    ]


def _configure(api: object) -> None:
    """Declare the handle-returning signatures the default ctypes lacks."""
    calls = typ.cast("typ.Any", api)
    calls.CreateJobObjectW.restype = ctypes.c_void_p
    calls.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    calls.OpenProcess.restype = ctypes.c_void_p
    calls.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    calls.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    calls.AssignProcessToJobObject.restype = ctypes.c_int
    calls.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    calls.TerminateJobObject.restype = ctypes.c_int
    calls.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    calls.QueryInformationJobObject.restype = ctypes.c_int
    calls.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    calls.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    calls.Thread32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry)]
    calls.Thread32First.restype = ctypes.c_int
    calls.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry)]
    calls.Thread32Next.restype = ctypes.c_int
    calls.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    calls.OpenThread.restype = ctypes.c_void_p
    calls.ResumeThread.argtypes = [ctypes.c_void_p]
    calls.ResumeThread.restype = ctypes.c_uint32
    calls.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    calls.WaitForSingleObject.restype = ctypes.c_uint32
    calls.CloseHandle.argtypes = [ctypes.c_void_p]
    calls.CloseHandle.restype = ctypes.c_int


def _kernel32(kernel32: object | None) -> object | None:
    """Return an injected API or load and configure the real DLL."""
    if kernel32 is not None:
        return kernel32
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    try:
        api = win_dll("kernel32", use_last_error=True)
    except OSError:
        return None
    _configure(api)
    return api


def _process_alive(calls: object, pid: int) -> bool:
    """Return whether ``pid`` still exists, using a synchronizing handle."""
    api = typ.cast("typ.Any", calls)
    handle = api.OpenProcess(
        _SYNCHRONIZE,
        False,  # ruff: ignore[boolean-positional-value-in-call] - WIN32 flag.
        pid,
    )
    if not handle:
        return False
    try:
        return api.WaitForSingleObject(handle, 0) != 0
    finally:
        api.CloseHandle(handle)


def _resume_thread(calls: object, thread_id: int) -> bool:
    """Resume one suspended thread.

    ``ResumeThread`` returns the previous suspend count; a successful call
    already drops the count by one, and ``CREATE_SUSPENDED`` starts it at one.
    A return of ``0`` therefore means the thread was not suspended, and ``1``
    means it is now running.

    Returns
    -------
    bool
        Whether the thread was opened and resumed without a Win32 failure.
    """
    api = typ.cast("typ.Any", calls)
    handle = api.OpenThread(
        _THREAD_SUSPEND_RESUME,
        False,  # ruff: ignore[boolean-positional-value-in-call] - WIN32 flag.
        thread_id,
    )
    if not handle:
        return False
    try:
        return api.ResumeThread(handle) != _RESUME_FAILED
    finally:
        api.CloseHandle(handle)


def _resume_owned_threads(calls: object, pid: int, snapshot: int) -> bool | None:
    """Resume every thread the snapshot reports for ``pid``.

    Returns
    -------
    bool or None
        ``True`` after a resume, ``False`` when a resume failed, or ``None``
        when the snapshot holds no thread for the process.
    """
    api = typ.cast("typ.Any", calls)
    entry = _ThreadEntry()
    entry.dwSize = ctypes.sizeof(_ThreadEntry)
    found = False
    has_entry = api.Thread32First(snapshot, ctypes.byref(entry))
    while has_entry:
        if entry.th32OwnerProcessID == pid:
            if not _resume_thread(api, entry.th32ThreadID):
                return False
            found = True
        has_entry = api.Thread32Next(snapshot, ctypes.byref(entry))
    return True if found else None


def resume_process(pid: int, *, kernel32: object | None = None) -> bool:
    """Resume every thread of a child created with ``CREATE_SUSPENDED``.

    Parameters
    ----------
    pid : int
        The suspended child's process identifier.
    kernel32 : object, optional
        Injected kernel32 API for tests; production loads the DLL.

    Returns
    -------
    bool
        Whether the child was resumed, or had already exited.
    """
    api = _kernel32(kernel32)
    if api is None:
        return False
    calls = typ.cast("typ.Any", api)
    snapshot = calls.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == _INVALID_HANDLE:
        return False
    try:
        resumed = _resume_owned_threads(calls, pid, snapshot)
        if resumed is not None:
            return resumed
        return not _process_alive(calls, pid)
    finally:
        calls.CloseHandle(snapshot)


class WindowsJob:
    """A job object that tracks one guarded child and its descendants."""

    def __init__(self, kernel32: object, handle: int) -> None:
        """Store the API module and job handle."""
        self._kernel32 = kernel32
        self._handle = handle

    @classmethod
    def attach(
        cls,
        process: _ProcessIdentity,
        *,
        kernel32: object | None = None,
    ) -> WindowsJob | None:
        """Assign a started process to a new job, or return ``None``.

        Parameters
        ----------
        process : _ProcessIdentity
            The started child, whose process identifier is used to obtain the
            handle the job needs.
        kernel32 : object, optional
            Injected kernel32 API for tests; production loads the DLL.

        Returns
        -------
        WindowsJob or None
            The owning job, or ``None`` when the job cannot be created or the
            child cannot be assigned to it.
        """
        api = _kernel32(kernel32)
        if api is None:
            return None
        calls = typ.cast("typ.Any", api)
        handle = calls.CreateJobObjectW(None, None)
        if not handle:
            return None
        process_handle = calls.OpenProcess(
            _SET_QUOTA | _TERMINATE,
            False,  # ruff: ignore[boolean-positional-value-in-call] - WIN32 flag.
            process.pid,
        )
        if not process_handle:
            calls.CloseHandle(handle)
            return None
        assigned = calls.AssignProcessToJobObject(handle, process_handle)
        calls.CloseHandle(process_handle)
        if not assigned:
            calls.CloseHandle(handle)
            return None
        return cls(api, typ.cast("int", handle))

    def wait_empty(self, timeout_ms: int = TERMINATION_TIMEOUT_MS) -> bool:
        """Drain the job by polling its documented active-process count.

        A job handle does not signal when its processes merely exit; Microsoft
        documents the signalled state only for an exceeded end-of-job time
        limit. The accounting record's ``ActiveProcesses`` is the documented
        observation, so it is polled until zero or the bound expires.

        Parameters
        ----------
        timeout_ms : int, optional
            Upper bound for the drain, in milliseconds.

        Returns
        -------
        bool
            Whether the job reported no active processes within the bound.
        """
        api = typ.cast("typ.Any", self._kernel32)
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            accounting = _JobAccounting()
            queried = api.QueryInformationJobObject(
                self._handle,
                _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                None,
            )
            if not queried:
                return False
            if accounting.ActiveProcesses == 0:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(_POLL_MS / 1000, remaining))

    def terminate(self, timeout_ms: int = TERMINATION_TIMEOUT_MS) -> bool:
        """Terminate every job process and drain it within the bound.

        Parameters
        ----------
        timeout_ms : int, optional
            Upper bound for the drain, in milliseconds.

        Returns
        -------
        bool
            Whether the job API reported that the tree was terminated and the
            job emptied within the bound. A caller that receives ``False`` must
            use its fallback cleanup; the timeout is also reported on stderr.
        """
        api = typ.cast("typ.Any", self._kernel32)
        if not api.TerminateJobObject(self._handle, _INTERRUPTED):
            return False
        if self.wait_empty(timeout_ms):
            return True
        print(
            "[cuprum env-lock] warning: the interrupted job did not empty "
            f"within {timeout_ms // 1000}s",
            file=sys.stderr,
            flush=True,
        )
        return False

    def close(self) -> None:
        """Release the job handle."""
        api = typ.cast("typ.Any", self._kernel32)
        api.CloseHandle(self._handle)
