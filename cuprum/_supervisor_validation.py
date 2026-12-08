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

from cuprum._supervisor_records import _ProtocolError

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


__all__ = [
    "_optional_int",
    "_string",
    "_typed_list",
]
