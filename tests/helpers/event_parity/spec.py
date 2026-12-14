"""The event-payload specification's vocabulary and its fixed expectations.

This module holds what a *rule* is judged against rather than the rules
themselves: the ``Rule`` and ``Violation`` types, the ``Expectation`` that fixes
every literal a run must produce, the ``_Finding`` a rule reports, and the
attribution that places an event in a stage without reading the field a rule is
about to judge. The rules live in :mod:`tests.helpers.event_parity.rules`; the
``check`` entry point is in :mod:`tests.helpers.event_parity.checks`.
"""

from __future__ import annotations

import dataclasses as dc
import enum
import os
import sys
import typing as typ
from pathlib import Path

from cuprum.events import ExecEvent, ExecPhase
from tests.helpers.event_parity import matrix, workload

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from tests.helpers.event_parity.runner import StageWitness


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

    """

    index: int
    argv: tuple[str, ...]
    pid: int | None
    stdout: tuple[str, ...]
    stderr: tuple[str, ...]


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


def _stage_count(cell: matrix.Cell) -> int:
    """Return how many stages a cell's subject runs.

    Returns
    -------
    int
        The number of children the cell spawns.
    """
    return workload.stage_count(cell.subject.value)


def _stage_lines(
    subject: str,
    stage: int,
    stream: str,
) -> tuple[str, ...]:
    """Return the lines one (stage, stream) delivers as *line events*.

    A pipeline's interior stdout is relayed into the next stage and discarded
    there, so it produces no line event even though the child wrote it.

    Returns
    -------
    tuple[str, ...]
        The lines this (stage, stream) must deliver as line events.
    """
    interior_stdout = (
        subject == matrix.Subject.PIPELINE.value and stage == 0 and stream == "stdout"
    )
    if interior_stdout:
        return ()
    return workload.literal_lines(subject, stage)[stream]


def build_expectation(
    cell: matrix.Cell,
    workdir: Path,
    scripts: cabc.Sequence[str],
    witnesses: cabc.Sequence[StageWitness],
) -> Expectation:
    """Build the literal expectation for one completed cell.

    Parameters
    ----------
    cell:
        The cell that ran.
    workdir:
        The directory the children ran in.
    scripts:
        The ``-c`` scripts, one per stage, in stage order.
    witnesses:
        The witnesses the children wrote, in stage order.

    Returns
    -------
    Expectation
        The literals every emitted event is judged against.
    """
    program = str(Path(sys.executable))
    subject = cell.subject.value
    witness_pids = [witness.pid for witness in witnesses]
    stages = tuple(
        StageExpectation(
            index=index,
            argv=(program, "-I", "-c", script),
            pid=witness_pids[index] if index < len(witness_pids) else None,
            stdout=_stage_lines(subject, index, "stdout"),
            stderr=_stage_lines(subject, index, "stderr"),
        )
        for index, script in enumerate(scripts)
    )
    return Expectation(
        program=program,
        project="runtime-tests",
        cwd=Path(os.path.realpath(workdir)),
        env={workload.PARITY_VARIABLE: workload.PARITY_VALUE},
        capture_mode="bytes" if cell.is_byte_mode else "text",
        tags={
            "project": "runtime-tests",
            "capture": cell.mode.capture,
            "echo": cell.mode.echo,
            "echo_stdout": cell.mode.echo,
            "echo_stderr": cell.mode.echo,
        },
        is_silent=cell.is_silent,
        stages=stages,
    )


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

    Attribution uses only what is *not* under test at that moment, so no check
    is circular. A pipeline event carries ``pipeline_stage_index`` in its tags.
    A line event is attributed by its line text, which the workload makes unique
    per (stage, stream). A lifecycle event is attributed by its argv, which the
    workload makes unique per stage. An event that attributes to no stage is
    itself a violation — the run emitted something the workload cannot explain.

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
    tags = event.tags
    tag = tags.get("pipeline_stage_index") if hasattr(tags, "get") else None
    if tag is not None:
        return int(typ.cast("int", tag))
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
