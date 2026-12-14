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
    reason=(
        "a Windows launcher stub reports a different pid, so the witness pid "
        "would not match the event pid for reasons unrelated to the suite"
    ),
)


def _run_cell(cell: matrix.Cell, tmp_path: pathlib.Path) -> checks.CellRun:
    """Run one cell in a directory of the test's own and remove it afterwards.

    A cell's children write witness files into their working directory, and
    the directory is removed even when the run or the check fails, so a failing
    item leaves nothing behind for the next one to find.

    Returns
    -------
    checks.CellRun
        The completed run, judged by the caller.
    """
    workdir = tmp_path / "cell"
    workdir.mkdir()
    try:
        return runner.run_cell(cell, workdir, _CLOCK_MODULES)
    finally:
        runner.cleanup_workdir(workdir)


@pytest.mark.parametrize("cell", matrix.ALL_ITEMS, ids=lambda cell: cell.cell_id)
def test_cell_meets_the_event_specification(
    cell: matrix.Cell,
    tmp_path: pathlib.Path,
) -> None:
    """A cell's run violates no rule, and each applicable rule examined something."""
    run = _run_cell(cell, tmp_path)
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


def _expected_modes() -> tuple[matrix.OutputMode, ...]:
    """Return the eight output modes, stated independently of the matrix.

    The matrix builder must not be asked what the product is: a builder that
    dropped a mode would then agree with its own expectation, and the guard
    would pass. These eight are written out from the plan's D1 — capture,
    echo, and callback each on or off — so the guard can disagree with the
    builder.

    Returns
    -------
    tuple[matrix.OutputMode, ...]
        Every on/off combination of the three output flags.
    """
    return (
        matrix.OutputMode(capture=False, echo=False, line_callback=False),
        matrix.OutputMode(capture=False, echo=False, line_callback=True),
        matrix.OutputMode(capture=False, echo=True, line_callback=False),
        matrix.OutputMode(capture=False, echo=True, line_callback=True),
        matrix.OutputMode(capture=True, echo=False, line_callback=False),
        matrix.OutputMode(capture=True, echo=False, line_callback=True),
        matrix.OutputMode(capture=True, echo=True, line_callback=False),
        matrix.OutputMode(capture=True, echo=True, line_callback=True),
    )


def _expected_core_triples() -> set[tuple[matrix.Subject, matrix.HookKind, object]]:
    """Return every (subject, hook, mode) the core product must contain.

    The modes and the hook kinds are named independently here, so removing a
    kind or a mode from the builder fails the guard rather than reshaping it.

    Returns
    -------
    set[tuple[matrix.Subject, matrix.HookKind, object]]
        The expected triples.
    """
    hooks = (
        matrix.HookKind.SYNC,
        matrix.HookKind.ASYNC,
        matrix.HookKind.AWAITABLE,
        matrix.HookKind.MIXED,
    )
    return {
        (subject, hook, mode)
        for subject in _CORE_SUBJECTS
        for hook in hooks
        for mode in _expected_modes()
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


_ON_MODE = matrix.OutputMode(capture=True, echo=True, line_callback=False)

# One cell of each kind whose hook result must reach the general awaitable
# branch: the parking hook alone, and the mixed cell that registers it beside a
# synchronous one.
_DISPATCH_CELLS = (
    matrix.Cell(matrix.Subject.COMMAND, matrix.HookKind.AWAITABLE, _ON_MODE),
    matrix.Cell(matrix.Subject.PIPELINE, matrix.HookKind.MIXED, _ON_MODE),
)


@pytest.mark.parametrize("cell", _DISPATCH_CELLS, ids=lambda cell: cell.cell_id)
def test_the_awaitable_cell_reaches_the_general_awaitable_branch(
    cell: matrix.Cell,
    tmp_path: pathlib.Path,
) -> None:
    """The awaitable cells exercise ``inspect.isawaitable``, not ``CoroutineType``.

    D1 requires the ``awaitable`` and ``mixed`` cells to register a hook whose
    result is an object with ``__await__``. If it returned a native coroutine
    the dispatcher would take its exact-type branch and the general branch
    would never be reached, silently narrowing what the cells prove.
    """
    run = _run_cell(cell, tmp_path)

    assert run.dispatch, (
        f"{cell.cell_id}: the awaitable hook must hand the dispatcher at least "
        "one result"
    )
    for shape in run.dispatch:
        assert shape.is_awaitable, (
            f"{cell.cell_id}: the result must satisfy inspect.isawaitable"
        )
        assert not shape.is_coroutine, (
            f"{cell.cell_id}: a native coroutine would take the exact-type "
            "branch; the general awaitable branch would not be exercised"
        )
