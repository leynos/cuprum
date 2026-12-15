"""The measurement layer behind ``bench_timeout_completion``.

A phase trace turns the lifecycle events one Cuprum run emits into a record of
interval durations, and several records into a summary. That work — recording
stamps, building one record's deltas, and summarizing a set of them — is pure
once the stamps exist, and it is separable from the code that spawns children
and parses a command line. Splitting it here keeps the CLI module within the
repository's per-file line ceiling and lets the arithmetic be tested without
running a process.

The intervals a record reports are a *partition* of the whole call: the opening
interval from the wall-clock call start to the child's ``start`` event, every
gap between consecutive phase stamps, and the closing interval to the call's
return. The one place the stamps do not separate two things is expiry: Cuprum
emits its ``timeout`` event after the child is terminated, so
``budget_to_timeout`` is the combined expiry-plus-teardown interval. That limit
is documented where the value is produced rather than hidden here.
"""

from __future__ import annotations

import dataclasses as dc
import statistics
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent as _ExecEvent


# The lifecycle phases this tool reports. ``timeout`` is emitted *after* the
# child has been terminated, not at the instant expiry was first handled, so
# ``budget_to_timeout`` below is the combined interval — budget expiry plus
# teardown — and cannot separate the two. The evidence document records that
# limitation. ``exit`` is the child's exit event and ``settled`` the terminal
# outcome; the rest bracket the run so a reader can see where the time went.
_PHASES = ("plan", "start", "timeout", "exit", "settled")


class _PhaseRecorder:
    """An ``sh.observe()`` hook that stamps each lifecycle phase once.

    It keeps only ``(phase, timestamp)`` pairs, and only for the phases in
    :data:`_PHASES`. Bounded deliberately: an observe hook sees every event a
    run emits, including per-line ones for a chatty child, and this tool must
    not accumulate them.
    """

    def __init__(self) -> None:
        """Start with no recorded phases."""
        self.stamps: list[tuple[str, float]] = []

    def __call__(self, event: _ExecEvent) -> None:
        """Record the phase and timestamp of a lifecycle event."""
        if event.phase in _PHASES:
            self.stamps.append((event.phase, event.timestamp))

    def first(self, phase: str) -> float | None:
        """Return the first instant recorded for *phase*, or ``None``."""
        return next((at for name, at in self.stamps if name == phase), None)


@dc.dataclass(frozen=True, slots=True)
class _RunSpan:
    """The whole-call boundaries and outcome one run recorded.

    Grouped so :func:`_record` takes the stamps and this span rather than four
    loose values, two of which are floats that mean opposite ends of the call
    and would be silently swappable positionally.
    """

    started_wall: float
    finished_wall: float
    outcome: str
    ready: bool


def _record(
    recorder: _PhaseRecorder,
    span: _RunSpan,
) -> dict[str, object]:
    """Turn one run's phase stamps into a record with its phase deltas.

    The deltas are a partition of ``whole_call_s``: the opening interval from
    the wall-clock call start to the child's ``start`` event, the execution
    interval, the closing interval from the child's exit to the call's return
    (via the settle stamp when present), and nothing else. ``span.ready``
    records whether an immune child reached its ignore handler before any
    termination, so a run that did not cannot be mistaken for one that
    exercised the escalation allowance.

    The execution interval is split differently depending on whether the run
    timed out, and exactly one of the two shapes is populated. A run that
    reached ``timeout`` reports ``budget_to_timeout_s`` plus
    ``timeout_to_exit_s``; a run that exited without one reports the single
    ``start_to_exit_s``. Both satisfy ``applicable intervals sum to
    whole_call_s``, which :func:`applicable_interval_total` makes checkable, so
    a normal ``noop`` run is partitioned just as a timed-out one is rather than
    leaving a gap where the timeout stamp would have been.

    Returns
    -------
    dict[str, object]
        One run's record: its outcome, readiness, whole-call duration, the
        interval fields (``None`` where a boundary was not reached), and the
        raw phase stamps.
    """
    started_wall = span.started_wall
    finished_wall = span.finished_wall
    start = recorder.first("start")
    timeout = recorder.first("timeout")
    exit_at = recorder.first("exit")
    settled = recorder.first("settled")

    def _since(origin: float | None, target: float | None) -> float | None:
        """Return the gap between two stamps when both exist."""
        if origin is None or target is None:
            return None
        return target - origin

    timed_out = timeout is not None
    return {
        "outcome": span.outcome,
        "ready": span.ready,
        "whole_call_s": finished_wall - started_wall,
        # From the wall-clock call start to the child's own start event: the
        # cost of spawning and announcing the child, which the earlier draft
        # silently dropped from the breakdown.
        "call_to_start_s": None if start is None else start - started_wall,
        # The timed-out shape: start -> timeout -> exit. Both are ``None`` for
        # a run that never timed out.
        "budget_to_timeout_s": _since(start, timeout),
        "timeout_to_exit_s": _since(timeout, exit_at),
        # The did-not-time-out shape: one start -> exit interval, so a normal
        # run's execution time is still on the timeline. It is ``None`` for a
        # timed-out run, whose execution is covered by the two fields above.
        "start_to_exit_s": None if timed_out else _since(start, exit_at),
        "exit_to_settled_s": _since(exit_at, settled),
        "settled_to_return_s": None if settled is None else finished_wall - settled,
        "phases": {name: recorder.first(name) for name in _PHASES},
    }


def applicable_interval_total(record: cabc.Mapping[str, object]) -> float:
    """Sum the interval fields that apply to one run's record.

    Exactly one execution shape is populated — the split deadline pair for a
    timed-out run, or ``start_to_exit_s`` for one that was not — so summing
    every interval field would double-count in one case and miss the interval
    in the other. This picks the applicable set and adds it, giving the figure
    that must equal ``whole_call_s``.

    Parameters
    ----------
    record:
        One run's record, as :func:`_record` produced it.

    Returns
    -------
    float
        The sum of the interval fields present for this run's shape. A field
        that is ``None`` — a phase the run did not reach — contributes zero.
    """
    total = 0.0
    for field in (
        "call_to_start_s",
        "budget_to_timeout_s",
        "timeout_to_exit_s",
        "start_to_exit_s",
        "exit_to_settled_s",
        "settled_to_return_s",
    ):
        value = record.get(field)
        if value is not None:
            total += typ.cast("float", value)
    return total


def _summarize(
    records: cabc.Sequence[cabc.Mapping[str, object]],
) -> dict[str, object]:
    """Summarize the numeric fields of *records* with counts and spread.

    A read-only ``Mapping`` rather than ``dict``: the function only reads, and a
    caller's records may be typed more narrowly than ``object`` (a
    ``dict[str, float]`` from a test, say). ``dict`` is invariant in its value
    type, so accepting ``dict`` would force those callers to widen a mapping
    they never mutate.

    Returns
    -------
    dict[str, object]
        The record count, and for each numeric field either a summary (its own
        count, mean, median, minimum, maximum and spread) or ``None`` when no
        record reached it.
    """
    numeric = (
        "whole_call_s",
        "call_to_start_s",
        "budget_to_timeout_s",
        "timeout_to_exit_s",
        "start_to_exit_s",
        "exit_to_settled_s",
        "settled_to_return_s",
    )
    summary: dict[str, object] = {"count": len(records)}
    for field in numeric:
        # ``.get`` rather than indexing: a record produced by an older run, or
        # one assembled by a caller that only reached the phases it cared
        # about, must contribute to the fields it has and simply be absent from
        # the rest. Indexing would turn a partial record into a crash, which is
        # the opposite of what an evidence tool should do.
        values = [
            typ.cast("float", reading)
            for record in records
            if (reading := record.get(field)) is not None
        ]
        if not values:
            summary[field] = None
            continue
        summary[field] = {
            "n": len(values),
            "mean": statistics.mean(values),
            "median": statistics.median(values),
            "min": min(values),
            "max": max(values),
            "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
        }
    return summary


__all__ = [
    "_PHASES",
    "_PhaseRecorder",
    "_RunSpan",
    "_record",
    "_summarize",
    "applicable_interval_total",
]
