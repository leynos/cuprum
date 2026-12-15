"""Unit tests for the phase arithmetic in `scripts.bench_timeout_completion`.

The tool spawns real children and its timing depends on load, so the tests here
do not run it end to end. What they cover is the part that has a right answer
regardless of how fast the machine is: given a set of phase timestamps, the
deltas the record reports, and how the summary treats the fields a given run
did not reach.

A record for a run that never timed out has no `timeout` stamp, and the whole
point of the tool is that such a run and a timed-out one are described without
inventing numbers for the phases either missed. That is what the sparse case
below pins.
"""

from __future__ import annotations

import json
import typing as typ

import pytest

from scripts import bench_timeout_completion as bench

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib


class _Recorder(bench._PhaseRecorder):
    """A recorder whose stamps a test sets directly."""

    def __init__(self, stamps: cabc.Sequence[tuple[str, float]]) -> None:
        """Start with the stamps the test wants to model."""
        super().__init__()
        self.stamps.extend(stamps)


def _span(
    started_wall: float,
    finished_wall: float,
    *,
    outcome: str = "ok",
    ready: bool = True,
) -> bench._RunSpan:
    """Build the whole-call span a record is measured against."""
    return bench._RunSpan(
        started_wall=started_wall,
        finished_wall=finished_wall,
        outcome=outcome,
        ready=ready,
    )


def test_record_reports_each_phase_delta() -> None:
    """Each delta is the gap between the stamps that boundary names."""
    recorder = _Recorder([
        ("start", 100.0),
        ("timeout", 101.0),
        ("exit", 101.5),
        ("settled", 101.6),
    ])

    record = bench._record(recorder, _span(99.0, 102.0, outcome="x"))

    assert record["budget_to_timeout_s"] == pytest.approx(1.0), (
        "the budget must be measured from the start event to the timeout event"
    )
    assert record["timeout_to_exit_s"] == pytest.approx(0.5), (
        "the exit gap must be the timeout event to the exit event"
    )
    assert record["exit_to_settled_s"] == pytest.approx(0.1), (
        "the settle gap must be the exit event to the settled event"
    )
    assert record["settled_to_return_s"] == pytest.approx(0.4), (
        "the return gap must be the settled event to the whole-call end"
    )


def test_record_leaves_unreached_phases_as_none() -> None:
    """A run that never timed out reports no timeout delta rather than a zero."""
    recorder = _Recorder([("start", 10.0), ("exit", 10.2), ("settled", 10.3)])

    record = bench._record(recorder, _span(9.0, 10.5))

    assert record["budget_to_timeout_s"] is None, (
        "a run with no timeout event must report no budget delta"
    )
    assert record["timeout_to_exit_s"] is None, (
        "a run with no timeout event must report no timeout-to-exit delta"
    )
    assert record["exit_to_settled_s"] == pytest.approx(0.1), (
        "the phases that did occur must still be reported"
    )


def test_summary_counts_only_records_that_reached_a_field() -> None:
    """The summary's `n` is the field's own coverage, not the record count."""
    records = [
        {"whole_call_s": 1.0, "budget_to_timeout_s": 0.9},
        {"whole_call_s": 1.2, "budget_to_timeout_s": None},
    ]

    summary = bench._summarize(records)

    assert summary["count"] == 2, "both records must be counted in the report"
    whole = typ.cast("dict[str, float]", summary["whole_call_s"])
    budget = typ.cast("dict[str, float]", summary["budget_to_timeout_s"])
    assert whole["n"] == 2, "every record reached the whole-call field"
    assert budget["n"] == 1, (
        "only the record that timed out must contribute to the budget summary"
    )
    assert budget["mean"] == pytest.approx(0.9), (
        "the budget mean must exclude the record that never reached the phase"
    )


def test_summary_reports_none_for_a_field_no_record_reached() -> None:
    """A field absent from every record is `None`, not a fabricated zero."""
    records = [{"whole_call_s": 1.0, "budget_to_timeout_s": None}]

    summary = bench._summarize(records)

    assert summary["budget_to_timeout_s"] is None, (
        "a field no record reached must be absent, not summarized as zero"
    )


def test_record_intervals_partition_the_whole_call_when_timed_out() -> None:
    """A timed-out run's split intervals, with the opening one, sum to the call."""
    recorder = _Recorder([
        ("start", 100.5),
        ("timeout", 101.5),
        ("exit", 101.6),
        ("settled", 101.7),
    ])

    record = bench._record(recorder, _span(100.0, 102.0, outcome="x", ready=True))

    total = bench.applicable_interval_total(record)
    assert total == pytest.approx(record["whole_call_s"]), (
        "the phase intervals, including the opening interval, must partition the "
        f"whole call; got {total!r} against {record['whole_call_s']!r}"
    )
    assert record["start_to_exit_s"] is None, (
        "a timed-out run uses the split deadline pair, not the execution interval"
    )


def test_record_intervals_partition_the_whole_call_when_not_timed_out() -> None:
    """A run that exits without a timeout still partitions the whole call.

    Without a ``timeout`` stamp both split intervals are ``None``; the record
    falls back to one ``start``-to-``exit`` interval so the execution time is
    not simply lost from the breakdown.
    """
    recorder = _Recorder([("start", 100.5), ("exit", 101.5), ("settled", 101.6)])

    record = bench._record(recorder, _span(100.0, 102.0))

    assert record["budget_to_timeout_s"] is None, (
        "a run with no timeout must not fabricate a deadline interval"
    )
    assert record["timeout_to_exit_s"] is None, (
        "a run with no timeout must not fabricate a timeout-to-exit interval"
    )
    assert record["start_to_exit_s"] == pytest.approx(1.0), (
        "a run with no timeout must report its execution interval instead"
    )
    total = bench.applicable_interval_total(record)
    assert total == pytest.approx(record["whole_call_s"]), (
        "the execution interval must complete the partition; got "
        f"{total!r} against {record['whole_call_s']!r}"
    )


def test_main_writes_a_json_report_with_one_record(tmp_path: pathlib.Path) -> None:
    """The CLI writes valid JSON for a run that exits without timing out.

    This exercises the executable boundary rather than the arithmetic: a
    regression that stopped ``main`` writing the requested file, or that
    dropped a settings or lifecycle field, would pass every other test here and
    fail this one. It runs the ``noop`` child, which exits at once, so no
    latency threshold is asserted and nothing waits on a deadline.
    """
    destination = tmp_path / "report.json"

    exit_code = bench.main([
        "--scenario",
        "noop",
        "--repetitions",
        "1",
        "--timeout",
        "5.0",
        "--output",
        str(destination),
    ])

    assert exit_code == 0, "the tool reports measurements and always exits 0"
    report = json.loads(destination.read_text(encoding="utf-8"))
    assert report["settings"]["timeout_s"] == pytest.approx(5.0), (
        "the report must echo the requested timeout"
    )
    assert report["settings"]["repetitions"] == 1, (
        "the report must echo the requested repetition count"
    )
    records = report["scenarios"]["noop"]["records"]
    assert len(records) == 1, f"one repetition must yield one record, got {records!r}"
    record = records[0]
    for field in ("outcome", "ready", "whole_call_s", "call_to_start_s", "phases"):
        assert field in record, f"the record must carry {field!r}: {record!r}"
    assert record["outcome"] == "ok", (
        f"a noop child must complete without timing out, got {record['outcome']!r}"
    )
