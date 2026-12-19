"""Public-surface and isolation cases for the supervised-descendant policy.

These cases cover the synchronous, byte, and echoed entry points, the policy
refusal on other platforms, and the promise that unrelated or concurrent
children are neither signalled nor reaped.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the test needs a child asyncio does not watch.
import sys
import typing as typ

import pytest

from cuprum import (
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    ScopeConfig,
    TimeoutExpired,
    scoped,
    sh,
)
from cuprum.events import ExecEvent, GroupTeardownOutcome
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    _reap_on_failure,
    _reap_on_failure_async,
    assert_running,
    python_command,
    start_tree,
    supervised_context,
    tree_command,
    wait_dead,
    wait_reaped,
)
from tests.helpers.timeouts import wait_for_pid_file

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum.sh import CommandResult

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


def test_echoed_output_and_exit_mapping(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A supervised command keeps its output and its exit status."""

    async def run_case() -> CommandResult:
        """Print to inherited stdout and exit non-zero."""
        return await python_command(
            "-c",
            "import sys; print('coverage-line'); sys.exit(3)",
        ).run(
            context=supervised_context(),
            output=RunOutputOptions(capture=True, echo=True),
        )

    result = asyncio.run(run_case())
    captured = capsys.readouterr()

    assert "coverage-line" in captured.out, (
        f"echoed stdout must reach the caller; got {captured.out!r}"
    )
    assert result.exit_code == 3, (
        f"the command's non-zero status must survive; got {result.exit_code!r}"
    )


def test_run_sync_uses_the_supervised_policy(tmp_path: Path) -> None:
    """The synchronous entry point reaches the same supervisor route.

    Output alone proves nothing here: every policy would print it. The
    sessioned ``SIGTERM``-immune worker is what supervision changes — under
    ``INHERIT`` it survives the timeout, and only the supervisor's subtree
    cleanup ends it.
    """
    pid_file = tmp_path / "run-sync.pid"

    with _reap_on_failure(pid_file, context="run_sync timeout worker"):
        with pytest.raises(TimeoutExpired):
            tree_command(pid_file, "sleep").run_sync(
                context=supervised_context(cancel_grace=0.2, timeout=3.0),
                output=RunOutputOptions(capture=True),
            )
        worker_pid = wait_for_pid_file(
            pid_file,
            seconds=5.0,
            context="run_sync timeout worker",
        )
        asyncio.run(wait_dead(worker_pid, context="run_sync timeout worker"))


def test_run_bytes_uses_the_supervised_policy(tmp_path: Path) -> None:
    """The byte entry point reaches the same supervisor route.

    As with ``run_sync``, the proof is the sessioned worker dying with the
    timed-out run; a byte round trip would pass on every policy.
    """
    pid_file = tmp_path / "run-bytes.pid"

    async def run_case() -> None:
        """Time out a byte run and require its sessioned worker to die."""
        async with _reap_on_failure_async(pid_file, context="run_bytes timeout worker"):
            with pytest.raises(TimeoutExpired):
                await tree_command(pid_file, "sleep").run_bytes(
                    context=supervised_context(cancel_grace=0.2, timeout=3.0),
                    output=RunOutputOptions(capture=True),
                )
            worker_pid = await asyncio.to_thread(
                wait_for_pid_file,
                pid_file,
                seconds=5.0,
                context="run_bytes timeout worker",
            )
            await wait_dead(worker_pid, context="run_bytes timeout worker")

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


def test_the_result_reports_the_command_identity_and_usage() -> None:
    """The public identity and measurements describe the command, not the supervisor."""

    async def run_case() -> None:
        """Run one short command and compare its reported identity."""
        source = "import os; print(os.getpid())"
        result = await python_command("-c", source).run(
            context=supervised_context(),
            output=RunOutputOptions(capture=True),
        )
        printed_pid = int(typ.cast("str", result.stdout))
        assert result.pid == printed_pid, (
            "the result must name the command the caller asked for, not the "
            f"supervisor; result pid {result.pid}, command pid {printed_pid}"
        )
        assert result.exit_code == 0, "the command's success must be preserved"
        assert result.max_rss_bytes is not None, (
            "the command's own wait4 usage must be reported, got None"
        )
        assert result.max_rss_bytes > 0, (
            f"the reported RSS must be positive; got {result.max_rss_bytes!r}"
        )

    asyncio.run(run_case())


def test_a_clean_supervised_run_reports_no_cleanup_incomplete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clean supervised run emits no incomplete-cleanup event or warning."""
    events: list[ExecEvent] = []
    catalogue = ProgramCatalogue.from_programs(
        sys.executable,
        name="clean-supervised",
    )
    command = sh.make(Program(sys.executable), catalogue=catalogue)(
        "-c",
        "print('clean')",
    )

    async def run_case() -> CommandResult:
        """Run one command that exits cleanly under the supervised policy."""
        return await command.run(
            context=supervised_context(),
            output=RunOutputOptions(capture=True),
        )

    with (
        scoped(ScopeConfig(allowlist=catalogue.allowlist)),
        sh.observe(events.append),
        caplog.at_level(logging.WARNING, logger="cuprum._group_teardown"),
    ):
        result = asyncio.run(run_case())

    assert result.exit_code == 0, (
        f"the clean command must succeed; got {result.exit_code!r}"
    )
    outcomes = [event.group_outcome for event in events]
    assert GroupTeardownOutcome.SUPERVISED_CLEANUP_INCOMPLETE not in outcomes, (
        f"a clean run must not publish an incomplete-cleanup event; got {outcomes!r}"
    )
    assert "cuprum.supervised_cleanup_incomplete" not in caplog.text, (
        f"a clean run must not warn about incomplete cleanup; got {caplog.messages!r}"
    )


def test_a_missing_executable_raises_file_not_found() -> None:
    """The supervisor reports a spawn failure before any command exists.

    The error keeps the kernel errno, so callers see the same exception a
    direct spawn would raise rather than a generic supervision failure.
    """
    missing = "/definitely/not/here/cuprum-issue-779"
    catalogue = ProgramCatalogue.from_programs(missing, name="missing")

    async def run_case() -> None:
        """Run a command whose executable does not exist."""
        command = sh.make(Program(missing), catalogue=catalogue)()
        with pytest.raises(FileNotFoundError) as excinfo:
            await command.run(context=supervised_context())
        assert missing in str(excinfo.value), (
            f"the error must name the missing executable; got {excinfo.value}"
        )

    asyncio.run(run_case())


def test_the_policy_is_refused_off_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request fails before any supervisor is spawned on another platform."""
    monkeypatch.setattr(sys, "platform", "darwin")

    async def run_case() -> None:
        """Ask for supervision where child subreaping does not exist."""
        with pytest.raises(ValueError, match="requires Linux"):
            await python_command("-c", "pass").run(context=supervised_context())

    asyncio.run(run_case())


def test_a_nonzero_exit_status_is_preserved() -> None:
    """A failed command reports its own exit status under the new policy."""

    async def run_case() -> None:
        """Run a command that exits 7 and read its result."""
        result = await python_command("-c", "import sys; sys.exit(7)").run(
            context=supervised_context(),
            output=RunOutputOptions(capture=True),
        )
        assert result.exit_code == 7, (
            f"the command's non-zero status must survive; got {result.exit_code}"
        )
        assert result.pid > 0, "the result must name a real command pid"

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


def test_a_missing_working_directory_preserves_its_filename() -> None:
    """A cwd failure names the directory, as an ordinary spawn would."""

    async def run_case() -> None:
        """Run a valid command from a directory that does not exist."""
        missing = "/definitely/not/here/cuprum-issue-779-cwd"
        with pytest.raises(FileNotFoundError) as excinfo:
            await python_command("-c", "pass").run(
                context=supervised_context(cwd=missing)
            )
        assert excinfo.value.filename == missing, (
            "the supervisor must preserve the failing directory; got "
            f"{excinfo.value.filename!r}"
        )

    asyncio.run(run_case())
