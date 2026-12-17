"""Per-run failure isolation, scoped registration and idle adapter contracts."""

from __future__ import annotations

import asyncio
import inspect
import logging
import typing as typ
from unittest import mock

import pytest

from cuprum.adapters.idle import IdleMetricsHook, IdleTracingHook
from cuprum.adapters.tracing_memory import InMemorySpan
from cuprum.events import new_exec_id
from cuprum.idle_observation import IdleEvent, _IdleObservers, observe_idle
from cuprum.unittests._hook_disposal_test_helpers import (
    _started_coroutine_raising,
    hook_returning,
)
from cuprum.unittests._rust_pump_test_helpers import RecordingCollector

if typ.TYPE_CHECKING:
    from cuprum.events import ExecId


@pytest.mark.parametrize("exec_id", [None, new_exec_id()])
def test_idle_projections(exec_id: ExecId | None) -> None:
    """Only scope can distinguish counter series, only commands have a join."""
    collector = RecordingCollector()
    span = InMemorySpan("parent")
    with observe_idle(IdleMetricsHook(collector)), observe_idle(IdleTracingHook(span)):
        _IdleObservers(exec_id)(8.5, 3.0)

    scope = "pipeline" if exec_id is None else "command"
    assert collector.counters == [
        ("cuprum_idle_heartbeats_total", 1.0, {"scope": scope})
    ], "elapsed times and execution IDs must never become labels"
    expected: dict[str, object] = {
        "cuprum.scope": scope,
        "cuprum.elapsed_total": 8.5,
        "cuprum.elapsed_idle": 3.0,
    }
    if exec_id is not None:
        expected["cuprum.exec_id"] = str(exec_id)
    assert span.events == [("cuprum.idle", expected)], "wrong parent span event"
    assert not span.ended, "the caller owns span lifetime"
    assert span.status_ok is None, "the caller owns span completion"


def test_failed_observers_retire_only_for_their_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Snapshots survive detach and retry failed registrations on a fresh run."""
    failing = mock.Mock(side_effect=asyncio.CancelledError("private"))
    received: list[IdleEvent] = []
    with observe_idle(failing):
        with observe_idle(received.append):
            first = _IdleObservers(None)
        second = _IdleObservers(None)
    first(1.0, 1.0)
    first(2.0, 2.0)
    second(3.0, 3.0)
    _IdleObservers(None)(4.0, 4.0)
    assert failing.call_count == 2, "one failure per run must retire the hook"
    assert [event.elapsed_total for event in received] == [1.0, 2.0], (
        "nested registrations must be frozen at launch and restored on exit"
    )
    assert caplog.messages == ["idle_observer_disabled"] * 2, (
        "report one sanitized warning per failed registration and run"
    )
    assert "private" not in caplog.text, "observer errors must stay private"


def test_disposal_and_warning_failures_do_not_skip_peers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a broken logging handler cannot turn a bad return into a lost tick."""
    warning = mock.Mock(side_effect=RuntimeError)
    monkeypatch.setattr(logging.getLogger("cuprum.idle"), "log", warning)
    coroutine = _started_coroutine_raising(ValueError("private"))
    received: list[IdleEvent] = []
    with observe_idle(hook_returning(coroutine)), observe_idle(received.append):
        observers = _IdleObservers(None)
        observers(2.0, 1.0)
        observers(3.0, 2.0)
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED, (
        "invalid coroutine returns must be closed"
    )
    assert warning.call_count == 1, "failed disposal should disable one observer"
    assert len(received) == 2, "later observers must still receive both ticks"
