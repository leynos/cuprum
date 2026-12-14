"""Post-exit pipe-window contracts for the supervised drain.

The drain's EOF window exists for a pipe a survivor still holds. A line
callback that begins inside that window is real work the caller asked for, so
the drain must wake on the callback's start and judge it against the run's own
remaining deadline rather than the shorter pipe allowance.
"""

from __future__ import annotations

import asyncio
import types
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._line_callbacks import _LineActivity
from cuprum._subprocess_stream_deadline import (
    _CollectionContext,
    _CollectionExpiredError,
)
from cuprum._subprocess_stream_post_exit import (
    _INCOMPLETE_CLEANUP_DRAIN_S,
    _WriterCompletion,
)
from cuprum._subprocess_stream_wait import _await_consumers_bounded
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
    from cuprum._subprocess_stream_post_exit import (
        _INCOMPLETE_WORK_SETTLE_S,
        _io_finished_late,
        _WriterCompletion,
    )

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
