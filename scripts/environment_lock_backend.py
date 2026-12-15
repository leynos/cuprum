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
import sys
import time
import typing as typ

from scripts.environment_lock_holder import (
    HolderState,
    HolderStatus,
    append_holder,
    describe_holder,
    holder_pid,
    holder_pids,
    read_holder,
    write_holder,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

__all__ = (
    "HolderState",
    "HolderStatus",
    "LockProbe",
    "LockState",
    "LockTimeoutError",
    "WaitHooks",
    "acquire_lock",
    "append_holder",
    "describe_holder",
    "descriptor_holds_lock",
    "holder_pid",
    "holder_pids",
    "open_lock_file",
    "probe_lock",
    "read_holder",
    "try_hold_lock",
    "write_holder",
)

#: Interval between lock attempts, in seconds.
_POLL_SECONDS = 0.1

#: Windows errors that mean the lock is held, rather than a real I/O failure.
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK, errno.EAGAIN})


class LockTimeoutError(RuntimeError):
    """The worktree environment lock was not acquired within the bound."""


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


class LockState(enum.Enum):
    """The outcome of one non-blocking lock probe."""

    FREE = "free"
    CONTENDED = "contended"
    ERROR = "error"


@dc.dataclass(frozen=True, slots=True)
class LockProbe:
    """A typed lock probe result that never hides an I/O failure.

    Attributes
    ----------
    state : LockState
        Whether the lock is free, held by another owner, or unreadable.
    error : OSError, optional
        The failure attached to :attr:`LockState.ERROR`.
    """

    state: LockState
    error: OSError | None = None


def probe_lock(lock_path: pth.Path) -> LockProbe:
    """Report whether the worktree lock is free, without claiming it.

    A probe that acquires the lock releases it again by closing the descriptor,
    so the query leaves no ownership behind. The result distinguishes genuine
    contention from an I/O failure instead of collapsing both into ``False``.

    Returns
    -------
    LockProbe
        ``FREE`` when the lock was acquirable, ``CONTENDED`` when another owner
        holds it, or ``ERROR`` with the failure attached.
    """
    try:
        fd = open_lock_file(lock_path)
    except OSError as error:
        return LockProbe(LockState.ERROR, error)
    try:
        acquired = _try_lock(fd)
    except OSError as error:
        return LockProbe(LockState.ERROR, error)
    finally:
        os.close(fd)
    state = LockState.FREE if acquired else LockState.CONTENDED
    return LockProbe(state)


def try_hold_lock(lock_path: pth.Path) -> bool:
    """Return whether the worktree lock is currently free.

    This is the boolean view of :func:`probe_lock` for the re-entry check; an
    unreadable lock reports ``False`` so the caller falls back rather than
    assuming ownership. Use :func:`probe_lock` when the distinction between
    contention and failure matters.

    Returns
    -------
    bool
        Whether the lock is currently free.
    """
    return probe_lock(lock_path).state is LockState.FREE


def _report_wait(lock_path: pth.Path, timeout: float) -> None:
    """Report one contention diagnostic, naming the waited-for lock."""
    holder = describe_holder(read_holder(lock_path, wait=False))
    print(
        f"[cuprum env-lock] waiting up to {timeout:g}s for {lock_path}; "
        f"{holder}; another gate owns this worktree's project environment",
        file=sys.stderr,
        flush=True,
    )


def _report_busy(lock_path: pth.Path) -> None:
    """Report a non-blocking acquisition that found the lock held."""
    holder = describe_holder(read_holder(lock_path, wait=False))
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
    deadline : float, optional
        Absolute clock value when the wait must end. Defaults to the clock plus
        the requested timeout; a caller that already spent part of the bound
        passes the original deadline so the report still names the requested
        timeout.
    """

    try_lock: cabc.Callable[[int], bool] = _try_lock
    clock: cabc.Callable[[], float] = time.monotonic
    sleep: cabc.Callable[[float], None] = time.sleep
    report: cabc.Callable[[pth.Path, float], None] = _report_wait
    deadline: float | None = None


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
        Clock, sleep, lock attempt, diagnostic seams, and an optional absolute
        deadline; production uses the defaults and tests inject fakes.

    Raises
    ------
    ValueError
        If ``timeout`` is not finite and non-negative. A non-finite bound
        would make the deadline comparison permanently false and wait forever.
    LockTimeoutError
        If the lock is still held when the bound expires.
    """  # ruff: ignore[docstring-extraneous-exception] - _validate_timeout raises it.
    _validate_timeout(timeout)
    wait_deadline = 0.0
    if timeout > 0:
        wait_deadline = (
            hooks.clock() + timeout if hooks.deadline is None else hooks.deadline
        )
        if hooks.clock() >= wait_deadline:
            hooks.report(lock_path, timeout)
            raise LockTimeoutError
    if hooks.try_lock(fd):
        return
    if timeout <= 0:
        _report_busy(lock_path)
        raise LockTimeoutError
    hooks.report(lock_path, timeout)
    _wait_for_lock(fd, hooks, deadline=wait_deadline)


def open_lock_file(lock_path: pth.Path) -> int:
    """Create the lock file and return a read-write descriptor."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
