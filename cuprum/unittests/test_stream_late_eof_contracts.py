"""Late-EOF contracts for the supervised post-exit drain.

A survivor can hold the pipe past the drain's short EOF window while every
callback finished inside the five-second work window. The drain expires with
the result preserved, and the run's final check must judge the work rather
than the EOF instant.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import types
import typing as typ

if typ.TYPE_CHECKING:
    import pytest

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._line_callbacks import _LineActivity
from cuprum._stream_late_io import _INCOMPLETE_WORK_SETTLE_S, _io_finished_late
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
)
from cuprum.unittests._stream_contract_support import (
    _ControlledClock,
    _owned_tasks,
    _StampedDrain,
    _worked_execution,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only

_EOF_WINDOW_S = 0.05
_LATE_EOF_CALLBACK_AT = 4.5
_LATE_EOF_PIPE_RELEASED_AT = 4.6
_ADVANCE_DEADLINE_S = 5.0
_MAX_ADVANCE_STEPS = 1000


@dc.dataclass
class _LateEofRun:
    """What one late-EOF drain produced, with the instants it ran at."""

    stamped: _StampedDrain
    started: float
    completed: float
    eof_at: float


def _controlled_execution(
    clock: _ControlledClock,
    activity: _LineActivity,
) -> _SubprocessExecution:
    """Return a supervised run with no timeout, measured on *clock*."""
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            supervises_descendants=False,
            timeout=None,
            started_at=clock.now,
            on_line=object(),
            line_activity=activity,
            observation=types.SimpleNamespace(monotonic_clock=clock),
        ),
    )


async def _advance_clock_until_done(
    drain: asyncio.Task[_DrainPair],
    clock: _ControlledClock,
) -> None:
    """Advance the controlled clock until the drain reaches its expiry check.

    The production round's timeout is real time even when its bound comes from
    the controlled clock, so each step advances the clock past any window that
    started during the last step and waits a short real interval for the drain
    to return an empty round and judge its expiry.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ADVANCE_DEADLINE_S
    steps = 0
    while not drain.done():
        assert steps < _MAX_ADVANCE_STEPS, (
            "the drain must expire within the step bound; it is still pending "
            f"after {steps} steps"
        )
        assert loop.time() < deadline, (
            "the drain must expire while the controlled clock advances; it is "
            f"still pending after {_ADVANCE_DEADLINE_S}s"
        )
        steps += 1
        clock.now += 0.02
        await asyncio.wait({drain}, timeout=0.01)


async def _drain_to_a_late_eof() -> _LateEofRun:
    """Drive the production drain while a survivor holds the pipe past EOF."""
    clock = _ControlledClock()
    started = clock.now
    activity = _LineActivity()
    holding = asyncio.Event()

    async def consume() -> _DrainPair:
        """Hold the pipe until the case releases it, as a survivor does."""
        await holding.wait()
        return typ.cast("_DrainPair", None)

    writer = _WriterCompletion(finished_at=0.0)
    ctx = _CollectionContext(
        process=typ.cast("asyncio.subprocess.Process", None),
        execution=_controlled_execution(clock, activity),
        tasks=_owned_tasks((None, None)),
        pid=None,
    )
    drain = asyncio.ensure_future(
        _await_consumers_bounded(ctx, consume, writer, unproven=True)
    )
    try:
        # Let the drain enter its first EOF window with nothing outstanding.
        await asyncio.sleep(0)
        clock.now = started + 1.0
        activity.begin()
        # Let the drain observe the callback start and return to the work
        # budget before the callback completes.
        await asyncio.sleep(0.01)
        clock.now = started + _LATE_EOF_CALLBACK_AT
        activity.end(clock)
        # Hold the pipe past the EOF window renewed from the completion. The
        # clock moves until an empty round judges expiry, so the case really
        # exercises the drain's expiry path instead of finishing on release.
        await _advance_clock_until_done(drain, clock)
        assert drain.done(), (
            "the drain must expire while the pipe is still held, or the case "
            "proves nothing about a late EOF"
        )
        assert not drain.cancelled(), (
            "the drain must expire on its own rather than be cancelled"
        )
        return _LateEofRun(
            stamped=_StampedDrain(writer=writer, error=drain.exception()),
            started=started,
            completed=started + _LATE_EOF_CALLBACK_AT,
            eof_at=clock.now,
        )
    finally:
        holding.set()
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


def test_late_eof_after_in_budget_work_reports_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe held past the EOF window preserves in-budget work.

    A survivor can hold the pipe open past the drain's short EOF window while
    every callback finished inside the five-second work window. The drain
    itself expires with the result preserved, and the run's final check must
    judge the *work*, not the EOF instant: judging work against the pipe window
    would turn a run whose callback finished in budget into a reported timeout.

    The clock is controlled and the EOF window is shortened so an empty round
    reaches the expiry check without waiting out the full window in real time.
    """
    import cuprum._subprocess_stream_deadline as deadline_mod
    from cuprum._stream_capture_finalize import (
        _finalize_captures_and_raise_if_io_finished_late,
        _LateIoFinalization,
    )

    monkeypatch.setattr(deadline_mod, "_INCOMPLETE_CLEANUP_DRAIN_S", _EOF_WINDOW_S)
    run = asyncio.run(_drain_to_a_late_eof())
    execution = _worked_execution(run.started, run.completed)

    assert isinstance(run.stamped.error, _CollectionExpiredError), (
        "the drain must expire when the pipe outlives its EOF window; got "
        f"{run.stamped.error!r}"
    )
    assert run.stamped.error.preserve is True, (
        "expiry on a held pipe must preserve the result the work produced"
    )
    # Non-vacuity: the pipe really outlived the renewed EOF window, and the
    # work really was inside the work window.
    assert run.eof_at - run.completed > _EOF_WINDOW_S, (
        "the pipe must outlive the EOF window renewed from the callback; got "
        f"{run.eof_at - run.completed!r}s"
    )
    assert run.completed - run.started < _INCOMPLETE_WORK_SETTLE_S, (
        "the callback must finish inside the work window, or it really is late"
    )
    assert not _io_finished_late(execution, run.stamped.writer), (
        "the work finished inside the five-second window, so it is not late"
    )
    # The run's own final check, on the production path, must agree: expiry on
    # a held pipe preserves the in-budget work, so the run reports success
    # rather than a timeout.
    asyncio.run(
        _finalize_captures_and_raise_if_io_finished_late(
            _LateIoFinalization(
                execution,
                run.stamped.writer,
                typ.cast("_DrainPair", None),
                (None, None),
            )
        )
    )
