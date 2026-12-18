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

from cuprum._supervisor_records import _ProtocolError

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _typed_field(
    message: cabc.Mapping[str, object],
    key: str,
    kind: type[object],
    noun: str,
) -> object | None:
    """Return a field's value when it is absent or of the accepted type.

    Returns
    -------
    object | None
        The field's value, or ``None`` when the field is absent.

    Raises
    ------
    _ProtocolError
        If the field is present but not *kind*.
    """
    value = message.get(key)
    if value is None:
        return None
    if not isinstance(value, kind):
        msg = f"control field {key!r} must be {noun}"
        raise _ProtocolError(msg)
    return value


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
    value = _typed_field(message, key, str, "a string")
    if value is None:
        msg = f"control field {key!r} must be a string"
        raise _ProtocolError(msg)
    return typ.cast("str", value)


def _optional_int(message: cabc.Mapping[str, object], key: str) -> int | None:
    """Return an optional integer field.

    Returns
    -------
    int | None
        The field's value, or ``None`` when it is absent.

    Raises
    ------
    _ProtocolError
        If the field is present but not a non-boolean integer.
    """
    value = _typed_field(message, key, int, "an integer or null")
    if isinstance(value, bool):
        msg = f"control field {key!r} must be an integer or null"
        raise _ProtocolError(msg)
    return typ.cast("int | None", value)


def _optional_bool(message: cabc.Mapping[str, object], key: str) -> bool:
    """Return an optional boolean field.

    Returns
    -------
    bool
        The field's value, or ``False`` when it is absent.

    Raises
    ------
    _ProtocolError
        If the field is present but not a boolean.
    """  # ruff: ignore[docstring-extraneous-exception] - _ProtocolError propagates from _typed_field.
    return _typed_field(message, key, bool, "a boolean") is True


def _number(value: object, label: str) -> float:
    """Convert one non-boolean JSON number to a float.

    Returns
    -------
    float
        The converted number.

    Raises
    ------
    _ProtocolError
        If the value is not a number, is a boolean, or overflows.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"control field {label} must be a number"
        raise _ProtocolError(msg)
    try:
        return float(value)
    except OverflowError as error:
        msg = f"control field {label} must be finite and non-negative"
        raise _ProtocolError(msg) from error


def _seconds_field(
    value: object,
    label: str,
    *,
    non_negative: bool = True,
) -> float:
    """Return one finite number of seconds.

    Returns
    -------
    float
        The value in seconds.

    Raises
    ------
    _ProtocolError
        If the value is not numeric or finite, or is negative when
        *non_negative* is set.
    """
    seconds = _number(value, label)
    if not math.isfinite(seconds):
        msg = f"control field {label} must be finite and non-negative"
        raise _ProtocolError(msg)
    if non_negative and seconds < 0:
        msg = f"control field {label} must be finite and non-negative"
        raise _ProtocolError(msg)
    return seconds


def _optional_seconds(message: cabc.Mapping[str, object], key: str) -> float:
    """Return an optional finite non-negative seconds field.

    Returns
    -------
    float
        The field's value in seconds, or ``0.0`` when it is absent.

    Raises
    ------
    _ProtocolError
        If the field is present but not numeric, finite, and non-negative.
    """  # ruff: ignore[docstring-extraneous-exception] - _ProtocolError propagates from _seconds_field.
    value = message.get(key)
    if value is None:
        return 0.0
    return _seconds_field(value, repr(key))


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


def _required_list[T](
    message: cabc.Mapping[str, object],
    key: str,
    kind: type[T],
) -> tuple[T, ...]:
    """Return a required typed list field, refusing an absent one.

    Unlike :func:`_typed_list`, an absent field is an error rather than an
    empty list: a final record that omits its cleanup fields is malformed, not
    a clean outcome.

    Returns
    -------
    tuple[T, ...]
        The field's values.

    Raises
    ------
    _ProtocolError
        If the field is absent or not a list of the expected kind.
    """  # ruff: ignore[docstring-extraneous-exception] - propagates from _require_field and _typed_list.
    _require_field(message, key)
    return _typed_list(message[key], key, kind)


def _require_field(message: cabc.Mapping[str, object], key: str) -> None:
    """Refuse a record that omits *key*.

    Raises
    ------
    _ProtocolError
        If the field is absent.
    """
    if key not in message:
        msg = f"record has no {key} field"
        raise _ProtocolError(msg)


def _required_bool(message: cabc.Mapping[str, object], key: str) -> bool:
    """Return a required boolean field, refusing an absent or null one."""
    _require_field(message, key)
    value = message[key]
    if not isinstance(value, bool):
        msg = f"control field {key!r} must be a boolean"
        raise _ProtocolError(msg)
    return value


def _required_seconds(message: cabc.Mapping[str, object], key: str) -> float:
    """Return a required seconds field, refusing an absent or null one."""
    _require_field(message, key)
    return _seconds_field(message[key], repr(key))


__all__ = [
    "_optional_bool",
    "_optional_int",
    "_optional_seconds",
    "_require_field",
    "_required_bool",
    "_required_list",
    "_required_seconds",
    "_seconds_field",
    "_string",
    "_typed_list",
]
