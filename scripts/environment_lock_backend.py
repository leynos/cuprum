"""Acquire one advisory lock for a worktree project environment.

The launcher uses this module for the platform-specific exclusion mechanism:
``flock`` on POSIX and ``msvcrt.locking`` on Windows. It also owns the bounded
wait and the one contention diagnostic. Only the standard library is imported,
so it is safe to load before the protected environment is acquired.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import importlib
import math
import os
import sys
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

__all__ = (
    "LockTimeoutError",
    "WaitHooks",
    "acquire_lock",
    "holder_description",
    "open_lock_file",
    "write_holder",
)

#: Interval between lock attempts, in seconds.
_POLL_SECONDS = 0.1

#: Windows errors that mean the lock is held, rather than a real I/O failure.
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK, errno.EAGAIN})

#: Upper bound for the holder record read from the lock file.
_HOLDER_LIMIT = 4096

#: Longest command label written to the lock file.
_HOLDER_LABEL_LIMIT = 200


class LockTimeoutError(RuntimeError):
    """The worktree environment lock was not acquired within the bound."""


def _holder_label(command: cabc.Sequence[str]) -> str:
    """Return a bounded, single-line label for the guarded command."""
    label = " ".join(command).replace("\n", " ").strip()
    return label[:_HOLDER_LABEL_LIMIT]


def write_holder(fd: int, command: cabc.Sequence[str]) -> None:
    """Record the holder's process identifier and command label.

    The lock file is diagnostic metadata; the advisory lock itself remains the
    exclusion mechanism. A failed write warns rather than failing the command.
    """
    record = f"{os.getpid()} {_holder_label(command)}\n".encode()
    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, record)
    except OSError as error:
        print(
            f"[cuprum env-lock] warning: could not record the lock holder: {error}",
            file=sys.stderr,
            flush=True,
        )


def holder_description(lock_path: pth.Path) -> str:
    """Return a bounded description of the lock file's recorded holder."""
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return "holder unknown"
    try:
        data = os.read(fd, _HOLDER_LIMIT)
    except OSError:
        return "holder unknown"
    finally:
        os.close(fd)
    line = data.decode("utf-8", "replace").strip()
    pid, _, label = line.partition(" ")
    if not pid.isdigit():
        return "holder unknown"
    suffix = f" ({label})" if label else ""
    return f"held by pid {pid}{suffix}"


def _report_wait(lock_path: pth.Path, timeout: float) -> None:
    """Report one contention diagnostic, naming the waited-for lock."""
    print(
        f"[cuprum env-lock] waiting up to {timeout:g}s for {lock_path}; "
        f"{holder_description(lock_path)}; another gate owns this worktree's "
        "project environment",
        file=sys.stderr,
        flush=True,
    )


def _report_busy(lock_path: pth.Path) -> None:
    """Report a non-blocking acquisition that found the lock held."""
    print(
        f"[cuprum env-lock] busy: {lock_path} is {holder_description(lock_path)}",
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
