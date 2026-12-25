"""Notification rounds obey the same budget as silent drain rounds."""

from __future__ import annotations

import asyncio
import types
import typing as typ
from unittest import mock

import pytest

from cuprum import _subprocess_stream_wait as waiting
from cuprum._line_callbacks import _LineActivity
from cuprum._stream_writer_completion import _WriterCompletion
from cuprum._subprocess_stream_deadline import _DrainState
from cuprum._subprocess_wait_types import _CollectionContext, _CollectionExpiredError
from cuprum.unittests._stream_contract_support import _empty_tasks

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair


def _notification_setup(
    clock: cabc.Callable[[], float],
    activity: _LineActivity,
    *,
    unproven: bool,
    timeout: float | None,
) -> tuple[_CollectionContext, _DrainState]:
    """Give the execution and drain the same clock and callback activity."""
    execution = types.SimpleNamespace(
        timeout=timeout,
        started_at=0.0,
        observation=types.SimpleNamespace(monotonic_clock=clock),
        on_line=object(),
        line_activity=activity,
        supervises_descendants=True,
    )
    context = _CollectionContext(
        typ.cast("asyncio.subprocess.Process", None),
        execution,
        _empty_tasks(),
        None,
        activity=activity,
    )
    state = _DrainState(
        unproven=unproven,
        work_started=0.0,
        clock=clock,
        writer=_WriterCompletion(),
        activity=activity,
        supervises_descendants=True,
    )
    return context, state


@pytest.mark.parametrize(
    ("unproven", "timeout"), [(True, 3.0), (True, None), (False, 3.0), (False, None)]
)
@pytest.mark.parametrize("completed", [False, True])
def test_notification_rounds_cannot_skip_expiry(
    unproven: bool, timeout: float | None, completed: bool
) -> None:
    """Notifications expire bounded work while unbounded work can complete."""

    async def drive() -> None:
        """Advance the run clock at each synthetic notification."""
        now = [0.0]
        activity = _LineActivity(in_flight=0 if completed else 1)
        context, state = _notification_setup(
            lambda: now[0], activity, unproven=unproven, timeout=timeout
        )
        gate = asyncio.Event()

        async def consume() -> _DrainPair:
            """Release the result only after the notification sequence."""
            await gate.wait()
            return typ.cast("_DrainPair", ("out", "err"))

        consumer = asyncio.create_task(consume())
        notification = asyncio.get_running_loop().create_future()
        notification.set_result(None)
        rounds = 0

        async def notified(
            *_args: object, **_kwargs: object
        ) -> set[asyncio.Future[typ.Any]]:
            """Return only notifications until the fourth round."""
            nonlocal rounds
            rounds += 1
            now[0] += 2.0
            if completed:
                activity.last_completed = now[0]
            if rounds == 4:
                gate.set()
                await consumer
                return {consumer}
            return {notification}

        with (
            mock.patch.object(waiting, "_round_waiters", return_value=[]),
            mock.patch.object(waiting, "_wait_one_round", notified),
        ):
            if not unproven and timeout is None:
                result = await waiting._drain_consumer_rounds(context, consumer, state)
                assert result == ("out", "err"), (
                    "an unbounded proven drain must continue"
                )
                assert rounds == 4, "notifications before completion must stay enabled"
            else:
                with pytest.raises(_CollectionExpiredError):
                    await waiting._drain_consumer_rounds(context, consumer, state)
                assert 1 < rounds < 4, (
                    "notifications must work before expiry and stop after it"
                )

    asyncio.run(drive())


@pytest.mark.parametrize(
    "policy", ["_eof_bound", "_drain_bound", "_continue_after_wait"]
)
@pytest.mark.parametrize("busy", [False, True])
def test_drain_decisions_leave_their_input_unchanged(policy: str, busy: bool) -> None:
    """Policies propose anchor and preservation changes without writing them."""
    import dataclasses as dc

    from cuprum import _subprocess_stream_deadline as deadline

    activity = _LineActivity(in_flight=int(busy), last_completed=1.0)
    execution = types.SimpleNamespace(
        timeout=10.0,
        started_at=0.0,
        observation=types.SimpleNamespace(monotonic_clock=lambda: 2.0),
        on_line=object(),
        line_activity=activity,
    )
    state = _DrainState(
        unproven=True,
        work_started=0.0,
        clock=lambda: 2.0,
        writer=_WriterCompletion(),
        activity=activity,
        settled_since=0.0,
        preserve=False,
    )
    before = dc.replace(state)
    match policy:
        case "_eof_bound":
            decision = deadline._eof_bound(
                typ.cast("_SubprocessExecution", execution), state
            )
        case "_drain_bound":
            decision = deadline._drain_bound(
                typ.cast("_SubprocessExecution", execution), _empty_tasks(), state
            )
        case _:
            decision = deadline._continue_after_wait(
                typ.cast("_SubprocessExecution", execution), _empty_tasks(), state, 2.0
            )
    assert state == before, f"{policy} must leave drain state unchanged"
    waiting._apply_drain_transition(state, decision)
    assert state.settled_since == decision.settled_since, "apply must update anchor"
    assert state.preserve is decision.preserve, "apply must update preservation"


def test_applying_expiry_keeps_its_classification() -> None:
    """Applying an expired transition raises the decision's preservation result."""
    from cuprum._subprocess_stream_deadline import _DrainTransition

    state = _DrainState(
        unproven=True,
        work_started=0.0,
        clock=lambda: 9.0,
        writer=_WriterCompletion(),
    )
    transition = _DrainTransition(
        bound=0.0,
        preserve=True,
        settled_since=4.0,
        expired=True,
    )
    with pytest.raises(_CollectionExpiredError) as caught:
        waiting._apply_drain_transition(state, transition)
    assert caught.value.preserve, "expiry must preserve the proposed outcome"
    assert state.settled_since == pytest.approx(4.0), (
        "apply must record the proposed anchor"
    )
