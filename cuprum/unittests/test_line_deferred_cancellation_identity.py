"""Deferred observer delivery keeps the cancelled reader's hook decision."""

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
from cuprum._stream_cancellation import _reader_cancelled
from cuprum._sync_callbacks import _CallbackScope
from cuprum.unittests.test_line_event_emission_support import _make_observation


@pytest.mark.parametrize("cancelled_reader", [False, True])
def test_deferred_hook_uses_the_reader_cancellation_state(
    monkeypatch: pytest.MonkeyPatch,
    cancelled_reader: bool,
) -> None:
    """Observer capacity cannot switch a skipped hook into a fresh user task."""
    monkeypatch.setattr(_line_event_emitter, "_OBSERVE_TASK_CEILING", 1)

    async def drive() -> None:
        """Finalize a decoded fragment while its reader retains cancellation."""
        capacity = asyncio.Event()
        seen: list[object] = []
        hooks: list[object] = []
        activity = _LineActivity()
        scope = _CallbackScope()
        observation = _make_observation((seen.append,))
        blocker = asyncio.create_task(capacity.wait())
        observation.pending_tasks.append(typ.cast("asyncio.Task[None]", blocker))
        reader = asyncio.current_task()
        assert reader is not None, "fixture requires the stream reader task"
        if cancelled_reader:
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(0)
        callback = _compose_line_callbacks(
            observation,
            _LineEmissionContext(
                stream="stdout",
                pid=1,
                on_line=hooks.append,
                started_at=0.0,
                activity=activity,
                callback_scope=scope,
                cancelled=_reader_cancelled,
            ),
        )
        assert callback is not None, "observed stream requires a callback"
        outcome = callback("fragment")
        assert outcome is not None, "full capacity must defer delivery"
        try:
            capacity.set()
            await outcome
            assert len(hooks) == int(not cancelled_reader), (
                "deferred work must retain the original reader cancellation decision"
            )
            assert scope.skip_reported is cancelled_reader, (
                "skip reporting must follow reader state"
            )
            assert len(seen) == 1, "the line observation still must be delivered"
            assert activity.in_flight == 0, "deferred activity must settle"
        finally:
            capacity.set()
            await blocker
            if cancelled_reader:
                reader.uncancel()

    asyncio.run(drive())
