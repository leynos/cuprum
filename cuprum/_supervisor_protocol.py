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

from cuprum._supervisor_payload import _env_tuple, _usage
from cuprum._supervisor_records import (
    _PROTOCOL_VERSION,
    _Exited,
    _Failure,
    _Final,
    _ProtocolError,
    _SpawnRequest,
    _Started,
    _Usage,
)
from cuprum._supervisor_validation import (
    _optional_int,
    _required_bool,
    _required_list,
    _required_seconds,
    _seconds_field,
    _string,
    _typed_list,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_MAX_FRAME_BYTES = 16 * 1024 * 1024
# The spawn request is unframed, so it carries its own bound. It is bounded
# well below the frame limit because the host builds it in memory before the
# supervisor exists.
_MAX_SPAWN_REQUEST_BYTES = 8 * 1024 * 1024
_FRAME_HEADER_BYTES = 4
_DEFAULT_GRACE_S = 0.5


def encode_frame(message: cabc.Mapping[str, object]) -> bytes:
    """Encode one message as a four-byte length followed by JSON."""
    payload = json.dumps(
        dict(message),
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
    try:
        # ValueError also covers UnicodeDecodeError and the integer
        # conversion limit that json raises as a plain ValueError.
        value: object = json.loads(payload.decode("ascii"))
    except ValueError as error:
        msg = "control frame payload is not valid JSON"
        raise _ProtocolError(msg) from error
    if not isinstance(value, dict):
        msg = "control frame payload must be a JSON object"
        raise _ProtocolError(msg)
    return value


def encode_terminate(*, force: bool) -> bytes:
    """Encode one terminate request for the supervisor's control channel.

    Returns
    -------
    bytes
        The framed request.
    """
    return encode_frame({"type": "terminate", "force": force})


def _close_errnos(message: cabc.Mapping[str, object]) -> tuple[int, ...]:
    """Decode optional release evidence independently of subtree cleanup."""
    if "close_errnos" not in message:
        return ()
    return _required_list(message, "close_errnos", int)


def decode_record(
    message: cabc.Mapping[str, object],
) -> _Started | _Exited | _Failure | _Final:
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
            filename = message.get("filename")
            if filename is not None and not isinstance(filename, str):
                msg = "control field 'filename' must be a string or null"
                raise _ProtocolError(msg)
            return _Failure(
                stage=_string(message, "stage"),
                errno=_optional_int(message, "errno"),
                message=_string(message, "message"),
                filename=filename,
                close_errnos=_close_errnos(message),
            )
        case "exited":
            return _Exited(
                status=_optional_int(message, "status"),
                exit_code=_optional_int(message, "exit_code"),
                usage=_usage(message.get("usage")),
            )
        case "final":
            status = _optional_int(message, "status")
            return _Final(
                status=status,
                exit_code=_optional_int(message, "exit_code"),
                usage=_usage(message.get("usage")),
                # Every cleanup field is required. Defaulting an absent one to
                # empty or false would report a supervisor that published no
                # cleanup outcome as a clean one, which is the reading this
                # whole path exists to avoid.
                survivors=_required_list(message, "survivors", int),
                signals_failed=_required_list(message, "signals_failed", int),
                reap_failures=_required_list(message, "reap_failures", int),
                budget_expired=_required_bool(message, "budget_expired"),
                escalated=_required_bool(message, "escalated"),
                elapsed_s=_required_seconds(message, "elapsed_s"),
                close_errnos=_close_errnos(message),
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
    version = message.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        msg = "spawn request protocol version must be an integer"
        raise _ProtocolError(msg)
    if version != _PROTOCOL_VERSION:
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
        If the field is present but not a finite number.
    """  # ruff: ignore[docstring-extraneous-exception] - _ProtocolError propagates from _seconds_field.
    grace = message.get("grace", _DEFAULT_GRACE_S)
    return max(0.0, _seconds_field(grace, "'grace'", non_negative=False))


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
    "_MAX_SPAWN_REQUEST_BYTES",
    "_Exited",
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
