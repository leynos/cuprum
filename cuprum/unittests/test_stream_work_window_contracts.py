"""Late-work contracts for the supervised post-exit drain.

A callback or writer that finishes after the work window must raise a
non-preserving timeout, while one finishing inside the window must not be
reported as late. A proven drain has no work window to judge against.
"""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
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
    _owned_tasks,
    _StampedDrain,
    _worked_execution,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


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
