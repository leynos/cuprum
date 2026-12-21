"""Process lifecycle and isolation contracts for supervised descendants."""

from __future__ import annotations

import asyncio
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the test needs a child asyncio does not watch.
import sys
import typing as typ

import pytest

from cuprum import TimeoutExpired
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    _reap_on_failure_async,
    assert_running,
    start_tree,
    wait_dead,
    wait_reaped,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

pytestmark = _linux_only


def test_wait_for_cancels_a_supervised_run(tmp_path: Path) -> None:
    """A caller's asyncio.wait_for cancellation takes the same cleanup."""
    pid_file = tmp_path / "wait-for.pid"

    async def run_case() -> None:
        """Cancel the run through wait_for while both processes are armed."""
        async with _reap_on_failure_async(pid_file, context="wait_for worker"):
            run = await start_tree(pid_file)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(run.task, 0.2)
            await wait_dead(run.worker_pid, context="wait_for-cancelled worker")

    asyncio.run(run_case())


def test_ordinary_exit_stops_a_worker_left_behind(tmp_path: Path) -> None:
    """A successful command still ends the descendants it leaves running.

    The leader exits at once, so the worker is adopted by the supervisor and
    outlives the process that started it. Ordinary exit must stop and reap it
    rather than leave it holding the run's stdout for its full sleep.
    """
    pid_file = tmp_path / "exit.pid"

    async def run_case() -> None:
        """Let the leader exit and require the adopted worker to be reaped."""
        async with _reap_on_failure_async(pid_file, context="ordinary-exit worker"):
            run = await start_tree(pid_file, leader_mode="exit")
            result = await run.task
            assert result.exit_code == 0, (
                f"the command's own success must be preserved; got {result.exit_code}"
            )
            await wait_dead(run.worker_pid, context="worker left by an exited leader")
            # The policy promises the worker is reaped, not merely stopped; the
            # zombie-tolerant probe above cannot tell those apart.
            await wait_reaped(
                run.worker_pid,
                context="worker left by an exited leader",
            )

    asyncio.run(run_case())


def test_an_unrelated_child_survives_and_keeps_its_wait_status(
    tmp_path: Path,
) -> None:
    """Cleanup is scoped to the supervised subtree.

    The sibling is a separate direct child of the host. The supervisor never
    sees it, so it must remain running and its status must remain uncollected
    for the host's own waiter.
    """
    pid_file = tmp_path / "unrelated.pid"

    async def run_case() -> None:
        """Time out one supervised run beside a sibling child."""
        async with _reap_on_failure_async(pid_file, context="unrelated-case worker"):
            sibling = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import time; time.sleep(60)",
            )
            # The sibling's own cleanup owns everything started after it, so
            # the exited child is created inside this scope rather than
            # outside: a failure before either is armed would otherwise strand
            # both.
            try:
                # pylint: disable-next=consider-using-with  # it must stay unreaped until after cleanup
                exited = subprocess.Popen(  # ruff: ignore[create-subprocess-in-async-function] - asyncio must not watch this child.
                    [sys.executable, "-c", "raise SystemExit(5)"],
                    shell=False,
                )
                await wait_dead(
                    exited.pid,
                    context="unrelated exited child before cleanup",
                )
                run = await start_tree(pid_file, run_timeout=3.0)
                with pytest.raises(TimeoutExpired):
                    await run.task
                assert sibling.returncode is None, (
                    "a supervised cleanup consumed an unrelated child's wait status"
                )
                assert_running(sibling.pid, context="unrelated sibling")
                status = await asyncio.to_thread(exited.wait)
                assert status == 5, (
                    "an exited unrelated child's status must remain for its owner; "
                    f"got {status!r}"
                )
                await wait_dead(run.worker_pid, context="supervised worker")
            finally:
                if sibling.returncode is None:
                    sibling.kill()
                    await sibling.wait()
                if "exited" in locals() and exited.returncode is None:
                    exited.kill()
                    await asyncio.to_thread(exited.wait)

    asyncio.run(run_case())


def test_concurrent_runs_clean_up_their_own_trees(tmp_path: Path) -> None:
    """Two supervised runs at once do not adopt or signal each other's workers."""
    first_file = tmp_path / "first.pid"
    second_file = tmp_path / "second.pid"

    async def run_case() -> None:
        """Cancel both runs and require each subtree to be reaped."""
        async with (
            _reap_on_failure_async(first_file, context="first run's worker"),
            _reap_on_failure_async(second_file, context="second run's worker"),
        ):
            first = await start_tree(first_file)
            second = await start_tree(second_file)
            assert_running(first.worker_pid, context="first run's worker")
            assert_running(second.worker_pid, context="second run's worker")
            try:
                first.task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first.task
                assert not second.task.done(), (
                    "cancelling the first run must not stop the second"
                )
                assert_running(second.worker_pid, context="second run's worker")
                second.task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await second.task
                await wait_dead(
                    first.worker_pid,
                    context="first run's worker cleanup",
                )
                await wait_dead(
                    second.worker_pid,
                    context="second run's worker cleanup",
                )
            finally:
                for task in (first.task, second.task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    first.task,
                    second.task,
                    return_exceptions=True,
                )

    asyncio.run(run_case())
