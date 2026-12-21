"""Project parent-side idle observations onto a collector or borrowed span.

Register either adapter with ``cuprum.idle_observation.observe_idle``.
The collector counts due ticks by scope. The caller's span receives timing
attributes and, for single commands, the execution ID.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum.adapters.metrics_adapter import MetricsCollector
    from cuprum.idle_observation import IdleEvent
    from cuprum.tracing_protocols import Span


@dc.dataclass(frozen=True, slots=True)
class IdleMetricsHook:
    """Count due heartbeats by scope through `observe_idle`.

    Parameters
    ----------
    collector : MetricsCollector
        Destination for the two possible counter series.
    """

    collector: MetricsCollector

    def __call__(self, event: IdleEvent) -> None:
        """Count a heartbeat regardless of diagnostic delivery.

        Parameters
        ----------
        event : IdleEvent
            Parent-side observation. Durations and IDs stay out of labels.
        """
        self.collector.inc_counter(
            "cuprum_idle_heartbeats_total", 1.0, {"scope": event.scope}
        )


@dc.dataclass(frozen=True, slots=True)
class IdleTracingHook:
    """Attach idle events to a caller-owned parent span via `observe_idle`.

    Parameters
    ----------
    span : Span
        Span kept open by the caller for the duration of the observed runs.
    """

    span: Span

    def __call__(self, event: IdleEvent) -> None:
        """Record one observation without changing the span's status or lifetime.

        Parameters
        ----------
        event : IdleEvent
            Aggregate observations omit the stage correlation attribute.
        """
        attributes: dict[str, object] = {
            "cuprum.scope": event.scope,
            "cuprum.elapsed_total": event.elapsed_total,
            "cuprum.elapsed_idle": event.elapsed_idle,
        }
        if event.exec_id is not None:
            attributes["cuprum.exec_id"] = str(event.exec_id)
        self.span.add_event("cuprum.idle", attributes)


__all__ = ["IdleMetricsHook", "IdleTracingHook"]
