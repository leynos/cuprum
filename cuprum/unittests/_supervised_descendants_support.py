"""Shared scaffolding for the supervised-descendant lifecycle tests.

The suite is split between the supervisor's deterministic mechanics and real
process-tree behaviour. Both need the same Linux gate, the same child script
that forks a worker into its own session while ignoring ``SIGTERM``, and the
same readiness and death assertions. They live here so the modules do not
drift apart in how they prove a process was really alive before an event and
really gone afterwards.

Readiness comes from the worker writing its own pid only after installing its
handler and calling ``setsid()``. A test that instead sampled the process table
could assert against a worker that was not yet armed, and a teardown that
happened to kill an unarmed child would pass for the wrong reason.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import logging
import os
import sys
import time
import typing as typ

import pytest

from cuprum import (
    ExecutionContext,
    ProcessGroupPolicy,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    TimeoutExpired,
    sh,
)
from cuprum.unittests._supervised_tree_source import (
    _TREE_SOURCE,
    require_tree_capability,
)
from cuprum.unittests._supervised_worker_ownership import (
    kill_recorded_worker as kill_recorded_worker,
)
from cuprum.unittests._supervised_worker_ownership import (
    os_kill_and_wait as os_kill_and_wait,
)
from cuprum.unittests._supervised_worker_ownership import (
    retain_worker,
)
from tests.helpers.process_exit import ExitObservation, observe_exit
from tests.helpers.timeouts import (
    wait_for_pid_file,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum.sh import CommandResult, SafeCmd

_LOGGER = logging.getLogger(__name__)

# Child subreaping is a Linux facility, and the policy is refused elsewhere.
_linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="child subreaping is available only on Linux",
)

# Kernel scheduling, not a bounded computation, decides when a worker exits;
# this is the window a loaded host gets before the case fails.
_EXIT_WINDOW_S = 5.0

_CATALOGUE = ProgramCatalogue.from_programs(sys.executable, name="supervised")
_PYTHON = sh.make(Program(sys.executable), catalogue=_CATALOGUE)

# The leader forks one worker into its own session, and both ignore SIGTERM.
# The worker records its pid only after ``setsid()`` and the handler, so the
# file's arrival proves the conditions the test needs. The leader records
# ``<pidfile>.leader`` and either exits at once or keeps running. The pipe is a
# readiness acknowledgement: the leader must not exit before the worker has
# recorded its pid, or the ordinary-exit cleanup could stop the worker first
# and the test would wait for a pid file that is never written.


@dc.dataclass(frozen=True, slots=True)
class _TreeRun:
    """The leader and independently sessioned worker of one started run."""

    task: asyncio.Task[CommandResult]
    leader_pid: int
    worker_pid: int


def supervised_context(
    *,
    cancel_grace: float = 0.2,
    timeout: float | None = None,
    cwd: str | None = None,
) -> ExecutionContext:
    """Return a context using the supervised policy with test-fast graces.

    Returns
    -------
    ExecutionContext
        The context every lifecycle test runs under.
    """
    return ExecutionContext(
        process_group=ProcessGroupPolicy.SUPERVISE_DESCENDANTS,
        cancel_grace=cancel_grace,
        timeout=timeout,
        cwd=cwd,
    )


def python_command(*args: str) -> SafeCmd:
    """Return a catalogued command running the current interpreter.

    Returns
    -------
    SafeCmd
        The command built from *args*.
    """
    return _PYTHON(*args)


def tree_command(pid_file: Path, leader_mode: str) -> SafeCmd:
    """Return a command that starts a sessioned ``SIGTERM``-immune worker.

    Parameters
    ----------
    pid_file:
        Where the worker and leader record their pids.
    leader_mode:
        ``"sleep"`` keeps the leader alive; ``"exit"`` has it exit at once,
        ``"close-stdio"`` also closes the worker's standard descriptors so the
        run's captured pipes reach end-of-file while cleanup continues,
        ``"unterminated"`` writes a line without a newline before exiting, and
        ``"late-worker-line"`` has the worker print a complete line a second
        after the leader is armed, while the leader exits at once.

    Returns
    -------
    SafeCmd
        The command, catalogued against the running interpreter.
    """
    require_tree_capability(os.environ)
    return _PYTHON("-c", _TREE_SOURCE, str(pid_file), leader_mode)


async def start_tree(
    pid_file: Path,
    leader_mode: str = "sleep",
    *,
    run_timeout: float | None = None,
) -> _TreeRun:
    """Start a supervised tree run and wait until both processes are armed.

    Returns
    -------
    _TreeRun
        The run's task and the recorded leader and worker identifiers. The
        caller owns how the task ends.
    """
    command = tree_command(pid_file, leader_mode)
    task = asyncio.create_task(
        command.run(
            context=supervised_context(timeout=run_timeout),
            output=RunOutputOptions(capture=True),
        )
    )
    try:
        worker_pid = await asyncio.to_thread(
            wait_for_pid_file,
            pid_file,
            context="supervised worker readiness",
        )
        leader_pid = await asyncio.to_thread(
            wait_for_pid_file,
            pid_file.with_name(pid_file.name + ".leader"),
            context="supervised leader readiness",
        )
    except BaseException:
        # The caller never receives the run, so the task must not outlive this
        # failed setup and leave a supervised tree running.
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    return _TreeRun(task=task, leader_pid=leader_pid, worker_pid=worker_pid)


def assert_running(pid: int, *, context: str) -> None:
    """Fail unless *pid* is a live, non-zombie process.

    A zombie still answers a null signal, so the probe asks the scheduler
    state instead. An unobservable host fails the case rather than skipping
    it, because this precondition is what makes the later cleanup assertion
    meaningful.
    """
    observed = observe_exit(pid)
    assert observed is not ExitObservation.UNOBSERVABLE, (
        f"{context}: the host cannot observe whether pid {pid} is running"
    )
    assert observed is ExitObservation.RUNNING, (
        f"{context}: process {pid} must be running before the event under "
        f"test; observed {observed.name}"
    )


async def wait_dead(pid: int, *, context: str) -> None:
    """Fail unless *pid* has gone within the helper's window.

    A supervised worker is not a child these tests reap: the supervisor, or
    whichever process adopted the worker, reaps it on its own schedule. An
    unreaped zombie still answers ``kill(pid, 0)``, so the router asks the
    scheduler state instead, through the same probe the descendant-tree tests
    use. A host that can answer neither way says nothing about the worker, so
    the explicit exit assertion skips rather than failing on an unobservable
    host.
    """
    observed = await asyncio.to_thread(_observe_exit_within, pid, _EXIT_WINDOW_S)
    if observed is ExitObservation.UNOBSERVABLE:
        pytest.skip(f"{context}: the host cannot observe whether pid {pid} exited")
    assert observed is ExitObservation.EXITED, (
        f"{context}: process {pid} must have exited; observed {observed.name}"
    )


async def wait_reaped(pid: int, *, context: str) -> None:
    """Fail unless *pid* has been reaped within the helper's window.

    ``wait_dead`` is zombie-tolerant because a supervised worker is not this
    process's child, so it can only prove the worker stopped. The
    ordinary-exit contract also promises the supervisor *reaps* it, and an
    unreaped zombie still answers a null signal. This probe therefore waits
    for ``ProcessLookupError``, which only a reaped pid produces.
    """
    reaped = await asyncio.to_thread(_reaped_within, pid, _EXIT_WINDOW_S)
    if reaped is None:
        pytest.skip(f"{context}: the host cannot observe whether pid {pid} was reaped")
    assert reaped, (
        f"{context}: process {pid} must be reaped, not merely exited; an "
        "unreaped zombie still answers a null signal"
    )


def _reaped_within(pid: int, seconds: float) -> bool | None:
    """Poll a null signal until it reports *pid* gone; ``None`` if unobservable."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            # Not this run's to inspect, so the probe proves nothing either way.
            return None
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _observe_exit_within(pid: int, seconds: float) -> ExitObservation:
    """Poll *pid* until it stops running or *seconds* elapse; return the answer."""
    deadline = time.monotonic() + seconds
    while (observed := observe_exit(pid)) is ExitObservation.RUNNING:
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return observed


def _report_cleanup_error(
    context: str,
    error: BaseException,
    active: BaseException,
) -> None:
    """Record a cleanup error beside the test failure it must not replace."""
    _LOGGER.warning(
        "supervised worker cleanup failed context=%s error=%s: %s",
        context,
        type(error).__name__,
        error,
    )
    active.add_note(f"cleanup failed for {context}: {type(error).__name__}: {error}")


@contextlib.contextmanager
def _reap_on_failure(
    pid_file: Path,
    *,
    context: str,
) -> cabc.Generator[None, None, None]:
    """Give a case a fallback reap that runs however its body ends.

    A run that returns unexpectedly, or an assertion that fails before the
    case reaches its own cleanup, would otherwise leave the sessioned worker
    alive for the rest of the session. A cleanup error is reported beside an
    active failure without replacing it; a successful body still raises it so
    cleanup cannot silently fail. A case that asserts the worker is gone does
    so inside this context, before the fallback can mask a leak.
    """
    with retain_worker(pid_file):
        try:
            yield
        except BaseException as active:
            try:
                os_kill_and_wait(pid_file, context=context)
            except Exception as error:  # ruff: ignore[blind-except] - preserve the active failure.
                _report_cleanup_error(context, error, active)
            raise
        os_kill_and_wait(pid_file, context=context)


@contextlib.asynccontextmanager
async def _reap_on_failure_async(
    pid_file: Path,
    *,
    context: str,
) -> cabc.AsyncGenerator[None, None]:
    """Give an async case the same fallback reap as the sync helper.

    A case already running a loop cannot use the synchronous helper: its
    fallback reaps through ``asyncio.run``, which refuses to nest. Cleanup runs
    off the loop and follows the sync helper's failure rules: a cleanup error
    is reported beside an active failure, and raised when the body succeeded.
    """
    with retain_worker(pid_file):
        try:
            yield
        except BaseException as active:
            try:
                await asyncio.to_thread(os_kill_and_wait, pid_file, context=context)
            except Exception as error:  # ruff: ignore[blind-except] - preserve the active failure.
                _report_cleanup_error(context, error, active)
            raise
        await asyncio.to_thread(os_kill_and_wait, pid_file, context=context)


__all__ = [
    "_TreeRun",
    "_linux_only",
    "_reap_on_failure",
    "_reap_on_failure_async",
    "assert_running",
    "captured_text",
    "kill_recorded_worker",
    "os_kill_and_wait",
    "python_command",
    "start_tree",
    "supervised_context",
    "tree_command",
    "wait_dead",
    "wait_reaped",
]


def captured_text(exc: TimeoutExpired) -> str:
    """Decode a timeout's stdout text, or the empty text when absent."""
    stdout = exc.stdout
    if stdout is None:
        return ""
    return stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
