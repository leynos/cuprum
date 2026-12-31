"""The shared harness for observing a cancelled run that is streaming stdin.

The same probe records a pending writer before or after child exit, so
cancellation can be coordinated without guessing the scheduler's timing.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import pathlib
import sys
import typing as typ

from cuprum.sh import ExecutionContext, RunOutputOptions, StdinStream
from tests.helpers.stream_pipes import drain_blocking_payload_size
from tests.helpers.timeouts import pending_tasks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import pytest

    from cuprum._subprocess_stdin import _StdinWriterContext
    from cuprum.sh import CommandResult, SafeCmd


_FINALIZED = "finalized"

# How long a run is given to reach the stance the test asked for. Generous: a
# child interpreter starts first, and this bounds readiness rather than being a
# claim about how long anything should take.
_READINESS_S = 20.0

# How long a cancelled run is given to unwind. Wide enough that a loaded host
# cannot fail it, and finite so a regression fails instead of hanging the suite
# behind pytest's own timeout.
_UNWIND_S = 10.0

# The run's own deadline, deliberately not what ends these runs: it is set high
# so a cancellation is the only thing that can end one, which is what makes the
# assertions about *cancellation* meaningful.
_RUN_DEADLINE_S = 60.0

# Short grace before the child is escalated to SIGKILL, so a teardown that must
# kill a child that ignores SIGTERM still finishes well inside the window.
_CANCEL_GRACE_S = 0.1

# Counting descriptors is a ``/proc`` reading, so it is taken where the kernel
# exposes one and skipped where it does not. The cancellation assertions that
# do not depend on it run everywhere.
_CAN_COUNT_FDS = sys.platform.startswith("linux")


def _open_fd_count() -> int:
    """Count the descriptors this process currently holds open."""
    return sum(1 for _ in pathlib.Path("/proc/self/fd").iterdir())


@dc.dataclass(slots=True)
class _CancellationProbe:
    """The per-run facts a cancelled streaming writer is observed through."""

    docked: asyncio.Event
    draining: asyncio.Event
    settling: asyncio.Event
    finalized: list[str]
    processes: list[asyncio.subprocess.Process]
    writer_task: asyncio.Task[object] | None = None
    # Read by the settle wrapper as the window opens, because it is the only
    # moment that can distinguish an occupied window from an empty one.
    writer_pending_at_settle: bool = False


def _new_probe() -> _CancellationProbe:
    """Build a probe with nothing recorded and every signal cleared."""
    return _CancellationProbe(
        docked=asyncio.Event(),
        draining=asyncio.Event(),
        settling=asyncio.Event(),
        finalized=[],
        processes=[],
    )


def _recording_writer(
    probe: _CancellationProbe,
    real_write: cabc.Callable[..., cabc.Awaitable[None]],
) -> cabc.Callable[..., cabc.Awaitable[None]]:
    """Wrap the streaming writer so a test can see the run's process and task.

    Both scenarios observe the writer the same way, so the recording is built
    once and handed to whichever seam a scenario patches.

    Returns
    -------
    collections.abc.Callable[..., collections.abc.Awaitable[None]]
        A writer that records, then streams exactly as the real one does.
    """

    async def tracked_write(
        process: asyncio.subprocess.Process,
        stream: StdinStream,
        context: _StdinWriterContext,
    ) -> None:
        """Record the run's process and writer task, then stream as usual."""
        probe.processes.append(process)
        # The writer runs as its own task, so this is that task's handle: the
        # one cuprum created and is therefore responsible for settling.
        probe.writer_task = asyncio.current_task()
        await real_write(process, stream, context)

    return tracked_write


def _install_probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    block_drain: bool,
) -> _CancellationProbe:
    """Track the real streaming writer and optionally signal blocked drains."""
    import cuprum._subprocess_stdin_stream as stream_module

    probe = _new_probe()
    real_write = stream_module._write_stdin_stream
    real_drain = asyncio.StreamWriter.drain
    monkeypatch.setattr(
        stream_module,
        "_write_stdin_stream",
        _recording_writer(probe, real_write),
    )
    if block_drain:

        async def tracked_drain(self: asyncio.StreamWriter) -> None:
            """Signal that the chunk write has entered ``drain()``, then drain."""
            probe.draining.set()
            await real_drain(self)

        monkeypatch.setattr(asyncio.StreamWriter, "drain", tracked_drain)
    return probe


# Bound the turns available for the writer to park before measuring it.
_SETTLE_PUMPS = 100


async def _let_writer_reach_its_park(stdin_task: asyncio.Task[object] | None) -> None:
    """Give the writer the scheduler turns it needs to reach its blocking write."""
    if stdin_task is None:
        return
    for _ in range(_SETTLE_PUMPS):
        await asyncio.sleep(0)
        if stdin_task.done():
            return


def _report_window_opened(
    probe: _CancellationProbe, stdin_task: asyncio.Task[object] | None
) -> None:
    """Sample the writer before the real wait can finish it."""
    probe.writer_pending_at_settle = stdin_task is not None and not stdin_task.done()
    probe.settling.set()


class _WaitOptions(typ.TypedDict, total=False):
    """Keyword arguments forwarded to asyncio.wait."""

    timeout: float | None
    return_when: str


def _install_post_exit_probe(monkeypatch: pytest.MonkeyPatch) -> _CancellationProbe:
    """Observe the public asyncio wait for the pending writer after child exit."""
    probe = _install_probe(monkeypatch, block_drain=False)
    real_wait = asyncio.wait

    async def observe_wait(
        futures: cabc.Iterable[asyncio.Future[object]],
        **options: typ.Unpack[_WaitOptions],
    ) -> tuple[set[asyncio.Future[object]], set[asyncio.Future[object]]]:
        """Signal only a wait on this run's writer after its child has exited."""
        tasks = tuple(futures)
        writer = probe.writer_task
        if writer is None or tasks != (writer,):
            return await real_wait(tasks, **options)
        if probe.processes[0].returncode is not None and not probe.settling.is_set():
            await _let_writer_reach_its_park(writer)
            _report_window_opened(probe, writer)
        return await real_wait(tasks, **options)

    monkeypatch.setattr(asyncio, "wait", observe_wait)
    return probe


@dc.dataclass(frozen=True, slots=True)
class _CancelledRunEvidence:
    """What a cancelled streaming run left behind, read once and recorded.

    Read as one record, straight after the run has ended, so nothing the run
    still legitimately owes is counted as a leak and nothing the caller's own
    failsafe touches can be mistaken for the run's doing.
    """

    finalized: tuple[str, ...]
    child_reaped: bool
    writer_settled: bool
    stdin_settled: bool
    pending: frozenset[asyncio.Task[object]]


def _record_aftermath(probe: _CancellationProbe) -> _CancelledRunEvidence:
    """Read what the run left behind, once it has ended.

    Read in one pass so every field describes the same moment. Recorded in one
    place because both scenarios assert against the same five facts, and a
    field that changed meaning in one of them would otherwise go on meaning the
    old thing in the other.

    Returns
    -------
    _CancelledRunEvidence
        The finalized producer, reaped child, settled writer and pipe, and the
        tasks still pending on the loop.
    """
    process = probe.processes[0]
    return _CancelledRunEvidence(
        finalized=tuple(probe.finalized),
        child_reaped=process.returncode is not None,
        writer_settled=probe.writer_task is not None and probe.writer_task.done(),
        stdin_settled=process.stdin is None or process.stdin.is_closing(),
        pending=frozenset(pending_tasks()),
    )


async def _reclaim_run(task: asyncio.Task[CommandResult]) -> None:
    """Leave no run-owned work behind, whatever happened before this.

    Bounded rather than a bare await: this runs in a ``finally``, so an await
    that outlived a regression would turn a failing test into a hanging suite.
    A task that has already finished is left alone, so a cancellation the
    caller has just observed is not overwritten here.
    """
    if task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
        await asyncio.wait_for(asyncio.shield(task), timeout=_UNWIND_S)


def _settlement_outcome(task: asyncio.Task[CommandResult]) -> str:
    """Describe how a cancelled run settled, without re-raising its outcome.

    Reading the task's result or exception is what keeps this a query: the
    caller learns how the run ended without the ending propagating, so the
    assertion it feeds is reached with a diagnosis instead of being skipped by
    the very failure it exists to report.

    Returns
    -------
    str
        ``"still unwinding"`` if the run outlasted its window,
        ``"cancelled"`` for the expected unwrapped cancellation, and otherwise
        the ending's type and message.
    """
    if not task.done():
        return "still unwinding"
    if task.cancelled():
        return "cancelled"
    error = task.exception()
    if error is None:
        return "completed without raising"
    return f"ended with {type(error).__name__}: {error!s}"


@dc.dataclass(frozen=True, slots=True)
class _StreamingStance:
    """The producer under test and the signal that says it is in place.

    The two travel together because they are one decision: each stance parks
    its producer somewhere specific, and the event is how that same stance
    reports it has arrived. Splitting them across arguments would let a caller
    pair one stance's producer with another's signal and wait forever for a
    state the run never reaches.
    """

    producer: cabc.AsyncIterator[bytes]
    ready: asyncio.Event


async def _cancel_when_ready(
    command: SafeCmd,
    probe: _CancellationProbe,
    stance: _StreamingStance,
    *,
    capture: bool,
) -> _CancelledRunEvidence:
    """Start the run, cancel it once the stance is reached, and record the aftermath.

    Returns
    -------
    _CancelledRunEvidence
        What the cancelled run left behind. The assertions below are what
        report a run that did not propagate ``CancelledError`` unwrapped, or
        that ended before the writer reached the stance under test.
    """
    task = asyncio.create_task(
        command.run(
            stdin=StdinStream(stance.producer),
            output=RunOutputOptions(capture=capture),
            context=ExecutionContext(cancel_grace=_CANCEL_GRACE_S),
            timeout=_RUN_DEADLINE_S,
        )
    )
    try:
        await asyncio.wait_for(stance.ready.wait(), timeout=_READINESS_S)
        assert not task.done(), (
            "the run ended before the writer reached the stance under test, "
            "so this case would not have cancelled a live writer at all"
        )
        # Positive control for the leak census below: the writer task this run
        # created is visible on the loop now, so a census that finds nothing
        # after the cancellation is reporting a real settling rather than
        # counting a loop that had nothing left on it to begin with.
        assert probe.writer_task in pending_tasks(), (
            "the run's stdin writer must be a live task while it streams, or "
            "the post-cancellation census proves nothing"
        )
        task.cancel()
        # Settlement is queried rather than awaited. Awaiting the task would
        # propagate its outcome, forcing this caller to catch it — and a catch
        # wide enough to record "ended some other way" is also wide enough to
        # swallow the very cancellation the assertion below is about.
        await asyncio.wait({task}, timeout=_UNWIND_S)
        outcome = _settlement_outcome(task)
        assert outcome == "cancelled", (
            "cancelling a run that is streaming stdin must propagate "
            "CancelledError unwrapped and promptly; got " + outcome
        )
    finally:
        await _reclaim_run(task)
    return _record_aftermath(probe)


def _assert_teardown_is_complete(evidence: _CancelledRunEvidence) -> None:
    """Assert a cancelled run left no producer, child, writer, or task behind."""
    assert evidence.finalized == (_FINALIZED,), (
        "cuprum owns the producer for the run, so cancelling the run must "
        f"still finalize it; got {evidence.finalized!r}"
    )
    assert evidence.child_reaped, (
        "a cancelled run must terminate and reap its child rather than leave it running"
    )
    assert evidence.writer_settled, (
        "the run's stdin writer task must settle, not survive the cancellation"
    )
    assert evidence.stdin_settled, (
        "the stdin writer must close its pipe, or the child-side end stays "
        "open past the run"
    )
    assert not evidence.pending, (
        "no run-owned task may outlive a cancelled run on the same loop; "
        f"still pending: {sorted(evidence.pending, key=repr)!r}"
    )


# Re-exported so a caller that builds a stance does not have to reach past this
# module for the payload size that stance depends on.
__all__ = [
    "_CANCEL_GRACE_S",
    "_CAN_COUNT_FDS",
    "_FINALIZED",
    "_READINESS_S",
    "_RUN_DEADLINE_S",
    "_UNWIND_S",
    "_CancellationProbe",
    "_CancelledRunEvidence",
    "_StreamingStance",
    "_assert_teardown_is_complete",
    "_cancel_when_ready",
    "_install_post_exit_probe",
    "_install_probe",
    "_open_fd_count",
    "_reclaim_run",
    "_record_aftermath",
    "_settlement_outcome",
    "drain_blocking_payload_size",
]
