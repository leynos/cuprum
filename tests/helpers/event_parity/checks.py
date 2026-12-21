"""The entry point that judges a cell run against every rule.

``check`` runs each rule where ``applies`` says it has content, so a rule that
examined nothing where it should have is reported rather than passing silently.
``render`` turns a cell's violations into the short report a person reads. The
rules themselves live in :mod:`tests.helpers.event_parity.rules`; the vocabulary
and literals they are judged against live in
:mod:`tests.helpers.event_parity.spec`.
"""

from __future__ import annotations

import typing as typ

from tests.helpers.event_parity import field_rules as _field_rules
from tests.helpers.event_parity import matrix
from tests.helpers.event_parity import mode_rules as _mode_rules
from tests.helpers.event_parity import rules as _rules
from tests.helpers.event_parity import time_rules as _time_rules
from tests.helpers.event_parity.expectation import build_expectation
from tests.helpers.event_parity.spec import (
    Expectation,
    Report,
    Rule,
    StageExpectation,
    Violation,
    _render_finding,
    applies,
    attribute,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.event_parity.runner import CellRun


def check(run: CellRun) -> Report:
    """Judge one run against every rule.

    Parameters
    ----------
    run:
        The completed cell run.

    Returns
    -------
    Report
        The violations found and the number of items each rule examined.
    """
    checks = (
        (Rule.FIELD, _field_rules._field_rule),
        (Rule.LITERAL, _field_rules._literal_rule),
        (Rule.LINES, _rules._lines_rule),
        (Rule.TIME, _time_rules._time_rule),
        (Rule.HOOK, _rules._hook_rule),
        (Rule.ORDER, _rules._order_rule),
        (Rule.MODE, _mode_rules._mode_rule),
    )
    violations: list[Violation] = []
    examined: dict[Rule, int] = {}
    for rule, function in checks:
        if not applies(rule, run.cell):
            examined[rule] = 0
            continue
        found, count = function(run)
        violations.extend(_render_finding(finding) for finding in found)
        examined[rule] = count
    return Report(violations=tuple(violations), examined=examined)


def render(cell: matrix.Cell, found: cabc.Sequence[Violation]) -> str:
    """Render a cell's violations as the short report a person reads.

    Green cells render to an empty string: a report that says "no violations"
    would make every passing pin share one snapshot and hide a cell's identity.

    Parameters
    ----------
    cell:
        The cell the violations came from.
    found:
        The violations to render, in discovery order.

    Returns
    -------
    str
        One header line naming the cell, then one line per violation.
    """
    if not found:
        return ""
    lines = [f"{cell.cell_id}: {len(found)} violation(s)"]
    lines.extend(
        f"  [{violation.rule}] {violation.field} at {violation.location}: "
        f"expected {violation.expected}, got {violation.actual}"
        for violation in found
    )
    return "\n".join(lines)


__all__ = [
    "Expectation",
    "Report",
    "Rule",
    "StageExpectation",
    "Violation",
    "applies",
    "attribute",
    "build_expectation",
    "check",
    "render",
]
