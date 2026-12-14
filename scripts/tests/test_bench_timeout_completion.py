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

import typing as typ

import pytest

from scripts import bench_timeout_completion as bench

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _Recorder(bench._PhaseRecorder):
    """A recorder whose stamps a test sets directly."""

    def __init__(self, stamps: cabc.Sequence[tuple[str, float]]) -> None:
        """Start with the stamps the test wants to model."""
        super().__init__()
        self.stamps.extend(stamps)


def test_record_reports_each_phase_delta() -> None:
    """Each delta is the gap between the stamps that boundary names."""
    recorder = _Recorder([
        ("start", 100.0),
        ("timeout", 101.0),
        ("exit", 101.5),
        ("settled", 101.6),
    ])

    record = bench._record(
        recorder,
        started_wall=99.0,
        finished_wall=102.0,
        outcome="x",
    )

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

    record = bench._record(recorder, started_wall=9.0, finished_wall=10.5, outcome="ok")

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
