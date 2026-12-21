"""Admission and payload conservation across independent presentation workers."""

from __future__ import annotations

import io
import threading
from unittest import mock

import pytest

from cuprum._bounded_delivery import _DeliveryPayload, _DeliveryWorker
from cuprum._delivery_admission import _WorkerPool
from cuprum.adapters.echo_metrics import EchoMetricsHook
from cuprum.echo_events import EchoErrorCategory, EchoEvent, EchoStream
from cuprum.echo_observation import observe_echo
from cuprum.sh import ExecutionContext, RunOutputOptions
from cuprum.sinks import GitHubActionsSink
from cuprum.unittests._rust_pump_test_helpers import RecordingCollector
from cuprum.unittests._sink_test_support import BlockedSink
from tests.helpers.catalogue import python_builder


def test_abandonment_retains_capacity_until_actual_exit() -> None:
    """A closed public run still consumes its slot while a write is blocked."""
    pool = _WorkerPool(1)
    sink = BlockedSink()
    routes = {EchoStream.STDOUT: sink}
    worker = _DeliveryWorker(routes, 1, pool=pool)
    try:
        worker.enqueue(EchoStream.STDOUT, _DeliveryPayload("a", 1), flush=True)
        assert sink.started.wait(2), "the worker must enter write before abandonment"
        worker.close(0)
        for _ in range(10):
            with pytest.raises(RuntimeError, match="capacity"):
                _DeliveryWorker(routes, 1, pool=pool)
    finally:
        sink.release.set()
        worker.close()
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), "the worker must exit after release"
    replacement = _DeliveryWorker(routes, 1, pool=pool)
    replacement.close()


def test_start_failure_restores_exactly_one_permit() -> None:
    """A failed start must leave the complete original capacity available."""
    attempts = iter((False, True))

    def fail_once(thread: threading.Thread) -> None:
        """Refuse the initial start before the target can run."""
        if not next(attempts):
            raise BlockingIOError
        thread.start()

    pool = _WorkerPool(1, start_thread=fail_once)
    with pytest.raises(BlockingIOError):
        _DeliveryWorker({}, 1, pool=pool)
    worker = _DeliveryWorker({}, 1, pool=pool)
    try:
        with pytest.raises(RuntimeError, match="capacity"):
            _DeliveryWorker({}, 1, pool=pool)
    finally:
        worker.close()


def test_refusal_preserves_room_and_generated_work_is_finite() -> None:
    """Large decoded views and zero-source writes cannot evade admission."""
    sink = BlockedSink()
    stream = EchoStream.STDOUT
    worker = _DeliveryWorker({stream: sink}, 2)
    try:
        worker.enqueue(stream, _DeliveryPayload("a", 1), flush=True)
        assert sink.started.wait(2), "the worker must enter write before the burst"
        assert (
            worker.enqueue(stream, _DeliveryPayload("x" * 4096, 1), flush=True) == 1
        ), "the oversized view must be refused"
        assert worker.queued_bytes == 0, "refusal must preserve source credit"
        for _ in range(50):
            worker.enqueue(stream, _DeliveryPayload("b", 0), flush=True)
        assert worker.queued_bytes == 0, "generated tails consume no source credit"
    finally:
        sink.release.set()
        worker.close(2)
    assert sink.getvalue() == "abb", "only two generated items should fit"


def test_pending_start_is_charged_before_thread_creation() -> None:
    """A competing admission cannot reap a thread still inside start."""
    attempts: list[str] = []

    def competing_start(thread: threading.Thread) -> None:
        """Attempt admission while the first start still owns its permit."""
        attempts.append(thread.name)
        if len(attempts) == 1:
            with pytest.raises(RuntimeError, match="capacity"):
                pool.start(lambda: None)
        thread.start()

    pool = _WorkerPool(1, start_thread=competing_start)
    thread = pool.start(lambda: None)
    thread.join(2)
    assert not thread.is_alive(), "the target must exit"
    assert attempts == [thread.name], (
        "rejected starts must not construct another thread"
    )


def test_shared_pool_refuses_seventeenth_run_without_losing_capture() -> None:
    """Hold the production permits through abandonment and exercise lazy refusal."""
    sink = BlockedSink(wait_timeout_s=30)
    workers: list[_DeliveryWorker] = []
    stream = EchoStream.STDOUT
    try:
        workers.extend(_DeliveryWorker({stream: sink}, 1) for _ in range(16))
        workers[0].enqueue(stream, _DeliveryPayload("a", 1), flush=True)
        assert sink.started.wait(2), "the first slot must survive public abandonment"
        workers[0].enqueue(stream, _DeliveryPayload("b", 1), flush=True)
        collector = RecordingCollector()
        hook = EchoMetricsHook(collector)
        hook.sample_delivery()
        assert collector.gauges[-1] == ("cuprum_delivery_queued_bytes", 1, {}), (
            "the active item must be excluded from queued bytes"
        )
        workers[0].close(0)
        hook.sample_delivery()
        assert collector.gauges[-3:] == [
            ("cuprum_delivery_workers", 16, {"state": "reserved"}),
            ("cuprum_delivery_workers", 1, {"state": "stranded"}),
            ("cuprum_delivery_queued_bytes", 0, {}),
        ], "abandonment must discard queued bytes while retaining the worker"
        with pytest.raises(RuntimeError, match="capacity"):
            _DeliveryWorker({stream: sink}, 1)
        lazy = _DeliveryWorker({stream: sink}, 1, startup=lambda: True)
        refused = lazy.enqueue(stream, _DeliveryPayload("b", 1), flush=True)
        assert refused == 1, "lazy refusal must account for the original byte"
        assert lazy.queued_bytes == 0, "a refused worker cannot retain data"
        events: list[EchoEvent] = []
        with observe_echo(events.append), pytest.raises(RuntimeError, match="capacity"):
            python_builder()("-c", "pass").run_sync(
                output=RunOutputOptions(
                    sink=GitHubActionsSink(io.StringIO()), group=True
                )
            )
        assert [event.error_category for event in events] == [
            EchoErrorCategory.CAPACITY_EXHAUSTED
        ], "framed setup refusal must emit one categorical event"
        mirror = io.StringIO()
        result = python_builder()("-c", "print('retained')").run_sync(
            output=RunOutputOptions(echo_stdout=True),
            context=ExecutionContext(stdout_sink=mirror),
        )
        assert result.stdout == "retained\n", "exhaustion must preserve capture"
        assert not mirror.getvalue(), "exhaustion must never write inline"
        assert any(
            item.error_category is EchoErrorCategory.CAPACITY_EXHAUSTED
            for item in result.relay_fallbacks
        ), "report unavailable workers separately from queue saturation"
    finally:
        sink.release.set()
        for worker in workers:
            worker.close()
            worker.require_thread().join(2)


@pytest.mark.parametrize("operation", ["write", "flush"])
def test_abandonment_during_method_lookup_prevents_call(operation: str) -> None:
    """Pause between payload resolution and entry into each bound method."""
    entered = threading.Event()
    release = threading.Event()
    sink = BlockedSink()
    sink.release.set()
    callback = mock.Mock()

    def resolve() -> mock.Mock:
        """Model a destination with a blocking method descriptor."""
        entered.set()
        if not release.wait(5):
            raise TimeoutError
        return callback

    stream = EchoStream.STDOUT
    descriptor = mock.PropertyMock(side_effect=resolve)
    with mock.patch.object(type(sink), operation, descriptor):
        worker = _DeliveryWorker({stream: sink}, 1)
        try:
            worker.enqueue(stream, _DeliveryPayload("a", 1), flush=True)
            assert entered.wait(2), "the method descriptor must be active"
        finally:
            worker.close(0)
            release.set()
            worker.require_thread().join(2)
        assert not worker.require_thread().is_alive(), "the abandoned worker must exit"
        callback.assert_not_called()
