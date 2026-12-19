"""Post-exit pipe-window contracts for the supervised drain.

The drain's EOF window exists for a pipe a survivor still holds. A line
callback that begins inside that window is real work the caller asked for, so
the drain must wake on the callback's start and judge it against the run's own
remaining deadline rather than the shorter pipe allowance.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._line_callbacks import _LineActivity
from cuprum._stream_late_io import _INCOMPLETE_WORK_SETTLE_S, _io_finished_late
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
)
from cuprum.unittests._stream_contract_support import _owned_tasks
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


def test_a_callback_starting_in_the_pipe_window_returns_to_the_deadline() -> None:
    """A callback that starts in the EOF window is judged at the run deadline.

    The consumer never finishes, so the only thing that can end the drain early
    is the callback's start. With the start notification the work window ends
    the wait; without it the drain would run out the longer pipe allowance.
    """

    async def run_case() -> tuple[bool, bool]:
        """Start a callback in the pipe window and observe the drain's bound."""
        loop = asyncio.get_running_loop()
        activity = _LineActivity()
        consuming = asyncio.Event()

        async def consume() -> _DrainPair:
            """Stay pending, as a reader waiting for a held-open pipe does."""
            consuming.set()
            await asyncio.sleep(30.0)
            return typ.cast("_DrainPair", None)

        ctx = _CollectionContext(
            process=typ.cast("asyncio.subprocess.Process", None),
            execution=typ.cast(
                "_SubprocessExecution",
                types.SimpleNamespace(
                    timeout=0.5,
                    started_at=loop.time(),
                    on_line=object(),
                    line_activity=activity,
                    observation=types.SimpleNamespace(
                        monotonic_clock=loop.time,
                    ),
                ),
            ),
            tasks=_owned_tasks((None, None)),
            pid=None,
        )
        drain = asyncio.ensure_future(
            _await_consumers_bounded(
                ctx,
                consume,
                _WriterCompletion(finished_at=0.0),
                unproven=True,
            )
        )
        await consuming.wait()
        # The drain is now in its pipe window with no work outstanding.
        await asyncio.sleep(0.05)
        activity.begin()
        try:
            # The work window ends well before the pipe allowance, so a drain
            # that never woke would still be waiting here.
            done, _ = await asyncio.wait({drain}, timeout=1.6)
            if not done:
                return False, False
            with pytest.raises(_CollectionExpiredError) as excinfo:
                drain.result()
            return True, excinfo.value.preserve
        finally:
            activity.in_flight = 0
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)

    finished, preserve = asyncio.run(run_case())

    assert finished, "the drain must wake when a callback starts in its pipe window"
    assert preserve is False, (
        "a callback that overran the run deadline must not preserve the result"
    )


def _bound_for(
    activity: _LineActivity,
    settled: float,
    clock: cabc.Callable[[], float],
) -> tuple[float | None, bool]:
    """Return the pipe-window bound for a settled drain.

    Returns
    -------
    tuple[float | None, bool]
        The remaining window and whether the result is preserved.
    """
    from cuprum._subprocess_stream_deadline import _drain_bound, _DrainState

    state = _DrainState(
        unproven=True,
        work_started=settled,
        clock=clock,
        writer=_WriterCompletion(finished_at=0.0),
    )
    state.settled_since = settled
    execution = types.SimpleNamespace(
        timeout=None,
        started_at=settled,
        on_line=object(),
        line_activity=activity,
        observation=types.SimpleNamespace(monotonic_clock=clock),
    )
    return _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _owned_tasks((None, None)),
        state,
    )


def test_a_callback_that_finished_after_the_work_deadline_does_not_restart_it() -> None:
    """Late callback work must raise the run's timeout, not extend the drain.

    ADR-0036 requires late callback work to raise a non-preserving timeout: an
    in-time callback is returned, and a callback that finished after the work
    deadline is late. Re-anchoring the pipe window from a late completion would
    instead report success, and a survivor that writes a line every couple of
    seconds would keep restarting it, holding the drain open past the deadline.
    """
    from cuprum._stream_late_io import _INCOMPLETE_WORK_SETTLE_S

    async def run_case() -> tuple[float | None, bool]:
        """Evaluate the bound for a completion after the work deadline."""
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        activity = _LineActivity()
        # The drain began two seconds ago, so the five-second work window ends
        # three seconds from now; the callback finished one second past it.
        started = loop.time() - 2.0
        activity.last_completed = started + _INCOMPLETE_WORK_SETTLE_S + 1.0
        return _bound_for(activity, started, loop.time)

    _remaining, preserve = asyncio.run(run_case())

    assert preserve is False, (
        "a callback that finished after the work deadline must not preserve "
        "the result, or a late completion would be reported as success"
    )


def test_a_callback_that_finished_inside_the_window_restarts_it() -> None:
    """A callback that ran and finished inside the pipe window restarts it.

    The round never sees such a callback as active: it began after the window
    started and ended before the drain resumed. Without restarting from its
    recorded completion, the original deadline would govern work that began
    after it and the pipe could close moments after the callback finished.
    """

    async def run_case() -> tuple[float | None, bool]:
        """Evaluate the bound inside a running loop."""
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        activity = _LineActivity()
        settled = loop.time() - 1.5
        activity.last_completed = settled + 1.0
        return _bound_for(activity, settled, loop.time)

    remaining, preserve = asyncio.run(run_case())

    assert preserve is True, "a settled drain must preserve the result"
    assert remaining is not None, "a settled drain must report a finite bound"
    assert remaining > _INCOMPLETE_CLEANUP_DRAIN_S - 1.2, (
        "the window must restart from the callback's completion, not its own "
        f"start; got {remaining!r}"
    )


def test_a_callback_that_never_ran_leaves_the_window_alone() -> None:
    """A drain whose window no callback touched still expires on schedule."""

    async def run_case() -> float | None:
        """Evaluate the bound inside a running loop."""
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        activity = _LineActivity()
        settled = loop.time() - _INCOMPLETE_CLEANUP_DRAIN_S + 0.2
        remaining, _preserve = _bound_for(activity, settled, loop.time)
        return remaining

    remaining = asyncio.run(run_case())

    assert remaining is not None, "a settled drain must report a finite bound"
    assert remaining < 0.5, (
        f"an untouched window must keep its original deadline; got {remaining!r}"
    )


def test_an_unproven_round_renews_its_window_from_an_on_time_completion() -> None:
    """A completion during an unproven wait renews the window it anchors.

    `_continue_after_wait` runs after an empty round; without re-reading the
    recorded completion it would judge expiry against the stale anchor and
    stop collecting before the renewed window ends.
    """
    from cuprum._subprocess_stream_deadline import (
        _continue_after_wait,
        _DrainState,
    )

    started = 100.0
    completed = started + 2.01
    activity = _LineActivity()
    activity.last_completed = completed
    clock = _ControlledClock(now=completed)
    execution = types.SimpleNamespace(
        timeout=None,
        started_at=started,
        on_line=object(),
        line_activity=activity,
        observation=types.SimpleNamespace(monotonic_clock=clock),
    )
    state = _DrainState(
        unproven=True,
        work_started=started,
        clock=clock,
        writer=_WriterCompletion(finished_at=0.0),
        settled_since=started,
    )

    _continue_after_wait(
        typ.cast("_SubprocessExecution", execution),
        _owned_tasks((None, None)),
        state,
        completed,
    )

    assert state.settled_since == completed, (
        "an on-time completion must renew the window anchor; got "
        f"{state.settled_since!r}"
    )
    assert state.preserve is True, (
        "a renewed pipe window must preserve the result it collects for"
    )


def test_an_unproven_round_without_completion_expires_at_its_deadline() -> None:
    """No completion leaves the original deadline to expire the drain."""
    from cuprum._subprocess_stream_deadline import (
        _continue_after_wait,
        _DrainState,
    )

    started = 100.0
    expired = started + _INCOMPLETE_CLEANUP_DRAIN_S + 0.01
    activity = _LineActivity()
    clock = _ControlledClock(now=expired)
    execution = types.SimpleNamespace(
        timeout=None,
        started_at=started,
        on_line=object(),
        line_activity=activity,
        observation=types.SimpleNamespace(monotonic_clock=clock),
    )
    state = _DrainState(
        unproven=True,
        work_started=started,
        clock=clock,
        writer=_WriterCompletion(finished_at=0.0),
        settled_since=started,
    )

    with pytest.raises(_CollectionExpiredError) as excinfo:
        _continue_after_wait(
            typ.cast("_SubprocessExecution", execution),
            _owned_tasks((None, None)),
            state,
            expired,
        )

    assert excinfo.value.preserve is True, (
        "expiry of a held pipe window preserves the already-collected result"
    )


def _worked_execution_with_timeout(
    started: float,
    *,
    timeout: float,
) -> _SubprocessExecution:
    """Return a supervised execution with a configured run deadline."""
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=timeout,
            started_at=started,
            on_line=object(),
            line_activity=_LineActivity(),
            supervises_descendants=True,
        ),
    )


def _worked_execution(started: float, completed: float) -> _SubprocessExecution:
    """Return a supervised execution whose callback finished at *completed*.

    Returns
    -------
    _SubprocessExecution
        A run with no configured timeout, so the work window is the fixed
        five-second settle measured from ``started``.
    """
    activity = _LineActivity()
    activity.last_completed = completed
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=None,
            started_at=started,
            on_line=object(),
            line_activity=activity,
            supervises_descendants=True,
        ),
    )


@pytest.mark.parametrize(
    ("offset", "writer_offset", "late"),
    [
        pytest.param(0.1, None, True, id="callback-past-window"),
        pytest.param(-0.1, None, False, id="callback-inside-window"),
        pytest.param(None, 0.1, True, id="writer-past-window"),
    ],
)
def test_work_is_judged_by_the_fixed_window_without_a_timeout(
    offset: float | None,
    writer_offset: float | None,
    late: bool,
) -> None:
    """Work is judged by the fixed settle window when no timeout is configured.

    With ``timeout=None`` the five-second settle measured from the drain's
    start is the only deadline a run has, so a callback or writer finishing
    past it is late and one finishing inside it is not.
    """
    started = 100.0
    completed = (
        started if offset is None else started + _INCOMPLETE_WORK_SETTLE_S + offset
    )
    finished_at = (
        0.0
        if writer_offset is None
        else started + _INCOMPLETE_WORK_SETTLE_S + writer_offset
    )
    writer = _WriterCompletion(finished_at=finished_at, work_started=started)
    execution = _worked_execution(started, completed)

    assert _io_finished_late(execution, writer) is late, (
        f"work must be {late=} against the fixed window at {started=}"
    )


async def _cancelled_writer(completed_at: float) -> _WriterCompletion:
    """Return a writer completion whose own task was cancelled on time.

    The writer's done callback has not run, so ``finished_at`` is unset and the
    post-drain check falls back to the completion the writer recorded itself.
    That reading is on time; only the task's cancelled state makes it late.

    Returns
    -------
    _WriterCompletion
        A writer completion whose task is cancelled and whose recorded finish
        is on time.
    """
    stdin_task = asyncio.ensure_future(asyncio.sleep(30.0))
    stdin_task.cancel()
    # Observe the cancellation so the task reports as cancelled, not pending.
    await asyncio.gather(stdin_task, return_exceptions=True)
    tasks = types.SimpleNamespace(
        consumers=(None, None),
        stdin_task=stdin_task,
        stdin_log=types.SimpleNamespace(completed_at=completed_at),
        idle=None,
        captures=(None, None),
        discard_on_cancel=None,
    )
    return _WriterCompletion(
        finished_at=None,
        tasks=typ.cast("typ.Any", tasks),
        work_started=100.0,
    )


def test_a_cancelled_writer_is_late_even_when_it_recorded_an_on_time_finish() -> None:
    """A cancelled writer must not be granted the EOF allowance.

    ``_WriterCompletion.cancelled`` is set by the done callback, which has not
    run yet in the window this case covers. The recorded completion is on
    time. Treating that as on-time work would let a writer cancelled before the
    deadline pass the late check, so the cancelled state must decide it.
    """

    async def run_case() -> bool:
        """Build the cancelled writer inside a loop and run the late check."""
        writer = await _cancelled_writer(completed_at=101.0)
        return _io_finished_late(_worked_execution(100.0, 101.0), writer)

    assert asyncio.run(run_case()), (
        "a cancelled writer must be judged late, not on time"
    )


@dc.dataclass
class _StampedDrain:
    """A settle subject that reports how the production drain stamped it."""

    writer: _WriterCompletion
    error: BaseException | None = None


async def _drain_past_the_window(unproven: bool) -> _StampedDrain:
    """Run the production drain for a run whose work outlasts the window.

    The consumer is already finished when the drain starts, so no work is in
    flight and the drain settles at once. The only thing the case is about is
    the instant the drain stamps on the writer, which the post-drain late-work
    checks later judge the work against.

    Returns
    -------
    _StampedDrain
        The writer as the drain stamped it, and any expiry it raised.
    """

    async def consume() -> _DrainPair:
        """Return a settled drain after one yield, as a finished reader does."""
        await asyncio.sleep(0)
        return typ.cast("_DrainPair", None)

    clock = asyncio.get_running_loop().time
    now = clock()
    activity = _LineActivity()
    # Line work that completed well past the fixed settle window, as caller
    # work does when a run has no configured timeout.
    activity.last_completed = now + _INCOMPLETE_WORK_SETTLE_S + 10.0
    writer = _WriterCompletion(finished_at=0.0)
    execution = typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=None,
            started_at=now,
            on_line=object(),
            line_activity=activity,
            observation=types.SimpleNamespace(monotonic_clock=clock),
        ),
    )
    ctx = _CollectionContext(
        process=typ.cast("asyncio.subprocess.Process", None),
        execution=execution,
        tasks=_owned_tasks((None, None)),
        pid=None,
    )
    error: BaseException | None = None
    try:
        await _await_consumers_bounded(ctx, consume, writer, unproven=unproven)
    except _CollectionExpiredError as exc:
        error = exc
    return _StampedDrain(writer=writer, error=error)


def test_a_proven_drain_leaves_unbounded_work_without_a_deadline() -> None:
    """Proven cleanup imposes no work window, so late work is still a success.

    The fixed settle window exists because an unproven — supervised — cleanup
    can leave a survivor holding the pipe. A proven cleanup has no such
    survivor, so a run with ``timeout=None`` has no work deadline at all and a
    callback that finishes later must not be reported as a timeout.
    """
    stamped = asyncio.run(_drain_past_the_window(unproven=False))

    assert stamped.error is None, (
        "a proven drain must not expire while its work is still within budget"
    )
    assert stamped.writer.work_started is None, (
        "a proven drain must not stamp a work deadline the run never had"
    )


def test_the_production_drain_stamps_unproven_work() -> None:
    """The drain deliberately stamps an unproven run's work window start.

    The post-drain late-work checks cannot recover that instant themselves: the
    drain names it locally and they run after the frame has gone. This case
    pins the stamp on the path that needs it, so removing it cannot pass as an
    unrelated change to the proven route.
    """
    stamped = asyncio.run(_drain_past_the_window(unproven=True))
    started = stamped.writer.work_started

    assert started is not None, (
        "an unproven drain must stamp the work window the late checks read"
    )
    completed = started + _INCOMPLETE_WORK_SETTLE_S + 1.0
    assert _io_finished_late(
        _worked_execution(started, completed),
        stamped.writer,
    ), "unproven work past its stamped window must be judged late"


@dc.dataclass
class _ControlledClock:
    """A monotonic clock the case advances by hand, without waiting."""

    now: float = 100.0

    def __call__(self) -> float:
        """Return the case's current instant."""
        return self.now


# Where the late-EOF case places its callback's completion, in seconds from the
# drain's start. The figures are deliberate: the callback finishes inside the
# five-second work window while the pipe outlives the shortened EOF window
# renewed from it, so the drain's own expiry check is reached. The window is
# shortened because an empty round's timeout is real time even when the clock
# is controlled.
_EOF_WINDOW_S = 0.05
_LATE_EOF_CALLBACK_AT = 4.5
_LATE_EOF_PIPE_RELEASED_AT = 4.6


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
    while not drain.done():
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
            execution,
            run.stamped.writer,
            typ.cast("_DrainPair", None),
            (None, None),
        )
    )


def test_a_done_writer_is_not_late_before_its_callback_runs() -> None:
    """A writer that finished in time is not late just before its callback runs.

    A task completes and asyncio schedules its done callbacks for a later loop
    pass, so a drain round can observe the writer finished while the callback
    that fills `finished_at` has not run. The writer records its own completion
    in the frame that finishes, so the late check must read that instead of
    treating an unset `finished_at` as a still-running producer.
    """

    async def run_case() -> bool:
        """Finish the writer inside the window, then check it before the callback."""
        await asyncio.sleep(0)
        started = asyncio.get_running_loop().time() - 1.0

        async def finish_fast() -> None:
            """Record a completion well inside the window, then return."""

        writer_task = asyncio.ensure_future(finish_fast())
        await asyncio.sleep(0)
        assert writer_task.done(), "the writer must have finished for this case"
        tasks = _owned_tasks(
            (None, None),
            stdin_task=writer_task,
            stdin_log=types.SimpleNamespace(completed_at=started + 0.1),
        )
        # The completion callback deliberately has not run: `finished_at` is
        # unset, which is exactly the window the finding describes.
        writer = _WriterCompletion(work_started=started, tasks=tasks)
        return _io_finished_late(
            _worked_execution_with_timeout(started, timeout=5.0),
            writer,
        )

    late = asyncio.run(run_case())

    assert late is False, (
        "a writer that finished inside the window must not be late merely "
        "because its done callback has not run yet"
    )
