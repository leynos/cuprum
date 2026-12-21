"""T4 rejects two stages exchanging their ``started_at`` values.

The start-readings clause is the only place the results' public start times are
compared, and it is easy to write it as a set comparison. That version accepts
the exchange reported by Codex on this PR: both stages still carry a fresh
reading, the multiset is unchanged, and every event is untouched, so no other
rule fires. The test drives a real two-stage pipeline and then swaps the
results' starts, which is the smallest change that a per-position comparison
catches and a sorted one cannot.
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


def _run(tmp_path: pathlib.Path) -> checks.CellRun:
    """Run the two-stage cell in a directory of the test's own.

    Returns
    -------
    checks.CellRun
        The completed run.
    """
    workdir = tmp_path / "cell"
    workdir.mkdir()
    try:
        return runner.run_cell(_PIPELINE, workdir, _CLOCK_MODULES)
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
