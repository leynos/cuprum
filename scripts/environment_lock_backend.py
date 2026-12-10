"""Acquire one advisory lock for a worktree project environment.

The launcher uses this module for the platform-specific exclusion mechanism:
``flock`` on POSIX and ``msvcrt.locking`` on Windows. It also owns the bounded
wait and the one contention diagnostic. Only the standard library is imported,
so it is safe to load before the protected environment is acquired.
"""

from __future__ import annotations

import dataclasses as dc
import enum
import errno
import importlib
import math
import os
import pathlib as pth
import sys
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

__all__ = (
    "HolderState",
    "HolderStatus",
    "LockTimeoutError",
    "WaitHooks",
    "acquire_lock",
    "describe_holder",
    "descriptor_holds_lock",
    "holder_pid",
    "holder_pids",
    "open_lock_file",
    "read_holder",
    "try_hold_lock",
    "write_holder",
)

#: Interval between lock attempts, in seconds.
_POLL_SECONDS = 0.1

#: Windows errors that mean the lock is held, rather than a real I/O failure.
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK, errno.EAGAIN})

#: Upper bound for the holder record read from the lock file.
_HOLDER_LIMIT = 4096

#: Longest program name written to the lock file.
_HOLDER_LABEL_LIMIT = 200

#: How many adopting owners the holder record keeps in its lineage.
_HOLDER_LINEAGE_LIMIT = 32

#: Byte zero carries the byte-range lock on Windows; metadata starts after it.
_HOLDER_OFFSET = 1


class LockTimeoutError(RuntimeError):
    """The worktree environment lock was not acquired within the bound."""


def _holder_label(command: cabc.Sequence[str]) -> str:
    """Return the guarded program's name, never its argument values."""
    if not command:
        return ""
    return pth.Path(command[0]).name[:_HOLDER_LABEL_LIMIT]


def write_holder(
    fd: int,
    command: cabc.Sequence[str],
    *,
    previous_pids: cabc.Sequence[int] = (),
) -> None:
    """Record the holder and its adopting ancestry, plus the program name.

    The newest owner comes first. Keeping the ancestry lets a parent or
    sibling whose marker names an earlier live owner still re-enter after a
    descendant adopted the descriptor. The lock file is diagnostic metadata;
    the advisory lock itself remains the exclusion mechanism. A failed write
    warns rather than failing the command.
    """
    lineage = (os.getpid(), *previous_pids)
    pid_field = "+".join(str(pid) for pid in lineage[:_HOLDER_LINEAGE_LIMIT])
    record = f"{pid_field} {_holder_label(command)}\n".encode()
    try:
        os.ftruncate(fd, _HOLDER_OFFSET)
        os.lseek(fd, _HOLDER_OFFSET, os.SEEK_SET)
        os.write(fd, record)
    except OSError as error:
        print(
            f"[cuprum env-lock] warning: could not record the lock holder: {error}",
            file=sys.stderr,
            flush=True,
        )


class HolderState(enum.Enum):
    """The outcome of reading a lock file's holder record."""

    RECORDED = "recorded"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


@dc.dataclass(frozen=True, slots=True)
class HolderStatus:
    """One read-only observation of the lock file's holder record.

    Attributes
    ----------
    state : HolderState
        Whether a holder was recorded, absent, or unreadable.
    pid : int or None
        The newest recorded process identifier, when a holder was recorded.
    label : str
        The recorded program name, when a holder was recorded.
    pids : tuple of int
        The recorded ancestry, newest first, when a holder was recorded.
    """

    state: HolderState
    pid: int | None = None
    label: str = ""
    pids: tuple[int, ...] = ()


def read_holder(lock_path: pth.Path) -> HolderStatus:
    """Read the lock file's holder record without taking the lock.

    Parameters
    ----------
    lock_path : pathlib.Path
        The lock file to read.

    Returns
    -------
    HolderStatus
        The recorded holder, an explicit absence, or an unreadable record.
    """
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except FileNotFoundError:
        return HolderStatus(HolderState.ABSENT)
    except OSError:
        return HolderStatus(HolderState.UNREADABLE)
    try:
        os.lseek(fd, _HOLDER_OFFSET, os.SEEK_SET)
        data = os.read(fd, _HOLDER_LIMIT)
    except OSError:
        return HolderStatus(HolderState.UNREADABLE)
    finally:
        os.close(fd)
    line = data.decode("utf-8", "replace").strip()
    pid_field, _, label = line.partition(" ")
    pid_texts = pid_field.split("+")
    if not all(text.isdigit() for text in pid_texts):
        return HolderStatus(HolderState.ABSENT)
    pids = tuple(int(text) for text in pid_texts)
    return HolderStatus(HolderState.RECORDED, pids[0], label, pids)


def holder_pid(status: HolderStatus) -> int | None:
    """Return the newest recorded holder pid, or ``None`` when none exists."""
    return status.pid if status.state is HolderState.RECORDED else None


def holder_pids(status: HolderStatus) -> tuple[int, ...]:
    """Return the recorded holder ancestry, newest first, or an empty tuple."""
    return status.pids if status.state is HolderState.RECORDED else ()


def describe_holder(status: HolderStatus) -> str:
    """Render a bounded holder description for a diagnostic."""
    if status.state is not HolderState.RECORDED or status.pid is None:
        return "holder unknown"
    suffix = f" ({status.label})" if status.label else ""
    return f"held by pid {status.pid}{suffix}"


def descriptor_holds_lock(fd: int, lock_path: pth.Path) -> bool:
    """Return whether *fd* is the open descriptor carrying the file lock.

    The launcher marks the lock descriptor inheritable, so every descendant
    that keeps it can prove it belongs to the owning process tree: the
    descriptor names the same file and already holds its lock. A closed,
    unrelated, or newly opened descriptor cannot pass, so re-entry is bound to
    ownership rather than to a diagnostic record. Windows children do not
    inherit the byte-range lock; the Windows path checks the live recorded
    holder instead.

    Returns
    -------
    bool
        Whether the descriptor names the lock file and already holds its lock.
    """
    if os.name == "nt":
        return False
    try:
        descriptor = os.fstat(fd)
        named = lock_path.stat()
    except OSError:
        return False
    if (descriptor.st_dev, descriptor.st_ino) != (named.st_dev, named.st_ino):
        return False
    return _try_lock_posix(fd)


def try_hold_lock(lock_path: pth.Path) -> bool:
    """Probe whether the worktree lock can be acquired right now."""
    try:
        fd = open_lock_file(lock_path)
    except OSError:
        return False
    try:
        return _try_lock(fd)
    finally:
        os.close(fd)


def _report_wait(lock_path: pth.Path, timeout: float) -> None:
    """Report one contention diagnostic, naming the waited-for lock."""
    holder = describe_holder(read_holder(lock_path))
    print(
        f"[cuprum env-lock] waiting up to {timeout:g}s for {lock_path}; "
        f"{holder}; another gate owns this worktree's project environment",
        file=sys.stderr,
        flush=True,
    )


def _report_busy(lock_path: pth.Path) -> None:
    """Report a non-blocking acquisition that found the lock held."""
    holder = describe_holder(read_holder(lock_path))
    print(
        f"[cuprum env-lock] busy: {lock_path} is {holder}",
        file=sys.stderr,
        flush=True,
    )


def _try_lock_posix(fd: int) -> bool:
    """Attempt an exclusive POSIX lock without blocking."""
    import fcntl  # POSIX-only; the Windows path never imports this.

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _try_lock_windows(fd: int, *, module: object | None = None) -> bool:
    """Attempt an exclusive Windows lock without blocking."""
    msvcrt = module if module is not None else importlib.import_module("msvcrt")
    locking = typ.cast("typ.Any", msvcrt).locking
    # Lock byte zero, away from the holder metadata written from byte one.
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        locking(fd, typ.cast("typ.Any", msvcrt).LK_NBLCK, 1)
    except OSError as error:
        if error.errno not in _LOCK_CONTENTION_ERRNOS:
            raise
        return False
    return True


def _try_lock(fd: int) -> bool:
    """Attempt the platform's exclusive lock without blocking."""
    if os.name == "nt":
        return _try_lock_windows(fd)
    return _try_lock_posix(fd)


@dc.dataclass(frozen=True, slots=True)
class WaitHooks:
    """The clock, sleep, and diagnostics an acquisition uses.

    Grouping them lets a test drive time and contention without sleeping or
    racing a real lock, while production supplies the defaults.

    Attributes
    ----------
    try_lock : collections.abc.Callable
        One non-blocking lock attempt.
    clock : collections.abc.Callable
        Monotonic clock.
    sleep : collections.abc.Callable
        Wait function.
    report : collections.abc.Callable
        One contention diagnostic.
    """

    try_lock: cabc.Callable[[int], bool] = _try_lock
    clock: cabc.Callable[[], float] = time.monotonic
    sleep: cabc.Callable[[float], None] = time.sleep
    report: cabc.Callable[[pth.Path, float], None] = _report_wait


#: The production seams, kept as one module-level value so the default argument
#: is not a function call evaluated at definition time.
_DEFAULT_WAIT_HOOKS = WaitHooks()


def _validate_timeout(timeout: float) -> None:
    """Refuse a bound that is not finite and non-negative."""
    if not math.isfinite(timeout) or timeout < 0:
        message = "the lock timeout must be finite and non-negative"
        raise ValueError(message)


def _wait_for_lock(
    fd: int,
    hooks: WaitHooks,
    *,
    deadline: float,
) -> None:
    """Retry until the lock is acquired or the deadline expires.

    A sleep may run longer than requested, so the deadline is checked again
    before the attempt that follows it. A contender that resumes after its
    bound has expired must not start the guarded command.

    Raises
    ------
    LockTimeoutError
        If the lock is still held when the deadline expires.
    """
    while True:
        remaining = deadline - hooks.clock()
        if remaining <= 0:
            raise LockTimeoutError
        hooks.sleep(min(_POLL_SECONDS, remaining))
        if hooks.clock() >= deadline:
            raise LockTimeoutError
        if hooks.try_lock(fd):
            return


def acquire_lock(
    fd: int,
    *,
    lock_path: pth.Path,
    timeout: float,
    hooks: WaitHooks = _DEFAULT_WAIT_HOOKS,
) -> None:
    """Acquire the lock within ``timeout`` seconds, reporting one wait.

    Parameters
    ----------
    fd : int
        An open descriptor for the lock file.
    lock_path : pathlib.Path
        The lock file, used only for diagnostics.
    timeout : float
        Seconds to wait. Zero attempts once and then reports contention.
    hooks : WaitHooks, optional
        Clock, sleep, lock attempt, and diagnostic seams; production uses the
        defaults and tests inject fakes.

    Raises
    ------
    ValueError
        If ``timeout`` is not finite and non-negative. A non-finite bound
        would make the deadline comparison permanently false and wait forever.
    LockTimeoutError
        If the lock is still held when the bound expires.
    """  # ruff: ignore[docstring-extraneous-exception] - _validate_timeout raises it.
    _validate_timeout(timeout)
    if hooks.try_lock(fd):
        return
    if timeout <= 0:
        _report_busy(lock_path)
        raise LockTimeoutError
    hooks.report(lock_path, timeout)
    _wait_for_lock(fd, hooks, deadline=hooks.clock() + timeout)


def open_lock_file(lock_path: pth.Path) -> int:
    """Create the lock file and return a read-write descriptor."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
