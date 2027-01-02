"""Observable contracts of the bounded presentation measurement workload."""

from __future__ import annotations

import threading
import tracemalloc
from unittest import mock

import pytest

from benchmarks.delivery_adapters import _adapter_trial
from benchmarks.delivery_bench import _parser, main
from benchmarks.delivery_workloads import (
    _command_trial,
    _MeasuredSink,
    _percentiles,
    _queue_trial,
    _QueueCase,
    _stop_worker,
    _worker,
    _worker_memory,
)


@pytest.mark.parametrize("phase", ["write", "flush"])
def test_blocked_burst_accounts_for_every_source_byte(phase: str) -> None:
    """The controlled active item cannot consume queued source-byte capacity."""
    outcome = _queue_trial(_QueueCase(16, 8, 4, 0.0, phase))
    assert outcome["queued_peak_source_bytes"] == 16, (
        "two chunks should fit behind the active operation"
    )
    assert outcome["active_payload_bytes"] == 8, "one chunk should remain active"
    assert outcome["rejected_source_bytes"] == 16, "two excess chunks should be refused"
    assert outcome["unconfirmed_source_bytes"] == 24, (
        "settlement should report active and queued bytes"
    )


@pytest.mark.parametrize("mode", ["capture-only", "inline", "bounded"])
def test_command_measurement_preserves_independent_capture(mode: str) -> None:
    """Public run_sync measurements verify capture as well as sink side effects."""
    outcome = _command_trial(mode, 128, 128)
    assert outcome["captured_bytes"] == 128, (
        "capture must include the complete command output"
    )
    assert outcome["delivered_bytes"] == (0 if mode == "capture-only" else 128), (
        "only echo-enabled modes should present output"
    )
    elapsed = outcome["full_run_sync_seconds"]
    assert isinstance(elapsed, float), "the timer should return floating-point seconds"
    assert elapsed > 0, "the synchronous trial must consume time"


@pytest.mark.parametrize(
    "dimension", ["--trials", "--capacities", "--chunk-bytes", "--workers"]
)
def test_benchmark_rejects_empty_workloads(dimension: str) -> None:
    """An empty sweep cannot be published as measurement evidence."""
    with pytest.raises(SystemExit):
        _parser().parse_args([dimension, "0"])


def test_percentiles_use_observed_nearest_rank() -> None:
    """The 95th percentile of twenty ordered observations is the nineteenth."""
    assert _percentiles([float(value) for value in range(1, 21)])[
        "p95"
    ] == pytest.approx(19.0), "nearest rank must select the nineteenth sample"


def test_oversized_priming_chunk_is_a_configuration_error() -> None:
    """Reject impossible trials before waiting for a blocked call."""
    with pytest.raises(ValueError, match="initial chunk"):
        _queue_trial(_QueueCase(1, 2, 1, 0.0, "write"))


def test_watchdog_outlasts_requested_settlement() -> None:
    """A long settlement trial must not measure the watchdog instead."""
    grace = 15.0
    sink = _MeasuredSink("write", grace_s=grace)
    with (
        mock.patch.object(sink.release, "wait", return_value=False) as wait,
        pytest.raises(TimeoutError, match="exceeded its watchdog"),
    ):
        sink.write("blocked")
    assert wait.call_args.args[0] > grace, "watchdog must allow the full grace"
    assert sink.expired.is_set(), "the expired trial must be invalidated"
    assert not sink.snapshot(), "a timed-out write cannot count as delivered"


def test_failed_memory_probe_restores_tracing() -> None:
    """A missing Linux status file must leave the caller's tracing state intact."""
    was_tracing = tracemalloc.is_tracing()
    with (
        mock.patch(
            "benchmarks.delivery_workloads._memory_bytes", side_effect=FileNotFoundError
        ),
        pytest.raises(FileNotFoundError),
    ):
        _worker_memory(1)
    assert tracemalloc.is_tracing() == was_tracing, "tracing ownership changed"


@pytest.mark.parametrize("arguments", [["--capacities", "1"], ["--graces", "1e300"]])
def test_invalid_sweep_fails_before_measurement(arguments: list[str]) -> None:
    """Invalid combinations must fail before collecting any worker samples."""
    with mock.patch("benchmarks.delivery_bench._worker_memory") as measure:
        with pytest.raises(ValueError, match=r"queue capacity|settlement allowances"):
            main(arguments)
        measure.assert_not_called()


def test_missing_backend_fails_before_measurement() -> None:
    """Preserve the forced Rust backend error without starting any trials."""
    with (
        mock.patch(
            "benchmarks.delivery_bench.get_stream_backend",
            side_effect=ImportError("missing extension"),
        ),
        mock.patch("benchmarks.delivery_bench._worker_memory") as measure,
        pytest.raises(ImportError, match="missing extension"),
    ):
        main([])
    measure.assert_not_called()


@pytest.mark.parametrize("chunks", [1, 32, 1024])
def test_adapter_retention_stays_bounded_for_unterminated_lines(chunks: int) -> None:
    """Longer child lines must not retain more than the configured prefix."""
    result = _adapter_trial(64, 128, chunks)
    assert result["partial_line_retained_bytes"] == 64, "prefix must fill its bound"
    assert result["finished_line_bytes"] <= 64, "marker and ending must share the bound"
    assert result["line_dropped_source_bytes"] > 0, "oversized source must report loss"
    assert result["escaped_title_characters"] == 3 * 64, (
        "escaping has threefold expansion"
    )


def test_benchmark_admission_preserves_start_failure() -> None:
    """Fail before publishing a worker whose cleanup assumes a real thread."""
    from cuprum._delivery_admission import _WorkerPool

    failure = BlockingIOError()
    start = mock.Mock(wraps=threading.Thread.start, side_effect=failure)
    pool = _WorkerPool(1, start_thread=start)
    with pytest.raises(BlockingIOError) as caught:
        _worker(_MeasuredSink("write"), 1, pool)
    assert caught.value is failure, "preserve the original thread startup error"
    assert pool.sample() == (0, 0, 0), "failed startup must clear pending usage"
    start.side_effect = None
    sink = _MeasuredSink("write")
    replacement = _worker(sink, 1, pool)
    try:
        assert replacement.require_thread().is_alive(), "the permit must be reusable"
        assert pool.sample() == (1, 0, 0), "charge the replacement exactly once"
    finally:
        _stop_worker(replacement, sink)
    assert pool.sample() == (0, 0, 0), "the replacement must exit after cleanup"


def test_measurement_snapshot_excludes_late_writes() -> None:
    """A late callback must not change a published benchmark row."""
    sink = _MeasuredSink()
    sink.write("a")
    snapshot = sink.snapshot()
    sink.write("bc")
    assert snapshot == [1], "the original row must retain only its first chunk"
    assert sink.snapshot() == [1, 2], "the next sample must observe both chunks"
