"""The wire protocol shared by the host and its per-run Linux supervisor.

The host writes one JSON spawn request into a memfd; the supervisor reads it,
starts the command, and reports on an ``AF_UNIX`` stream socket. Reports are
length-prefixed JSON frames. The record types live in
:mod:`cuprum._supervisor_records` and are re-exported here, so importers of this
module keep one import path for the whole protocol.

Everything here is standard-library only.
"""

from __future__ import annotations

import json
import struct
import typing as typ

from cuprum._supervisor_records import (
    _PROTOCOL_VERSION,
    _Failure,
    _Final,
    _ProtocolError,
    _SpawnRequest,
    _Started,
    _Usage,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_MAX_FRAME_BYTES = 16 * 1024 * 1024
_FRAME_HEADER_BYTES = 4
_PAIR_LENGTH = 2
_DEFAULT_GRACE_S = 0.5


def encode_frame(message: cabc.Mapping[str, object]) -> bytes:
    """Encode one message as a four-byte length followed by JSON."""
    payload = json.dumps(
        message,
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return struct.pack("!I", len(payload)) + payload


class _FrameDecoder:
    """Split a byte stream into complete protocol frames."""

    def __init__(self) -> None:
        """Start with an empty buffer."""
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[dict[str, object]]:
        """Append *data* and return every complete frame it produced.

        Returns
        -------
        list[dict[str, object]]
            The complete records, in arrival order.

        Raises
        ------
        _ProtocolError
            If a frame declares a length beyond the protocol limit.
        """
        self._buffer.extend(data)
        messages: list[dict[str, object]] = []
        while len(self._buffer) >= _FRAME_HEADER_BYTES:
            length = struct.unpack("!I", self._buffer[:_FRAME_HEADER_BYTES])[0]
            if length > _MAX_FRAME_BYTES:
                msg = f"control frame of {length} bytes exceeds the limit"
                raise _ProtocolError(msg)
            if len(self._buffer) < _FRAME_HEADER_BYTES + length:
                break
            payload = bytes(
                self._buffer[_FRAME_HEADER_BYTES : _FRAME_HEADER_BYTES + length]
            )
            del self._buffer[: _FRAME_HEADER_BYTES + length]
            messages.append(_decode_object(payload))
        return messages


def _decode_object(payload: bytes) -> dict[str, object]:
    """Decode one JSON payload and require a JSON object.

    Returns
    -------
    dict[str, object]
        The decoded object.

    Raises
    ------
    _ProtocolError
        If the payload is not a JSON object.
    """
    value: object = json.loads(payload.decode("ascii"))
    if not isinstance(value, dict):
        msg = "control frame payload must be a JSON object"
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
        If the record is present but not an object.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        msg = "control field 'usage' must be an object or null"
        raise _ProtocolError(msg)
    usage = typ.cast("dict[str, object]", value)
    return _Usage(
        max_rss_bytes=int(typ.cast("int", usage.get("max_rss_bytes", 0))),
        user_cpu_seconds=float(typ.cast("float", usage.get("user_cpu_seconds", 0.0))),
        system_cpu_seconds=float(
            typ.cast("float", usage.get("system_cpu_seconds", 0.0))
        ),
    )


def decode_record(
    message: cabc.Mapping[str, object],
) -> _Started | _Failure | _Final:
    """Decode one supervisor record.

    Returns
    -------
    _Started | _Failure | _Final
        The decoded record.

    Raises
    ------
    _ProtocolError
        If the object is not a record this protocol defines.
    """
    match message.get("type"):
        case "started":
            pid = _optional_int(message, "pid")
            if pid is None:
                msg = "started record must carry a pid"
                raise _ProtocolError(msg)
            return _Started(pid=pid)
        case "error":
            return _Failure(
                stage=_string(message, "stage"),
                errno=_optional_int(message, "errno"),
                message=_string(message, "message"),
            )
        case "final":
            status = _optional_int(message, "status")
            return _Final(
                status=status,
                exit_code=_optional_int(message, "exit_code"),
                usage=_usage(message.get("usage")),
                survivors=_typed_list(message.get("survivors", []), "survivors", int),
                signals_failed=_typed_list(
                    message.get("signals_failed", []),
                    "signals_failed",
                    int,
                ),
                reap_failures=_typed_list(
                    message.get("reap_failures", []),
                    "reap_failures",
                    int,
                ),
                budget_expired=bool(message.get("budget_expired", False)),
                elapsed_s=float(typ.cast("float", message.get("elapsed_s", 0.0))),
            )
        case other:
            msg = f"unknown control record type {other!r}"
            raise _ProtocolError(msg)


def _require_version(message: cabc.Mapping[str, object]) -> None:
    """Reject a spawn request for another protocol version.

    Raises
    ------
    _ProtocolError
        If the request names no version this codec understands.
    """
    if message.get("version") != _PROTOCOL_VERSION:
        msg = "spawn request protocol version mismatch"
        raise _ProtocolError(msg)


def _request_argv(message: cabc.Mapping[str, object]) -> tuple[str, ...]:
    """Return the request's non-empty argument vector.

    Returns
    -------
    tuple[str, ...]
        The command's argv.

    Raises
    ------
    _ProtocolError
        If the request names no command.
    """
    argv = _typed_list(message.get("argv"), "argv", str)
    if not argv:
        msg = "spawn request must name a non-empty argv"
        raise _ProtocolError(msg)
    return argv


def _request_cwd(message: cabc.Mapping[str, object]) -> str | None:
    """Return the request's optional working directory.

    Returns
    -------
    str | None
        The configured directory, or ``None`` to inherit.

    Raises
    ------
    _ProtocolError
        If the field is present but not a string.
    """
    cwd = message.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        msg = "spawn request field 'cwd' must be a string or null"
        raise _ProtocolError(msg)
    return cwd


def _request_grace(message: cabc.Mapping[str, object]) -> float:
    """Return the request's non-negative cleanup grace.

    Returns
    -------
    float
        The graceful window in seconds.

    Raises
    ------
    _ProtocolError
        If the field is present but not a number.
    """
    grace = message.get("grace", _DEFAULT_GRACE_S)
    if not isinstance(grace, int | float):
        msg = "spawn request field 'grace' must be a number"
        raise _ProtocolError(msg)
    return max(0.0, float(grace))


def decode_spawn_request(payload: bytes) -> _SpawnRequest:
    """Decode and validate the unframed spawn request.

    Returns
    -------
    _SpawnRequest
        The validated request.

    Raises
    ------
    _ProtocolError
        If the payload is not a well-formed request for this protocol version.
    """  # ruff: ignore[docstring-extraneous-exception] - _ProtocolError propagates from the request helpers.
    message = _decode_object(payload)
    _require_version(message)
    return _SpawnRequest(
        argv=_request_argv(message),
        env=_env_tuple(message.get("env")),
        cwd=_request_cwd(message),
        grace=_request_grace(message),
    )


__all__ = [
    "_Failure",
    "_Final",
    "_FrameDecoder",
    "_ProtocolError",
    "_SpawnRequest",
    "_Started",
    "_Usage",
    "decode_record",
    "decode_spawn_request",
    "encode_frame",
]
