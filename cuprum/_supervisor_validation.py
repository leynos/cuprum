"""Validate the fields of the supervisor's control records.

The framing codec and the record validators are separate concerns: the codec
turns bytes into JSON objects, while these helpers turn those objects into the
typed record fields the host and the supervisor consume. Keeping them apart
gives each module one responsibility and keeps the codec inside the project's
complexity and module-size thresholds.

Everything here is standard-library only.
"""

from __future__ import annotations

import typing as typ

from cuprum._supervisor_records import _ProtocolError, _Usage

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PAIR_LENGTH = 2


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
    if not isinstance(value, int):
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
    if not isinstance(value, list) or not all(isinstance(item, kind) for item in value):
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
    if not isinstance(item, list) or len(item) != _PAIR_LENGTH:
        msg = "each control environment entry must be a string pair"
        raise _ProtocolError(msg)
    key, entry = typ.cast("list[object]", item)
    if not isinstance(key, str) or not isinstance(entry, str):
        msg = "each control environment entry must be a string pair"
        raise _ProtocolError(msg)
    return key, entry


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
    try:
        return _Usage(
            max_rss_bytes=int(typ.cast("int", usage.get("max_rss_bytes", 0))),
            user_cpu_seconds=float(
                typ.cast("float", usage.get("user_cpu_seconds", 0.0))
            ),
            system_cpu_seconds=float(
                typ.cast("float", usage.get("system_cpu_seconds", 0.0))
            ),
        )
    except (TypeError, ValueError, OverflowError) as error:
        msg = "control field 'usage' carries non-numeric values"
        raise _ProtocolError(msg) from error


__all__ = [
    "_env_tuple",
    "_optional_int",
    "_string",
    "_typed_list",
    "_usage",
]
