"""Metrics collector doubles for tests that pin labels and gauge values."""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class RecordingCollector:
    """Metrics collector double that keeps every call with its labels.

    ``InMemoryMetrics`` discards labels, which is exactly the dimension these
    tests exist to pin, so the label mapping is copied per call here.
    """

    def __init__(self) -> None:
        """Start with no recorded counter, histogram, or gauge calls."""
        self.counters: list[tuple[str, float, dict[str, str]]] = []
        self.histograms: list[tuple[str, float, dict[str, str]]] = []
        self.gauges: list[tuple[str, float, dict[str, str]]] = []

    def inc_counter(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record a counter increment and the labels it carried."""
        self.counters.append((name, value, dict(labels)))

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record a histogram observation and the labels it carried."""
        self.histograms.append((name, value, dict(labels)))

    def set_gauge(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record a gauge value and the labels it carried."""
        self.gauges.append((name, value, dict(labels)))

    def counter_names(self) -> list[str]:
        """Return the names of the counters recorded, in call order."""
        return [name for name, _value, _labels in self.counters]

    def gauge_values(self, name: str) -> list[float]:
        """Return the values recorded for gauge ``name``, in call order."""
        return [value for gauge, value, _labels in self.gauges if gauge == name]


class SlottedGaugeCollector:
    """A gauge collector with no ``__weakref__`` slot."""

    __slots__ = ("gauges",)

    def __init__(self) -> None:
        """Start with no recorded gauge values."""
        self.gauges: list[float] = []

    def inc_counter(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Ignore counter increments."""
        del name, value, labels

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Ignore histogram observations."""
        del name, value, labels

    def set_gauge(
        self,
        name: str,
        value: float,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record the reported value."""
        del name, labels
        self.gauges.append(value)
