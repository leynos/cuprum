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
until it stops or the bound expires. The job carries
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``, so a hard-killed launcher ends its
remaining members when the job handle closes.

The module imports only the standard library. It is imported on every platform
so the bootstrap import contract covers it, but the job API is used only when
the launcher takes the Windows supervision path.
"""

from __future__ import annotations

import ctypes
import time
import typing as typ

from scripts.environment_lock_win32 import (
    CREATE_SUSPENDED,
    INVALID_HANDLE,
    JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
    JOB_OBJECT_BASIC_PROCESS_ID_LIST,
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    RESUME_FAILED,
    SET_QUOTA,
    SYNCHRONIZE,
    TERMINATE,
    TH32CS_SNAPTHREAD,
    THREAD_SUSPEND_RESUME,
    ExtendedLimitInformation,
    JobAccounting,
    ProcessIdList,
    ThreadEntry,
)

__all__ = (
    "CREATE_SUSPENDED",
    "TERMINATION_TIMEOUT_MS",
    "WindowsJob",
    "resume_process",
)


class _ProcessIdentity(typ.Protocol):
    """The process identifier the job API needs."""

    pid: int


#: Upper bound for the job to drain after termination or a normal exit.
#: A gate that leaves members running past this bound fails rather than
#: releasing the lock with unconfirmed cleanup.
TERMINATION_TIMEOUT_MS = 120_000

#: Interval between active-process readings, in milliseconds.
_POLL_MS = 50

#: The exit code recorded for the terminated job.
_INTERRUPTED = 130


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
    calls.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    calls.SetInformationJobObject.restype = ctypes.c_int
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
    calls.Thread32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(ThreadEntry)]
    calls.Thread32First.restype = ctypes.c_int
    calls.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(ThreadEntry)]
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
        SYNCHRONIZE,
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
        THREAD_SUSPEND_RESUME,
        False,  # ruff: ignore[boolean-positional-value-in-call] - WIN32 flag.
        thread_id,
    )
    if not handle:
        return False
    try:
        return api.ResumeThread(handle) != RESUME_FAILED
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
    entry = ThreadEntry()
    entry.dwSize = ctypes.sizeof(ThreadEntry)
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
    snapshot = calls.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == INVALID_HANDLE:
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
        limits = ExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        configured = calls.SetInformationJobObject(
            handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        )
        if not configured:
            calls.CloseHandle(handle)
            return None
        process_handle = calls.OpenProcess(
            SET_QUOTA | TERMINATE,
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

        Notes
        -----
        A drain that expires leaves its members running. Closing the last job
        handle then ends them, because the job carries
        ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.
        """
        api = typ.cast("typ.Any", self._kernel32)
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            accounting = JobAccounting()
            queried = api.QueryInformationJobObject(
                self._handle,
                JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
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

    def active_process_ids(self) -> list[int]:
        """Return the ids still assigned to the job.

        Returns
        -------
        list of int
            Up to the listing capacity's process ids; an empty list when the
            query fails or the job is empty.
        """
        api = typ.cast("typ.Any", self._kernel32)
        listing = ProcessIdList()
        queried = api.QueryInformationJobObject(
            self._handle,
            JOB_OBJECT_BASIC_PROCESS_ID_LIST,
            ctypes.byref(listing),
            ctypes.sizeof(listing),
            None,
        )
        if not queried:
            return []
        count = min(listing.NumberOfProcessIdsInList, len(listing.ProcessIdList))
        return [int(listing.ProcessIdList[index]) for index in range(count)]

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
        return self.wait_empty(timeout_ms)

    def close(self) -> None:
        """Release the job handle."""
        api = typ.cast("typ.Any", self._kernel32)
        api.CloseHandle(self._handle)
