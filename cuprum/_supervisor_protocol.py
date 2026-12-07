"""The wire protocol shared by the host and its per-run Linux supervisor.

The host writes one JSON spawn request into a memfd; the supervisor reads it,
starts the command, and reports on an ``AF_UNIX`` stream socket. Reports are
length-prefixed JSON frames. Everything here is standard-library only.
"""

from __future__ import annotations

import dataclasses as dc
import json
import struct
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_PROTOCOL_VERSION = 1
_MAX_FRAME_BYTES = 16 * 1024 * 1024
_FRAME_HEADER_BYTES = 4
_PAIR_LENGTH = 2


class _ProtocolError(Exception):
    """A control frame is not one of the records this protocol defines."""


@dc.dataclass(frozen=True, slots=True)
class _SpawnRequest:
    """What the host asks the supervisor to start and how to clean up."""

    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...] | None
    cwd: str | None
    grace: float


@dc.dataclass(frozen=True, slots=True)
class _Usage:
    """The command's own ``wait4`` usage, already normalized to bytes."""

    max_rss_bytes: int
    user_cpu_seconds: float
    system_cpu_seconds: float


@dc.dataclass(frozen=True, slots=True)
class _Started:
    """The command has been created; its identifier is the public one."""

    pid: int


@dc.dataclass(frozen=True, slots=True)
class _Failure:
    """The supervisor could not start or supervise the command."""

    stage: str
    errno: int | None
    message: str


@dc.dataclass(frozen=True, slots=True)
class _Final:
    """How the command ended and what cleanup left behind."""

    status: int | None
    exit_code: int | None
    usage: _Usage | None
    survivors: tuple[int, ...]
    signals_failed: tuple[int, ...]
    reap_failures: tuple[int, ...]
    budget_expired: bool
    elapsed_s: float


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


def _int_tuple(message: cabc.Mapping[str, object], key: str) -> tuple[int, ...]:
    """Return an integer-list field as a tuple.

    Returns
    -------
    tuple[int, ...]
        The field's values.

    Raises
    ------
    _ProtocolError
        If the field is not a list of integers.
    """
    value = message.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, int) for item in value):
        msg = f"control field {key!r} must be a list of integers"
        raise _ProtocolError(msg)
    return tuple(typ.cast("list[int]", value))


def _string_tuple(value: object, key: str) -> tuple[str, ...]:
    """Return a required list of strings as a tuple.

    Returns
    -------
    tuple[str, ...]
        The list's values.

    Raises
    ------
    _ProtocolError
        If the value is not a list of strings.
    """
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        msg = f"control field {key!r} must be a list of strings"
        raise _ProtocolError(msg)
    return tuple(typ.cast("list[str]", value))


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
    pairs: list[tuple[str, str]] = []
    for item in typ.cast("list[object]", value):
        if not isinstance(item, list) or len(item) != _PAIR_LENGTH:
            msg = "each control environment entry must be a string pair"
            raise _ProtocolError(msg)
        key, entry = typ.cast("list[object]", item)
        if not isinstance(key, str) or not isinstance(entry, str):
            msg = "each control environment entry must be a string pair"
            raise _ProtocolError(msg)
        pairs.append((key, entry))
    return tuple(pairs)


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
                survivors=_int_tuple(message, "survivors"),
                signals_failed=_int_tuple(message, "signals_failed"),
                reap_failures=_int_tuple(message, "reap_failures"),
                budget_expired=bool(message.get("budget_expired", False)),
                elapsed_s=float(typ.cast("float", message.get("elapsed_s", 0.0))),
            )
        case other:
            msg = f"unknown control record type {other!r}"
            raise _ProtocolError(msg)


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
    """
    message = _decode_object(payload)
    if message.get("version") != _PROTOCOL_VERSION:
        msg = "spawn request protocol version mismatch"
        raise _ProtocolError(msg)
    argv = _string_tuple(message.get("argv"), "argv")
    if not argv:
        msg = "spawn request must name a non-empty argv"
        raise _ProtocolError(msg)
    cwd = message.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        msg = "spawn request field 'cwd' must be a string or null"
        raise _ProtocolError(msg)
    grace = message.get("grace", 0.5)
    if not isinstance(grace, int | float):
        msg = "spawn request field 'grace' must be a number"
        raise _ProtocolError(msg)
    return _SpawnRequest(
        argv=argv,
        env=_env_tuple(message.get("env")),
        cwd=cwd,
        grace=max(0.0, float(grace)),
    )


def final_message(record: _Final) -> dict[str, object]:
    """Render a final record as its wire message.

    Returns
    -------
    dict[str, object]
        The wire message the host decodes.
    """
    usage = record.usage
    return {
        "type": "final",
        "status": record.status,
        "exit_code": record.exit_code,
        "usage": None if usage is None else dc.asdict(usage),
        "survivors": list(record.survivors),
        "signals_failed": list(record.signals_failed),
        "reap_failures": list(record.reap_failures),
        "budget_expired": record.budget_expired,
        "elapsed_s": record.elapsed_s,
    }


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
    "final_message",
]
