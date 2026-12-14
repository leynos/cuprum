"""The seeded-fault tables: each row's cell, predicted rules, and count.

Table 3 of the ExecPlan lives here so the test module stays within the Pylint
line cap. Three rows differ from the plan's first draft, and each difference is
recorded in the plan's Decision log (D14):

- ``line_dropped`` is rejected by TIME as well as LINES. A dropped line leaves
  its wall-clock reading unspent, and T4 counts the readings no event carries.
- ``line_altered`` and ``cr_kept`` are rejected by LITERAL as well as LINES. An
  altered line text no longer attributes to its stage by text, so the literal
  rule reports the same event as unattributable.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from tests.helpers.event_parity import checks, matrix

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class Row(typ.NamedTuple):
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


# The base cell: a two-stage pipeline, both hook shapes, capture and echo on,
# no callback. No callback means ORDER does not apply, which lets the field and
# line faults be judged on their own.
BASE = matrix.Cell(
    subject=matrix.Subject.PIPELINE,
    hook=matrix.HookKind.MIXED,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)

# The order cell adds a synchronous hook and a caller callback, so ORDER applies.
ORDERED = matrix.Cell(
    subject=matrix.Subject.PIPELINE,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=True),
)

# A single-command cell whose ``lines()`` driver parks an awaitable hook, and a
# pipeline cell of the same shape: both lose every record under a skipped drain.
LINES_AWAITABLE = matrix.Cell(
    subject=matrix.Subject.LINES,
    hook=matrix.HookKind.AWAITABLE,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)
PIPELINE_AWAITABLE = matrix.Cell(
    subject=matrix.Subject.PIPELINE,
    hook=matrix.HookKind.AWAITABLE,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)

# A ``lines()`` cell whose iterator is the subject: the sink that feeds it is
# the seam the iterator faults wrap, and the payload is the command's own.
LINES_SYNC = matrix.Cell(
    subject=matrix.Subject.LINES,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=True, line_callback=False),
)

# Table 3 of the plan, row for row. ``applications`` is the number of times the
# fault bit in this cell: three for a per-stream emitter field (stdout and
# stderr of each of the two stages, minus the interior stage's unobserved
# stdout), and one per line for the line-level rewrites.
ROWS: tuple[Row, ...] = (
    Row(
        "program",
        BASE,
        frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}),
        "program",
        3,
    ),
    Row("argv", BASE, frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}), "argv", 3),
    Row("cwd", BASE, frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}), "cwd", 3),
    Row("env", BASE, frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}), "env", 3),
    Row("pid", BASE, frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}), "pid", 3),
    Row("tags", BASE, frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}), "tags", 3),
    Row(
        "project",
        BASE,
        frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}),
        "project",
        3,
    ),
    Row(
        "env_mode",
        BASE,
        frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}),
        "env_mode",
        3,
    ),
    Row(
        "capture_mode",
        BASE,
        frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}),
        "capture_mode",
        3,
    ),
    Row("exec_id", BASE, frozenset({checks.Rule.FIELD}), "exec_id", 3),
    Row(
        "stage_pids_swapped",
        BASE,
        frozenset({checks.Rule.FIELD, checks.Rule.LITERAL}),
        "pid",
        3,
    ),
    # An altered line text no longer attributes to its stage, so the literal
    # rule reports the same event as unattributed (D14).
    Row(
        "line_altered",
        BASE,
        frozenset({checks.Rule.LINES, checks.Rule.LITERAL}),
        "line",
        8,
    ),
    # Dropping a line leaves the event's reading unspent, so T4 rejects it as
    # well as checks.Rule.LINES (D14).
    Row(
        "line_dropped",
        BASE,
        frozenset({checks.Rule.LINES, checks.Rule.TIME}),
        "line",
        8,
    ),
    Row(
        "line_duplicated",
        BASE,
        frozenset({checks.Rule.LINES, checks.Rule.TIME}),
        "line",
        8,
    ),
    Row(
        "line_swapped",
        BASE,
        frozenset({checks.Rule.LINES, checks.Rule.TIME}),
        "line",
        8,
    ),
    Row(
        "cr_kept", BASE, frozenset({checks.Rule.LINES, checks.Rule.LITERAL}), "line", 8
    ),
    Row("clock_prepared", BASE, frozenset({checks.Rule.TIME}), "timestamp", 3),
    Row("clock_other", BASE, frozenset({checks.Rule.TIME}), "timestamp", 3),
    # A second wall-clock reading per stream leaves readings no event carries,
    # which is exactly what T4 counts (D14).
    Row("extra_clock_read", BASE, frozenset({checks.Rule.TIME}), "started_at", 2),
    Row(
        "event_replayed",
        BASE,
        frozenset({checks.Rule.LINES, checks.Rule.TIME}),
        "line",
        8,
    ),
    Row(
        "awaitable_dropped",
        BASE,
        frozenset({checks.Rule.LINES, checks.Rule.HOOK, checks.Rule.TIME}),
        "line",
        16,
    ),
    # The iterator witness is the only place a ``lines()`` cell's deliveries are
    # checked, so these two rows run on a lines cell and are rejected by MODE
    # alone, naming the iterator.
    Row(
        "iterator_dropped",
        LINES_SYNC,
        frozenset({checks.Rule.MODE}),
        "iterator",
        7,
    ),
    Row(
        "iterator_reordered",
        LINES_SYNC,
        frozenset({checks.Rule.MODE}),
        "iterator",
        7,
    ),
    # Swapping a stage's start and exit timestamps leaves the reading multiset
    # unchanged, so only the emission-association clause (T6) rejects it. It
    # applies once per stage; BASE is a two-stage pipeline.
    Row(
        "stamps_swapped",
        BASE,
        frozenset({checks.Rule.TIME}),
        "timestamp",
        2,
    ),
)

# The callbacks and delivered lines below are more than one item, so ORDER is
# checked there and nowhere else among the mode faults.
ASYNC_MODE_CELLS: tuple[matrix.Cell, ...] = tuple(
    cell
    for cell in matrix.MATRIX
    if cell.hook is matrix.HookKind.ASYNC
    and cell.subject in {matrix.Subject.COMMAND, matrix.Subject.PIPELINE}
)


@dc.dataclass(frozen=True, slots=True)
class ModeFault:
    """One mode-coupled fault and the rejection it must produce.

    Attributes
    ----------
    name:
        The fault name passed to ``faults.installed``.
    affected:
        The predicate saying which cells the fault must be rejected in.
    rules:
        The exact rule set the rejection must use in every affected cell.
    field:
        The primary field the rejection must name in every affected cell.

    """

    name: str
    affected: cabc.Callable[[matrix.Cell], bool]
    rules: frozenset[checks.Rule]
    field: str


# Each mode-coupled fault, the cells it affects, and the rejection predicted
# there. A cell it does not affect must be accepted, and an affected cell must
# be rejected by exactly ``rules`` naming ``field`` — so a fault that silenced
# emission *and* something else could not pass as a single-rule fault.
MODE_FAULTS: tuple[ModeFault, ...] = (
    ModeFault(
        "no_emission_with_callback",
        lambda cell: cell.mode.line_callback,
        frozenset({checks.Rule.LINES}),
        "line",
    ),
    ModeFault(
        "no_emission_when_capture_off",
        lambda cell: not cell.mode.capture and not cell.mode.is_silent,
        frozenset({checks.Rule.LINES}),
        "line",
    ),
    ModeFault(
        "no_emission_when_echo_on",
        lambda cell: cell.mode.echo,
        frozenset({checks.Rule.LINES}),
        "line",
    ),
    ModeFault(
        "echo_dropped",
        lambda cell: cell.mode.echo,
        frozenset({checks.Rule.MODE}),
        "echo",
    ),
)

__all__ = [
    "ASYNC_MODE_CELLS",
    "BASE",
    "LINES_AWAITABLE",
    "LINES_SYNC",
    "MODE_FAULTS",
    "ORDERED",
    "PIPELINE_AWAITABLE",
    "ROW",
    "ROWS",
    "ModeFault",
    "Row",
]

# The row type this module exports; spelled once so ``__all__`` names it.
ROW = Row
