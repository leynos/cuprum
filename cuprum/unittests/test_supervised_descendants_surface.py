"""Public entrypoint and result contracts for supervised descendants."""

from __future__ import annotations

import asyncio
import logging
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
    python_command,
    supervised_context,
    tree_command,
    wait_dead,
)
from tests.helpers.timeouts import wait_for_pid_file

if typ.TYPE_CHECKING:
    from pathlib import Path

    from cuprum.sh import CommandResult

pytestmark = _linux_only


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
