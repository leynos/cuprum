"""Admission and payload conservation across independent presentation workers."""

from __future__ import annotations

import contextlib
import io
import threading
import typing as typ
from unittest import mock

import pytest

from cuprum._bounded_delivery import (
    _DeliveryPayload,
    _DeliveryResources,
    _DeliveryWorker,
)
from cuprum._delivery_admission import _DELIVERY_POOL, _WorkerPool
from cuprum.adapters.echo_metrics import EchoMetricsHook
from cuprum.echo_events import EchoErrorCategory, EchoEvent, EchoStream
from cuprum.echo_observation import observe_echo
from cuprum.sh import ExecutionContext, RunOutputOptions
from cuprum.sinks import GitHubActionsSink
from cuprum.unittests._pump_metrics_test_helpers import RecordingCollector
from cuprum.unittests._sink_test_support import BlockedSink
from tests.helpers.catalogue import python_builder

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def test_abandonment_retains_capacity_until_actual_exit() -> None:
    """A closed public run still consumes its slot while a write is blocked."""
    pool = _WorkerPool(1)
    sink = BlockedSink()
    routes = {EchoStream.STDOUT: sink}
    worker = _DeliveryWorker(routes, 1, resources=_DeliveryResources(pool))
    worker.start()
    try:
        worker.admit_and_enqueue(
            EchoStream.STDOUT, _DeliveryPayload("a", 1), flush=True
        )
        assert sink.started.wait(2), "the worker must enter write before abandonment"
        worker.close(0)
        for _ in range(10):
            with pytest.raises(RuntimeError, match="capacity"):
                _DeliveryWorker(routes, 1, resources=_DeliveryResources(pool)).start()
    finally:
        sink.release.set()
        worker.close()
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), "the worker must exit after release"
    replacement = _DeliveryWorker(routes, 1, resources=_DeliveryResources(pool))
    replacement.start()
    replacement.close()


def test_factory_rolls_back_constructor_failure_before_retry() -> None:
    """The configured pool must release a failed reservation without starting."""
    from cuprum._delivery_factory import _configure_delivery
    from cuprum._sink_lifecycle import _SinkBracket

    def refuse_construction(_target: cabc.Callable[[], None]) -> threading.Thread:
        """Fail after reservation and before the thread can start."""
        raise BlockingIOError

    pool = _WorkerPool(1, thread_factory=refuse_construction)
    worker = _configure_delivery(
        RunOutputOptions(echo_stdout=True),
        (io.StringIO(), io.StringIO()),
        bracket=_SinkBracket(None),
        resources=_DeliveryResources(pool),
    )
    assert worker is not None, "echo should create a lazy owner"
    for _ in range(2):
        with pytest.raises(BlockingIOError):
            worker.start()
        assert pool.sample() == (0, 0, 0), "failed construction must restore credit"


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
        _DeliveryWorker({}, 1, resources=_DeliveryResources(pool)).start()
    worker = _DeliveryWorker({}, 1, resources=_DeliveryResources(pool))
    worker.start()
    try:
        with pytest.raises(RuntimeError, match="capacity"):
            _DeliveryWorker({}, 1, resources=_DeliveryResources(pool)).start()
    finally:
        worker.close()


def test_refusal_preserves_room_and_generated_work_is_finite() -> None:
    """Large decoded views and zero-source writes cannot evade admission."""
    sink = BlockedSink()
    stream = EchoStream.STDOUT
    worker = _DeliveryWorker({stream: sink}, 2)
    worker.start()
    try:
        worker.admit_and_enqueue(stream, _DeliveryPayload("a", 1), flush=True)
        assert sink.started.wait(2), "the worker must enter write before the burst"
        assert (
            worker.admit_and_enqueue(
                stream, _DeliveryPayload("x" * 4096, 1), flush=True
            ).lost_bytes
            == 1
        ), "the oversized view must be refused"
        assert worker.queued_bytes == 0, "refusal must preserve source credit"
        for _ in range(50):
            worker.admit_and_enqueue(stream, _DeliveryPayload("b", 0), flush=True)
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


@contextlib.contextmanager
def _occupied_pool(
    pool: _WorkerPool, sink: BlockedSink
) -> cabc.Iterator[_DeliveryWorker]:
    """Retire only successfully admitted workers, including on partial setup."""
    resources = _DeliveryResources(pool)
    workers: list[_DeliveryWorker] = []
    try:
        for _ in range(16):
            owner = _DeliveryWorker({EchoStream.STDOUT: sink}, 1, resources=resources)
            owner.start()
            workers.append(owner)
        yield workers[0]
    finally:
        sink.release.set()
        for worker in workers:
            worker.close()
            worker.require_thread().join(2)
        assert all(not worker.require_thread().is_alive() for worker in workers), (
            "every occupied slot must retire"
        )


def test_isolated_pool_reports_abandonment_and_refuses_seventeenth_owner() -> None:
    """A refused owner must leave queue state and occupancy unchanged."""
    pool = _WorkerPool(16)
    resources = _DeliveryResources(pool)
    sink = BlockedSink(wait_timeout_s=30)
    stream = EchoStream.STDOUT
    with _occupied_pool(pool, sink) as first:
        first.admit_and_enqueue(stream, _DeliveryPayload("a", 1), flush=True)
        assert sink.started.wait(2), "the first slot must survive public abandonment"
        first.admit_and_enqueue(stream, _DeliveryPayload("b", 1), flush=True)
        full = first.admit_and_enqueue(stream, _DeliveryPayload("c", 1), flush=True)
        assert full.category is EchoErrorCategory.DROPPED, "report FIFO refusal"
        assert full.lost_bytes == 1, "account for refused source bytes"
        collector = RecordingCollector()
        hook = EchoMetricsHook(collector, delivery_sampler=pool.sample)
        hook.sample_delivery()
        assert collector.gauges[-1] == ("cuprum_delivery_queued_bytes", 1, {}), (
            "the active item must be excluded from queued bytes"
        )
        first.close(0)
        hook.sample_delivery()
        assert collector.gauges[-3:] == [
            ("cuprum_delivery_workers", 16, {"state": "reserved"}),
            ("cuprum_delivery_workers", 1, {"state": "stranded"}),
            ("cuprum_delivery_queued_bytes", 0, {}),
        ], "abandonment must discard queued bytes while retaining the worker"
        with pytest.raises(RuntimeError, match="capacity"):
            _DeliveryWorker({stream: sink}, 1, resources=resources).start()
        lazy = _DeliveryWorker({stream: sink}, 1, resources=resources)
        refused = lazy.admit_and_enqueue(stream, _DeliveryPayload("b", 1), flush=True)
        assert refused.category is EchoErrorCategory.CAPACITY_EXHAUSTED, (
            "report pool refusal"
        )
        assert refused.lost_bytes == 1, (
            "lazy refusal must account for the original byte"
        )
        assert lazy.queued_bytes == 0, "a refused worker cannot retain data"
    hook.sample_delivery()
    assert all(value == 0 for _, value, _ in collector.gauges[-3:]), (
        "the isolated pool must report zero after its owners exit"
    )


def test_shared_pool_refuses_seventeenth_run_without_losing_capture() -> None:
    """Verify public setup refusal and capture under production saturation."""
    with _occupied_pool(_DELIVERY_POOL, BlockedSink()):
        events: list[EchoEvent] = []
        with observe_echo(events.append), pytest.raises(RuntimeError, match="capacity"):
            python_builder()("-c", "pass").run_sync(
                output=RunOutputOptions(
                    sink=GitHubActionsSink(io.StringIO(), force=True), group=True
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
            worker.admit_and_enqueue(stream, _DeliveryPayload("a", 1), flush=True)
            assert entered.wait(2), "the method descriptor must be active"
        finally:
            worker.close(0)
            release.set()
            worker.require_thread().join(2)
        assert not worker.require_thread().is_alive(), "the abandoned worker must exit"
        callback.assert_not_called()


def test_status_reads_leave_admission_and_delivery_unchanged() -> None:
    """Inspect an idle owner, a blocked FIFO and a frozen loss report twice."""
    pool = _WorkerPool(1)
    stream = EchoStream.STDOUT
    sink = BlockedSink()
    worker = _DeliveryWorker({stream: sink}, 1, resources=_DeliveryResources(pool))
    for _ in range(2):
        assert worker.queued_bytes == 0, "idle reads must leave the queue empty"
        assert not worker.failures, "no failure before admission"
        assert not worker.undelivered_bytes, "no initial loss"
        assert not worker.has_worker, "status reads must not start a worker"
        assert pool.sample() == (0, 0, 0), "no admission"
    worker.start()
    try:
        worker.admit_and_enqueue(stream, _DeliveryPayload("a", 1), flush=True)
        assert sink.started.wait(2), "hold the active item outside the queue"
        worker.admit_and_enqueue(stream, _DeliveryPayload("b", 1), flush=True)
        owner = worker.require_thread()
        for _ in range(2):
            assert worker.queued_bytes == 1, "inspection must not dequeue the item"
            assert pool.sample() == (1, 0, 1), "occupancy must stay charged"
            assert worker.require_thread() is owner, "never replace the admitted owner"
        result = worker.close(0)
        for _ in range(2):
            assert worker.undelivered_bytes == result.undelivered_bytes, "stable loss"
            assert worker.failures == result.failures, "stable failures"
            assert pool.sample() == (1, 1, 0), "inspection cannot reap a live owner"
        assert worker.take_close_result() is result, "reads must not consume the report"
    finally:
        sink.release.set()
        worker.close()
        worker.require_thread().join(2)
    assert sink.getvalue() == "a", "only the already entered operation can complete"


def test_idle_close_does_not_report_loss(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hold an empty worker before drain completion to expose false abandonment."""
    from cuprum._delivery_writer import _DeliveryWriter

    entered, release = threading.Event(), threading.Event()

    class IdleWriter(_DeliveryWriter):
        """Delay the first queue inspection until after zero-grace settlement."""

        def run(self) -> None:
            """Hold the idle writer without blocking the queue condition."""
            entered.set()
            release.wait(5)
            super().run()

    pool = _WorkerPool(1)
    worker = _DeliveryWorker(
        {}, 1, resources=_DeliveryResources(pool, writer=IdleWriter)
    )
    worker.start()
    try:
        assert entered.wait(2), "the idle writer must be live during close"
        result = worker.close(0)
        assert not result.undelivered_bytes, "an empty queue loses no payload"
        assert pool.sample() == (1, 0, 0), "idle retirement is not abandonment"
    finally:
        release.set()
        worker.close(0)
        worker.require_thread().join(2)
    assert not worker.require_thread().is_alive(), "check warnings after retirement"
    assert "presentation_delivery_failed" not in caplog.messages, "no loss to report"


def test_unowned_queries_never_start_or_adopt() -> None:
    """Failed ownership queries leave reservations and scheduling untouched."""
    pool = _WorkerPool(1)
    worker = _DeliveryWorker({}, 1, resources=_DeliveryResources(pool))
    for _ in range(2):
        with pytest.raises(RuntimeError, match="has not started"):
            worker.require_thread()
        with pytest.raises(RuntimeError, match="no settlement owner"):
            worker.require_settlement()
        assert not worker.has_worker, "a query must not admit a worker"
        assert pool.sample() == (0, 0, 0), "failed reads must not reserve a slot"
