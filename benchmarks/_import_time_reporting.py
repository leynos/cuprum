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


def _stable_modules(measurement: ImportMeasurement) -> tuple[int | None, str | None]:
    """Return the module count and, if it varied, the reason it did.

    ``ImportMeasurement.modules`` raises when the samples disagree. That is a
    broken tree worth reporting, but not a reason to discard the samples, so the
    renderers call this instead and show an unknown count rather than aborting.

    Returns
    -------
    tuple[int | None, str | None]
        The count when it is stable, else ``None`` and a short description.
    """
    try:
        return measurement.modules, None
    except ValueError as exc:
        return None, str(exc)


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
    rows = list(measurements)
    # Size the tree column to the labels present, so a long path from
    # `_distinct_labels` widens the column instead of pushing every later cell
    # out of line with its header.
    tree_width = max([_TREE_COLUMN_WIDTH, *(len(m.label) for m in rows)])
    header = (
        f"{'tree':<{tree_width}}  "
        f"{'statement':<{_STATEMENT_COLUMN_WIDTH}}  "
        f"{'modules':>{_MODULES_COLUMN_WIDTH}}  "
        f"{'import min':>{_MIN_COLUMN_WIDTH}}  "
        f"{'import med':>{_MEDIAN_COLUMN_WIDTH}}  "
        f"{'total min':>{_TOTAL_COLUMN_WIDTH}}"
    )
    lines = [header, "-" * len(header)]
    lines.extend(_summary_row(m, tree_width) for m in rows)
    return "\n".join(lines)


def _summary_row(measurement: ImportMeasurement, tree_width: int) -> str:
    """Render one measurement as a table row.

    Parameters
    ----------
    measurement : ImportMeasurement
        The measurement to render.
    tree_width : int
        The width of the tree column, shared with the header.

    Returns
    -------
    str
        The row, with a too-wide statement ellipsised rather than wrapped.
    """
    statement = measurement.statement
    if len(statement) > _STATEMENT_COLUMN_WIDTH:
        statement = statement[: _STATEMENT_COLUMN_WIDTH - 3] + "..."
    modules, _ = _stable_modules(measurement)
    modules_cell = "?" if modules is None else str(modules)
    return (
        f"{measurement.label:<{tree_width}}  "
        f"{statement:<{_STATEMENT_COLUMN_WIDTH}}  "
        f"{modules_cell:>{_MODULES_COLUMN_WIDTH}}  "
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
        key: getattr(measurement, attribute)
        for key, attribute in _SCALAR_KEYS
        if attribute != "modules"
    }
    modules, modules_error = _stable_modules(measurement)
    document["modules"] = modules
    if modules_error is not None:
        document["modules_error"] = modules_error
    document["samples"] = [
        {
            "import_ms": sample.import_ms,
            "total_ms": sample.total_ms,
            "modules": sample.modules,
        }
        for sample in measurement.samples
    ]
    return document
