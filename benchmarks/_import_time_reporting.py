"""Rendering for the import-time harness: a summary table and a JSON document.

Rendering is kept apart from sampling so the arithmetic and the truncation can
be tested without spawning an interpreter.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._import_time_models import ImportMeasurement

__all__ = ["measurement_to_json", "summarize"]

#: The width of each name column in the summary table.
_TREE_COLUMN_WIDTH = 24
_STATEMENT_COLUMN_WIDTH = 46
_MODULES_COLUMN_WIDTH = 7
_MIN_COLUMN_WIDTH = 10
_MEDIAN_COLUMN_WIDTH = 10
_TOTAL_COLUMN_WIDTH = 9

#: The measurements a JSON document carries, keyed by their report name.
_SCALAR_KEYS: tuple[tuple[str, str], ...] = (
    ("label", "label"),
    ("root", "root"),
    ("statement", "statement"),
    ("modules", "modules"),
    ("min_import_ms", "min_import_ms"),
    ("median_import_ms", "median_import_ms"),
    ("min_total_ms", "min_total_ms"),
    ("median_total_ms", "median_total_ms"),
)


def summarize(measurements: cabc.Iterable[ImportMeasurement]) -> str:
    """Render the measurements as an aligned table.

    Parameters
    ----------
    measurements : collections.abc.Iterable[ImportMeasurement]
        The measurements to render, one row each.

    Returns
    -------
    str
        A multi-line table with one row per measurement.
    """
    header = (
        f"{'tree':<{_TREE_COLUMN_WIDTH}}  "
        f"{'statement':<{_STATEMENT_COLUMN_WIDTH}}  "
        f"{'modules':>{_MODULES_COLUMN_WIDTH}}  "
        f"{'import min':>{_MIN_COLUMN_WIDTH}}  "
        f"{'import med':>{_MEDIAN_COLUMN_WIDTH}}  "
        f"{'total min':>{_TOTAL_COLUMN_WIDTH}}"
    )
    lines = [header, "-" * len(header)]
    lines.extend(_summary_row(measurement) for measurement in measurements)
    return "\n".join(lines)


def _summary_row(measurement: ImportMeasurement) -> str:
    """Render one measurement as a table row.

    Returns
    -------
    str
        The row, with a too-wide statement ellipsised rather than wrapped.
    """
    statement = measurement.statement
    if len(statement) > _STATEMENT_COLUMN_WIDTH:
        statement = statement[: _STATEMENT_COLUMN_WIDTH - 3] + "..."
    return (
        f"{measurement.label:<{_TREE_COLUMN_WIDTH}}  "
        f"{statement:<{_STATEMENT_COLUMN_WIDTH}}  "
        f"{measurement.modules:>{_MODULES_COLUMN_WIDTH}}  "
        f"{measurement.min_import_ms:>{_MIN_COLUMN_WIDTH}.1f}  "
        f"{measurement.median_import_ms:>{_MEDIAN_COLUMN_WIDTH}.1f}  "
        f"{measurement.min_total_ms:>{_TOTAL_COLUMN_WIDTH}.1f}"
    )


def measurement_to_json(measurement: ImportMeasurement) -> dict[str, typ.Any]:
    """Render one measurement as a JSON-serializable mapping.

    Returns
    -------
    dict[str, typing.Any]
        The measurement's summary values plus every raw sample.
    """
    document: dict[str, typ.Any] = {
        key: getattr(measurement, attribute) for key, attribute in _SCALAR_KEYS
    }
    document["samples"] = [
        {
            "import_ms": sample.import_ms,
            "total_ms": sample.total_ms,
            "modules": sample.modules,
        }
        for sample in measurement.samples
    ]
    return document
