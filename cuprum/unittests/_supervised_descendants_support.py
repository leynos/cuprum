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
import dataclasses as dc
import sys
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
from tests.helpers.timeouts import (
    process_is_running,
    wait_for_pid_file,
    wait_for_process_death,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum.sh import CommandResult, SafeCmd

# Child subreaping is a Linux facility, and the policy is refused elsewhere.
_linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="child subreaping is available only on Linux",
)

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
        time.sleep(1.0)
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
    """Fail unless *pid* is a live process."""
    assert process_is_running(pid), (
        f"{context}: process {pid} must be running before the event under "
        "test, or the assertion afterwards cannot prove cleanup"
    )


async def wait_dead(pid: int, *, context: str) -> None:
    """Fail unless *pid* has gone within the helper's window."""
    await asyncio.to_thread(
        wait_for_process_death,
        pid,
        context=context,
    )


__all__ = [
    "_TreeRun",
    "_linux_only",
    "assert_running",
    "captured_text",
    "python_command",
    "start_tree",
    "supervised_context",
    "tree_command",
    "wait_dead",
]


def captured_text(exc: TimeoutExpired) -> str:
    """Decode a timeout's stdout text, or the empty text when absent."""
    stdout = exc.stdout
    if stdout is None:
        return ""
    return stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else stdout
