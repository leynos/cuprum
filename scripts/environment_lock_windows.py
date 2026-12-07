"""Own a Windows job object for one guarded child process tree.

On Windows the launcher supervises the guarded command instead of replacing its
own process. An interrupted command can leave a descendant running after the
direct child exits, so terminating only that child would release the worktree
lock while the descendant still uses ``.venv``. Assigning the child to a job
object lets the interruption path terminate the whole tree and wait for the job
to empty before the lock descriptor closes.

The module imports only the standard library. It is imported on every platform
so the bootstrap import contract covers it, but the job API is used only when
the launcher takes the Windows supervision path.
"""

from __future__ import annotations

import ctypes
import sys
import typing as typ


class _ProcessIdentity(typ.Protocol):
    """The process identifier the job API needs."""

    pid: int


#: Upper bound for the job to empty after termination, in milliseconds.
_TERMINATION_TIMEOUT_MS = 30_000

#: ``WaitForSingleObject`` result for a timed-out wait.
_WAIT_TIMEOUT = 0x102

#: The exit code recorded for the terminated job.
_INTERRUPTED = 130

#: Process access rights required by ``AssignProcessToJobObject``.
_SET_QUOTA = 0x0100
_TERMINATE = 0x0001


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
    calls.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    calls.WaitForSingleObject.restype = ctypes.c_uint32
    calls.CloseHandle.argtypes = [ctypes.c_void_p]
    calls.CloseHandle.restype = ctypes.c_int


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
        if kernel32 is not None:
            api = kernel32
        else:
            win_dll = getattr(ctypes, "WinDLL", None)
            if win_dll is None:
                return None
            try:
                api = win_dll("kernel32", use_last_error=True)
            except OSError:
                # A host without the Windows API cannot own a job; the caller
                # falls back to direct termination.
                return None
            _configure(api)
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

    def terminate(self) -> bool:
        """Terminate every job process and wait boundedly for it to empty.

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
        result = api.WaitForSingleObject(self._handle, _TERMINATION_TIMEOUT_MS)
        if result == _WAIT_TIMEOUT:
            print(
                "[cuprum env-lock] warning: the interrupted job did not empty "
                f"within {_TERMINATION_TIMEOUT_MS // 1000}s",
                file=sys.stderr,
                flush=True,
            )
            return False
        return True

    def close(self) -> None:
        """Release the job handle."""
        api = typ.cast("typ.Any", self._kernel32)
        api.CloseHandle(self._handle)
