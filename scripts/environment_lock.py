"""Serialize worktree project-environment access across concurrent gates.

Cuprum keeps one persistent uv project environment at ``.venv`` in each
worktree. Several Make leaves can mutate that environment (``uv venv --clear``,
``uv sync``, ``uv run``, ``maturin develop``) while other leaves consume it
(``uv run pytest``, ``ty check --python .venv``, interpreter probes). Two
independent gate processes that reach the same worktree at once can therefore
delete or replace the environment under a running consumer.

This launcher is the single supported entrypoint for such operations. It takes
one advisory exclusive lock per canonicalized worktree at
``.cache/cuprum-environment.lock``, validates that the command has not been
redirected to another environment, and then runs the command with the lock held
for the command and every descendant that inherits the descriptor. A
descendant that targets the same lock path runs without reacquiring, so nested
Make and uv calls cannot deadlock. The lock file is created if absent and never
unlinked; the kernel releases the lock when the owning descriptor closes.

The launcher, its policy module, and its lock backend import only the Python
standard library. They run before the environment they protect is acquired, so
importing ``cuprum``, ``tests``, or a third-party package would make the guard
depend on the very environment whose mutation it is preventing. Reaching the
sibling bootstrap modules through the repository's ``scripts`` namespace is the
narrow exception: those files are standard-library-only repository code, not
project dependencies. The ambient environment is this process-boundary
adapter's input, and tests inject it through :func:`run` rather than reading it
globally.

Usage::

    python3 scripts/environment_lock.py --worktree /path/to/worktree -- \
        uv run pytest

Exit status is the guarded command's own status. A lock that cannot be
acquired within the bound exits with :data:`LOCK_TIMEOUT_EXIT` before the
command starts. A rejected environment redirection exits with
:data:`CONFIGURATION_EXIT` before acquisition.
"""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import pathlib as pth
import signal
import sys
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

# The launcher runs both as ``python3 scripts/environment_lock.py`` and as
# ``scripts.environment_lock`` from the tests. Adding the repository root makes
# the namespace-package sibling imports resolve in both cases without depending
# on the protected project environment.
_REPOSITORY_ROOT = pth.Path(__file__).resolve().parent.parent
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

# The imports follow the bootstrap path insertion by design.
from scripts.environment_lock_backend import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap path.
    LockTimeoutError,
    WaitHooks,
    acquire_lock,
    describe_holder,
    holder_pid,
    read_holder,
    write_holder,
)
from scripts.environment_lock_execution import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap path.
    _DEFAULT_EXECUTION_HOOKS as _EXECUTION,
)
from scripts.environment_lock_execution import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap path.
    ExecutionHooks,
    RunOptions,
)
from scripts.environment_lock_policy import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap path.
    ConfigurationError,
    LockRequest,
    PolicyOptions,
    canonical_worktree,
    lock_path_for,
    require_shared_environment,
)
from scripts.environment_lock_supervise import (  # ruff: ignore[module-import-not-at-top-of-file] - bootstrap path.
    spawn_and_wait as _spawn_and_wait,
)

__all__ = (
    "CONFIGURATION_EXIT",
    "DEFAULT_TIMEOUT_SECONDS",
    "LOCK_TIMEOUT_EXIT",
    "MARKER_ENV",
    "ConfigurationError",
    "ExecutionHooks",
    "LockRequest",
    "LockTimeoutError",
    "PolicyOptions",
    "RunOptions",
    "WaitHooks",
    "acquire_lock",
    "canonical_worktree",
    "lock_path_for",
    "main",
    "require_shared_environment",
    "run",
)

# The names above are imported rather than assigned so the bootstrap modules
# remain the single definition and the DF12 re-export contract is satisfied.

#: Names the worktree environment lock in the guarded child environment.
MARKER_ENV = "CUPRUM_ENVIRONMENT_LOCK_HELD"

#: Exit status for a contender that could not acquire the lock in time.
LOCK_TIMEOUT_EXIT = 75

#: Exit status for a command that would redirect uv outside the locked tree.
CONFIGURATION_EXIT = 78

#: How long a contender waits for the lock by default, in seconds.
DEFAULT_TIMEOUT_SECONDS = 3600.0


def _marker_matches(
    environ: cabc.Mapping[str, str],
    request: LockRequest,
    hooks: ExecutionHooks = _EXECUTION,
) -> bool:
    """Return whether this process descends from the current lock holder.

    The marker carries the holder's pid as well as the lock identity. A
    descendant that keeps the inherited environment after its owner exits
    therefore cannot re-enter on a lock another gate now owns: the recorded
    holder either no longer matches or no longer exists, so it waits for the
    lock instead. The record is re-read after a failed probe, so an owner that
    exits and a new one that acquires between the first read and the probe
    cannot admit the stale descendant.

    Returns
    -------
    bool
        Whether the marker names the lock's current recorded holder.
    """
    identity = os.path.normcase(str(request.lock_path))
    marker = environ.get(MARKER_ENV)
    if marker is None:
        return False
    recorded_path, _, pid_text = marker.rpartition(":")
    if recorded_path != identity or not pid_text.isdigit():
        return False
    holder = holder_pid(read_holder(request.lock_path))
    if holder != int(pid_text):
        return False
    if not hooks.is_alive(holder):
        return False
    if hooks.probe(request.lock_path):
        return False
    # The probe failed, so some owner holds the lock. The record read before
    # the probe is not authoritative: the previous owner may have exited and a
    # new one acquired in between. Confirm the record still names the live
    # holder before treating this process as a descendant of it.
    confirmed = holder_pid(read_holder(request.lock_path))
    return confirmed == holder and hooks.is_alive(confirmed)


def _restore_signal_dispositions() -> None:
    """Undo Python's ignored SIGPIPE before process replacement."""
    if os.name == "nt":
        return
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)


def _launch_failure(program: str, error: OSError) -> int:
    """Report a command that could not start and return its launch status."""
    status = 126 if isinstance(error, PermissionError) else 127
    print(
        f"[cuprum env-lock] could not start {program}: {error}",
        file=sys.stderr,
        flush=True,
    )
    return status


def _supervise(
    command: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
    hooks: ExecutionHooks = _EXECUTION,
) -> int:
    """Run the command with the caller's standard streams and status."""
    argv = list(command)
    if os.name == "nt":
        try:
            return _spawn_and_wait(argv, environ)
        except OSError as error:
            return _launch_failure(argv[0], error)
    _restore_signal_dispositions()
    try:
        hooks.replace(argv, dict(environ))
    except OSError as error:
        return _launch_failure(argv[0], error)
    message = "os.execvpe returned unexpectedly"
    raise AssertionError(message)


def _split_command(argv: cabc.Sequence[str]) -> tuple[list[str], list[str]]:
    """Split launcher options from the command at the first ``--``."""
    separator = list(argv).index("--") if "--" in argv else -1
    if separator < 0:
        message = "the guarded command must follow a -- separator"
        raise ConfigurationError(message)
    return list(argv[:separator]), list(argv[separator + 1 :])


def _parser() -> argparse.ArgumentParser:
    """Build the launcher argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Run a command with one exclusive worktree project-environment lock."
        ),
    )
    parser.add_argument(
        "--worktree",
        type=pth.Path,
        default=None,
        help="canonical worktree root; defaults to this script's repository",
    )
    parser.add_argument(
        "--lock-file",
        type=pth.Path,
        default=None,
        help="explicit lock file, for tests and diagnosis",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=(
            "seconds to wait for the lock before failing; "
            f"default {DEFAULT_TIMEOUT_SECONDS:g}"
        ),
    )
    parser.add_argument(
        "--grouped",
        action="store_true",
        help="treat the command as a guarded shell script that runs uv itself",
    )
    parser.add_argument(
        "--try",
        dest="nonblocking",
        action="store_true",
        help="attempt the lock once and exit busy rather than waiting",
    )
    return parser


def _validate_timeout(bound: float) -> None:
    """Refuse a bound that could wait forever or mean nothing."""
    if not math.isfinite(bound) or bound < 0:
        message = "--timeout must be a finite, non-negative number of seconds"
        raise ConfigurationError(message)


@contextlib.contextmanager
def _lock_descriptor(
    lock_path: pth.Path,
    hooks: ExecutionHooks = _EXECUTION,
) -> cabc.Iterator[int]:
    """Own the lock descriptor for acquisition and supervision."""
    fd = hooks.open_lock(lock_path)
    try:
        yield fd
    finally:
        os.close(fd)


def _run_guarded(
    request: LockRequest,
    command: cabc.Sequence[str],
    environ: cabc.Mapping[str, str],
    *,
    options: RunOptions,
) -> int:
    """Acquire the worktree lock and run the command beneath it."""
    hooks = options.hooks
    timeout = options.timeout
    with _lock_descriptor(request.lock_path, hooks) as fd:
        started = hooks.clock()
        try:
            acquire_lock(fd, lock_path=request.lock_path, timeout=timeout)
        except LockTimeoutError:
            elapsed = hooks.clock() - started
            print(
                f"[cuprum env-lock] gave up after {elapsed:.1f}s "
                f"(bound {timeout:g}s) waiting for {request.lock_path}; "
                f"{describe_holder(read_holder(request.lock_path))}; "
                "the guarded command did not start",
                file=sys.stderr,
                flush=True,
            )
            return LOCK_TIMEOUT_EXIT
        write_holder(fd, command)
        child_environment = dict(environ)
        marker_identity = os.path.normcase(str(request.lock_path))
        child_environment[MARKER_ENV] = f"{marker_identity}:{os.getpid()}"
        os.set_inheritable(
            fd,
            True,  # ruff: ignore[boolean-positional-value-in-call] - C API flag.
        )
        return _supervise(command, child_environment, hooks)


def run(
    argv: cabc.Sequence[str],
    *,
    environ: cabc.Mapping[str, str] | None = None,
    timeout: float | None = None,
    hooks: ExecutionHooks = _EXECUTION,
) -> int:
    """Run one guarded command and return its exit status.

    Parameters
    ----------
    argv : collections.abc.Sequence of str
        Launcher options, the ``--`` separator, and the command.
    environ : collections.abc.Mapping of str to str, optional
        Environment for the command; defaults to the ambient environment.
    timeout : float, optional
        Lock-wait bound overriding ``--timeout``.

    Returns
    -------
    int
        The guarded command's status, or a launcher status for a refusal.

    Notes
    -----
    On POSIX a successful command is executed with ``os.execvpe`` and replaces
    the calling process, so it does not return a status to Python. The Windows
    path supervises the child and returns its status. Launcher refusals return
    the launcher's own status on both platforms.

    Examples
    --------
    >>> run(["--worktree", "/repo", "--", "true"], environ={})  # doctest: +SKIP
    0
    """
    child_environment = dict(os.environ if environ is None else environ)
    try:
        options, command = _split_command(argv)
        parsed = _parser().parse_args(options)
        worktree = canonical_worktree(parsed.worktree)
        request = LockRequest(
            worktree=worktree,
            lock_path=lock_path_for(worktree, parsed.lock_file),
        )
        require_shared_environment(
            command,
            child_environment,
            worktree,
            options=PolicyOptions(grouped=parsed.grouped),
        )
        if _marker_matches(child_environment, request):
            return _supervise(command, child_environment, hooks)
        bound = parsed.timeout if timeout is None else timeout
        if parsed.nonblocking:
            bound = 0.0
        _validate_timeout(bound)
        return _run_guarded(
            request,
            command,
            child_environment,
            options=RunOptions(timeout=bound, hooks=hooks),
        )
    except ConfigurationError as error:
        print(f"[cuprum env-lock] {error}", file=sys.stderr, flush=True)
        return CONFIGURATION_EXIT


def main(argv: cabc.Sequence[str] | None = None) -> int:
    """Run the launcher from the command line."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        return run(arguments)
    except ConfigurationError as error:
        print(f"[cuprum env-lock] {error}", file=sys.stderr, flush=True)
        return CONFIGURATION_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
