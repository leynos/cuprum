"""Every matrix cell meets the event-payload specification on a real run.

One item per cell: the run is executed once, judged by the whole specification,
and failed with a short report naming the cell, rule, field, event, expected
value, and actual value. A guard checks that the parametrized cells are exactly
the product the matrix declares, and that every rule examined at least one item
where ``applies`` says it must — so no rule can report a clean run over nothing.

The wall clock is injected through each observation module's ``time`` name, so
readings are distinct and countable. Which module owns the pipeline clock is
supplied here rather than branched on inside the harness.
"""

from __future__ import annotations

import sys

import pytest

import cuprum._command_internals as command_internals
import cuprum._pipeline_observation as pipeline_observation
from tests.helpers.event_parity import checks, matrix, runner

_CLOCK_MODULES = (command_internals, pipeline_observation)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason=(
        "a Windows launcher stub reports a different pid, so the witness pid "
        "would not match the event pid for reasons unrelated to the suite"
    ),
)


def _run(cell: matrix.Cell) -> checks.Report:
    """Run one cell and return the specification's verdict."""
    run = runner.run_cell(cell, runner.fresh_workdir(), _CLOCK_MODULES)
    return checks.check(run)


@pytest.mark.parametrize("cell", matrix.ALL_ITEMS, ids=lambda cell: cell.cell_id)
def test_cell_meets_the_event_specification(cell: matrix.Cell) -> None:
    """A cell's run violates no rule, and each applicable rule examined something."""
    run = runner.run_cell(cell, runner.fresh_workdir(), _CLOCK_MODULES)
    report = checks.check(run)

    assert not report.violations, checks.render(cell, report.violations)

    empty = [
        rule.value
        for rule in checks.Rule
        if checks.applies(rule, cell) and report.examined.get(rule, 0) == 0
    ]
    assert not empty, (
        f"{cell.cell_id}: these rules apply but examined nothing: {empty}; "
        f"examined={dict(report.examined)}"
    )


_CORE_SUBJECTS = frozenset({
    matrix.Subject.COMMAND,
    matrix.Subject.PIPELINE,
    matrix.Subject.LINES,
})


def _expected_core_triples() -> set[tuple[matrix.Subject, matrix.HookKind, object]]:
    """Return every (subject, hook, mode) the core product must contain.

    The modes are taken from the matrix module's own mode builder, so the
    expectation tracks the declaration rather than restating the eight
    combinations independently.

    Returns
    -------
    set[tuple[matrix.Subject, matrix.HookKind, object]]
        The expected triples.
    """
    modes = matrix._all_modes()
    return {
        (subject, hook, mode)
        for subject in _CORE_SUBJECTS
        for hook in matrix.HookKind
        for mode in modes
    }


def test_the_cells_are_the_full_product() -> None:
    """The parametrized cells are the matrix's declared product, uniquely.

    A matrix that quietly dropped a combination would still pass every item
    that remained, so the product itself is asserted rather than assumed.
    ``LINES`` is a full subject, so its cells are part of the product even
    though it installs its own sink and none of its cells is silent.
    """
    actual = {(cell.subject, cell.hook, cell.mode) for cell in matrix.MATRIX}
    expected = _expected_core_triples()
    assert actual == expected, (
        "the core matrix must be the full product of subjects, hook kinds, "
        f"and modes; missing={sorted(expected - actual)!r}, "
        f"extra={sorted(actual - expected)!r}"
    )


def test_cell_identifiers_are_unique() -> None:
    """Every cell has a distinct identifier, so a failure names one cell."""
    identifiers = [cell.cell_id for cell in matrix.ALL_ITEMS]
    assert len(set(identifiers)) == len(identifiers), (
        f"cell identifiers must be unique; duplicates="
        f"{sorted({i for i in identifiers if identifiers.count(i) > 1})!r}"
    )


def test_byte_items_exist_only_where_the_tree_can_run_them() -> None:
    """Byte-mode items are the twelve the plan declares, and none is silent."""
    byte_items = [cell for cell in matrix.ALL_ITEMS if cell.is_byte_mode]
    assert len(byte_items) == 12, (
        f"byte mode is twelve items (four hooks by three modes); got {len(byte_items)}"
    )
    assert all(not cell.is_silent for cell in byte_items), (
        "a byte item must consume a stream, or no line event exists"
    )


def test_concurrent_items_are_one_per_hook_kind() -> None:
    """Concurrent-overlap items cross each hook kind once."""
    concurrent = [cell for cell in matrix.ALL_ITEMS if cell.is_concurrent]
    assert {cell.hook for cell in concurrent} == set(matrix.HookKind), (
        "concurrent items must cover every hook kind exactly once"
    )
    assert len(concurrent) == len(matrix.HookKind), (
        f"concurrent items must be one per hook kind; got {len(concurrent)}"
    )
