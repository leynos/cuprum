"""The production seams the launcher uses to run one guarded command.

The hooks keep the clock, the lock-file opener, process replacement and the
re-entry probe injectable for tests and diagnosis. They import only the
standard library and the lock backend, so they are safe to load before the
protected project environment exists.
"""

from __future__ import annotations

import dataclasses as dc
import importlib
import os
import time
import typing as typ

from scripts.environment_lock_backend import (
    descriptor_holds_lock,
    open_lock_file,
    try_hold_lock,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def _windows_pid_alive(pid: int) -> bool:
    """Return whether a Windows process still exists."""
    ctypes = importlib.import_module("ctypes")
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return True
    try:
        kernel32 = win_dll("kernel32", use_last_error=True)
    except OSError:
        return True
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(
        0x00100000,  # SYNCHRONIZE
        False,  # ruff: ignore[boolean-positional-value-in-call] - WIN32 flag.
        pid,
    )
    if not handle:
        return False
    try:
        return bool(kernel32.WaitForSingleObject(handle, 0))
    finally:
        kernel32.CloseHandle(handle)


def pid_is_alive(pid: int) -> bool:
    """Return whether ``pid`` names a live process.

    Re-entry trusts the holder record, which is written after acquisition. If
    the recorded owner exits and another gate acquires the lock before a stale
    descendant re-enters, the record may still name the previous owner while
    the lock is already held by the new one. Requiring the recorded owner to be
    alive closes that interleaving, because a marker can only be stale after
    its owner has exited.

    Returns
    -------
    bool
        Whether the process exists. A liveness check is deliberately
        conservative: an error that does not prove absence counts as alive, so
        a supported re-entry is never refused for a diagnostic failure.
    """
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        # EPERM and other platform errors mean the process exists but cannot
        # be signalled; only a definite absence refuses re-entry.
        return True
    return True


def _exec_replace(argv: list[str], environ: dict[str, str]) -> typ.NoReturn:
    """Replace this process with the guarded command."""
    os.execvpe(  # ruff: ignore[start-process-with-no-shell] - process replacement.
        argv[0],
        argv,
        environ,
    )


@dc.dataclass(frozen=True, slots=True)
class ExecutionHooks:
    """The production seams for launching and timing the guarded command.

    Attributes
    ----------
    clock : collections.abc.Callable
        Monotonic clock used for the timeout diagnostic.
    open_lock : collections.abc.Callable
        Opens the lock descriptor.
    replace : collections.abc.Callable
        Replaces the process with the guarded command on POSIX.
    probe : collections.abc.Callable
        Attempts the lock without waiting, for the re-entry check.
    is_alive : collections.abc.Callable
        Reports whether the recorded holder still exists.
    holds : collections.abc.Callable
        Reports whether an inherited descriptor already carries the lock.
    """

    clock: cabc.Callable[[], float] = dc.field(default_factory=lambda: time.monotonic)
    open_lock: cabc.Callable[[pth.Path], int] = dc.field(
        default_factory=lambda: open_lock_file,
    )
    replace: cabc.Callable[[list[str], dict[str, str]], typ.NoReturn] = dc.field(
        default_factory=lambda: _exec_replace,
    )
    probe: cabc.Callable[[pth.Path], bool] = dc.field(
        default_factory=lambda: try_hold_lock,
    )
    is_alive: cabc.Callable[[int], bool] = dc.field(
        default_factory=lambda: pid_is_alive,
    )
    holds: cabc.Callable[[int, pth.Path], bool] = dc.field(
        default_factory=lambda: descriptor_holds_lock,
    )


#: The default production seams, kept as one value so defaults are not calls.
_DEFAULT_EXECUTION_HOOKS = ExecutionHooks()


@dc.dataclass(frozen=True, slots=True)
class RunOptions:
    """The timeout and execution seams for one guarded run.

    Attributes
    ----------
    timeout : float
        Lock-wait bound in seconds.
    hooks : ExecutionHooks
        Execution seams for timing, locking, replacement, and probing.
    deadline : float, optional
        Absolute clock value when the wait must end. The requested ``timeout``
        is still reported; the deadline includes any work done before
        acquisition, such as marker validation.
    """

    timeout: float
    hooks: ExecutionHooks = _DEFAULT_EXECUTION_HOOKS
    deadline: float | None = None
