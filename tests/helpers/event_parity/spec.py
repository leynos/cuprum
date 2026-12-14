"""The event-payload specification's vocabulary and its fixed expectations.

This module holds what a *rule* is judged against rather than the rules
themselves: the ``Rule`` and ``Violation`` types, the ``Expectation`` structures
a run is compared with, the ``_Finding`` a rule reports, and the attribution
that places an event in a stage without reading the field a rule is about to
judge. ``Expectation`` is built in
:mod:`tests.helpers.event_parity.expectation`; the rules live in
:mod:`tests.helpers.event_parity.rules` and
:mod:`tests.helpers.event_parity.time_rules`; the ``check`` entry point is in
:mod:`tests.helpers.event_parity.checks`.
"""

from __future__ import annotations

import dataclasses as dc
import enum
import typing as typ

from cuprum.events import ExecEvent, ExecPhase
from tests.helpers.event_parity import matrix

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


class Rule(enum.StrEnum):
    """The invariant each check belongs to."""

    FIELD = "field"
    LITERAL = "literal"
    LINES = "lines"
    TIME = "time"
    HOOK = "hook"
    ORDER = "order"
    MODE = "mode"


@dc.dataclass(frozen=True, slots=True)
class Violation:
    """One failure of the specification.

    Attributes
    ----------
    rule:
        Which invariant was broken.
    field:
        The event field, journal source, or mode witness at fault.
    location:
        Where in the run it happened: the hook, stage, phase, and item index.
    expected:
        What the specification requires, rendered.
    actual:
        What the run produced, rendered.

    """

    rule: Rule
    field: str
    location: str
    expected: str
    actual: str


@dc.dataclass(frozen=True, slots=True)
class Report:
    """The violations one run produced, and how much each rule examined.

    Attributes
    ----------
    violations:
        Every violation, in discovery order.
    examined:
        How many items each rule examined. A rule absent from the mapping
        examined none, which is itself a failure where ``applies`` holds.

    """

    violations: tuple[Violation, ...]
    examined: cabc.Mapping[Rule, int]


@dc.dataclass(frozen=True, slots=True)
class StageExpectation:
    """What one stage of a cell must emit.

    Attributes
    ----------
    index:
        The stage's position, as the workload numbers it.
    argv:
        The full argv, programme first, this stage runs with.
    pid:
        The pid the stage's witness recorded, or ``None`` when absent.
    stdout:
        The literal lines the stage's stdout must deliver, in order.
    stderr:
        The literal lines the stage's stderr must deliver, in order.
    pipeline_tags:
        The pipeline tags this stage must carry, or ``None`` when the subject
        is not a pipeline. They are literals: the stage's own index and the
        run's width, never a copy of what the event happened to say.

    """

    index: int
    argv: tuple[str, ...]
    pid: int | None
    stdout: tuple[str, ...]
    stderr: tuple[str, ...]
    pipeline_tags: cabc.Mapping[str, object] | None


@dc.dataclass(frozen=True, slots=True)
class Expectation:
    """Everything fixed about one cell, independent of what it emitted.

    Attributes
    ----------
    program:
        The catalogued programme name every event must name.
    project:
        The catalogue's project name every event must carry.
    cwd:
        The working directory every event must report.
    env:
        The environment overlay every event must report.
    capture_mode:
        The capture mode every event must report, as the tree spells it.
    env_mode:
        The environment policy every event must report, as the tree spells it.
    tags:
        The base observation tags every event must carry. It holds the
        ``capture`` and ``echo`` flags and their per-stream spelling, which
        are the only payload that varies by mode.
    is_silent:
        Whether no stream is consumed, so no line event may exist.
    stages:
        What each stage must emit.

    """

    program: str
    project: str
    cwd: Path
    env: cabc.Mapping[str, str]
    capture_mode: str
    env_mode: str
    tags: cabc.Mapping[str, object]
    is_silent: bool
    stages: tuple[StageExpectation, ...]


# The phases that carry a line, and the fields a line event may legitimately
# differ from another event of its stage in.
_LINE_PHASES = frozenset({"stdout", "stderr"})
_LINE_SENSITIVE_FIELDS = frozenset({"phase", "line", "timestamp"})

# The phases every stage emits beyond its lines. ``settled`` is added only when
# the tree under test declares it.
_BASE_LIFECYCLE = ("plan", "start", "exit")

_PHASE_MEMBERS = frozenset(typ.get_args(ExecPhase))
_EVENT_FIELDS = tuple(field.name for field in dc.fields(ExecEvent))

# Epoch seconds for any plausible run are far above this; a monotonic reading
# for a run that starts near process launch is far below it. The runner's
# injected wall clock starts at 1e9, so the two cannot be confused.
_WALL_CLOCK_FLOOR = 1e8

# Tags the harness itself sets on some cells. They are accounted for in the tag
# expectation rather than compared, because they describe the harness's own
# instrumentation rather than the run under test.
_HARNESS_TAGS = frozenset({"event_parity_lines_iterated"})


def applies(rule: Rule, cell: matrix.Cell) -> bool:
    """Whether ``rule`` has content in ``cell``.

    Parameters
    ----------
    rule:
        The invariant under question.
    cell:
        The cell about to run.

    Returns
    -------
    bool
        ``True`` when the rule must examine at least one item in this cell.

    Raises
    ------
    ValueError
        If ``rule`` is not one this specification defines.
    """
    match rule:
        case Rule.FIELD:
            return not cell.is_silent
        case Rule.LITERAL | Rule.LINES | Rule.TIME | Rule.MODE:
            return True
        case Rule.HOOK:
            return cell.hook is matrix.HookKind.MIXED
        case Rule.ORDER:
            return cell.mode.line_callback and cell.hook in {
                matrix.HookKind.SYNC,
                matrix.HookKind.MIXED,
            }
        case _:
            msg = f"unknown rule: {rule!r}"
            raise ValueError(msg)


def attribute(event: ExecEvent, expectation: Expectation) -> int | None:
    """Return which stage an event belongs to, or ``None`` if it cannot be told.

    Attribution uses only what is *not* under test at the moment the event is
    placed, so no check is circular (D10). A line event is attributed by its
    line text, which the workload makes unique per (stage, stream). Every
    other event is attributed by its argv, which the workload makes unique per
    stage. Neither ``exec_id`` nor a stage tag is read here: those are then
    checked against this attribution instead of deciding it.

    An event that attributes to no stage is itself a violation — the run
    emitted something the workload cannot explain.

    Parameters
    ----------
    event:
        The event to place.
    expectation:
        The cell's fixed expectations.

    Returns
    -------
    int | None
        The stage index, or ``None`` when the event cannot be attributed.
    """
    if str(event.phase) in _LINE_PHASES and event.line is not None:
        matches = [
            stage.index
            for stage in expectation.stages
            if event.line in {*stage.stdout, *stage.stderr}
        ]
        return matches[0] if len(matches) == 1 else None
    matches = [
        stage.index for stage in expectation.stages if tuple(event.argv) == stage.argv
    ]
    return matches[0] if len(matches) == 1 else None


def _grouped(
    events: cabc.Sequence[ExecEvent],
    stage: int,
    expectation: Expectation,
) -> dict[str, list[ExecEvent]]:
    """Group one stage's events by phase, preserving order."""
    grouped: dict[str, list[ExecEvent]] = {}
    for event in events:
        if attribute(event, expectation) != stage:
            continue
        grouped.setdefault(str(event.phase), []).append(event)
    return grouped


@dc.dataclass(frozen=True, slots=True)
class _Finding:
    """One violation before its values are rendered.

    The rules build these, and ``_report`` renders them once. Keeping the raw
    values until then avoids rendering a value the caller may not inspect.
    """

    rule: Rule
    field: str
    location: str
    expected: object
    actual: object


def _render_finding(finding: _Finding) -> Violation:
    """Render one finding as a ``Violation`` with both values as strings."""
    return Violation(
        rule=finding.rule,
        field=finding.field,
        location=finding.location,
        expected=repr(finding.expected),
        actual=repr(finding.actual),
    )


@dc.dataclass(frozen=True, slots=True)
class _Location:
    """Where one event sat in a run: its hook, stage, phase, and position.

    Bundled so the rules that compare events take one argument rather than
    four, and so a finding's location is rendered the same way everywhere.
    """

    hook: str
    stage: int | None
    phase: str
    index: int = 0

    def render(self) -> str:
        """Render the location for a violation.

        Returns
        -------
        str
            The hook, stage, phase, and index, with an absent stage spelled out.
        """
        stage_text = "unattributed" if self.stage is None else str(self.stage)
        return (
            f"hook={self.hook} stage={stage_text} phase={self.phase} index={self.index}"
        )
