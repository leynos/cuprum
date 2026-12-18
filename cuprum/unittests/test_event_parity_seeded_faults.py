"""Seeded faults prove each specification rule can fail.

The matrix's passing cells only mean something if the checks would have failed
on a broken tree. Each row installs one deliberate defect at its production
seam, runs the base cell, and requires the exact rule set and primary field the
plan predicts. A fault that is accepted, is rejected without naming its primary
field, or is applied a number of times other than the predicted one is itself a
failure — so a fault that silently stopped biting cannot pass as evidence.

The three mode-coupled faults run over the async command and pipeline cells:
they must be rejected in exactly the cells they affect and accepted in the
rest, which is what makes them evidence for specific combinations rather than
for the matrix as a whole.
"""

from __future__ import annotations

import sys
import typing as typ

import pytest

import cuprum._command_internals as command_internals
import cuprum._pipeline_observation as pipeline_observation
from tests.helpers.event_parity import checks, faults, matrix, runner
from tests.helpers.event_parity.checks import Rule
from tests.helpers.event_parity.fault_rows import (
    ASYNC_MODE_CELLS,
    BASE,
    MODE_FAULTS,
    ORDERED,
    ROWS,
    SKIPPED_DRAINS,
    ModeFault,
    Row,
    SkippedDrain,
)

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

_CLOCK_MODULES = (command_internals, pipeline_observation)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the witness pid matches the event pid on Linux only",
)


def _run_under(name: str, cell: matrix.Cell) -> tuple[checks.Report, int]:
    """Run one cell under one fault and return the report and applications.

    The cell's directory is removed whether or not the run raised, so a fault
    that breaks the runner cannot leave evidence for the next row to find.

    Returns
    -------
    tuple[checks.Report, int]
        The specification's verdict and how many times the fault bit.
    """
    workdir = runner.fresh_workdir()
    try:
        with faults.installed(name) as counter:
            run = runner.run_cell(cell, workdir, _CLOCK_MODULES)
    finally:
        runner.cleanup_workdir(workdir)
    return checks.check(run), counter.applied


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row.fault)
def test_a_seeded_fault_is_rejected_by_its_predicted_rules(row: Row) -> None:
    """A fault trips exactly the predicted rules and names its primary field."""
    report, applied = _run_under(row.fault, row.cell)

    assert applied == row.applications, (
        f"{row.fault}: expected the fault to apply {row.applications} times, "
        f"but it applied {applied}; a fault that did not bite is not evidence"
    )
    assert report.violations, (
        f"{row.fault}: the specification accepted a deliberately broken tree"
    )
    rejected_by = {violation.rule for violation in report.violations}
    assert rejected_by == row.rules, (
        f"{row.fault}: expected rules {sorted(r.value for r in row.rules)}, "
        f"got {sorted(r.value for r in rejected_by)}"
    )
    named = {violation.field for violation in report.violations}
    assert row.field in named, (
        f"{row.fault}: the rejection must name {row.field!r}; it named {named!r}"
    )


def test_the_stamp_buffering_control_is_accepted() -> None:
    """Buffering the same events without swapping passes every rule.

    ``stamps_swapped`` delays events to exchange their readings; this control
    delays them identically and leaves the readings alone. It must be accepted,
    so the swap's rejection is attributable to the exchanged timestamps rather
    than to buffering having reordered the run.
    """
    report, applied = _run_under("stamps_buffered", BASE)

    assert applied == 2, (
        f"the buffer must apply once per pipeline stage; it applied {applied}"
    )
    assert not report.violations, (
        "buffering without exchanging readings must satisfy every rule; got "
        f"{[(v.rule.value, v.field) for v in report.violations]!r}"
    )


def test_callback_before_hook_is_rejected_by_order() -> None:
    """A callback that runs before the hook breaks the order rule alone."""
    report, applied = _run_under("callback_before_hook", ORDERED)

    assert applied == 8, (
        f"the fault must apply once per delivered line; it applied {applied} times"
    )
    assert {violation.rule for violation in report.violations} == {Rule.ORDER}, (
        "a reordered callback must be caught by the order rule and nothing else"
    )
    assert {violation.field for violation in report.violations} == {"order"}, (
        "the order rule must name the order it expected"
    )


def test_tags_every_phase_is_rejected_by_the_literal_rule() -> None:
    """Inverting ``capture`` on every phase is caught by the literal, not FIELD.

    This is the fault the ``start`` comparison cannot see: the emitter and
    ``emit`` are changed together, so only the literal tag expectation catches
    it. If this row were rejected by FIELD as well, the literal rule would be
    adding nothing. The base cell composes two stream emitters, so the fault
    applies exactly twice; a minimum would let a seam that stopped biting in one
    stream pass.
    """
    report, applied = _run_under("tags_every_phase", BASE)

    assert applied == 2, (
        "the base cell composes two stream emitters, so the tag fault must "
        f"apply exactly twice; it applied {applied}"
    )
    assert {violation.rule for violation in report.violations} == {Rule.LITERAL}, (
        "a tag inverted on every phase must be caught by the literal rule alone"
    )
    assert {violation.field for violation in report.violations} == {"tags"}, (
        "the literal rule must name the tags it expected"
    )


@pytest.mark.parametrize("predicted", SKIPPED_DRAINS, ids=lambda d: d.cell.cell_id)
def test_skipped_final_drain_is_rejected(predicted: SkippedDrain) -> None:
    """A no-op final drain loses the parked hook's records in one such cell.

    The awaitable hook parks past ``exit`` and yields 200 turns, so a run that
    does not wait for it loses every line record; this is why the drain cannot
    be checked with a hook that merely yields once. The whole scope the
    acceptance criterion names is covered -- every non-silent cell whose hook is
    ``awaitable`` or ``mixed``, 52 of them -- but as one parametrized item per
    cell rather than a single loop, so each run stays inside the plan's
    ten-second item budget and a failure names the cell directly. The
    predictions are derived from the cell (see ``_skipped_drain_for``) so the
    criterion and the test cannot drift apart.
    """
    report, applied = _run_under("drain_skipped", predicted.cell)
    cell_id = predicted.cell.cell_id

    assert applied == predicted.applications, (
        "the drain fault replaces the drain and counts each call to the "
        f"replacement, so it must be called {predicted.applications} times; "
        f"it was called {applied} times in {cell_id}, which means a run "
        "that never reached its finalization would pass as evidence"
    )
    rejected_by = {violation.rule for violation in report.violations}
    assert rejected_by == predicted.rules, (
        f"{cell_id}: a skipped drain must be rejected by exactly "
        f"{sorted(r.value for r in predicted.rules)}, got "
        f"{sorted(r.value for r in rejected_by)}"
    )
    named = {violation.field for violation in report.violations}
    assert predicted.field in named, (
        f"{cell_id}: the rejection must name {predicted.field!r}; it named {named!r}"
    )


def test_a_t5_stamp_fault_is_rejected_by_the_time_rule_alone() -> None:
    """A callback stamp that steps backwards breaks T5 and nothing else.

    The fault leaves the observe-hook events untouched, so FIELD, LINES, and
    ORDER stay satisfied: a rejection here is evidence that ``LineEvent.at`` is
    checked at all rather than being carried along by another rule.
    """
    report, applied = _run_under("line_at_decreasing", ORDERED)

    assert applied == 8, (
        f"the fault must apply once per delivered line; it applied {applied}"
    )
    assert {violation.rule for violation in report.violations} == {Rule.TIME}, (
        "a decreasing stamp must be caught by the time rule alone"
    )
    assert {violation.field for violation in report.violations} == {"at"}, (
        "the time rule must name the stamp it found decreasing"
    )


@pytest.mark.parametrize("fault", MODE_FAULTS, ids=[f.name for f in MODE_FAULTS])
def test_a_mode_coupled_fault_is_rejected_only_where_it_bites(
    fault: ModeFault,
) -> None:
    """A mode-coupled fault is rejected by its rules exactly where it applies.

    Every accepted cell and every rejected cell is reported with its own
    application count, so a fault that stopped biting anywhere is visible
    rather than merely absent from the rejected set.
    """
    misjudged = [
        problem
        for cell in ASYNC_MODE_CELLS
        for problem in _mode_fault_problems(fault, cell)
    ]

    assert not misjudged, (
        f"{fault.name} must be rejected exactly where it applies; misjudged: "
        f"{misjudged!r}"
    )


class _Verdict(typ.NamedTuple):
    """One cell's verdict under one mode fault.

    Attributes
    ----------
    rejected_by:
        The rule set that rejected the run, empty when it was accepted.
    named:
        The fields the rejection named.
    applied:
        How many times the fault was applied in this cell.

    """

    rejected_by: set[checks.Rule]
    named: set[str]
    applied: int


def _mode_fault_problems(fault: ModeFault, cell: matrix.Cell) -> list[str]:
    """Return what is wrong with one cell's verdict under one mode fault.

    Returns
    -------
    list[str]
        One message per divergence: an accepted cell that was rejected, an
        affected cell the fault did not bite in, or an affected cell rejected
        by the wrong rules or field.
    """
    report, applied = _run_under(fault.name, cell)
    verdict = _Verdict(
        rejected_by={violation.rule for violation in report.violations},
        named={violation.field for violation in report.violations},
        applied=applied,
    )
    if not fault.affected(cell):
        return _accepted_problems(fault, cell, verdict)
    return _rejected_problems(fault, cell, verdict)


def _accepted_problems(
    fault: ModeFault,
    cell: matrix.Cell,
    verdict: _Verdict,
) -> list[str]:
    """Report a cell the fault must leave untouched but that was rejected.

    An unaffected cell still applies the fault wherever its seam reaches an
    emitter, so the exact count is asserted here too: a fault that stopped
    biting is a failure even where it cannot change the verdict.

    Returns
    -------
    list[str]
        One message per divergence, or none when the cell was accepted and the
        fault applied the predicted number of times.
    """
    problems: list[str] = []
    predicted = fault.applications(cell)
    if not predicted.matches(verdict.applied):
        problems.append(
            f"{cell.cell_id}: the fault must apply {predicted.describe()} times "
            f"even where it is harmless; it applied {verdict.applied}"
        )
    if verdict.rejected_by:
        rejected = sorted(r.value for r in verdict.rejected_by)
        problems.append(
            f"{cell.cell_id}: must be accepted, but was rejected by "
            f"{rejected} (applied {verdict.applied})"
        )
    return problems


def _rejected_problems(
    fault: ModeFault,
    cell: matrix.Cell,
    verdict: _Verdict,
) -> list[str]:
    """Report an affected cell the fault missed, or rejected for wrong reasons.

    Returns
    -------
    list[str]
        One message per divergence, or none when the rejection matched.
    """
    if _matches_prediction(fault, cell, verdict):
        return []
    return [_wrong_rules(fault, cell, verdict)]


def _matches_prediction(
    fault: ModeFault,
    cell: matrix.Cell,
    verdict: _Verdict,
) -> bool:
    """Whether one affected cell was rejected exactly as the plan predicts.

    Returns
    -------
    bool
        True when the fault applied the exact predicted number of times, the
        rule set is exact, and the field is named.
    """
    right_count = fault.applications(cell).matches(verdict.applied)
    right_rules = verdict.rejected_by == fault.rules
    right_field = fault.field in verdict.named
    return right_count and right_rules and right_field


def _wrong_rules(fault: ModeFault, cell: matrix.Cell, verdict: _Verdict) -> str:
    """Render why an affected cell's rejection did not match the prediction.

    Returns
    -------
    str
        The message naming what bit, and what was expected.
    """
    expected = sorted(r.value for r in fault.rules)
    actual = sorted(r.value for r in verdict.rejected_by)
    bitten = "" if verdict.applied else "the fault applied 0 times; "
    return (
        f"{cell.cell_id}: {bitten}expected rules {expected} naming "
        f"{fault.field!r}, got {actual} naming {sorted(verdict.named)} "
        f"(applied {verdict.applied})"
    )


def test_the_rendered_report_is_stable(snapshot: SnapshotAssertion) -> None:
    """The failure report a person reads is pinned, and its values asserted.

    The report is what a caller uses to locate a failing cell, so its shape is
    a small stable interface. The snapshot locks the format; the semantic
    assertions beside it state the facts a reader must be able to trust, which
    a blob comparison alone would not establish.
    """
    violations = (
        checks.Violation(
            rule=checks.Rule.FIELD,
            field="cwd",
            location="hook=sync stage=0 phase=stdout index=2",
            expected="PosixPath('/work')",
            actual="None",
        ),
        checks.Violation(
            rule=checks.Rule.TIME,
            field="at",
            location="callback stage=1 stream=stderr index=0",
            expected=">= 3.0",
            actual="2.0",
        ),
    )
    rendered = checks.render(ORDERED, violations)

    header = f"{ORDERED.cell_id}: 2 violation(s)"
    assert rendered.splitlines()[0] == header, (
        "the header must name the cell and the violation count"
    )
    assert all(line.startswith("  [") for line in rendered.splitlines()[1:]), (
        "each violation must start with its bracketed rule"
    )
    assert "] cwd at " in rendered, "a rendered violation must name its field"
    assert "got None" in rendered, "a rendered violation must show the value it found"
    assert snapshot == rendered, (
        "the rendered report must match the pinned snapshot; a change here is a "
        "format change a reader would see, so update the snapshot only when the "
        "new shape is the intended one"
    )
