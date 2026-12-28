"""Decoded lines own activity across observer backpressure and hook delivery."""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum import _line_event_emitter
from cuprum._line_callbacks import (
    _compose_line_callbacks,
    _LineActivity,
    _LineEmissionContext,
)
from cuprum.unittests.test_line_event_emission_support import _make_observation

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum.lines import LineEvent


@pytest.mark.parametrize("hook", [False, True])
@pytest.mark.parametrize("cancel", ["none", "before-start", "waiting"])
def test_deferred_line_owns_one_activity_until_delivery_or_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    hook: bool,
    cancel: str,
) -> None:
    """The decoded line owns one count even before its deferred task starts."""
    monkeypatch.setattr(_line_event_emitter, "_OBSERVE_TASK_CEILING", 1)

    asyncio.run(_drive_delivery(hook, cancel))


async def _drive_delivery(hook: bool, cancel: str) -> None:
    """Hold observer capacity until the selected cancellation point."""
    capacity = asyncio.Event()
    hook_started = asyncio.Event()
    release_hook = asyncio.Event()
    seen: list[object] = []
    activity = _LineActivity()
    observation = _make_observation((seen.append,), clock=lambda: 10.0)
    blocker = asyncio.create_task(capacity.wait())
    observation.pending_tasks.append(typ.cast("asyncio.Task[None]", blocker))

    async def on_line(event: LineEvent) -> None:
        """Keep the hook pending while the reader checks activity."""
        assert event.text == "held", "the original decoded line must be delivered"
        assert activity.in_flight == 1, (
            "hook delivery must reuse the capacity wait count"
        )
        hook_started.set()
        await release_hook.wait()

    callback = _compose_line_callbacks(
        observation,
        _LineEmissionContext(
            stream="stdout",
            pid=1,
            on_line=on_line if hook else None,
            started_at=0.0,
            activity=activity,
            monotonic_clock=lambda: 10.0,
            cancelled=lambda: False,
        ),
    )
    assert callback is not None, "observer needs a line callback"
    outcome = callback("held")
    assert outcome is not None, "capacity waiting must return an awaitable"
    delivery = asyncio.ensure_future(outcome)
    assert activity.in_flight == 1, (
        "decoding must mark capacity waiting as active immediately"
    )
    try:
        if cancel == "before-start":
            delivery.cancel()
        elif cancel == "waiting":
            await asyncio.sleep(0)
            delivery.cancel()
        else:
            capacity.set()
            if hook:
                await asyncio.wait_for(hook_started.wait(), timeout=5.0)
                release_hook.set()
        if cancel == "none":
            await delivery
            assert activity.last_completed == pytest.approx(10.0), (
                "completion must be recorded"
            )
            assert len(seen) == 1, "exactly one observation must be emitted"
        else:
            with pytest.raises(asyncio.CancelledError):
                await delivery
            assert activity.cancelled, "lost line work must be recorded as cancellation"
            assert not seen, "a cancelled capacity wait must not emit a line"
        assert activity.in_flight == 0, "every delivery route must release activity"
    finally:
        delivery.cancel()
        capacity.set()
        release_hook.set()
        await asyncio.gather(delivery, blocker, return_exceptions=True)


def test_unobserved_stream_does_not_create_activity() -> None:
    """A stream with no observer or user hook keeps its empty callback path."""
    activity = _LineActivity()
    callback = _compose_line_callbacks(
        _make_observation(),
        _LineEmissionContext(
            stream="stdout",
            pid=1,
            on_line=None,
            started_at=0.0,
            activity=activity,
            cancelled=lambda: False,
        ),
    )
    assert callback is None, "unobserved streams must not create a callback"
    assert activity.in_flight == 0, "unobserved streams must not create work"


def test_observer_only_activity_selects_work_and_reports_lateness() -> None:
    """Observer-only capacity waits count as work and retain their deadline."""
    import types

    from cuprum._stream_late_io import _line_work_finished_late
    from cuprum._subprocess_stream_deadline import _work_active
    from cuprum.unittests._stream_contract_support import _empty_tasks

    activity = _LineActivity()
    execution = typ.cast(
        "_SubprocessExecution",
        types.SimpleNamespace(
            on_line=None,
            line_activity=activity,
            started_at=0.0,
            timeout=1.0,
        ),
    )
    activity.begin()
    assert _work_active(execution, _empty_tasks()), (
        "observer backpressure must use the work window"
    )
    activity.end(lambda: 2.0)
    assert not _work_active(execution, _empty_tasks()), (
        "settled observer work must release the work window"
    )
    assert _line_work_finished_late(execution), (
        "observer work completing after deadline must be late"
    )
