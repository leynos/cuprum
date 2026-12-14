"""The lines, time, hook, order, and mode rules.

Each rule returns the findings it produced and the number of items it examined,
so a rule that silently stopped examining its subject is caught. The types and
fixed expectations they are judged against live in
:mod:`tests.helpers.event_parity.spec`; the field and literal rules, which share
their own helpers, live in :mod:`tests.helpers.event_parity.field_rules`.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from tests.helpers.event_parity import matrix
from tests.helpers.event_parity.spec import (
    _BASE_LIFECYCLE,
    _LINE_PHASES,
    _PHASE_MEMBERS,
    _WALL_CLOCK_FLOOR,
    Expectation,
    Rule,
    _Finding,
    _grouped,
    _Location,
    _stage_count,
    attribute,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent
    from tests.helpers.event_parity.runner import CellRun, JournalEntry


def _lines_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Each hook's lines must be the literal lines, once each, in order.

    Each stage must also emit exactly one ``plan``, ``start``, and ``exit``,
    and one ``settled`` where the tree declares that phase. The awaitable hook
    parks past ``exit``, so these counts are also the waiting check: a run that
    did not wait for its hooks would report fewer records than it should.

    Returns
    -------
    tuple[list[_Finding], int]
        The lines and lifecycle counts that diverged, and the number examined.
    """
    violations: list[_Finding] = []
    examined = 0
    expectation = run.expectation
    for hook, events in run.events_by_hook.items():
        for stage in range(_stage_count(run.cell)):
            view = _StageView(
                hook=hook, stage=stage, grouped=_grouped(events, stage, expectation)
            )
            found, count = _lines_findings_for_stage(view, expectation)
            violations.extend(found)
            examined += count
    return violations, examined


@dc.dataclass(frozen=True, slots=True)
class _StageView:
    """One stage's events for one hook, grouped by phase, plus its identity."""

    hook: str
    stage: int
    grouped: cabc.Mapping[str, list[ExecEvent]]

    def location(self, phase: str) -> str:
        """Render this stage's location for a finding at ``phase``.

        Returns
        -------
        str
            The hook, stage, and phase.
        """
        return f"hook={self.hook} stage={self.stage} phase={phase}"


def _lines_findings_for_stage(
    view: _StageView,
    expectation: Expectation,
) -> tuple[list[_Finding], int]:
    """Check one stage's line text and its lifecycle counts for one hook.

    Returns
    -------
    tuple[list[_Finding], int]
        The divergences and the number of checks examined.
    """
    violations = [
        finding
        for phase in ("stdout", "stderr")
        if (finding := _line_finding(view, phase, expectation)) is not None
    ]
    settled = ("settled",) if "settled" in _PHASE_MEMBERS else ()
    violations.extend(
        finding
        for phase in (*_BASE_LIFECYCLE, *settled)
        if (finding := _phase_finding(view, phase)) is not None
    )
    examined = 2 + len(_BASE_LIFECYCLE) + len(settled)
    return violations, examined


def _line_finding(
    view: _StageView,
    phase: str,
    expectation: Expectation,
) -> _Finding | None:
    """Return the finding for one phase's line text, or ``None`` if it matches."""
    expected = _literal_lines(expectation, view.stage, phase)
    observed = tuple(
        typ.cast("str", event.line) for event in view.grouped.get(phase, [])
    )
    if observed == expected:
        return None
    return _Finding(
        rule=Rule.LINES,
        field="line",
        location=view.location(phase),
        expected=expected,
        actual=observed,
    )


def _phase_finding(view: _StageView, phase: str) -> _Finding | None:
    """Return the finding when a lifecycle phase occurs other than once."""
    count = len(view.grouped.get(phase, []))
    if count == 1:
        return None
    return _Finding(
        rule=Rule.LINES,
        field="phase",
        location=view.location(phase),
        expected=1,
        actual=count,
    )


def _literal_lines(
    expectation: Expectation,
    stage: int,
    phase: str,
) -> tuple[str, ...]:
    """Return the lines one (stage, phase) must deliver, or none if silent."""
    if expectation.is_silent:
        return ()
    if stage >= len(expectation.stages):
        return ()
    return getattr(expectation.stages[stage], phase)


def _time_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Check each event's timestamp is its own fresh reading of the wall clock.

    A line event's ``timestamp`` is a reading of the injected wall clock,
    distinct within its hook and strictly increasing within a (stage, stream).
    The readings no event carries number one per stage and equal the results'
    ``started_at`` values.

    Returns
    -------
    tuple[list[_Finding], int]
        The timestamps that broke the invariant, and the number of events seen.
    """
    violations: list[_Finding] = []
    examined = 0
    readings = set(run.clock_readings)
    expectation = run.expectation
    for hook, events in run.events_by_hook.items():
        # Distinctness is per hook: a mixed cell's two hooks are handed the
        # *same* event object, so the same reading appearing under both is the
        # contract, not a reused reading.
        found, count = _time_rule_for_hook(hook, events, readings, expectation)
        violations.extend(found)
        examined += count
    return violations, examined


def _time_rule_for_hook(
    hook: str,
    events: cabc.Sequence[ExecEvent],
    readings: cabc.Set[float],
    expectation: Expectation,
) -> tuple[list[_Finding], int]:
    """Check one hook's timestamps are fresh, distinct, and increasing per stream."""
    violations: list[_Finding] = []
    seen: set[float] = set()
    previous: dict[tuple[int | None, str], float] = {}
    for index, event in enumerate(events):
        stage_index = attribute(event, expectation)
        where = _Location(hook, stage_index, str(event.phase), index)
        stamp = event.timestamp
        violations.extend(_timestamp_findings(stamp, readings, seen, where))
        seen.add(stamp)
        if str(event.phase) in _LINE_PHASES:
            key = (stage_index, str(event.phase))
            last = previous.get(key)
            if last is not None and stamp <= last:
                violations.append(
                    _Finding(
                        rule=Rule.TIME,
                        field="timestamp",
                        location=where.render(),
                        expected=f"> {last!r}",
                        actual=stamp,
                    )
                )
            previous[key] = stamp
    return violations, len(events)


def _timestamp_findings(
    stamp: float,
    readings: cabc.Set[float],
    seen: cabc.Set[float],
    where: _Location,
) -> cabc.Iterator[_Finding]:
    """Yield a finding for a timestamp that is not fresh and distinct.

    Yields
    ------
    _Finding
        One finding if the stamp is not a reading, and one if it repeats.
    """
    if stamp not in readings:
        # A monotonic reading sits near zero, far below the wall clock's epoch
        # base, so it is reported by name rather than only as "not a reading".
        detail = (
            "a reading of the run's wall clock, not its monotonic clock"
            if stamp < _WALL_CLOCK_FLOOR
            else "a reading of the run's wall clock"
        )
        yield _Finding(
            rule=Rule.TIME,
            field="timestamp",
            location=where.render(),
            expected=detail,
            actual=stamp,
        )
    if stamp in seen:
        yield _Finding(
            rule=Rule.TIME,
            field="timestamp",
            location=where.render(),
            expected="a reading no other event carries",
            actual=stamp,
        )


def _hook_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Both hooks of a mixed cell must receive the same event objects."""
    examined = 0
    if run.cell.hook is not matrix.HookKind.MIXED:
        return [], 0
    left = run.events_by_hook.get("sync", ())
    right = run.events_by_hook.get("awaitable", ())
    violations: list[_Finding] = []
    for index, (first, second) in enumerate(zip(left, right, strict=False)):
        examined += 1
        if first is not second:
            violations.append(
                _Finding(
                    rule=Rule.HOOK,
                    field="event",
                    location=f"index={index}",
                    expected="the same event object both hooks received",
                    actual="distinct objects",
                )
            )
    if len(left) != len(right):
        violations.append(
            _Finding(
                rule=Rule.HOOK,
                field="count",
                location="whole run",
                expected=len(left),
                actual=len(right),
            )
        )
    return violations, examined


def _order_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """With a synchronous hook and a callback, each line reaches hook then callback."""
    violations: list[_Finding] = []
    examined = 0
    journal = run.journal
    index = 0
    while index < len(journal):
        entry = journal[index]
        if entry.source != "hook":
            index += 1
            continue
        examined += 1
        following = journal[index + 1] if index + 1 < len(journal) else None
        if not _callback_follows(entry, following):
            expected = f"callback({entry.stream}, {entry.text!r}) right after the hook"
            violations.append(
                _Finding(
                    rule=Rule.ORDER,
                    field="order",
                    location=f"journal={index}",
                    expected=expected,
                    actual="no matching callback followed",
                )
            )
        index += 1
    return violations, examined


def _callback_follows(
    hook_entry: JournalEntry,
    following: JournalEntry | None,
) -> bool:
    """Whether the journal entry after a hook is its matching callback."""
    return (
        following is not None
        and following.source == "callback"
        and following.text == hook_entry.text
        and following.stream == hook_entry.stream
    )
