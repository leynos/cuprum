"""Real-process checks for the supervised-descendant policy.

Each test starts a command that forks a worker into its own session and arms
that worker against ``SIGTERM``. The worker records its pid only after
``setsid()`` and the handler are in place, so the assertions can distinguish a
teardown that reached it from one that merely outlived it.

The cases cover the three ways a supervised run ends — a configured timeout, an
async cancellation, and an ordinary command exit — plus the isolation promises:
an unrelated child of the host is neither signalled nor have its wait status
consumed, and a missing executable still reports ``FileNotFoundError`` from the
supervisor before any command exists.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the test needs a child asyncio does not watch.
import sys
import time
import typing as typ

import pytest

import cuprum._subprocess_stream_deadline as stream_deadline
from cuprum import (
    LineEvent,
    LineHook,
    Program,
    ProgramCatalogue,
    RunOutputOptions,
    StdinInput,
    StdinStream,
    TimeoutExpired,
    sh,
)
from cuprum.capture_policy import FileBackedCapture
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    assert_running,
    python_command,
    start_tree,
    supervised_context,
    tree_command,
    wait_dead,
)
from tests.helpers.timeouts import process_is_running, wait_for_pid_file

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_stream_deadline import _DrainState
    from cuprum._subprocess_wait_types import _RunTaskOwnership
    from cuprum._supervisor_process import _SupervisedProcess
    from cuprum.sh import CommandResult

pytestmark = _linux_only


def _captured(exc: TimeoutExpired) -> str:
    """Return a timeout's captured stdout as text for assertions."""
    if isinstance(exc.output, bytes):
        return exc.output.decode("utf-8", "replace")
    return exc.output or ""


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
        # The pid files are the armed-state evidence; a liveness assert after
        # the deadline would race a correct cleanup that had already fired.
        started = time.monotonic()
        run = await start_tree(pid_file, run_timeout=3.0)
        with pytest.raises(TimeoutExpired) as excinfo:
            await run.task
        elapsed = time.monotonic() - started
        assert elapsed < 3.0 + 0.2 + 4.0, (
            "a timed-out supervised run must settle within its documented "
            f"allowance; got {elapsed:.3f}s"
        )
        assert "worker-ready" in _captured(excinfo.value), (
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
        run = await start_tree(pid_file)
        assert_running(run.worker_pid, context="sessioned worker")
        run.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run.task
        assert not process_is_running(run.worker_pid), (
            "the worker must be dead when cancellation returns"
        )
        await wait_dead(run.worker_pid, context="cancelled sessioned worker")
        await wait_dead(run.leader_pid, context="cancelled supervised leader")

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
        assert_running(worker_pid, context="sessioned worker after leader exit")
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

    async def run_case() -> CommandResult:
        """Run a captured tree whose final record is lost with the supervisor."""
        return await tree_command(pid_file, "exit").run(
            context=supervised_context(cancel_grace=0.2),
            output=RunOutputOptions(capture=True),
        )

    try:
        result = asyncio.run(run_case())
        assert result.exit_code == 0, (
            f"the command's status must survive a lost final record; got {result!r}"
        )
    finally:
        worker_pid = int(pid_file.read_text()) if pid_file.exists() else None
        if worker_pid is not None and process_is_running(worker_pid):
            os.kill(worker_pid, signal.SIGKILL)
            asyncio.run(wait_dead(worker_pid, context="lost-final worker"))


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
    monkeypatch.setattr(
        stream_deadline,
        "_drain_bound",
        _record_pipe_window(stream_deadline._drain_bound, pipe_window_at),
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

    asyncio.run(run_case())


@dc.dataclass(frozen=True, slots=True)
class _LineWorkCase:
    """One arrangement of line work, cleanup, and the run deadline."""

    leader_mode: str
    grace: float
    timeout: float
    line_delay: float
    times_out: bool


@pytest.mark.parametrize(
    "case",
    [
        _LineWorkCase("close-stdio", 0.6, 1.0, 0.7, times_out=True),
        _LineWorkCase("close-stdio", 5.5, 5.0, 0.5, times_out=False),
        _LineWorkCase("exit", 5.5, 5.0, 0.5, times_out=False),
        _LineWorkCase("close-stdio", 3.0, 1.5, 1.0, times_out=True),
    ],
    ids=[
        "pending-after-cleanup",
        "finished-before-deadline",
        "worker-holds-the-pipe",
        "finished-after-deadline",
    ],
)
def test_line_work_is_judged_against_the_run_deadline(
    tmp_path: Path,
    case: _LineWorkCase,
) -> None:
    """Line work is judged by when its callback finished, not by pipe EOF."""
    pid_file = tmp_path / "line-work.pid"

    async def hook(_event: LineEvent) -> None:
        """Hold each delivered line for the case's line delay."""
        await asyncio.sleep(case.line_delay)

    async def run_case() -> CommandResult:
        """Run the case's tree with its line work under its own deadline."""
        return await tree_command(pid_file, case.leader_mode).run(
            context=supervised_context(
                cancel_grace=case.grace,
                timeout=case.timeout,
            ),
            output=RunOutputOptions(
                capture=True,
                on_line=typ.cast("LineHook", hook),
            ),
        )

    if case.times_out:
        with pytest.raises(TimeoutExpired):
            asyncio.run(run_case())
        return
    result = asyncio.run(run_case())
    assert result.exit_code == 0, (
        f"in-time line work must survive cleanup; got {result!r}"
    )


def test_an_unterminated_line_callback_cannot_finish_after_the_deadline(
    tmp_path: Path,
) -> None:
    """A callback for an unterminated line is rechecked after the drain."""
    pid_file = tmp_path / "unterminated.pid"

    ran: list[LineEvent] = []
    started: list[float] = []
    finished: list[float] = []

    async def hook(event: LineEvent) -> None:
        """Finish inside the settle window but after the run deadline."""
        ran.append(event)
        started.append(time.monotonic())
        await asyncio.sleep(0.1)
        finished.append(time.monotonic())

    async def run_case() -> None:
        """Require TimeoutExpired for the late unterminated-line callback."""
        with pytest.raises(TimeoutExpired) as excinfo:
            await tree_command(pid_file, "unterminated").run(
                context=supervised_context(cancel_grace=4.0, timeout=2.0),
                output=RunOutputOptions(
                    capture=True,
                    on_line=typ.cast("LineHook", hook),
                ),
            )
        assert ran, "the unterminated-line callback must have run"
        assert finished, "the unterminated-line callback must have finished"
        assert "partial" in _captured(excinfo.value), (
            "the drained timeout output must carry the fragment"
        )

    began = time.monotonic()
    asyncio.run(run_case())

    fragment_start = next(
        start
        for start, event in zip(started, ran, strict=True)
        if event.text == "partial"
    )
    assert fragment_start - began > 2.0, (
        "the fragment callback must start after the run deadline; "
        f"started after {fragment_start - began:.3f}s"
    )
    worker_pid = int(pid_file.read_text(encoding="utf-8"))
    assert not process_is_running(worker_pid), (
        "the timeout must leave no pipe-holding worker behind"
    )


def test_a_late_callback_finalizes_a_spilled_capture(
    tmp_path: Path,
) -> None:
    """A post-drain timeout removes an unkept spill file before it raises."""
    pid_file = tmp_path / "spill.pid"
    spill_dir = tmp_path / "spills"
    spill_dir.mkdir()

    ran: list[LineEvent] = []
    spill_seen: list[bool] = []

    async def hook(event: LineEvent) -> None:
        """Finish inside the settle window but after the run deadline."""
        ran.append(event)
        spill_seen.append(any(spill_dir.iterdir()))
        await asyncio.sleep(0.1)

    async def run_case() -> None:
        """Require TimeoutExpired and a finalized spill directory."""
        with pytest.raises(TimeoutExpired):
            await tree_command(pid_file, "unterminated").run(
                context=supervised_context(cancel_grace=4.0, timeout=2.0),
                output=RunOutputOptions(
                    capture_stdout=FileBackedCapture(
                        spill_threshold_bytes=4,
                        directory=spill_dir,
                    ),
                    capture_stderr=False,
                    on_line=typ.cast("LineHook", hook),
                ),
            )

    asyncio.run(run_case())

    assert ran, "the late callback must have run"
    assert any(spill_seen), "a spill file must have been created before removal"
    assert not list(spill_dir.iterdir()), (
        "the post-drain timeout must remove the unkept spill file"
    )


def test_a_late_stdin_producer_times_out_when_cleanup_outlasts_it(
    tmp_path: Path,
) -> None:
    """A producer finishing after the deadline is a timeout, not success."""
    pid_file = tmp_path / "late-producer.pid"

    started = time.monotonic()
    yielded: list[float] = []

    async def producer() -> cabc.AsyncIterator[bytes]:
        """Finish the first chunk after the run deadline."""
        await asyncio.sleep(1.5)
        yielded.append(time.monotonic())
        yield b"x"

    async def run_case() -> None:
        """Require TimeoutExpired although cleanup ends after the producer."""
        with pytest.raises(TimeoutExpired):
            await tree_command(pid_file, "exit").run(
                context=supervised_context(cancel_grace=2.5, timeout=1.0),
                output=RunOutputOptions(capture=True),
                stdin=StdinStream(producer()),
            )

    asyncio.run(run_case())

    assert yielded, "the producer never yielded"
    assert yielded[0] - started > 1.0, (
        "the producer must yield after the run deadline; "
        f"yielded after {yielded[0] - started:.3f}s"
    )


def test_completed_output_survives_a_cleanup_past_the_deadline(
    tmp_path: Path,
) -> None:
    """I/O that already finished is returned even when cleanup outlasts it."""
    pid_file = tmp_path / "completed-io.pid"

    async def run_case() -> CommandResult:
        """Run a command whose streams end at once under a slow cleanup."""
        return await tree_command(pid_file, "close-stdio").run(
            context=supervised_context(cancel_grace=2.5, timeout=2.0),
            output=RunOutputOptions(capture=True),
        )

    result = asyncio.run(run_case())

    assert result.exit_code == 0, (
        f"the in-time command's result must survive cleanup; got {result!r}"
    )
    assert "leader-ready" in (result.stdout or ""), (
        f"the completed capture must be returned; got {result.stdout!r}"
    )


def test_a_zero_timeout_expires_before_the_handshake_completes() -> None:
    """A non-positive run deadline bounds supervisor startup too."""

    async def run_case() -> None:
        """Require TimeoutExpired rather than a startup RuntimeError."""
        with pytest.raises(TimeoutExpired):
            await python_command("-c", "pass").run(
                context=supervised_context(timeout=0.0),
            )

    asyncio.run(run_case())


def test_slow_cleanup_does_not_consume_the_command_timeout(
    tmp_path: Path,
) -> None:
    """A command that exits in time keeps its result while cleanup settles."""
    pid_file = tmp_path / "slow-cleanup.pid"

    async def run_case() -> CommandResult:
        """Run a leader that exits at once under a cleanup grace beyond timeout."""
        return await tree_command(pid_file, "exit").run(
            context=supervised_context(cancel_grace=2.5, timeout=2.0),
            output=RunOutputOptions(capture=True),
        )

    result = asyncio.run(run_case())

    assert result.exit_code == 0, (
        f"the command's own exit must survive cleanup; got {result.exit_code!r}"
    )
    worker_pid = int(pid_file.read_text())
    asyncio.run(wait_dead(worker_pid, context="slow-cleanup worker"))


def test_wait_for_cancels_a_supervised_run(tmp_path: Path) -> None:
    """A caller's asyncio.wait_for cancellation takes the same cleanup."""
    pid_file = tmp_path / "wait-for.pid"

    async def run_case() -> None:
        """Cancel the run through wait_for while both processes are armed."""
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


def test_run_sync_uses_the_supervised_policy() -> None:
    """The synchronous entry point reaches the same supervisor route."""
    result = python_command("-c", "print('sync')").run_sync(
        context=supervised_context(),
    )

    assert (result.stdout or "").strip() == "sync", (
        f"run_sync must preserve captured output; got {result.stdout!r}"
    )


def test_run_bytes_uses_the_supervised_policy() -> None:
    """The byte entry point reaches the same supervisor route."""

    async def run_case() -> bytes | None:
        """Run one byte command under the supervised policy."""
        result = await python_command(
            "-c",
            "import sys; sys.stdout.buffer.write(b'\\x00ok')",
        ).run_bytes(context=supervised_context())
        return result.stdout

    assert asyncio.run(run_case()) == b"\x00ok", (
        "the supervised run_bytes path must preserve captured bytes"
    )


def test_ordinary_exit_stops_a_worker_left_behind(tmp_path: Path) -> None:
    """A successful command still ends the descendants it leaves running.

    The leader exits at once, so the worker is adopted by the supervisor and
    outlives the process that started it. Ordinary exit must stop and reap it
    rather than leave it holding the run's stdout for its full sleep.
    """
    pid_file = tmp_path / "exit.pid"

    async def run_case() -> None:
        """Let the leader exit and require the adopted worker to be reaped."""
        run = await start_tree(pid_file, leader_mode="exit")
        result = await run.task
        assert result.exit_code == 0, (
            f"the command's own success must be preserved; got {result.exit_code}"
        )
        await wait_dead(run.worker_pid, context="worker left by an exited leader")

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
        sibling = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(60)",
        )
        # pylint: disable-next=consider-using-with  # it must stay unreaped until after cleanup
        exited = subprocess.Popen(  # ruff: ignore[create-subprocess-in-async-function] - asyncio must not watch this child.
            [sys.executable, "-c", "raise SystemExit(5)"],
            shell=False,
        )
        try:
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
            if exited.returncode is None:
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
            await wait_dead(first.worker_pid, context="first run's worker cleanup")
            await wait_dead(second.worker_pid, context="second run's worker cleanup")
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
