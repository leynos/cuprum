"""Admission and payload conservation across independent presentation workers."""

from __future__ import annotations

import threading
from unittest import mock

import pytest

from cuprum._bounded_delivery import _DeliveryPayload, _DeliveryWorker
from cuprum._delivery_admission import _WorkerPool
from cuprum.echo_events import EchoStream
from cuprum.unittests._sink_test_support import BlockedSink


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
        worker._thread.join(2)
    assert not worker._thread.is_alive(), "the worker must exit after release"
    replacement = _DeliveryWorker(routes, 1, pool=pool)
    replacement.close()


def test_start_failure_restores_exactly_one_permit() -> None:
    """A failed start must leave the complete original capacity available."""
    pool = _WorkerPool(1)

    with (
        mock.patch.object(threading.Thread, "start", side_effect=BlockingIOError),
        pytest.raises(BlockingIOError),
    ):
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
    pool = _WorkerPool(1)
    original_start = threading.Thread.start
    attempts: list[str] = []

    def competing_start(thread: threading.Thread) -> None:
        """Attempt admission while the first start still owns its permit."""
        attempts.append(thread.name)
        if len(attempts) == 1:
            with pytest.raises(RuntimeError, match="capacity"):
                pool.start(lambda: None)
        original_start(thread)

    with mock.patch.object(threading.Thread, "start", competing_start):
        thread = pool.start(lambda: None)
    thread.join(2)
    assert not thread.is_alive(), "the target must exit"
    assert attempts == [thread.name], (
        "rejected starts must not construct another thread"
    )
