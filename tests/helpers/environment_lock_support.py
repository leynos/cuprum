"""Run the worktree environment guard and direct Make fixtures.

The fixture state — FIFO handshakes, the fake ``uv``, and the disposable
worktree — lives in :mod:`tests.helpers.environment_lock_fixture`. This module
owns the process boundary: it builds the launcher or Make argv, starts the
process, and returns its status and streams. The split keeps both modules
inside the line budget the lint gate enforces.
"""

from __future__ import annotations

import contextlib
import dataclasses as dc
import os
import shutil
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv.
import sys
import typing as typ

from tests.helpers.docs import repo_root
from tests.helpers.environment_lock_fixture import (
    GUARD_SCRIPT,
    FakeUv,
    Fifo,
    base_environment,
    make_guard_worktree,
    make_worktree,
    read_until,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

# The fixture names are re-exported so a test names one support module and does
# not have to know which half owns each helper.
__all__ = (
    "FakeUv",
    "Fifo",
    "GuardOptions",
    "MakeOptions",
    "base_environment",
    "make_guard_worktree",
    "make_worktree",
    "owned_process",
    "read_until",
    "run_guard",
    "spawn_guard",
    "start_make",
    "terminate_process",
    "wait_process",
)


@dc.dataclass(frozen=True, slots=True)
class GuardOptions:
    """Environment and launcher options for one guarded fixture invocation.

    Attributes
    ----------
    env : collections.abc.Mapping of str to str, optional
        Environment for the command; defaults to the scrubbed ambient one.
    lock_file : pathlib.Path, optional
        Explicit lock file for the isolation and reentrancy tests.
    timeout : float, optional
        Lock-wait bound passed to the launcher.
    nonblocking : bool, optional
        Pass ``--try`` so contention is reported rather than waited out.
    grouped : bool, optional
        Pass ``--grouped`` for a guarded shell script that runs uv itself.
    start_new_session : bool, optional
        Give the process its own group, as the interruption test needs.
    """

    env: cabc.Mapping[str, str] | None = None
    lock_file: pth.Path | None = None
    timeout: float | None = None
    nonblocking: bool = False
    grouped: bool = False
    start_new_session: bool = False


@dc.dataclass(frozen=True, slots=True)
class MakeOptions:
    """The fake uv and environment one direct Make invocation uses.

    Attributes
    ----------
    fake_uv : FakeUv
        The controlled uv double the Makefile must resolve.
    env : collections.abc.Mapping of str to str
        Environment for the Make process and its recipes.
    start_new_session : bool, optional
        Give Make its own process group for the interruption test.
    extra_args : collections.abc.Sequence of str, optional
        Extra Make arguments before the targets, such as ``-o build``.
    """

    fake_uv: FakeUv
    env: cabc.Mapping[str, str]
    start_new_session: bool = True
    extra_args: cabc.Sequence[str] = ()


_DEFAULT_GUARD_OPTIONS = GuardOptions()


def _guard_argv(
    root: pth.Path,
    command: cabc.Sequence[str],
    options: GuardOptions,
) -> list[str]:
    """Build the launcher argv for one fixture invocation."""
    argv = [sys.executable, str(repo_root() / GUARD_SCRIPT), "--worktree", str(root)]
    if options.lock_file is not None:
        argv.extend(["--lock-file", str(options.lock_file)])
    if options.timeout is not None:
        argv.extend(["--timeout", str(options.timeout)])
    if options.nonblocking:
        argv.append("--try")
    if options.grouped:
        argv.append("--grouped")
    argv.append("--")
    argv.extend(command)
    return argv


def run_guard(
    root: pth.Path,
    command: cabc.Sequence[str],
    *,
    options: GuardOptions = _DEFAULT_GUARD_OPTIONS,
) -> subprocess.CompletedProcess[str]:
    """Run one guarded command to completion and capture both streams."""
    return subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        _guard_argv(root, command, options),
        capture_output=True,
        check=False,
        cwd=root,
        env=dict(base_environment() if options.env is None else options.env),
        text=True,
        timeout=60,
    )


def spawn_guard(
    root: pth.Path,
    command: cabc.Sequence[str],
    *,
    options: GuardOptions = _DEFAULT_GUARD_OPTIONS,
) -> subprocess.Popen[bytes]:
    """Start one guarded command with pipes for both streams."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        _guard_argv(root, command, options),
        cwd=root,
        env=dict(base_environment() if options.env is None else options.env),
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=options.start_new_session,
    )


def _make_argv(
    root: pth.Path,
    targets: cabc.Sequence[str],
    options: MakeOptions,
) -> list[str]:
    """Build the direct Make argv for the disposable worktree."""
    make = shutil.which("make")
    if make is None:
        message = "the Make-level contract requires GNU Make"
        raise AssertionError(message)
    executable = options.fake_uv.executable
    path = f"{executable.parent}{os.pathsep}{os.environ.get('PATH', '')}"
    return [
        make,
        "-C",
        str(root),
        *options.extra_args,
        *targets,
        f"UV_GUARD_PYTHON={sys.executable}",
        f"UV={executable}",
        f"LOCAL_TOOL_PATH={path}",
        "CARGO=true",
    ]


def start_make(
    root: pth.Path,
    targets: cabc.Sequence[str],
    *,
    options: MakeOptions,
) -> subprocess.Popen[bytes]:
    """Start one direct Make invocation in the disposable worktree."""
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        _make_argv(root, targets, options),
        env=dict(options.env),
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=options.start_new_session,
    )


def _close_pipes(process: subprocess.Popen[bytes]) -> None:
    """Close a fixture process's pipes after a bounded cleanup."""
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                continue


def _terminate(process: subprocess.Popen[bytes], *, kill_group: bool) -> None:
    """Kill the process, or its owned group, without unbounded waiting."""
    try:
        if kill_group:
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(ProcessLookupError):
            process.kill()


def terminate_process(
    process: subprocess.Popen[bytes],
    *,
    kill_group: bool = False,
) -> None:
    """Terminate an owned fixture process tree and reap it within a bound.

    Parameters
    ----------
    process : subprocess.Popen
        A process started by this module.
    kill_group : bool, optional
        Kill the process group instead of only the direct child. Use this when
        the process was started with ``start_new_session=True``.
    """
    if process.poll() is not None and not kill_group:
        return
    _terminate(process, kill_group=kill_group)
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        _close_pipes(process)


@contextlib.contextmanager
def owned_process(
    process: subprocess.Popen[bytes],
    *,
    kill_group: bool,
) -> cabc.Generator[subprocess.Popen[bytes], None, None]:
    """Own a fixture process and terminate it if the test fails early."""
    try:
        yield process
    finally:
        terminate_process(process, kill_group=kill_group)


def wait_process(
    process: subprocess.Popen[bytes],
    *,
    timeout: float = 30.0,
    kill_group: bool = False,
) -> tuple[int, str, str]:
    """Wait for a fixture process, returning its status and both streams.

    Parameters
    ----------
    process : subprocess.Popen
        A process started by this module.
    timeout : float, optional
        Upper bound used only to turn a hang into a named failure.
    kill_group : bool, optional
        Kill the owned process group during timeout cleanup.

    Returns
    -------
    tuple of (int, str, str)
        The exit status, standard output, and standard error.

    Raises
    ------
    AssertionError
        If the process does not finish within the bound; its output is
        included in the diagnostic.
    """
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        terminate_process(process, kill_group=kill_group)
        stdout = typ.cast("bytes", expired.output or b"")
        stderr = typ.cast("bytes", expired.stderr or b"")
        message = (
            f"fixture process did not finish within {timeout:g}s; "
            f"stdout={stdout.decode(errors='replace')!r} "
            f"stderr={stderr.decode(errors='replace')!r}"
        )
        raise AssertionError(message) from None
    return (
        process.returncode,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )
