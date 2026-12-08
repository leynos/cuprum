"""Validate the environment and usage fields of the supervisor's records.

The scalar and list validators live in :mod:`cuprum._supervisor_validation`;
this module owns the compound environment and resource-usage records. Keeping
the two groups separate gives each module a coherent subject and keeps the
mean complexity of a pure validation table within the project's threshold.

Only the standard library is imported.
"""

from __future__ import annotations

import math
import typing as typ

from cuprum._supervisor_records import _ProtocolError, _Usage

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _string_pair(item: object) -> tuple[str, str]:
    """Return one environment entry as a key-value pair.

    Returns
    -------
    tuple[str, str]
        The pair's key and value.

    Raises
    ------
    _ProtocolError
        If the entry is not a two-string pair.
    """
    match item:
        case list([key, entry]) if isinstance(key, str) and isinstance(entry, str):
            return key, entry
        case _:
            msg = "each control environment entry must be a string pair"
            raise _ProtocolError(msg)


def _env_tuple(value: object) -> tuple[tuple[str, str], ...] | None:
    """Return an encoded environment as pairs, or ``None`` for inheritance.

    Returns
    -------
    tuple[tuple[str, str], ...] | None
        The environment entries, or ``None`` to inherit.

    Raises
    ------
    _ProtocolError
        If the value is not a list of string pairs.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        msg = "control field 'env' must be a list of pairs or null"
        raise _ProtocolError(msg)
    return tuple(_string_pair(item) for item in typ.cast("list[object]", value))


def _usage(value: object) -> _Usage | None:
    """Decode an optional resource-usage record.

    Returns
    -------
    _Usage | None
        The decoded usage, or ``None`` when the record carried none.

    Raises
    ------
    _ProtocolError
        If the record is present but not an object of numeric fields.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        msg = "control field 'usage' must be an object or null"
        raise _ProtocolError(msg)
    usage = typ.cast("dict[str, object]", value)
    return _Usage(
        max_rss_bytes=_required_int(usage, "max_rss_bytes"),
        user_cpu_seconds=_required_seconds(usage, "user_cpu_seconds"),
        system_cpu_seconds=_required_seconds(usage, "system_cpu_seconds"),
    )


def _required_int(usage: cabc.Mapping[str, object], key: str) -> int:
    """Return one required non-boolean integer measurement.

    Returns
    -------
    int
        The measurement.

    Raises
    ------
    _ProtocolError
        If the field is absent, not an integer, or a boolean.
    """
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"control field 'usage.{key}' must be an integer"
        raise _ProtocolError(msg)
    return value


def _required_seconds(usage: cabc.Mapping[str, object], key: str) -> float:
    """Return one required finite non-negative CPU measurement.

    Returns
    -------
    float
        The measurement in seconds.

    Raises
    ------
    _ProtocolError
        If the field is absent, not numeric, or not finite and non-negative.
    """
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"control field 'usage.{key}' must be a number"
        raise _ProtocolError(msg)
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        msg = f"control field 'usage.{key}' must be finite and non-negative"
        raise _ProtocolError(msg)
    return seconds
