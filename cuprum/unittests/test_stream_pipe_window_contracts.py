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

from cuprum._subprocess_stream_wait import _apply_drain_transition

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair

from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._line_callbacks import _LineActivity
from cuprum._stream_late_io import _INCOMPLETE_WORK_SETTLE_S
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_wait import _await_consumers_bounded
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
)
from cuprum.unittests._stream_contract_support import (
    _await_ready_or_done,
    _ControlledClock,
    _owned_tasks,
)
from cuprum.unittests._supervisor_review_support import _posix_only

pytestmark = _posix_only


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
        activity=activity,
    )
    state.settled_since = settled
    execution = types.SimpleNamespace(
        timeout=None,
        started_at=settled,
        on_line=object(),
        line_activity=activity,
        observation=types.SimpleNamespace(monotonic_clock=clock),
    )
    decision = _drain_bound(
        typ.cast("_SubprocessExecution", execution),
        _owned_tasks((None, None)),
        state,
    )
    return decision.bound, decision.preserve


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
                    supervises_descendants=False,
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
        try:
            await _await_ready_or_done(
                consuming,
                drain,
                timeout=5.0,
                label="the pipe-window consumer",
            )
            # The drain is now in its pipe window with no work outstanding.
            await asyncio.sleep(0.05)
            activity.begin()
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


def test_a_callback_that_finished_after_the_work_deadline_does_not_restart_it() -> None:
    """Late callback work must raise the run's timeout, not extend the drain.

    ADR-0036 requires late callback work to raise a non-preserving timeout: an
    in-time callback is returned, and a callback that finished after the work
    deadline is late. Re-anchoring the pipe window from a late completion would
    instead report success, and a survivor that writes a line every couple of
    seconds would keep restarting it, holding the drain open past the deadline.
    """
    started = 100.0
    completed = started + _INCOMPLETE_WORK_SETTLE_S + 1.0
    activity = _LineActivity()
    activity.last_completed = completed
    clock = _ControlledClock(now=completed)

    remaining, preserve = _bound_for(activity, started, clock)

    assert preserve is False, (
        "a callback that finished after the work deadline must not preserve "
        "the result, or a late completion would be reported as success"
    )
    assert remaining == pytest.approx(0.0), (
        "late work must report a zero bound rather than renewing the window; "
        f"got {remaining!r}"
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


@pytest.mark.parametrize(
    ("elapsed", "expected_remaining"),
    [
        pytest.param(0.0, _INCOMPLETE_CLEANUP_DRAIN_S, id="untouched"),
        pytest.param(1.5, _INCOMPLETE_CLEANUP_DRAIN_S - 1.5, id="partly-elapsed"),
        pytest.param(_INCOMPLETE_CLEANUP_DRAIN_S, 0.0, id="expiry-boundary"),
    ],
)
def test_a_callback_that_never_ran_leaves_the_window_alone(
    elapsed: float,
    expected_remaining: float,
) -> None:
    """A drain whose window no callback touched keeps its exact deadline."""
    settled = 100.0
    clock = _ControlledClock(now=settled + elapsed)
    activity = _LineActivity()

    remaining, preserve = _bound_for(activity, settled, clock)

    assert preserve is True, "an untouched pipe window must preserve the result"
    assert remaining is not None, "a settled drain must report a finite bound"
    assert remaining == pytest.approx(expected_remaining), (
        "an untouched window must report the exact time left; expected "
        f"{expected_remaining!r}, got {remaining!r}"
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
        activity=activity,
        settled_since=started,
    )

    _apply_drain_transition(
        state,
        _continue_after_wait(
            typ.cast("_SubprocessExecution", execution),
            _owned_tasks((None, None)),
            state,
            completed,
        ),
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
    expired = started + _INCOMPLETE_CLEANUP_DRAIN_S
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
        activity=activity,
        settled_since=started,
    )

    with pytest.raises(_CollectionExpiredError) as excinfo:
        _apply_drain_transition(
            state,
            _continue_after_wait(
                typ.cast("_SubprocessExecution", execution),
                _owned_tasks((None, None)),
                state,
                expired,
            ),
        )

    assert excinfo.value.preserve is True, (
        "expiry of a held pipe window preserves the already-collected result"
    )
