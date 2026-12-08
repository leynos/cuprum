"""Validate the fields of the supervisor's control records.

The framing codec and the record validators are separate concerns: the codec
turns bytes into JSON objects, while these helpers turn those objects into the
typed record fields the host and the supervisor consume. Keeping them apart
gives each module one responsibility and keeps the codec inside the project's
complexity and module-size thresholds.

Everything here is standard-library only.
"""

from __future__ import annotations

import math
import typing as typ

from cuprum._supervisor_records import _ProtocolError, _Usage

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _string(message: cabc.Mapping[str, object], key: str) -> str:
    """Return a required string field.

    Returns
    -------
    str
        The field's value.

    Raises
    ------
    _ProtocolError
        If the field is absent or not a string.
    """
    value = message.get(key)
    if not isinstance(value, str):
        msg = f"control field {key!r} must be a string"
        raise _ProtocolError(msg)
    return value


def _optional_int(message: cabc.Mapping[str, object], key: str) -> int | None:
    """Return an optional integer field.

    Returns
    -------
    int | None
        The field's value, or ``None`` when it is absent.

    Raises
    ------
    _ProtocolError
        If the field is present but not an integer.
    """
    value = message.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"control field {key!r} must be an integer or null"
        raise _ProtocolError(msg)
    return value


def _typed_list[T](value: object, key: str, kind: type[T]) -> tuple[T, ...]:
    """Return a field that must be a list of *kind*.

    Returns
    -------
    tuple[T, ...]
        The list's values.

    Raises
    ------
    _ProtocolError
        If the value is not a list of the expected kind.
    """

    def _matches(item: object) -> bool:
        """Return whether *item* is an acceptable value of *kind*."""
        if kind is int:
            return isinstance(item, int) and not isinstance(item, bool)
        return isinstance(item, kind)

    if not isinstance(value, list) or not all(_matches(item) for item in value):
        msg = f"control field {key!r} must be a list of {kind.__name__} values"
        raise _ProtocolError(msg)
    return tuple(typ.cast("list[T]", value))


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
    rss = usage.get("max_rss_bytes")
    if isinstance(rss, bool) or not isinstance(rss, int):
        msg = "control field 'usage.max_rss_bytes' must be an integer"
        raise _ProtocolError(msg)
    return _Usage(
        max_rss_bytes=rss,
        user_cpu_seconds=_usage_seconds(usage, "user_cpu_seconds"),
        system_cpu_seconds=_usage_seconds(usage, "system_cpu_seconds"),
    )


def _usage_seconds(usage: cabc.Mapping[str, object], key: str) -> float:
    """Return one finite non-negative CPU measurement.

    Returns
    -------
    float
        The measurement in seconds.

    Raises
    ------
    _ProtocolError
        If the field is absent, not numeric, or not finite.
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


__all__ = [
    "_env_tuple",
    "_optional_int",
    "_string",
    "_typed_list",
    "_usage",
]
