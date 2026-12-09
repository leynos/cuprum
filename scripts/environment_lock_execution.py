"""The production seams the launcher uses to run one guarded command.

The hooks keep the clock, the lock-file opener, process replacement and the
re-entry probe injectable for tests and diagnosis. They import only the
standard library and the lock backend, so they are safe to load before the
protected project environment exists.
"""

from __future__ import annotations

import dataclasses as dc
import os
import time
import typing as typ

from scripts.environment_lock_backend import open_lock_file, try_hold_lock

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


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
    """

    timeout: float
    hooks: ExecutionHooks = _DEFAULT_EXECUTION_HOOKS
