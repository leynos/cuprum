"""The field and literal rules: what a line event must equal, and must say.

Two rules live here. The field rule compares every line event with its own
stage's ``start`` event outside the fields a line varies in, which catches a
field the emitter drops. The literal rule compares the fixed fields against the
workload's literals, which catches a field the emitter and ``emit`` got wrong
together — the only way an inverted tag is visible at all.
"""

from __future__ import annotations

import os
import typing as typ
from pathlib import Path

from tests.helpers.event_parity import workload
from tests.helpers.event_parity.expectation import _stage_count
from tests.helpers.event_parity.spec import (
    _EVENT_FIELDS,
    _HARNESS_TAGS,
    _LINE_PHASES,
    _LINE_SENSITIVE_FIELDS,
    Expectation,
    Rule,
    StageExpectation,
    _Finding,
    _grouped,
    _Location,
    attribute,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent
    from tests.helpers.event_parity.runner import CellRun, StageWitness


def _field_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Compare every line event with its own stage's ``start`` outside lines.

    ``start`` is built by the generic ``emit``, which neither optimization
    changed, so it is a trustworthy reference for the fields the emitter binds.
    Comparing against it catches a field the emitter drops; the literal rule
    catches a field both got wrong together. Because the field set is read off
    ``ExecEvent``, a field added later is covered without editing a list.

    Returns
    -------
    tuple[list[_Finding], int]
        The fields that diverged, and the number of line events examined.
    """
    violations: list[_Finding] = []
    examined = 0
    expectation = run.expectation
    for hook, events in run.events_by_hook.items():
        for stage in range(_stage_count(run.cell)):
            found, count = _field_rule_for_stage(hook, stage, events, expectation)
            violations.extend(found)
            examined += count
    return violations, examined


def _field_rule_for_stage(
    hook: str,
    stage: int,
    events: cabc.Sequence[ExecEvent],
    expectation: Expectation,
) -> tuple[list[_Finding], int]:
    """Compare one stage's line events with its ``start`` event."""
    grouped = _grouped(events, stage, expectation)
    starts = grouped.get("start", [])
    if not starts:
        return [], 0
    start = starts[0]
    violations: list[_Finding] = []
    examined = 0
    for phase in sorted(_LINE_PHASES):
        for index, event in enumerate(grouped.get(phase, [])):
            examined += 1
            where = _Location(hook=hook, stage=stage, phase=phase, index=index)
            violations.extend(_compare_with_start(event, start, where))
    return violations, examined


def _compare_with_start(
    event: ExecEvent,
    start: ExecEvent,
    where: _Location,
) -> cabc.Iterator[_Finding]:
    """Yield one finding per field a line event reports differently from ``start``.

    Yields
    ------
    _Finding
        One finding per field that diverged.
    """
    for name in _EVENT_FIELDS:
        if name in _LINE_SENSITIVE_FIELDS:
            continue
        actual = getattr(event, name)
        expected = getattr(start, name)
        if actual != expected:
            yield _Finding(
                rule=Rule.FIELD,
                field=name,
                location=where.render(),
                expected=expected,
                actual=actual,
            )


def _literal_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Check fixed fields against the run's own literals, not only against ``start``.

    The witness also proves the child really ran in ``cwd`` under ``env``:
    without it, a run whose overlay was dropped before spawn could still emit
    the overlay on its events and pass the ``env`` comparison.

    Returns
    -------
    tuple[list[_Finding], int]
        The fixed fields that diverged, and the number examined.
    """
    expectation = run.expectation
    witness_findings = _witness_findings(run, expectation)
    event_findings, examined = _event_literal_findings(run, expectation)
    examined += 2 * len(expectation.stages)
    return witness_findings + event_findings, examined


def _witness_findings(run: CellRun, expectation: Expectation) -> list[_Finding]:
    """Check each witness proves the child ran in ``cwd`` under ``env``."""
    findings: list[_Finding] = []
    real_cwd = Path(os.path.realpath(expectation.cwd))
    expected_parity = expectation.env[workload.PARITY_VARIABLE]
    for stage in expectation.stages:
        witness = _witness_for(run, stage.index)
        if witness is None:
            continue
        if Path(witness.cwd) != real_cwd:
            findings.append(
                _Finding(
                    rule=Rule.LITERAL,
                    field="cwd",
                    location=f"stage={stage.index} witness",
                    expected=str(expectation.cwd),
                    actual=witness.cwd,
                )
            )
        if witness.parity != expected_parity:
            findings.append(
                _Finding(
                    rule=Rule.LITERAL,
                    field="env",
                    location=f"stage={stage.index} witness",
                    expected=expected_parity,
                    actual=witness.parity,
                )
            )
    return findings


def _event_literal_findings(
    run: CellRun,
    expectation: Expectation,
) -> tuple[list[_Finding], int]:
    """Check every event's fields against their literals, and its attribution."""
    findings: list[_Finding] = []
    examined = 0
    for hook, events in run.events_by_hook.items():
        for event in events:
            found, count = _literal_findings_for_event(hook, event, expectation)
            findings.extend(found)
            examined += count
    return findings, examined


def _literal_findings_for_event(
    hook: str,
    event: ExecEvent,
    expectation: Expectation,
) -> tuple[list[_Finding], int]:
    """Check one event's literals and attribution.

    Returns
    -------
    tuple[list[_Finding], int]
        The fields that diverged, and the number of fields examined. An
        unattributable event yields one finding and examines no fields.
    """
    stage_index = attribute(event, expectation)
    if stage_index is None:
        return ([_unattributed(hook, event)], 0)
    stage = expectation.stages[stage_index]
    findings: list[_Finding] = []
    examined = 0
    for name, expected in _literals(event, expectation, stage):
        examined += 1
        actual = getattr(event, name)
        if actual != expected:
            findings.append(
                _Finding(
                    rule=Rule.LITERAL,
                    field=name,
                    location=f"hook={hook} stage={stage_index} phase={event.phase}",
                    expected=expected,
                    actual=actual,
                )
            )
    return findings, examined


def _unattributed(hook: str, event: ExecEvent) -> _Finding:
    """Return the finding for an event no single stage explains."""
    return _Finding(
        rule=Rule.LITERAL,
        field="stage",
        location=f"hook={hook} phase={event.phase}",
        expected="an event attributable to exactly one stage",
        actual=f"argv={event.argv!r} line={event.line!r}",
    )


def _witness_for(run: CellRun, stage: int) -> StageWitness | None:
    """Return the witness a stage's child wrote, or ``None``."""
    if stage >= len(run.witnesses):
        return None
    return run.witnesses[stage]


# Each fixed field, the condition under which the tree declares it, and how to
# read its expected value. One table per field keeps the literal rule from
# growing a branch for every field the plan names, and lets a tree that
# predates a field simply not declare it.
_LITERAL_FIELDS: tuple[
    tuple[str, cabc.Callable[[Expectation, StageExpectation, ExecEvent], object]], ...
] = (
    ("program", lambda exp, _stage, _event: exp.program),
    ("argv", lambda _exp, stage, _event: stage.argv),
    ("cwd", lambda exp, _stage, _event: exp.cwd),
    ("env", lambda exp, _stage, _event: dict(exp.env)),
    ("project", lambda exp, _stage, _event: exp.project),
    ("env_mode", lambda exp, _stage, _event: exp.env_mode),
    ("capture_mode", lambda exp, _stage, _event: exp.capture_mode),
    ("tags", lambda exp, stage, event: _expected_tags(event, exp, stage)),
    ("pid", lambda _exp, stage, event: _expected_pid(event, stage)),
)


def _literals(
    event: ExecEvent,
    expectation: Expectation,
    stage: StageExpectation,
) -> cabc.Iterator[tuple[str, object]]:
    """Yield each fixed field this event carries and its literal value.

    A field the tree under test does not declare is skipped, so the same
    expectation judges a tree that predates ``capture_mode``.

    Yields
    ------
    tuple[str, object]
        One field name and the literal value it must carry.
    """
    declared = set(_EVENT_FIELDS)
    for name, resolve in _LITERAL_FIELDS:
        if name in declared:
            yield (name, resolve(expectation, stage, event))


def _expected_tags(
    event: ExecEvent,
    expectation: Expectation,
    stage: StageExpectation,
) -> dict[str, object]:
    """Return the whole tag payload an event must carry, as literals.

    The workload's tags are exactly the base stage tags — project, capture,
    echo, and the per-stream echo spellings — plus the pipeline's stage
    indices. The pipeline indices are literals from the stage expectation, not
    a copy of the event's own tag; otherwise a wrong ``pipeline_stages`` value
    would be checked against itself. The harness's own instrumentation tag is
    the one value copied, because it describes the harness rather than the run
    under test.

    Returns
    -------
    dict[str, object]
        The tags the event must carry.
    """
    # A pipeline stage's tags must carry the literal index and width even when
    # the event under test says something else. Building the pipeline half from
    # the stage expectation is what makes an inverted ``pipeline_stages`` on
    # every phase visible; copying it from the event would check it against
    # itself (D10).
    merged = dict(expectation.tags)
    if stage.pipeline_tags is not None:
        merged.update(stage.pipeline_tags)
    for key in _HARNESS_TAGS:
        if key in event.tags:
            merged[key] = event.tags[key]
    return merged


def _expected_pid(event: ExecEvent, stage: StageExpectation) -> int | None:
    """Return the pid an event of ``stage`` at this phase must carry.

    Returns
    -------
    int | None
        ``None`` on ``plan``, the stage's witness pid otherwise.
    """
    if event.phase == "plan":
        return None
    return stage.pid
