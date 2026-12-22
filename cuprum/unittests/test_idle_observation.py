"""Per-run failure isolation, scoped registration and idle adapter contracts."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cuprum.adapters.idle import IdleMetricsHook, IdleTracingHook
from cuprum.adapters.tracing_memory import InMemorySpan
from cuprum.events import ExecId, new_exec_id
from cuprum.idle_observation import IdleEvent, _IdleObservers, observe_idle
from cuprum.unittests._hook_disposal_test_helpers import (
    _started_coroutine_raising,
    hook_returning,
)
from cuprum.unittests._pump_metrics_test_helpers import RecordingCollector
from cuprum.unittests.strategies import PROPERTY_SETTINGS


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
    for record in caplog.records:
        fields = vars(record)
        assert fields["cuprum_scope"] == "pipeline", "wrong aggregate scope"
        assert "cuprum_exec_id" not in fields, "no single child owns the silence"
        assert fields["cuprum_error_type"] == "CancelledError", "wrong category"
    assert "private" not in caplog.text, "observer errors must stay private"


def test_disposal_and_warning_failures_do_not_skip_peers() -> None:
    """Even a broken logging handler cannot turn a bad return into a lost tick."""
    warning = mock.Mock(side_effect=RuntimeError)
    coroutine = _started_coroutine_raising(ValueError("private"))
    received: list[IdleEvent] = []
    with (
        mock.patch.object(logging.getLogger("cuprum.idle"), "log", warning),
        observe_idle(hook_returning(coroutine)),
        observe_idle(received.append),
    ):
        observers = _IdleObservers(None)
        observers(2.0, 1.0)
        observers(3.0, 2.0)
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED, (
        "invalid coroutine returns must be closed"
    )
    assert warning.call_count == 1, "failed disposal should disable one observer"
    assert len(received) == 2, "later observers must still receive both ticks"


def _record_until_failure(
    received: list[IdleEvent], failure: int | None, event: IdleEvent
) -> None:
    """Fail on the designated one-based tick after recording the attempt."""
    received.append(event)
    if len(received) == failure:
        raise RuntimeError


@PROPERTY_SETTINGS
@given(
    failures=st.lists(st.none() | st.integers(1, 8), min_size=1, max_size=6),
    ticks=st.integers(1, 10),
    exec_id=st.none() | st.uuids().map(ExecId),
)
def test_observers_receive_exactly_their_live_prefix(
    failures: list[int | None], ticks: int, exec_id: ExecId | None
) -> None:
    """Each registration sees the ordered prefix ending at its first failure."""
    histories: list[list[IdleEvent]] = [[] for _ in failures]
    late: list[IdleEvent] = []
    with contextlib.ExitStack() as stack:
        for history, failure in zip(histories, failures, strict=True):
            hook = functools.partial(_record_until_failure, history, failure)
            stack.enter_context(observe_idle(hook))
        observers = _IdleObservers(exec_id)
        stack.enter_context(observe_idle(late.append))
        for tick in range(1, ticks + 1):
            observers(float(tick), float(tick))

    assert not late, "an armed run must ignore registrations made after launch"
    for history, failure in zip(histories, failures, strict=True):
        _check_prefix(history, min(ticks, failure or ticks), exec_id)


def _check_prefix(history: list[IdleEvent], end: int, exec_id: ExecId | None) -> None:
    """Check exact delivery order and stable ownership through retirement."""
    scope = "pipeline" if exec_id is None else "command"
    assert [event.elapsed_total for event in history] == list(range(1, end + 1)), (
        f"expected the first {end} ticks in order"
    )
    assert all(e.scope == scope and e.exec_id == exec_id for e in history), (
        "scope and correlation must remain stable throughout the run"
    )


class _PrivateCustomerError(Exception):
    """Stand in for a caller-defined error outside the category list."""


class _PrivateCustomerRuntimeError(RuntimeError):
    """Exercise classification through a standard base class."""


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (_PrivateCustomerError, "Exception"),
        (_PrivateCustomerRuntimeError, "RuntimeError"),
    ],
)
def test_warning_hides_custom_exception_names(
    error: type[Exception], category: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Bound the structured field even when a caller names its own exception."""
    failure = error("private payload")
    with observe_idle(mock.Mock(side_effect=failure)):
        _IdleObservers(None)(1.0, 1.0)
    (record,) = caplog.records
    assert vars(record)["cuprum_error_type"] == category, "use the public category"
    assert record.exc_info is None, "the exception must not reach logging handlers"
    assert all(value is not failure for value in vars(record).values()), (
        "handlers must never receive the original exception"
    )
    for output in (caplog.text, repr(vars(record))):
        assert error.__name__ not in output, "custom error names must stay private"
        assert "private payload" not in output, "omit the exception message"


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_idle_observer_preserves_process_control(
    signal: type[BaseException], caplog: pytest.LogCaptureFixture
) -> None:
    """An interrupt or exit must reach the parent without a retirement warning."""
    interruption = signal()
    with (
        observe_idle(mock.Mock(side_effect=interruption)),
        pytest.raises(signal) as seen,
    ):
        _IdleObservers(None)(1.0, 1.0)
    assert seen.value is interruption, "the original control signal must escape"
    assert "idle_observer_disabled" not in caplog.messages, "do not log an interrupt"


def test_explicit_detach_affects_only_future_snapshots() -> None:
    """A running watchdog keeps its snapshot across explicit detachment."""
    events: list[IdleEvent] = []
    registration = observe_idle(events.append)
    try:
        active = _IdleObservers(None)
        active(1.0, 1.0)
    finally:
        registration.detach()
    registration.detach()
    active(2.0, 2.0)
    _IdleObservers(None)(3.0, 3.0)
    assert [event.elapsed_total for event in events] == [1.0, 2.0], (
        "only the already armed watchdog should retain the observer"
    )
