"""Metric-operation planning for the Prometheus-style metrics adapter.

This module holds the pure event-to-operation reducer behind
:class:`~cuprum.adapters.metrics_adapter.MetricsHook`: the single source of
truth for which counters and histogram observations each execution-event
phase yields. Keeping this planning logic separate from the collector-facing
API in :mod:`cuprum.adapters.metrics_adapter` lets the mapping be exercised
and verified without a collector, and keeps each module within the
project's line-count limit.
"""

from __future__ import annotations

import dataclasses as dc
import types
import typing as typ

from cuprum._reclaim_reporting import _teardown_operation_label
from cuprum.events import TerminalOutcome

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.events import ExecEvent


class _UnhandledMetricsPhaseError(ValueError):
    """Raised when metrics receive a phase outside the known event contract."""

    def __init__(self, phase: object) -> None:
        """Capture the unsupported phase and initialize its diagnostic."""
        self.phase = phase
        msg = f"Unhandled metrics phase: {phase}"
        super().__init__(msg)


@dc.dataclass(frozen=True, slots=True)
class _CounterOp:
    """A counter increment the metrics hook intends to apply."""

    name: str
    value: float
    #: Extra labels merged over the event's common ones. Only the resource
    #: operations set this: the accounting mode is meaningful for the resource
    #: metrics and would be an ``unknown``-valued column on every other one.
    labels: cabc.Mapping[str, str] = dc.field(default_factory=dict)


@dc.dataclass(frozen=True, slots=True)
class _HistogramOp:
    """A histogram observation the metrics hook intends to apply."""

    name: str
    value: float
    #: Extra labels, as on :class:`_CounterOp`.
    labels: cabc.Mapping[str, str] = dc.field(default_factory=dict)


type _MetricOp = _CounterOp | _HistogramOp

# Phases that map to a single unit-counter increment, keyed by event phase.
# Read-only, so the single source of truth for these metric names cannot be
# rewritten at runtime by an importing module.
_PHASE_COUNTERS: cabc.Mapping[str, str] = types.MappingProxyType({
    "start": "cuprum_executions_total",
    "stdout": "cuprum_stdout_lines_total",
    "stderr": "cuprum_stderr_lines_total",
    "stdin_error": "cuprum_stdin_errors_total",
    "stdio_error": "cuprum_stdio_errors_total",
    "timeout": "cuprum_timeouts_total",
    "teardown_error": "cuprum_teardown_errors_total",
    "capture_eof_grace_expired": "cuprum_capture_eof_grace_expired_total",
    "pipeline_fail_fast": "cuprum_pipeline_fail_fast_total",
    "settled": "cuprum_terminal_outcomes_total",
    # ``group_teardown`` is deliberately absent: its counter carries a bounded
    # outcome label, so it is built by ``_group_teardown_operations`` rather
    # than by the unit-counter path this mapping feeds. Listing it here as well
    # would give the metric name two definitions that could drift apart.
})

# The unit-counter phases whose counter describes the execution as a whole and
# therefore carries the effective execution modes. The stream, drain, and pipe
# counters deliberately do not: their volume is per-line or per-event, and
# multiplying every one of those series to repeat a per-execution constant
# would buy nothing an operator cannot read off ``cuprum_executions_total``.
_EXECUTION_MODE_PHASES: frozenset[str] = frozenset({"start"})


def _env_mode_label(event: ExecEvent) -> dict[str, str]:
    """Return the ``env_mode`` label for an event that records a policy.

    A bounded label by construction: :class:`~cuprum.context.env_overlay.EnvMode`
    is a closed three-value ``StrEnum`` resolved by production code, so no
    caller-supplied string can reach it. Absent rather than invented when an
    event carries no mode, so a hand-built event does not fabricate one.

    Returns
    -------
    dict[str, str]
        The ``env_mode`` label, or an empty mapping when the event records no
        mode, so callers may merge it unconditionally.
    """
    if event.env_mode is None:
        return {}
    # Rendered, not passed through, for the same reason as the resource mode
    # below: the label must be the plain string an operator filters on rather
    # than the member's ``repr``.
    return {"env_mode": str(event.env_mode)}


def _capture_mode_label(event: ExecEvent) -> dict[str, str]:
    """Return the ``capture_mode`` label for an event that records one.

    Bounded by construction, as :func:`_env_mode_label` is:
    :class:`~cuprum.events.CaptureMode` is a closed two-value ``StrEnum``
    resolved by production code, so no caller-supplied string can reach it.
    Without it a byte-exact run and a text run of the same command contribute
    to the same failure series, and the mode that hit a failure cannot be read
    off the metrics at all.

    Returns
    -------
    dict[str, str]
        The ``capture_mode`` label, or an empty mapping when the event records
        no mode, so callers may merge it unconditionally.
    """
    if event.capture_mode is None:
        return {}
    return {"capture_mode": str(event.capture_mode)}


def _execution_mode_labels(event: ExecEvent) -> dict[str, str]:
    """Return both per-execution mode labels for an event.

    The two modes travel together: each is a bounded policy name known before
    the child is spawned, and each describes the whole execution rather than one
    measurement, so any counter that carries one carries the other.

    Returns
    -------
    dict[str, str]
        Both labels, each omitted when the event records no such mode, so
        callers may merge the result unconditionally.
    """
    return {**_env_mode_label(event), **_capture_mode_label(event)}


def _resource_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Return the resource-measurement ops for a terminal ``exit`` event."""
    operations: list[_MetricOp] = []
    mode = event.resource_usage_mode
    if mode is None:
        return ()
    # Rendered, not passed through: the mode is a ``StrEnum``, and the label
    # must reach the collector as the plain string that appears in the series
    # an operator filters on rather than as the member's ``repr``.
    labels = {"resource_usage_mode": str(mode)}
    # The counter is emitted whenever a mode is recorded, the ``unavailable``
    # case included: that it is worth counting at all is the one signal a bare
    # absence of resource samples cannot carry.
    operations.append(
        _CounterOp("cuprum_resource_usage_measurements_total", 1.0, labels)
    )
    # Each figure yields a histogram only where it was actually measured, so an
    # unmeasured platform contributes no samples rather than a stream of zeros
    # that would drag every percentile toward it.
    if event.max_rss_bytes is not None:
        operations.append(
            _HistogramOp(
                "cuprum_child_max_rss_bytes",
                float(event.max_rss_bytes),
                labels,
            )
        )
    if event.user_cpu_seconds is not None:
        operations.append(
            _HistogramOp(
                "cuprum_child_user_cpu_seconds",
                event.user_cpu_seconds,
                labels,
            )
        )
    if event.system_cpu_seconds is not None:
        operations.append(
            _HistogramOp(
                "cuprum_child_system_cpu_seconds",
                event.system_cpu_seconds,
                labels,
            )
        )
    return tuple(operations)


def _exit_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Preserve the former private exit projection for direct importers."""
    operations: list[_MetricOp] = []
    if event.exit_code is not None and event.exit_code != 0:
        operations.append(
            _CounterOp("cuprum_failures_total", 1.0, _execution_mode_labels(event))
        )
    if event.duration_s is not None:
        operations.append(_HistogramOp("cuprum_duration_seconds", event.duration_s))
    return (*operations, *_resource_operations(event))


def _settled_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Return category, failure, and duration ops for a settled event."""
    outcome = event.terminal_outcome
    if outcome is None:
        return ()

    operations: list[_MetricOp] = [
        _CounterOp(
            "cuprum_terminal_outcomes_total",
            1.0,
            {"terminal_outcome": str(outcome)},
        )
    ]
    if outcome is not TerminalOutcome.EXIT_ZERO:
        operations.append(
            _CounterOp("cuprum_failures_total", 1.0, _execution_mode_labels(event))
        )
    if event.duration_s is not None:
        operations.append(_HistogramOp("cuprum_duration_seconds", event.duration_s))
    return tuple(operations)


def _group_teardown_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Return counter and duration ops for a ``group_teardown`` event.

    The counter is labelled by the bounded outcome category so an operator can
    separate a group this run could not signal from one it could not reap; the
    pid is deliberately not a label, since it is unbounded across a process's
    lifetime and would shatter one series into thousands.

    The settle duration is observed only on the outcome that measured one. A
    refused signal never reached a wait, and recording a zero for it would drag
    every percentile toward a figure that was never taken.

    Returns
    -------
    tuple[_MetricOp, ...]
        The bounded counter every teardown yields, plus the settle histogram
        on the one outcome that measured a wait.
    """
    outcome = event.group_outcome
    if outcome is None:
        # The event contract requires a category on this phase; an event
        # without one is malformed, and the phase counter is still the right
        # answer rather than a KeyError from the metrics hook.
        return (_CounterOp("cuprum_group_teardowns_total", 1.0),)
    operations: list[_MetricOp] = [
        _CounterOp("cuprum_group_teardowns_total", 1.0, {"outcome": str(outcome)})
    ]
    if event.settle_s is not None:
        # Labelled by outcome, like the counter beside it: the reading means
        # different things for a settlement timeout and a supervised cleanup
        # round, and an unlabelled histogram would mix the two distributions.
        operations.append(
            _HistogramOp(
                "cuprum_group_settle_seconds",
                event.settle_s,
                {"outcome": str(outcome)},
            )
        )
    return tuple(operations)


def _stdio_error_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Return the boundary counter for a ``stdio_error`` event.

    A per-boundary label rather than a fourth common one: the boundary category
    belongs only on this counter, and adding it to the common label set would
    attach it to every series the hook emits, where it is ``None`` for all but
    this phase. The metric name still comes from ``_PHASE_COUNTERS``, so it has
    one definition like the other unit counters.

    Returns
    -------
    tuple[_MetricOp, ...]
        The boundary counter, labelled with the event's category when it has
        one.
    """
    labels = (
        {}
        if event.error_category is None
        else {"error_category": str(event.error_category)}
    )
    # Read from the mapping rather than repeated as a literal: the docstring
    # above claims the metric name has one definition, and hardcoding it here
    # would give it two that could drift apart.
    return (_CounterOp(_PHASE_COUNTERS["stdio_error"], 1.0, labels),)


def _teardown_error_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Return the step-labelled counter for a ``teardown_error`` event.

    The operation names which cleanup step failed, which is what makes the
    counter actionable: a failed drain, a child that could not be terminated,
    and a descriptor that could not be released need different responses. The
    label is bounded by ``_ReclaimOperation`` plus the timeout reporter's
    ``drain``; anything else is folded into one fallback value.

    Returns
    -------
    tuple[_MetricOp, ...]
        The teardown counter, labelled with the failed step or the fallback.
    """
    return (
        _CounterOp(
            _PHASE_COUNTERS["teardown_error"],
            1.0,
            {"operation": _teardown_operation_label(event.operation)},
        ),
    )


# Phases whose answer is one helper's own, keyed by event phase. Read-only, and
# resolved as a lookup rather than a chain of equality tests so the reducer
# below stays within the project's complexity bar as phases are added.
_PHASE_HELPERS: cabc.Mapping[str, cabc.Callable[[ExecEvent], tuple[_MetricOp, ...]]] = (
    types.MappingProxyType({
        "exit": _resource_operations,
        "settled": _settled_operations,
        "group_teardown": _group_teardown_operations,
        "stdio_error": _stdio_error_operations,
    })
)


def _metric_operations(event: ExecEvent) -> tuple[_MetricOp, ...]:
    """Map an execution event to the metric operations it should produce."""
    # The pure event-to-operation reducer behind ``MetricsHook.__call__``: the
    # single source of truth for which counters and histogram observations each
    # phase yields, so the operations can be verified without a collector.
    # Labels are applied by the caller.
    phase = event.phase
    # ``plan`` yields nothing; a ``stdin`` event without a byte count yields
    # nothing; an unknown phase is a contract violation and raises
    # ``_UnhandledMetricsPhaseError``.
    match phase:
        case "plan":
            return ()
        case "stdin":
            if event.byte_count is None:
                return ()
            return (_CounterOp("cuprum_stdin_bytes_total", float(event.byte_count)),)
        case _:
            # Every phase that contributes more than a unit counter, or that
            # needs a label decision, is resolved by name in the helper below
            # rather than as repeated literal arms here.
            return _phase_operations(event, phase)


def _phase_operations(event: ExecEvent, phase: str) -> tuple[_MetricOp, ...]:
    """Return the metric operations a non-trivial phase yields.

    Split from :func:`_metric_operations` so neither reducer carries more
    answers than a reader can hold at once: this one holds the phases that
    resolve to their own helper or need a label decision, while the caller
    keeps the empty, unit and contract-violation cases.

    Returns
    -------
    tuple[_MetricOp, ...]
        The operations *phase* yields.

    Raises
    ------
    _UnhandledMetricsPhaseError
        If *phase* is neither a helper-backed phase nor a known unit counter.
    """
    # ``exit`` keeps only the resource measurement: duration and failure
    # metrics now come from ``settled``. That mapping, and the others whose
    # answer is a helper's own, is resolved through ``_PHASE_HELPERS``.
    helper = _PHASE_HELPERS.get(phase)
    if helper is not None:
        return helper(event)
    if phase == "teardown_error" and event.operation is not None:
        return _teardown_error_operations(event)
    counter_name = _PHASE_COUNTERS.get(phase)
    if counter_name is None:
        raise _UnhandledMetricsPhaseError(phase)
    # The unit-counter phases stay keyed by `_PHASE_COUNTERS` rather than
    # repeated as a literal alternation, so the metric names have exactly one
    # definition. Both per-execution modes are carried, not only ``env_mode``:
    # a unit counter that named one mode and not the other could not separate
    # a byte-exact run from a text one, which is the pair ``start`` describes.
    labels = _execution_mode_labels(event) if phase in _EXECUTION_MODE_PHASES else {}
    return (_CounterOp(counter_name, 1.0, labels),)


__all__ = [
    "_PHASE_COUNTERS",
    "_CounterOp",
    "_HistogramOp",
    "_MetricOp",
    "_UnhandledMetricsPhaseError",
    "_capture_mode_label",
    "_env_mode_label",
    "_execution_mode_labels",
    "_exit_operations",
    "_group_teardown_operations",
    "_metric_operations",
    "_phase_operations",
    "_resource_operations",
    "_stdio_error_operations",
    "_teardown_error_operations",
]
