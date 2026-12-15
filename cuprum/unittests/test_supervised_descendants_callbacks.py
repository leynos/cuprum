"""Callback cases around the supervised post-exit drain.

The cases pin how line callbacks interact with the work and pipe windows,
including a fragment callback parked while reconciliation runs and a
cancellation during settlement.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
import typing as typ

import pytest

from cuprum import (
    LineEvent,
    LineHook,
    RunOutputOptions,
    TimeoutExpired,
)
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    _reap_on_failure,
    assert_running,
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


def test_a_no_timeout_callback_beyond_the_work_window_times_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An active callback past the no-timeout work window reports a timeout."""
    pid_file = tmp_path / "work-window.pid"

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )

    async def on_line(_event: LineEvent) -> None:
        """Outlast the five-second work window."""
        await asyncio.sleep(8.0)

    async def run_case() -> None:
        """Require the synthetic work-window timeout, not an invariant error."""
        with pytest.raises(TimeoutExpired) as excinfo:
            await tree_command(pid_file, "exit").run(
                context=supervised_context(cancel_grace=0.2),
                output=RunOutputOptions(
                    capture=True,
                    on_line=typ.cast("LineHook", on_line),
                ),
            )
        assert excinfo.value.timeout == pytest.approx(5.0), (
            f"the synthetic work window must be reported; got {excinfo.value.timeout!r}"
        )

    try:
        asyncio.run(run_case())
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="work-window worker"))


def test_finished_callbacks_do_not_hold_a_long_timeout_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A survivor-held pipe is bounded by the EOF window, not the run budget."""
    pid_file = tmp_path / "finished-callbacks.pid"

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )

    finished: list[float] = []
    slept = False

    async def on_line(_event: LineEvent) -> None:
        """Take longer than the pipe window but finish well inside the budget."""
        nonlocal slept
        if not slept:
            slept = True
            await asyncio.sleep(1.5)
        finished.append(time.monotonic())

    async def run_case() -> CommandResult:
        """Run an active callback tree under an hour-long run deadline."""
        return await tree_command(pid_file, "exit").run(
            context=supervised_context(cancel_grace=0.2, timeout=3600.0),
            output=RunOutputOptions(
                capture=True,
                on_line=typ.cast("LineHook", on_line),
            ),
        )

    started = time.monotonic()
    try:
        result = asyncio.run(run_case())
        elapsed = time.monotonic() - started
        assert finished, "the active callback must finish, not be cancelled"
        assert result.exit_code == 0, (
            f"the command's result must survive the survivor; got {result!r}"
        )
        assert elapsed < 8.0, (
            "settled work must not hold the run for its whole budget; "
            f"took {elapsed:.3f}s"
        )
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="long-timeout worker"))


def test_a_parked_fragment_callback_is_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fragment callback parked during reconciliation cannot hang the run."""
    pid_file = tmp_path / "parked-fragment.pid"
    seen: list[str] = []

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so its worker survives holding the pipes."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )

    async def on_line(event: LineEvent) -> None:
        """Park forever on the unterminated fragment."""
        seen.append(event.text)
        if event.text == "partial":
            await asyncio.Event().wait()

    async def run_case() -> None:
        """Require the timeout, preserved stderr, and no leftover tasks."""
        before = asyncio.all_tasks()
        with pytest.raises(TimeoutExpired) as excinfo:
            await tree_command(pid_file, "unterminated").run(
                context=supervised_context(cancel_grace=0.2),
                output=RunOutputOptions(
                    capture=True,
                    on_line=typ.cast("LineHook", on_line),
                ),
            )
        stderr = excinfo.value.stderr
        stderr_text = (
            stderr.decode("utf-8", "replace")
            if isinstance(stderr, bytes)
            else (stderr or "")
        )
        assert "fragment-note" in stderr_text, (
            f"the completed stderr capture must survive; got {stderr_text!r}"
        )
        leftovers = asyncio.all_tasks() - before - {asyncio.current_task()}
        assert not leftovers, f"the run left tasks behind: {leftovers!r}"

    try:
        asyncio.run(run_case())
        assert "partial" in seen, "the fragment callback must have started"
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="parked-fragment worker"))


def test_stream_cancellation_during_settlement_reconciles(
    tmp_path: Path,
) -> None:
    """A captured run cancelled during post-exit settlement leaves no worker."""
    pid_file = tmp_path / "stream-settlement.pid"

    async def run_case() -> None:
        """Cancel once the leader exited and captured settlement is running."""
        before = asyncio.all_tasks()
        task = asyncio.create_task(
            tree_command(pid_file, "exit").run(
                context=supervised_context(cancel_grace=2.0),
                output=RunOutputOptions(capture=True),
            )
        )
        worker_pid = await asyncio.to_thread(
            wait_for_pid_file,
            pid_file,
            context="streamed worker readiness",
        )
        leader_pid = await asyncio.to_thread(
            wait_for_pid_file,
            pid_file.with_name(pid_file.name + ".leader"),
            context="streamed leader readiness",
        )
        await wait_dead(leader_pid, context="streamed leader exit")
        assert_running(worker_pid, context="streamed worker after leader exit")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not process_is_running(worker_pid), (
            "streamed reconciliation must finish descendant cleanup first"
        )
        leftovers = asyncio.all_tasks() - before - {asyncio.current_task()}
        assert not leftovers, f"the cancelled run left tasks behind: {leftovers!r}"

    # The worker assertion above stays inside the scope and before the
    # fallback, so a production cleanup that failed still fails this case
    # rather than passing because a later kill tidied up after it.
    with _reap_on_failure(pid_file, context="streamed settlement worker"):
        asyncio.run(run_case())
