"""Generated work/EOF transition properties for the post-exit drain.

The drain state machine has two windows and re-evaluates them after every
wait, so its correctness depends on orderings an example table cannot cover.
These properties generate sequences of work start, work settle, clock advance,
and writer-completion events and assert the invariants the state machine
promises:

- a settled drain's bound never exceeds the cleanup window;
- ``settled_since`` is reset only when work becomes active again;
- ``_CollectionExpiredError`` is raised only after the applicable window has
  elapsed; and
- ``preserve`` is set only for settled work.

Strategies: the steps are drawn from a four-way choice with clock advances in
``[0, 6]`` seconds. The default Hypothesis example budget is used.
"""

from __future__ import annotations

import dataclasses as dc
import types
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cuprum._cleanup_windows import _INCOMPLETE_CLEANUP_DRAIN_S
from cuprum._line_callbacks import _LineActivity
from cuprum._stream_late_io import _INCOMPLETE_WORK_SETTLE_S
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_deadline import (
    _continue_after_wait,
    _drain_bound,
    _DrainState,
)
from cuprum._subprocess_stream_wait import _apply_drain_transition
from cuprum._subprocess_wait_types import _CollectionExpiredError

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution


@dc.dataclass(slots=True)
class _StdinTask:
    """A stdin writer that can still be pending or already finished."""

    finished: bool = False

    def done(self) -> bool:
        """Return whether the writer has finished."""
        return self.finished


@dc.dataclass(slots=True)
class _Clock:
    """A monotonic substitute advanced only by the generated steps."""

    now: float = 0.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now


def _execution(clock: _Clock, activity: _LineActivity) -> _SubprocessExecution:
    """Return the execution bundle the drain reads."""
    return typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            timeout=None,
            started_at=0.0,
            on_line=object(),
            line_activity=activity,
            observation=types.SimpleNamespace(monotonic_clock=clock),
        ),
    )


_DELTAS = st.floats(
    min_value=0.0,
    max_value=6.0,
    allow_nan=False,
    allow_infinity=False,
)
_STEPS = st.lists(
    st.tuples(st.sampled_from(("begin", "end", "advance", "writer")), _DELTAS),
    max_size=25,
)


def _apply_step(case: _Case, step: str, delta: float) -> None:
    """Apply one generated work, clock, or writer event."""
    match step:
        case "begin":
            case.activity.in_flight = 1
        case "end":
            case.activity.in_flight = 0
            case.activity.last_completed = case.clock.now
        case "advance":
            case.clock.now += delta
        case _:
            case.writer.finished_at = case.clock.now
            case.stdin.finished = True


def _last_completion_is_late(case: _Case) -> bool:
    """Return whether the recorded line work finished after the work deadline."""
    completed = case.activity.last_completed
    if completed is None:
        return False
    return completed > case.state.work_started + _INCOMPLETE_WORK_SETTLE_S


def _assert_bound(
    case: _Case,
    *,
    was_settled: bool,
    bound: float | None,
    preserve: bool,
) -> None:
    """Assert the bound and classification one generated state selects."""
    work_active = case.activity.in_flight > 0 or not case.stdin.done()
    if work_active:
        assert case.state.settled_since is None, (
            "active work must clear the settlement sample"
        )
        assert preserve is False, "active work must not preserve the result"
        assert bound == pytest.approx(_INCOMPLETE_WORK_SETTLE_S - case.clock.now), (
            f"active work must report its remaining work window; got {bound!r}"
        )
        return
    late = _last_completion_is_late(case)
    if late:
        # ADR-0036: a callback that finished after the work deadline raises the
        # run's timeout, so a settled drain with late work neither preserves the
        # result nor waits out a fresh pipe window.
        assert preserve is False, (
            "late work must not preserve the result, or it is reported as success"
        )
        assert bound == pytest.approx(0.0), (
            f"late work must not restart the pipe window; got {bound!r}"
        )
        return
    assert preserve is True, "settled work must preserve the result"
    assert case.state.settled_since == pytest.approx(case.anchor()), (
        "the EOF anchor must be the one the events imply, not one re-sampled "
        f"on an idle round; got {case.state.settled_since!r}"
    )
    if not was_settled:
        assert case.state.settled_since == pytest.approx(case.clock.now), (
            "the first settlement must sample the current clock"
        )
    expected_remaining = case.anchor() + _INCOMPLETE_CLEANUP_DRAIN_S - case.clock.now
    assert bound == pytest.approx(expected_remaining), (
        "a settled drain must report the exact time left in its EOF window, "
        f"not merely a value inside the window; expected {expected_remaining!r}, "
        f"got {bound!r}"
    )


@dc.dataclass(frozen=True, slots=True)
class _ExpiryFacts:
    """The per-step facts an expiry assertion decides from."""

    work_active: bool
    expired: bool
    work_expired: bool
    late: bool


def _assert_expiry(
    *,
    raised: _CollectionExpiredError | None,
    facts: _ExpiryFacts,
) -> None:
    """Assert the drain expires exactly when its applicable window elapsed.

    Late work is an expiry in its own right: the drain raises as soon as it
    sees a completion past the work deadline, without waiting for the pipe
    window to elapse.
    """
    window_elapsed = facts.expired or facts.work_expired or facts.late
    if window_elapsed:
        assert raised is not None, (
            "the drain must expire once its applicable window elapsed"
        )
        expected_preserve = not facts.work_active and not facts.late
        assert raised.preserve is expected_preserve, (
            "only a settled, on-time drain preserves the command's result"
        )
        return
    assert raised is None, "the drain expired before its window elapsed"


@dc.dataclass(slots=True)
class _Case:
    """The mutable drain state one generated sequence runs against.

    ``expected_anchor`` is the EOF window's start as the *generated events*
    imply it, tracked independently of ``state``. Predicting expiry from the
    state the drain mutates would let a faulty re-anchor — resetting
    ``settled_since`` on every idle round — predict its own wrong answer and
    still pass.
    """

    clock: _Clock
    activity: _LineActivity
    stdin: _StdinTask
    writer: _WriterCompletion
    state: _DrainState
    execution: _SubprocessExecution
    tasks: typ.Any
    expected_anchor: float | None = None

    def anchor(self) -> float:
        """Return the implied EOF anchor, which settlement always sets."""
        assert self.expected_anchor is not None, (
            "a settled drain must have an implied EOF anchor"
        )
        return self.expected_anchor


def _expected_anchor(
    previous: float | None,
    completed: float | None,
    now: float,
) -> float:
    """Return the EOF anchor the generated events imply.

    The drain samples the anchor at settlement and re-anchors only to a
    completion later than the anchor it already holds. This mirrors that rule
    from the recorded events alone — never from the state the drain mutates —
    so a drain that re-sampled on an idle round would disagree with it.

    Returns
    -------
    float
        The anchor the generated events imply.
    """
    started = now if previous is None else previous
    if completed is not None and completed > started:
        return completed
    return started


def _run_step(case: _Case, step: str, delta: float) -> None:
    """Apply one step and assert the drain's invariants for the new state."""
    _apply_step(case, step, delta)
    work_active = case.activity.in_flight > 0 or not case.stdin.done()
    if work_active:
        case.expected_anchor = None
    else:
        case.expected_anchor = _expected_anchor(
            case.expected_anchor,
            case.activity.last_completed,
            case.clock.now,
        )
    was_settled = case.state.settled_since is not None
    decision = _drain_bound(case.execution, case.tasks, case.state)
    bound, preserve = decision.bound, decision.preserve
    _apply_drain_transition(case.state, decision)
    _assert_bound(
        case,
        was_settled=was_settled,
        bound=bound,
        preserve=preserve,
    )

    expired = (
        not work_active
        and case.expected_anchor is not None
        and case.clock.now >= case.expected_anchor + _INCOMPLETE_CLEANUP_DRAIN_S
    )
    work_expired = work_active and (
        case.clock.now >= case.state.work_started + _INCOMPLETE_WORK_SETTLE_S
    )
    raised: _CollectionExpiredError | None = None
    try:
        _apply_drain_transition(
            case.state,
            _continue_after_wait(
                case.execution, case.tasks, case.state, case.clock.now
            ),
        )
    except _CollectionExpiredError as error:
        raised = error
    _assert_expiry(
        raised=raised,
        facts=_ExpiryFacts(
            work_active=work_active,
            expired=expired,
            work_expired=work_expired,
            late=_last_completion_is_late(case),
        ),
    )


@given(steps=_STEPS)
def test_the_unproven_drain_bound_obeys_its_windows(
    steps: list[tuple[str, float]],
) -> None:
    """Every generated work/EOF sequence keeps the drain's invariants."""
    clock = _Clock()
    activity = _LineActivity()
    stdin = _StdinTask()
    writer = _WriterCompletion(finished_at=None)
    tasks = types.SimpleNamespace(
        consumers=(None, None),
        stdin_task=stdin,
        captures=(None, None),
        discard_on_cancel=None,
    )
    case = _Case(
        clock=clock,
        activity=activity,
        stdin=stdin,
        writer=writer,
        state=_DrainState(
            unproven=True,
            work_started=0.0,
            clock=clock,
            writer=writer,
            activity=activity,
        ),
        execution=_execution(clock, activity),
        tasks=tasks,
    )

    for step, delta in steps:
        _run_step(case, step, delta)
