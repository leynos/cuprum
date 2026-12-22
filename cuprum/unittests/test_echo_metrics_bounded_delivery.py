"""Metrics coverage for bounded-delivery echo events.

Feed categorical delivery events into EchoMetricsHook and check the labels
and byte counts recorded by the metrics collector. Replace the worker pool
to verify that new hooks sample the current occupancy source.
"""

from __future__ import annotations

from unittest import mock

import pytest

from cuprum import _delivery_admission
from cuprum.adapters.echo_metrics import (
    ECHO_DELIVERY_BYTES_TOTAL,
    ECHO_DELIVERY_EVENTS_TOTAL,
    EchoMetricsHook,
)
from cuprum.echo_events import EchoErrorCategory, EchoEvent, EchoStream
from cuprum.unittests._pump_metrics_test_helpers import RecordingCollector


@pytest.mark.parametrize(
    ("category", "byte_count"),
    [
        (EchoErrorCategory.DROPPED, 7),
        (EchoErrorCategory.CAPACITY_EXHAUSTED, 5),
        (EchoErrorCategory.DELIVERY_ERROR, None),
        (EchoErrorCategory.UNDELIVERED, 11),
    ],
    ids=["queue-drop", "capacity", "sink-error", "shutdown-loss"],
)
def test_delivery_events_and_bytes_use_bounded_metric_labels(
    category: EchoErrorCategory,
    byte_count: int | None,
) -> None:
    """Every delivery outcome is counted without payload or sink labels."""
    collector = RecordingCollector()
    hook = EchoMetricsHook(collector)
    event = EchoEvent(
        stream=EchoStream.STDERR,
        error_category=category,
        dropped_bytes=byte_count,
    )

    hook(event)

    event_name, event_count, event_labels = collector.counters[0]
    assert event_name == ECHO_DELIVERY_EVENTS_TOTAL
    assert event_count == pytest.approx(1.0)
    assert event_labels == {"stream": "stderr", "error_category": category.value}
    if byte_count is None:
        assert len(collector.counters) == 1
    else:
        byte_metric, byte_count_value, byte_labels = collector.counters[1]
        assert byte_metric == ECHO_DELIVERY_BYTES_TOTAL
        assert byte_count_value == pytest.approx(float(byte_count))
        assert byte_labels == {
            "stream": "stderr",
            "error_category": category.value,
        }


def test_default_sampler_binds_current_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replacing the pool before constructing a hook must change its samples."""
    pool = mock.create_autospec(_delivery_admission._WorkerPool, instance=True)
    pool.sample.return_value = (7, 3, 123)
    monkeypatch.setattr(_delivery_admission, "_DELIVERY_POOL", pool)
    collector = RecordingCollector()
    EchoMetricsHook(collector).sample_delivery()
    assert collector.gauge_values("cuprum_delivery_workers") == [7, 3], (
        "default occupancy must come from the pool selected at construction"
    )
    assert collector.gauge_values("cuprum_delivery_queued_bytes") == [123], (
        "queued bytes must come from the same pool"
    )
