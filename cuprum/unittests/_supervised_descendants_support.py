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
import select
import signal
import sys
import time
import typing as typ
from pathlib import Path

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
from tests.helpers.process_exit import ExitObservation, observe_exit
from tests.helpers.timeouts import (
    wait_for_pid_file,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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
_TREE_SOURCE = """
import os, signal, sys, time

pidfile, leader_mode = sys.argv[1], sys.argv[2]
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready_r, ready_w = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(ready_r)
    os.setsid()
    with open(f"/proc/{os.getpid()}/stat") as stat_handle:
        start_time = stat_handle.read().rsplit(")", 1)[1].split()[19]
    with open(pidfile + ".identity", "w") as handle:
        handle.write(start_time)
    with open(pidfile, "w") as handle:
        handle.write(str(os.getpid()))
    print("worker-ready", flush=True)
    os.write(ready_w, b"1")
    os.close(ready_w)
    if leader_mode == "close-stdio":
        os.close(0)
        os.close(1)
        os.close(2)
    if leader_mode == "late-worker-line":
        # Wait for the test to release this line, which it does only once it
        # has seen the drain select its pipe window. A fixed sleep here would
        # race that selection on a loaded host and make the ordering assertion
        # fail for a reason that has nothing to do with stream handling.
        release = pidfile + ".release"
        release_deadline = time.monotonic() + 10.0
        while not os.path.exists(release) and time.monotonic() < release_deadline:
            time.sleep(0.01)
        if not os.path.exists(release):
            # The test never released this line, so it cannot have seen the
            # pipe window. Printing anyway would let a delayed host produce a
            # line that happens to follow the window, turning a broken
            # handshake into a passing ordering assertion. Stop without the
            # line so the test fails as the handshake failure it is.
            os._exit(0)
        print("late-line", flush=True)
    while True:
        time.sleep(60)
os.close(ready_w)
with open(pidfile + ".leader", "w") as handle:
    handle.write(str(os.getpid()))
print("leader-ready", flush=True)
if leader_mode == "unterminated":
    os.read(ready_r, 1)
    print("fragment-note", file=sys.stderr, flush=True)
    sys.stdout.write("partial")
    sys.stdout.flush()
    os._exit(0)
if leader_mode in {"exit", "close-stdio", "late-worker-line"}:
    os.read(ready_r, 1)
    os._exit(0)
# The read end stays open while the leader sleeps: the worker's one-byte
# acknowledgement must not meet a closed pipe.
while True:
    time.sleep(60)
"""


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


def _read_recorded_pid(pid_file: Path, *, context: str) -> int | None:
    """Return the pid recorded in *pid_file*, or ``None`` when it is absent.

    Returns
    -------
    int | None
        The recorded positive pid, or ``None`` when no file exists.

    Raises
    ------
    RuntimeError
        If the file exists but is empty or does not contain a positive pid.
    """
    try:
        contents = pid_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    stripped = contents.strip()
    if not stripped:
        msg = f"{context}: pid file {pid_file} is empty"
        raise RuntimeError(msg)
    try:
        pid = int(stripped)
    except ValueError as error:
        msg = f"{context}: pid file {pid_file} is malformed: {stripped!r}"
        raise RuntimeError(msg) from error
    if pid <= 0:
        msg = f"{context}: pid file {pid_file} names invalid pid {pid}"
        raise RuntimeError(msg)
    return pid


def os_kill_and_wait(pid_file: Path, *, context: str) -> None:
    """Kill the worker recorded in *pid_file*, then require it to exit.

    Readiness is the pid file itself, so an absent file means the worker never
    armed and there is nothing to clean up. A file that exists but is empty,
    malformed, unreadable, cannot be observed, or whose worker survives
    ``SIGKILL`` is a cleanup failure and is raised rather than reported as
    success.
    """
    kill_recorded_worker(pid_file, context=context)


def _stop_recorded_worker(
    pid: int,
    *,
    start_time: int,
    context: str,
) -> None:
    """Signal a worker only through a pidfd matching its recorded identity."""
    if not _require_process_identity(pid, start_time=start_time, context=context):
        return
    try:
        pidfd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    except (AttributeError, OSError) as error:
        msg = f"{context}: an identity-safe process handle is unavailable"
        raise RuntimeError(msg) from error
    try:
        if not _require_process_identity(
            pid,
            start_time=start_time,
            context=context,
        ):
            return
        _signal_pidfd(pidfd, pid=pid, context=context)
    finally:
        os.close(pidfd)


def _require_process_identity(
    pid: int,
    *,
    start_time: int,
    context: str,
) -> bool:
    """Confirm that *pid* still names the recorded worker, if it exists."""
    current_start_time = _process_start_time(pid, context=context)
    if current_start_time is None:
        return False
    if current_start_time != start_time:
        msg = f"{context}: worker identity changed before cleanup"
        raise RuntimeError(msg)
    return True


def _process_start_time(pid: int, *, context: str) -> int | None:
    """Return a process start tick, or ``None`` after it has exited."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (IndexError, ValueError) as error:
        msg = f"{context}: worker identity is unobservable"
        raise RuntimeError(msg) from error


def _signal_pidfd(pidfd: int, *, pid: int, context: str) -> None:
    """Stop the process pinned by *pidfd* and wait for its exit event."""
    try:
        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    except ProcessLookupError:
        return
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    if not poller.poll(int(_EXIT_WINDOW_S * 1000)):
        msg = f"{context}: process {pid} survived SIGKILL"
        raise RuntimeError(msg)


def kill_recorded_worker(pid_file: Path, *, context: str) -> int | None:
    """Kill a recorded worker if it is still running and return its pid.

    This is a cleanup helper for ``finally`` blocks. An absent pid file means
    the worker never armed and returns ``None``. Any other failure to read,
    parse, observe, or signal the worker is raised so cleanup errors are never
    silently converted into success; the shared fallback contexts report such
    an error beside an active test failure instead of replacing it.

    Returns
    -------
    int | None
        The recorded pid, or ``None`` when the worker never wrote its file.

    Raises
    ------
    RuntimeError
        If the worker identity is missing, unobservable, or no longer matches
        the recorded process, or if identity-safe cleanup cannot be completed.
    """
    pid = _read_recorded_pid(pid_file, context=context)
    if pid is None:
        return None
    identity_file = pid_file.with_name(pid_file.name + ".identity")
    try:
        recorded_start_time = int(identity_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        msg = f"{context}: worker identity is unavailable"
        raise RuntimeError(msg) from error
    _stop_recorded_worker(pid, start_time=recorded_start_time, context=context)
    return pid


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
