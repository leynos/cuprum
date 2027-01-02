"""Teardown cases for the supervised-descendant policy.

These real-process cases cover the three ways a supervised run ends: a
configured timeout, an async cancellation, and an ordinary command exit. They
also cover the hand-off from a lost supervisor record to the bounded drain.
"""

from __future__ import annotations

import asyncio
import time
import typing as typ

import pytest

from cuprum import (
    RunOutputOptions,
    StdinInput,
    TimeoutExpired,
)
from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    _reap_on_failure_async,
    assert_running,
    captured_text,
    start_tree,
    supervised_context,
    tree_command,
    wait_dead,
)
from tests.helpers.timeouts import process_is_running, wait_for_pid_file

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum._supervisor_process import _SupervisedProcess
    from cuprum.sh import CommandResult


pytestmark = _linux_only

_LOST_FINAL_CANCEL_GRACE_S = 0.2
_LOST_FINAL_SCHEDULING_SLACK_S = 1.0


async def _retrieve_retained_run_task(
    task: asyncio.Task[CommandResult],
    *,
    timeout_s: float,
    active_error: BaseException | None,
) -> None:
    """Retrieve a bounded task outcome without replacing an active failure."""
    done, _ = await asyncio.wait({task}, timeout=0)
    if task not in done:
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
    if task not in done:
        if active_error is None:
            msg = "the retained supervised run did not stop after cancellation"
            raise AssertionError(msg)
        active_error.add_note(
            "the retained supervised run remained pending after bounded cancellation"
        )
        return
    if task.cancelled():
        return
    _report_retained_run_error(task.exception(), active_error)


def _report_retained_run_error(
    task_error: BaseException | None,
    active_error: BaseException | None,
) -> None:
    """Preserve an active failure while surfacing a retained task's exception."""
    if task_error is None or task_error is active_error:
        return
    if active_error is None:
        raise task_error
    active_error.add_note(
        f"the retained supervised run failed during cleanup: {task_error}"
    )


async def _observe_lost_final_recovery(pid_file: Path) -> CommandResult:
    """Bound lost-final recovery before releasing any retained worker."""
    observation_window = (
        _INCOMPLETE_CLEANUP_DRAIN_S
        + _LOST_FINAL_CANCEL_GRACE_S
        + _LOST_FINAL_SCHEDULING_SLACK_S
    )
    run_task: asyncio.Task[CommandResult] | None = None
    active_error: BaseException | None = None
    try:
        async with _reap_on_failure_async(pid_file, context="lost-final worker"):
            started_at = time.monotonic()
            run_task = asyncio.create_task(
                tree_command(pid_file, "exit").run(
                    context=supervised_context(cancel_grace=_LOST_FINAL_CANCEL_GRACE_S),
                    output=RunOutputOptions(capture=True),
                )
            )
            await asyncio.to_thread(
                wait_for_pid_file,
                pid_file,
                context="lost-final worker readiness",
            )
            remaining_window = max(
                0.0,
                observation_window - (time.monotonic() - started_at),
            )
            done, _ = await asyncio.wait({run_task}, timeout=remaining_window)
            assert run_task in done, (
                "lost-final recovery must finish before the drain and grace "
                f"allowance expires ({observation_window:.2f}s)"
            )
            result = run_task.result()
            assert result.exit_code == 0, (
                f"the command's status must survive a lost final record; got {result!r}"
            )
            return result
    except BaseException as error:
        active_error = error
        raise
    finally:
        if run_task is not None:
            await _retrieve_retained_run_task(
                run_task,
                timeout_s=observation_window,
                active_error=active_error,
            )


def test_timeout_stops_and_reaps_a_sessioned_sigterm_immune_worker(
    tmp_path: Path,
) -> None:
    """The coverage-watchdog contract: timeout, capture, and cleanup together.

    The worker prints a coverage-shaped line before blocking, inherits the
    run's stdout, and ignores ``SIGTERM``. A timeout must still stop and reap
    it, and the output already written must survive on ``TimeoutExpired``. The
    caller does no sweeping of its own: the run is the only thing that ends the
    worker.
    """

    async def run_case() -> None:
        """Expire the run's deadline after both processes recorded readiness."""
        pid_file = tmp_path / "tree.pid"
        async with _reap_on_failure_async(pid_file, context="timeout worker"):
            # The pid files are the armed-state evidence; a liveness assert
            # after the deadline would race a correct cleanup that already fired.
            started = time.monotonic()
            run = await start_tree(pid_file, run_timeout=3.0)
            with pytest.raises(TimeoutExpired) as excinfo:
                await run.task
            elapsed = time.monotonic() - started
            assert elapsed < 3.0 + 0.2 + 4.0, (
                "a timed-out supervised run must settle within its documented "
                f"allowance; got {elapsed:.3f}s"
            )
            assert "worker-ready" in captured_text(excinfo.value), (
                "the worker's inherited output must survive the timeout; got "
                f"{excinfo.value.output!r}"
            )
            assert not process_is_running(run.worker_pid), (
                "the worker must be dead when the timeout returns, not only later"
            )
            assert not process_is_running(run.leader_pid), (
                "the leader must be dead when the timeout returns"
            )
            await wait_dead(run.worker_pid, context="sessioned worker cleanup")
            await wait_dead(run.leader_pid, context="supervised leader cleanup")

    asyncio.run(run_case())


def test_async_cancellation_stops_and_reaps_the_worker(tmp_path: Path) -> None:
    """A caller cancellation takes the same descendant cleanup as a timeout."""
    pid_file = tmp_path / "cancel.pid"

    async def run_case() -> None:
        """Cancel the run while both processes are armed."""
        async with _reap_on_failure_async(pid_file, context="cancelled worker"):
            run = await start_tree(pid_file)
            assert_running(run.worker_pid, context="sessioned worker")
            assert_running(run.leader_pid, context="supervised leader")
            started = time.monotonic()
            run.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run.task
            elapsed = time.monotonic() - started
            assert not process_is_running(run.worker_pid), (
                "the worker must be reaped when cancellation returns"
            )
            assert not process_is_running(run.leader_pid), (
                "the leader must be reaped when cancellation returns"
            )
            assert elapsed < supervised_context().cancel_grace + 4.0, (
                f"cancellation exceeded the supervisor allowance at {elapsed:.3f}s"
            )

    asyncio.run(run_case())


@pytest.mark.parametrize(
    "stdin_pending",
    [False, True],
    ids=["idle", "pending-writer"],
)
def test_cancellation_after_exit_settles_the_tree(
    tmp_path: Path,
    stdin_pending: bool,
) -> None:
    """A cancellation after the command exits still reaps the worker."""
    pid_file = tmp_path / f"post-exit-{stdin_pending}.pid"

    async def run_case() -> None:
        """Cancel once the leader has exited but the worker is still armed."""
        async with _reap_on_failure_async(pid_file, context="post-exit worker"):
            command = tree_command(pid_file, "exit")
            stdin = StdinInput(data=b"x" * (1 << 20)) if stdin_pending else None
            task = asyncio.create_task(
                command.run(
                    context=supervised_context(cancel_grace=2.0),
                    output=RunOutputOptions(capture=False),
                    stdin=stdin,
                )
            )
            worker_pid = await asyncio.to_thread(
                wait_for_pid_file,
                pid_file,
                context="post-exit worker readiness",
            )
            leader_pid = await asyncio.to_thread(
                wait_for_pid_file,
                pid_file.with_name(pid_file.name + ".leader"),
                context="post-exit leader readiness",
            )
            await wait_dead(leader_pid, context="post-exit leader exit")
            assert_running(
                worker_pid,
                context="sessioned worker after leader exit",
            )
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not process_is_running(worker_pid), (
                "cancellation must return only after descendant cleanup"
            )

    asyncio.run(run_case())


def test_a_lost_final_record_bounds_a_survivor_holding_the_pipes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unproven cleanup cannot hang the run on a survivor's pipe."""
    pid_file = tmp_path / "lost-final.pid"

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )
    asyncio.run(_observe_lost_final_recovery(pid_file))
