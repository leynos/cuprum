"""Post-exit work-window cases for the supervised-descendant policy.

Each case pins when a callback or stdin producer may still finish: the work
window, the pipe window it transitions to, and the synthetic window a run
without a configured timeout uses.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
import typing as typ

import cuprum._subprocess_stream_wait as stream_wait
from cuprum import (
    LineEvent,
    LineHook,
    RunOutputOptions,
)
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    supervised_context,
    tree_command,
    wait_dead,
)
from tests.helpers.timeouts import process_is_running

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    import pytest

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stream_deadline import _DrainState
    from cuprum._subprocess_wait_types import _RunTaskOwnership
    from cuprum._supervisor_process import _SupervisedProcess
    from cuprum.sh import CommandResult

pytestmark = _linux_only


def test_a_lost_final_record_keeps_on_time_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On-time callbacks keep the result even when cleanup is unproven."""
    pid_file = tmp_path / "lost-final-ontime.pid"

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )

    started: list[float] = []
    finished: list[float] = []
    slept = False

    async def on_line(_event: LineEvent) -> None:
        """Take longer than the synthetic bound but finish within the deadline."""
        nonlocal slept
        started.append(time.monotonic())
        if not slept:
            slept = True
            await asyncio.sleep(2.0)
        finished.append(time.monotonic())

    async def run_case() -> CommandResult:
        """Run a captured tree with in-time callbacks and a lost final."""
        return await tree_command(pid_file, "exit").run(
            context=supervised_context(cancel_grace=0.2, timeout=4.0),
            output=RunOutputOptions(
                capture=True,
                on_line=typ.cast("LineHook", on_line),
            ),
        )

    try:
        result = asyncio.run(run_case())
        assert started, "the callback must have started"
        assert finished, "the callback must finish rather than be cancelled"
        assert result.exit_code == 0, (
            f"on-time work must survive an unproven cleanup; got {result!r}"
        )
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="lost-final on-time worker"))


def test_a_lost_final_record_without_a_timeout_settles_callback_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A callback with no run deadline starts, finishes, and keeps the result."""
    pid_file = tmp_path / "lost-final-no-timeout.pid"
    started: list[float] = []
    finished: list[float] = []

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )

    async def on_line(_event: LineEvent) -> None:
        """Outlast the former one-second bound but finish inside the work window."""
        started.append(time.monotonic())
        await asyncio.sleep(1.5)
        finished.append(time.monotonic())

    async def run_case() -> CommandResult:
        """Run a captured tree with no timeout and a lost final record."""
        return await tree_command(pid_file, "exit").run(
            context=supervised_context(cancel_grace=0.2),
            output=RunOutputOptions(
                capture=True,
                on_line=typ.cast("LineHook", on_line),
            ),
        )

    try:
        result = asyncio.run(run_case())
        assert started, "the callback must have started"
        assert finished, "the callback must finish rather than be cancelled"
        assert result.exit_code == 0, (
            f"the command's result must survive the callback work; got {result!r}"
        )
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="no-timeout worker"))


def _record_pipe_window(
    real: cabc.Callable[
        [_SubprocessExecution, _RunTaskOwnership, _DrainState],
        tuple[float | None, bool],
    ],
    recorded: list[float],
) -> cabc.Callable[
    [_SubprocessExecution, _RunTaskOwnership, _DrainState],
    tuple[float | None, bool],
]:
    """Return a drain-bound wrapper that records the first pipe window."""

    def bound(
        execution: _SubprocessExecution,
        tasks: _RunTaskOwnership,
        state: _DrainState,
    ) -> tuple[float | None, bool]:
        """Record the first pipe-window selection, then delegate."""
        remaining, preserve = real(execution, tasks, state)
        if preserve and not recorded:
            recorded.append(time.monotonic())
        return remaining, preserve

    return bound


def test_a_callback_can_start_during_the_eof_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A callback that starts during the EOF window returns to its budget."""
    pid_file = tmp_path / "eof-start.pid"
    ran: list[str] = []
    started: list[float] = []
    finished: list[str] = []

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )
    pipe_window_at: list[float] = []
    # The round wait is where ``_drain_bound`` is called, so the recorder is
    # installed on the module that reads it.
    monkeypatch.setattr(
        stream_wait,
        "_drain_bound",
        _record_pipe_window(stream_wait._drain_bound, pipe_window_at),
    )

    async def on_line(event: LineEvent) -> None:
        """Sleep only for the late complete line delivered after the sample."""
        ran.append(event.text)
        started.append(time.monotonic())
        if event.text == "late-line":
            await asyncio.sleep(2.0)
        finished.append(event.text)

    async def run_case() -> CommandResult:
        """Run a tree whose line starts a callback during the EOF window."""
        return await tree_command(pid_file, "late-worker-line").run(
            context=supervised_context(cancel_grace=0.2, timeout=10.0),
            output=RunOutputOptions(
                capture=True,
                on_line=typ.cast("LineHook", on_line),
            ),
        )

    began = time.monotonic()
    try:
        result = asyncio.run(run_case())
        assert "late-line" in ran, "the late line callback must have run"
        late_start = next(
            start
            for start, text in zip(started, ran, strict=True)
            if text == "late-line"
        )
        assert late_start - began > 0.4, (
            "the worker line must arrive after the drain sample; "
            f"started after {late_start - began:.3f}s"
        )
        assert pipe_window_at, "the drain must have selected the pipe window"
        assert late_start >= pipe_window_at[0], (
            "the worker line must arrive after the pipe window begins; "
            f"started {pipe_window_at[0] - late_start:.3f}s before it"
        )
        assert "late-line" in finished, (
            "the callback must finish rather than be cancelled"
        )
        assert result.exit_code == 0, (
            f"the callback must finish within its budget; got {result!r}"
        )
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="eof-start worker"))
