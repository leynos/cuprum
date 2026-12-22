"""T4 rejects two stages exchanging their ``started_at`` values.

The start-readings clause is the only place the results' public start times are
compared, and it is easy to write it as a set comparison. That version accepts
the exchange reported by Codex on this PR: both stages still carry a fresh
reading, the multiset is unchanged, and every event is untouched, so no other
rule fires. The test drives a real two-stage pipeline and then swaps the
results' starts, which is the smallest change that a per-position comparison
catches and a sorted one cannot.

The last case is the same clause applied to ``SafeCmd.lines()``: its result now
reports the wall-clock reading taken at spawn, so T4 compares it against the
reading no event carries, and a result that reports the wrong start is
rejected by name.
"""

from __future__ import annotations

import dataclasses as dc
import sys
import typing as typ

import pytest

import cuprum._command_internals as command_internals
import cuprum._pipeline_observation as pipeline_observation
from tests.helpers.event_parity import checks, matrix, runner

if typ.TYPE_CHECKING:
    import pathlib

_CLOCK_MODULES = (command_internals, pipeline_observation)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="a Windows launcher stub reports a different pid, so the run differs",
)

_PIPELINE = matrix.Cell(
    subject=matrix.Subject.PIPELINE,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)

_LINES = matrix.Cell(
    subject=matrix.Subject.LINES,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)


def _run(tmp_path: pathlib.Path, cell: matrix.Cell = _PIPELINE) -> checks.CellRun:
    """Run *cell* in a directory of the test's own.

    Returns
    -------
    checks.CellRun
        The completed run.
    """
    workdir = tmp_path / "cell"
    workdir.mkdir()
    try:
        return runner.run_cell(cell, workdir, _CLOCK_MODULES)
    finally:
        runner.cleanup_workdir(workdir)


def test_an_unmodified_pipeline_run_is_clean(tmp_path: pathlib.Path) -> None:
    """The baseline is green, so the swap below is the only difference."""
    report = checks.check(_run(tmp_path))

    assert not report.violations, checks.render(_PIPELINE, report.violations)


def test_swapping_two_stages_start_readings_is_rejected(tmp_path: pathlib.Path) -> None:
    """Exchanging the stages' starts trips T4 and names ``started_at``."""
    run = _run(tmp_path)
    assert len(run.started_at) == 2, (
        f"a two-stage pipeline must publish two starts; got {run.started_at!r}"
    )
    swapped = dc.replace(run, started_at=run.started_at[::-1])

    report = checks.check(swapped)

    rejected_by = {violation.rule for violation in report.violations}
    assert checks.Rule.TIME in rejected_by, (
        "swapping the stages' start readings must trip the time rule; "
        f"rejected by {sorted(str(rule) for rule in rejected_by)}"
    )
    named = {violation.field for violation in report.violations}
    assert "started_at" in named, (
        f"the rejection must name started_at; named {sorted(named)}"
    )


def test_a_lines_run_reports_its_spawn_reading_and_t4_rejects_a_wrong_one(
    tmp_path: pathlib.Path,
) -> None:
    """A ``lines()`` result's start is the spawn reading, and T4 compares it.

    The baseline run must be clean, so the only difference in the second case
    is the tampered start. Replacing the result's start with the placeholder
    ``0.0`` then trips T4, which names ``started_at``, though the tampered
    start also leaves an emission reading unaccounted for and so trips T6 too.
    The T4 finding is what proves the time rule compares a ``lines()`` result's
    start rather than exempting it.
    """
    baseline = _run(tmp_path, _LINES)
    report = checks.check(baseline)

    assert not report.violations, checks.render(_LINES, report.violations)
    assert len(baseline.started_at) == 1, (
        "a single-command lines run must publish one start; got "
        f"{baseline.started_at!r}"
    )
    start = baseline.started_at[0]
    assert start > 0.0, (
        "a completed lines run must report its spawn wall-clock reading, not the "
        f"0.0 placeholder; got {start!r}"
    )
    assert start in baseline.clock_readings, (
        f"the published start must be a reading of the injected wall clock; "
        f"got {start!r} against {baseline.clock_readings!r}"
    )

    tampered = dc.replace(baseline, started_at=(0.0,))
    tampered_report = checks.check(tampered)

    rejected_by = {violation.rule for violation in tampered_report.violations}
    assert checks.Rule.TIME in rejected_by, (
        "a lines result whose start is the placeholder must trip the time rule; "
        f"rejected by {sorted(str(rule) for rule in rejected_by)}"
    )
    named = {violation.field for violation in tampered_report.violations}
    assert "started_at" in named, (
        f"the rejection must name started_at; named {sorted(named)}"
    )
