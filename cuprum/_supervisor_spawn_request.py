"""Describe supervised spawns and encode the host's resolved command inputs.

The host supplies inherited environment values before the isolated supervisor
interpreter can coerce its locale. JSON ASCII escaping preserves surrogate
characters and the protocol bound applies to the complete resolved request.
"""

from __future__ import annotations

import dataclasses as dc
import json
import typing as typ

from cuprum._supervisor_protocol import _MAX_SPAWN_REQUEST_BYTES, _PROTOCOL_VERSION

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._constants import PipeStream
    from cuprum._pipeline_types import _StageObservation


@dc.dataclass(frozen=True, slots=True)
class _SupervisedSpawnConfig:
    """Everything the supervisor needs to reproduce an ordinary spawn."""

    argv: tuple[str, ...]
    stdin: int | None
    stdout: int | None
    stderr: int | None
    pipes: frozenset[PipeStream]
    env: cabc.Mapping[str, str] | None
    cwd: str | None
    grace: float
    inherited_environment: cabc.Mapping[str, str]
    clock: cabc.Callable[[], float]
    deadline: float | None = None
    configured_timeout: float | None = None
    observation: _StageObservation | None = None


def _spawn_request_payload(
    config: _SupervisedSpawnConfig,
    *,
    inherited_environment: cabc.Mapping[str, str],
) -> bytes:
    """Encode the unframed spawn request written into the supervisor's memfd.

    Returns
    -------
    bytes
        The JSON payload the supervisor decodes.

    Raises
    ------
    ValueError
        If the encoded request exceeds the protocol's request-size limit.
    """
    payload = json.dumps(
        {
            "version": _PROTOCOL_VERSION,
            "argv": list(config.argv),
            "env": [
                list(item)
                for item in (
                    inherited_environment if config.env is None else config.env
                ).items()
            ],
            "cwd": config.cwd,
            "grace": config.grace,
        },
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    if len(payload) > _MAX_SPAWN_REQUEST_BYTES:
        msg = f"the supervised spawn request exceeds {_MAX_SPAWN_REQUEST_BYTES} bytes"
        raise ValueError(msg)
    return payload
