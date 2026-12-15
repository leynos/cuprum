"""The mode-coupled and skipped-drain fault tables.

Split from :mod:`tests.helpers.event_parity.fault_rows` so each module stays
within the repository's file-size ceiling. Table 3's per-fault rows live in
that module; the tables here add the mode-coupled faults, whose predicted rule
set and rejection depend on the cell rather than on one fixed cell, and the
skipped drain, whose exact rule set differs between a pipeline and a
``lines()`` run.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from tests.helpers.event_parity import checks, matrix

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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

# A byte-mode cell that captures but does not echo: its result carries the
# child's raw bytes, which is what the invalid-byte fault alters.
BYTES_CAPTURED = matrix.Cell(
    subject=matrix.Subject.BYTES,
    hook=matrix.HookKind.SYNC,
    mode=matrix.OutputMode(capture=True, echo=False, line_callback=False),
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
class Applications:
    """The number of times a fault must apply in a cell.

    Most seams apply once per composed stream, so the count is exact. The echo
    seam applies once per read *chunk*, and chunk boundaries depend on how the
    child's writes were split across reads, which C9 forbids depending on; there
    the prediction is a minimum, one per echoed stream, and no maximum.

    Attributes
    ----------
    minimum:
        The fewest applications the cell must show.
    maximum:
        The most it may show, or ``None`` when the seam's unit is a chunk and
        the count is not fixed.

    """

    minimum: int
    maximum: int | None

    def matches(self, applied: int) -> bool:
        """Whether ``applied`` is within the prediction.

        Returns
        -------
        bool
            ``True`` when the count is at least the minimum and, when a maximum
            is set, at most it.
        """
        return applied >= self.minimum and (
            self.maximum is None or applied <= self.maximum
        )

    def describe(self) -> str:
        """Render the prediction for a failure message.

        Returns
        -------
        str
            ``"exactly N"``, or ``"at least N"`` when no maximum is set.
        """
        if self.maximum is None:
            return f"at least {self.minimum}"
        return f"exactly {self.minimum}"


def _exact(count: int) -> Applications:
    """Return an exact prediction of ``count`` applications."""
    return Applications(minimum=count, maximum=count)


@dc.dataclass(frozen=True, slots=True)
class ModeFault:
    """One mode-coupled fault and the rejection it must produce.

    Attributes
    ----------
    name:
        The fault name passed to ``faults.installed``.
    affected:
        The predicate saying which cells the fault must be rejected in.
    applications:
        The predicted number of times the fault applies in a cell. For a
        per-stream seam it is the number of composed streams the fault's mode
        governs; an unaffected cell still applies the fault wherever its seam
        reaches an emitter, and the count is asserted there too, so a fault that
        stopped biting is visible even where it cannot change the verdict.
    rules:
        The exact rule set the rejection must use in every affected cell.
    field:
        The primary field the rejection must name in every affected cell.

    """

    name: str
    affected: cabc.Callable[[matrix.Cell], bool]
    applications: cabc.Callable[[matrix.Cell], Applications]
    rules: frozenset[checks.Rule]
    field: str


def _composed_streams(cell: matrix.Cell) -> int:
    """Return how many per-stream emitters a cell composes.

    Returns
    -------
    int
        Two for a non-silent command, three for a pipeline, and none for any
        other subject.
    """
    if cell.subject is matrix.Subject.PIPELINE:
        return 3
    if cell.subject is matrix.Subject.COMMAND and not cell.is_silent:
        return 2
    return 0


# Each mode-coupled fault, the cells it affects, the exact number of times it
# must apply, and the rejection predicted there. A cell it does not affect must
# be accepted, and an affected cell must be rejected by exactly ``rules`` naming
# ``field`` — so a fault that silenced emission *and* something else could not
# pass as a single-rule fault. The count is the number of composed streams the
# fault's mode reaches, so a fault that stopped biting in one stream is caught.
MODE_FAULTS: tuple[ModeFault, ...] = (
    ModeFault(
        "no_emission_with_callback",
        lambda cell: cell.mode.line_callback,
        lambda cell: _exact(_composed_streams(cell) if cell.mode.line_callback else 0),
        frozenset({checks.Rule.LINES}),
        "line",
    ),
    ModeFault(
        "no_emission_when_capture_off",
        lambda cell: not cell.mode.capture and not cell.mode.is_silent,
        lambda cell: _exact(0 if cell.mode.capture else _composed_streams(cell)),
        frozenset({checks.Rule.LINES}),
        "line",
    ),
    ModeFault(
        "no_emission_when_echo_on",
        lambda cell: cell.mode.echo,
        lambda cell: _exact(_composed_streams(cell) if cell.mode.echo else 0),
        frozenset({checks.Rule.LINES}),
        "line",
    ),
    ModeFault(
        "echo_dropped",
        lambda cell: cell.mode.echo,
        # With echo on, the seam is called once per read chunk, so the count is
        # not fixed: every echoed stream's bytes arrive in at least one chunk.
        # With echo off, production never calls it at all -- the call is guarded
        # by ``echo_output`` -- so the expected count there is exactly zero.
        # A bare minimum of zero would also accept a fault that bit in a cell
        # it must leave untouched.
        lambda cell: (
            Applications(minimum=_composed_streams(cell), maximum=None)
            if cell.mode.echo
            else _exact(0)
        ),
        frozenset({checks.Rule.MODE}),
        "echo",
    ),
)


@dc.dataclass(frozen=True, slots=True)
class SkippedDrain:
    """The exact rejection a skipped final drain must produce in one cell.

    The drain is replaced, not run, so each call to the replacement is counted
    rather than each hook task it would have run. ``applications`` is that call
    count: one for each finalization path the cell reaches, which is fixed by
    the cell's subject and not by scheduling. Without it, ``applied == 0``
    would prove nothing about whether the replacement ran at all.

    Attributes
    ----------
    cell:
        The cell whose drain is skipped.
    rules:
        The exact rule set the lost records must trip.
    field:
        One primary field the rejection must name. ``line`` for a cell that
        loses line records outright, and no other field may be required: the
        per-cell rule sets differ because a ``lines()`` run loses a different
        set of records from a pipeline.
    applications:
        The exact number of times the replacement drain must be called.

    """

    cell: matrix.Cell
    rules: frozenset[checks.Rule]
    field: str
    applications: int


# A skipped drain loses the parked awaitable hook's records in every cell that
# has such a hook and is not silent. The rejection is regular, so it is derived
# rather than tabulated: each such cell loses line records (LINES) and each
# unspent reading is visible (TIME); a ``mixed`` cell additionally breaks the
# two hooks' agreement, which HOOK reports. A concurrent cell reaches two
# finalization paths, one per child, so its replacement is called twice; every
# other qualifying cell reaches one. Measured across all 52 qualifying cells:
# 26 awaitable cells trip ``LINES, TIME``, 26 mixed cells trip
# ``LINES, HOOK, TIME``, and the only double-call cells are the two concurrent
# ones. Deriving it keeps the acceptance criterion ("every non-silent cell with
# an awaitable or mixed hook") and the test in agreement by construction.
def _skipped_drain_for(cell: matrix.Cell) -> SkippedDrain:
    """Return the rejection a skipped drain must produce in one qualifying cell.

    Returns
    -------
    SkippedDrain
        The predicted rules, primary field, and replacement call count.
    """
    rules = {checks.Rule.LINES, checks.Rule.TIME}
    if cell.hook is matrix.HookKind.MIXED:
        rules.add(checks.Rule.HOOK)
    applies = 2 if cell.subject is matrix.Subject.CONCURRENT else 1
    return SkippedDrain(cell, frozenset(rules), "line", applies)


# Every non-silent cell whose hook is awaitable or mixed -- the scope the
# acceptance criterion names.
SKIPPED_DRAIN_CELLS: tuple[matrix.Cell, ...] = tuple(
    cell
    for cell in matrix.ALL_ITEMS
    if not cell.is_silent
    and cell.hook in {matrix.HookKind.AWAITABLE, matrix.HookKind.MIXED}
)

SKIPPED_DRAINS: tuple[SkippedDrain, ...] = tuple(
    _skipped_drain_for(cell) for cell in SKIPPED_DRAIN_CELLS
)


__all__ = [
    "ASYNC_MODE_CELLS",
    "BASE",
    "BYTES_CAPTURED",
    "LINES_AWAITABLE",
    "LINES_SYNC",
    "MODE_FAULTS",
    "ORDERED",
    "PIPELINE_AWAITABLE",
    "SKIPPED_DRAINS",
    "SKIPPED_DRAIN_CELLS",
    "Applications",
    "ModeFault",
    "SkippedDrain",
]
