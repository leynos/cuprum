"""The time rule: wall-clock readings, the results' starts, and ``at`` stamps.

Split from :mod:`tests.helpers.event_parity.rules` so each module stays within
the repository's file-size ceiling. Six clauses are checked, per Table 2 of the
plan: T1 every timestamp is a wall-clock reading, T2 each emission takes a
fresh reading, T3 timestamps increase per (stage, stream), T4 the readings no
event carries are one per stage and equal the results' ``started_at`` values,
T5 a callback's ``LineEvent.at`` is non-negative and non-decreasing per
(stage, stream), and T6 the k-th emission carries the k-th post-spawn reading.
A line-stream run is judged by T4 like every other subject once the tree under
test carries the spawn wall-clock reading on its line-stream run record; trees
that predate that record are checked only for stray readings.
"""

from __future__ import annotations

import collections
import dataclasses as dc
import math
import typing as typ

from tests.helpers.event_parity import matrix
from tests.helpers.event_parity.expectation import _stage_count
from tests.helpers.event_parity.spec import (
    _LINE_PHASES,
    _WALL_CLOCK_FLOOR,
    Expectation,
    Rule,
    _Finding,
    _Location,
    attribute,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent
    from cuprum.lines import LineEvent
    from tests.helpers.event_parity.runner import CellRun


def _time_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Check the wall-clock readings, the results' ``started_at``, and ``at``.

    Six clauses are checked here, per Table 2 of the plan: every timestamp is
    a reading of the injected wall clock (T1); each emission takes a fresh
    reading, so distinct events carry distinct readings (T2); readings are
    taken at emission, so a (stage, stream)'s timestamps strictly increase
    (T3); the readings no event carries number exactly one per stage and equal
    the result's ``started_at`` values (T4); a callback's ``LineEvent.at`` is
    non-negative and non-decreasing within each (stage, stream), measured from
    that stage's own start (T5); and the k-th emission carries the k-th reading
    (T6), so a swap between two events is caught even though it leaves every
    multiset above unchanged.

    A line-stream run is held to T4 like every other subject on a tree whose
    line-stream run record carries the spawn wall-clock reading. A tree that
    predates that record publishes no spawn-time reading and a placeholder
    start, so its line-stream run has nothing for T4 to compare and is checked
    only for stray readings.

    Returns
    -------
    tuple[list[_Finding], int]
        The timestamps and clock readings that broke the invariant, and the
        number of items examined.
    """
    violations: list[_Finding] = []
    examined = 0
    readings = set(run.clock_readings)
    expectation = run.expectation
    emission = _emission_readings(run)
    for hook, events in run.events_by_hook.items():
        # Distinctness is per hook: a mixed cell's two hooks are handed the
        # *same* event object, so the same reading appearing under both is the
        # contract, not a reused reading.
        found, count = _time_rule_for_hook(hook, events, readings, expectation)
        violations.extend(found)
        examined += count
        found, count = _association_rule(hook, events, emission)
        violations.extend(found)
        examined += count
    carried = {
        event.timestamp for events in run.events_by_hook.values() for event in events
    }
    found, count = _start_readings_rule(run, carried)
    violations.extend(found)
    examined += count
    found, count = _line_stamps_rule(run)
    violations.extend(found)
    examined += count
    return violations, examined


def _readings_outside(run: CellRun, carried: cabc.Set[float]) -> list[float]:
    """Return the clock readings that events do not carry, in taken order.

    Returns
    -------
    list[float]
        Each reading the events do not carry, in the order the clock took it.
    """
    remaining = collections.Counter(run.clock_readings)
    for reading in carried:
        if remaining.get(reading):
            remaining[reading] -= 1
    return [reading for reading in run.clock_readings if remaining[reading]]


def _lines_start_is_recorded() -> bool:
    """Whether the tree under test records a spawn wall-clock start for lines.

    The line-stream run record carries the wall-clock reading sampled at spawn
    only on trees that stamp it. Older trees keep the ``_LineStreamRun`` without
    that field and publish the ``CommandResult.started_at`` default, so the
    harness can tell from the declaration whether T4's start comparison
    applies.

    Returns
    -------
    bool
        ``True`` when ``_LineStreamRun`` declares ``wall_clock_started_at``.
    """
    from cuprum._line_stream.line_queue import _LineStreamRun

    return any(
        field.name == "wall_clock_started_at" for field in dc.fields(_LineStreamRun)
    )


def _expected_starts(run: CellRun) -> list[float]:
    """Return the start readings this subject's results must publish, in order.

    Returns
    -------
    list[float]
        ``started_at`` in stage order. A line-stream run on a tree that
        publishes no spawn wall-clock reading contributes an empty list, since
        it has no reading for T4 to compare.
    """
    if run.cell.subject is matrix.Subject.LINES and not _lines_start_is_recorded():
        return []
    return list(run.started_at)


def _emission_readings(run: CellRun) -> list[float]:
    """Return the wall-clock readings in emission order, spawn reads removed.

    The injected clock records every reading in the order it was taken, so the
    readings that remain after the per-stage spawn reads are exactly the
    readings each emission took, in the order the emissions happened. A spawn
    read is identified by its value, because the clock never repeats a reading.

    Returns
    -------
    list[float]
        The readings the run's events must carry, in emission order.
    """
    return _readings_outside(run, set(run.started_at))


def _association_rule(
    hook: str,
    events: cabc.Sequence[ExecEvent],
    emission: cabc.Sequence[float],
) -> tuple[list[_Finding], int]:
    """Check the k-th emission carries the k-th reading of the run's clock (T6).

    T1, T2, and T4 constrain each event's timestamp to *a* reading and the set
    of readings to the multiset the clock took, but two events that exchanged
    their readings leave all three satisfied. Only comparing the sequence,
    emission by emission, proves the reading an event carries is the one taken
    for that emission. The dispatcher calls a hook in emission order, and every
    recorder reserves its slot at call time, so a hook's recorded order is the
    emission order.

    Returns
    -------
    tuple[list[_Finding], int]
        One finding when the hook's stamps are not the emission readings in
        order, and the number of events examined.
    """
    stamps = [event.timestamp for event in events]
    if stamps == list(emission):
        return [], len(events)
    return (
        [
            _Finding(
                rule=Rule.TIME,
                field="timestamp",
                location=f"hook={hook} whole run",
                expected=list(emission),
                actual=stamps,
            )
        ],
        len(events),
    )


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


def _start_readings_rule(
    run: CellRun,
    carried: cabc.Set[float],
) -> tuple[list[_Finding], int]:
    """Check the readings no event carries are one per stage and the starts (T4).

    The only other wall-clock reads are one per stage, taken before the spawn,
    and they equal the results' ``started_at`` values. An extra read leaves a
    reading no event and no result accounts for; a read assigned to the wrong
    stage reorders the result values away from the stages.

    ``run.clock_readings`` is a multiset, so a reading taken twice leaves two
    entries and the extra one is visible. A line-stream run on a tree that
    records its spawn wall-clock reading is compared here like every other
    subject; a tree that predates that record takes no wall-clock reading
    before its spawn and publishes a placeholder start, so its run has nothing
    to compare and is checked only for stray readings.

    The comparison is by *position*, not as two sorted multisets. Every stage
    spawns once, in stage order, before any emission, so the unspent readings
    in clock order are exactly ``run.started_at`` in stage order. Sorting both
    sides would accept two stages exchanging their start timestamps, which is
    the defect this clause exists to catch: the readings would still be the
    right multiset, each one fresh, but attributed to the wrong stages.

    Returns
    -------
    tuple[list[_Finding], int]
        The readings that diverged, and the number of items examined.
    """
    unused = _readings_outside(run, carried)
    stages = _stage_count(run.cell)
    expected = _expected_starts(run)
    if unused == expected:
        return [], stages
    return (
        [
            _Finding(
                rule=Rule.TIME,
                field="started_at",
                location="whole run",
                expected=expected,
                actual=unused,
            )
        ],
        stages,
    )


def _line_stamps_rule(run: CellRun) -> tuple[list[_Finding], int]:
    """Check each ``LineEvent.at`` is non-negative and non-decreasing (T5).

    ``at`` is monotonic seconds from the stage's own start, and a pipeline
    delivers every stage's stderr to one callback, each measured from its own
    start. It is therefore ordered per (stage, stream), never per stream: a
    single stream ordering would fail correct code (``Surprises &
    discoveries``). A delivery that cannot be attributed to a stage is itself
    a violation.

    Returns
    -------
    tuple[list[_Finding], int]
        The stamps that broke the invariant, and the number of deliveries
        examined.
    """
    violations: list[_Finding] = []
    previous: dict[tuple[int | None, str], float] = {}
    expectation = run.expectation
    for index, line in enumerate(run.callback_lines):
        stage = _stage_for_callback(line, expectation)
        where = f"callback stage={stage} stream={line.stream} index={index}"
        # ``nan`` compares False against everything, so it would slip past both
        # the non-negative and the ordering check unless it is rejected first.
        if not math.isfinite(line.at):
            violations.append(
                _Finding(
                    rule=Rule.TIME,
                    field="at",
                    location=where,
                    expected="a finite number of seconds",
                    actual=line.at,
                )
            )
            continue
        if line.at < 0:
            violations.append(
                _Finding(
                    rule=Rule.TIME,
                    field="at",
                    location=where,
                    expected="non-negative seconds since the stage started",
                    actual=line.at,
                )
            )
        key = (stage, str(line.stream))
        last = previous.get(key)
        if last is not None and line.at < last:
            violations.append(
                _Finding(
                    rule=Rule.TIME,
                    field="at",
                    location=where,
                    expected=f">= {last!r}",
                    actual=line.at,
                )
            )
        previous[key] = line.at
    return violations, len(run.callback_lines)


def _stage_for_callback(
    line: LineEvent,
    expectation: Expectation,
) -> int | None:
    """Return the stage a callback delivery belongs to, from its text.

    A ``LineEvent`` carries no argv and no tags, so its text — unique per
    (stage, stream) in the workload — is the only non-circular attribution.

    Returns
    -------
    int | None
        The stage index, or ``None`` when no single stage explains the text.
    """
    matches = [
        stage.index
        for stage in expectation.stages
        if line.text in {*stage.stdout, *stage.stderr}
    ]
    return matches[0] if len(matches) == 1 else None
