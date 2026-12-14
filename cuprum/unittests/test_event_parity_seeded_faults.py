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

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_CLOCK_MODULES = (command_internals, pipeline_observation)

# The base cell: a two-stage pipeline, both hook shapes, capture and echo on,
# no callback. No callback means ORDER does not apply, which lets the field and
# line faults be judged on their own.
_BASE = matrix.Cell(
    subject=matrix.Subject.PIPELINE,
    hook=matrix.HookKind.MIXED,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)

# The order cell adds a synchronous hook and a caller callback, so ORDER applies.
_ORDER = matrix.Cell(
    subject=matrix.Subject.PIPELINE,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=True),
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the witness pid matches the event pid on Linux only",
)


class _Row(typ.NamedTuple):
    """One seeded fault and the rejection the plan predicts.

    Attributes
    ----------
    fault:
        The fault name passed to ``faults.installed``.
    cell:
        The cell to run under the fault.
    rules:
        The exact rule set that must reject the fault.
    field:
        The primary field the rejection must name.
    applications:
        The exact number of times the fault must be applied.

    """

    fault: str
    cell: matrix.Cell
    rules: frozenset[checks.Rule]
    field: str
    applications: int


_F = checks.Rule.FIELD
_L = checks.Rule.LITERAL
_LINES = checks.Rule.LINES
_T = checks.Rule.TIME
_H = checks.Rule.HOOK
_O = checks.Rule.ORDER

# Table 3 of the plan, row for row. ``applications`` is the number of times the
# fault bit in this cell: three for a per-stream emitter field (stdout and
# stderr of each of the two stages, minus the interior stage's unobserved
# stdout), and one per line for the line-level rewrites.
_ROWS: tuple[_Row, ...] = (
    _Row("program", _BASE, frozenset({_F, _L}), "program", 3),
    _Row("argv", _BASE, frozenset({_F, _L}), "argv", 3),
    _Row("cwd", _BASE, frozenset({_F, _L}), "cwd", 3),
    _Row("env", _BASE, frozenset({_F, _L}), "env", 3),
    _Row("pid", _BASE, frozenset({_F, _L}), "pid", 3),
    _Row("tags", _BASE, frozenset({_F, _L}), "tags", 3),
    _Row("exec_id", _BASE, frozenset({_F}), "exec_id", 3),
    _Row("stage_pids_swapped", _BASE, frozenset({_F, _L}), "pid", 3),
    _Row("line_altered", _BASE, frozenset({_LINES}), "line", 8),
    _Row("line_dropped", _BASE, frozenset({_LINES}), "line", 8),
    _Row("line_duplicated", _BASE, frozenset({_LINES, _T}), "line", 8),
    _Row("line_swapped", _BASE, frozenset({_LINES, _T}), "line", 8),
    _Row("cr_kept", _BASE, frozenset({_LINES}), "line", 8),
    _Row("clock_prepared", _BASE, frozenset({_T}), "timestamp", 3),
    _Row("clock_other", _BASE, frozenset({_T}), "timestamp", 3),
    _Row("event_replayed", _BASE, frozenset({_LINES, _T}), "line", 8),
    _Row(
        "awaitable_dropped",
        _BASE,
        frozenset({_LINES, _H}),
        "line",
        16,
    ),
)


def _run_under(name: str, cell: matrix.Cell) -> tuple[checks.Report, int]:
    """Run one cell under one fault and return the report and applications."""
    with faults.installed(name) as counter:
        run = runner.run_cell(cell, runner.fresh_workdir(), _CLOCK_MODULES)
    return checks.check(run), counter.applied


@pytest.mark.parametrize(
    "row",
    _ROWS,
    ids=lambda row: row.fault,
)
def test_a_seeded_fault_is_rejected_by_its_predicted_rules(row: _Row) -> None:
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


def test_callback_before_hook_is_rejected_by_order() -> None:
    """A callback that runs before the hook breaks the order rule alone."""
    report, applied = _run_under("callback_before_hook", _ORDER)

    assert applied == 8, (
        f"the fault must apply once per delivered line; it applied {applied} times"
    )
    assert {violation.rule for violation in report.violations} == {_O}, (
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
    adding nothing.
    """
    report, applied = _run_under("tags_every_phase", _BASE)

    assert applied >= 1, "the tag fault must have been applied at least once"
    assert {violation.rule for violation in report.violations} == {_L}, (
        "a tag inverted on every phase must be caught by the literal rule alone"
    )
    assert {violation.field for violation in report.violations} == {"tags"}, (
        "the literal rule must name the tags it expected"
    )


def test_skipped_final_drain_is_rejected() -> None:
    """A no-op final drain loses the parked hook's records on every non-silent cell.

    The awaitable hook parks past ``exit`` and yields 200 turns, so a run that
    does not wait for it loses every line record. This is why the drain cannot
    be checked with a hook that merely yields once.
    """
    report, applied = _run_under("drain_skipped", _BASE)

    assert applied == 0, (
        "the drain fault replaces the drain rather than running inside it, so it "
        f"records no applications; it recorded {applied}"
    )
    rejected_by = {violation.rule for violation in report.violations}
    assert {_LINES, _H} <= rejected_by, (
        f"a skipped drain must lose records and break the hook comparison; "
        f"it was caught only by {sorted(r.value for r in rejected_by)}"
    )
    assert "line" in {violation.field for violation in report.violations}, (
        "the rejection must name the missing line"
    )


_ASYNC_MODE_CELLS = tuple(
    cell
    for cell in matrix.MATRIX
    if cell.hook is matrix.HookKind.ASYNC
    and cell.subject in {matrix.Subject.COMMAND, matrix.Subject.PIPELINE}
)

# Each mode-coupled fault: the fault, and the predicate saying which cells it
# affects. It must be rejected in exactly those cells and accepted in the rest.
_MODE_FAULTS = (
    ("no_emission_with_callback", lambda cell: cell.mode.line_callback),
    (
        "no_emission_when_capture_off",
        lambda cell: not cell.mode.capture and not cell.mode.is_silent,
    ),
    ("no_emission_when_echo_on", lambda cell: cell.mode.echo),
)


@pytest.mark.parametrize(
    ("name", "affected"),
    _MODE_FAULTS,
    ids=[name for name, _ in _MODE_FAULTS],
)
def test_a_mode_coupled_fault_is_rejected_only_where_it_bites(
    name: str,
    affected: cabc.Callable[[matrix.Cell], bool],
) -> None:
    """A mode-coupled fault is rejected in exactly the cells it affects."""
    misjudged: list[str] = []
    for cell in _ASYNC_MODE_CELLS:
        report, applied = _run_under(name, cell)
        should_fail = affected(cell)
        did_fail = bool(report.violations)
        if should_fail != did_fail:
            misjudged.append(
                f"{cell.cell_id}: expected rejected={should_fail}, "
                f"got {did_fail} (applied {applied})"
            )
    assert not misjudged, (
        f"{name} must be rejected exactly where it applies; misjudged: {misjudged!r}"
    )
