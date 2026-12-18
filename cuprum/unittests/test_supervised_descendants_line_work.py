"""Line-work and capture cases for the supervised-descendant policy.

These cases judge line callbacks and stdin producers against the run deadline,
including unterminated fragments, spilled captures, and completed output
surviving a slower cleanup.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

import pytest

from cuprum import (
    LineEvent,
    LineHook,
    RunOutputOptions,
    StdinStream,
    TimeoutExpired,
)
from cuprum.capture_policy import FileBackedCapture
from cuprum.unittests._supervised_descendants_support import (
    _linux_only,
    _reap_on_failure,
    captured_text,
    python_command,
    supervised_context,
    tree_command,
    wait_dead,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from cuprum._supervisor_process import _SupervisedProcess
    from cuprum.sh import CommandResult

pytestmark = _linux_only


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

    with _reap_on_failure(pid_file, context=f"{case.leader_mode} worker"):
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
        assert "partial" in captured_text(excinfo.value), (
            "the drained timeout output must carry the fragment"
        )

    began = time.monotonic()
    with _reap_on_failure(pid_file, context="unterminated-line worker"):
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
        # The worker is not a child this test reaps: the supervisor, or
        # whatever adopted it, reaps it on its own schedule, and an unreaped
        # zombie still answers kill(pid, 0). Asserted inside the context so
        # the fallback cannot mask a leak.
        worker_pid = int(pid_file.read_text(encoding="utf-8"))
        asyncio.run(wait_dead(worker_pid, context="unterminated-line worker"))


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

    with _reap_on_failure(pid_file, context="late-callback worker"):
        asyncio.run(run_case())

        assert ran, "the late callback must have run"
        assert any(spill_seen), "a spill file must have been created before removal"
        assert not list(spill_dir.iterdir()), (
            "the post-drain timeout must remove the unkept spill file"
        )
        # The capture behaviour above says nothing about the worker: a timeout
        # that left the sessioned worker alive would still pass those
        # assertions. Check the descendant really ended here, inside the
        # context, so the fallback reap cannot mask a leak.
        worker_pid = int(pid_file.read_text(encoding="utf-8"))
        asyncio.run(wait_dead(worker_pid, context="late-callback worker"))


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

    with _reap_on_failure(pid_file, context="late-producer worker"):
        asyncio.run(run_case())

        assert yielded, "the producer never yielded"
        assert yielded[0] - started > 1.0, (
            "the producer must yield after the run deadline; "
            f"yielded after {yielded[0] - started:.3f}s"
        )
        # A timeout that reported the late producer but left the sessioned
        # worker running would satisfy the assertions above. Require the
        # descendant to be gone, inside the context, so the fallback cannot
        # mask a leak.
        worker_pid = int(pid_file.read_text(encoding="utf-8"))
        asyncio.run(wait_dead(worker_pid, context="late-producer worker"))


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

    with _reap_on_failure(pid_file, context="completed-output worker"):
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

    with _reap_on_failure(pid_file, context="slow-cleanup worker"):
        result = asyncio.run(run_case())

        assert result.exit_code == 0, (
            f"the command's own exit must survive cleanup; got {result.exit_code!r}"
        )
        worker_pid = int(pid_file.read_text())
        asyncio.run(wait_dead(worker_pid, context="slow-cleanup worker"))


def test_a_pending_stdin_producer_stays_within_the_work_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stdin producer still pending is active work under the work budget.

    A pending writer counts as active work, so the drain uses the work window
    rather than the shorter pipe window while the producer runs.
    """
    pid_file = tmp_path / "late-producer-window.pid"
    started: list[float] = []
    finished: list[float] = []

    async def kill_and_lose_final(self: object) -> None:
        """Kill the supervisor so cleanup is unproven."""
        await asyncio.sleep(0)
        typ.cast("_SupervisedProcess", self).hard_kill()

    monkeypatch.setattr(
        "cuprum._supervisor_process._SupervisedProcess._read_final",
        kill_and_lose_final,
    )

    async def producer() -> cabc.AsyncIterator[bytes]:
        """Sleep longer than the pipe window, then yield one chunk."""
        # Longer than the pipe window: retaining the chunk shows the pending
        # producer was judged against the work budget, not the pipe window.
        await asyncio.sleep(2.0)
        started.append(time.monotonic())
        yield b"x"
        finished.append(time.monotonic())

    async def run_case() -> CommandResult:
        """Run under a long deadline so the work window can absorb the wait."""
        return await tree_command(pid_file, "exit").run(
            context=supervised_context(cancel_grace=0.2, timeout=10.0),
            output=RunOutputOptions(capture=True),
            stdin=StdinStream(producer()),
        )

    with _reap_on_failure(pid_file, context="late-producer worker"):
        result = asyncio.run(run_case())

        assert started, "the producer must have started"
        assert finished, "the producer must finish inside the work budget"
        assert result.exit_code == 0, (
            f"a producer within the work window must keep the result; got {result!r}"
        )
