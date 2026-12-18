"""The host side of the supervisor startup handshake.

The supervisor reports its command on a control channel; this module owns the
bounded read of that first record. The reclamation of a supervisor whose
startup never produced one lives in ``cuprum._supervisor_reclaim``, so each
module stays inside the project's size ceiling.

Only the standard library and the protocol codec are used.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._subprocess_timeout import _raise_timeout_expired, _TimeoutContext
from cuprum._supervisor_protocol import (
    _Failure,
    _ProtocolError,
    _Started,
    decode_record,
)

if typ.TYPE_CHECKING:
    from cuprum._supervisor_channel import _AsyncFrameReader

# The supervisor is a fresh interpreter that imports two small stdlib-only
# modules. Ten seconds admits a loaded host without hanging a broken one.
_START_TIMEOUT_S = 10.0


async def _read_first_message(
    reader: _AsyncFrameReader,
    argv: tuple[str, ...],
    *,
    startup_timeout: float | None,
    configured_timeout: float | None,
) -> dict[str, object] | None:
    """Read the supervisor's first framed record within the run's budget.

    *startup_timeout* is what remains of the run's deadline when the supervisor
    was spawned. It can only shorten the fixed handshake cap; when it expires,
    the run's own ``TimeoutExpired`` is raised instead of a startup error, so a
    short deadline is not silently extended by supervisor startup.

    Returns
    -------
    dict[str, object] | None
        The record, or ``None`` at end of stream.

    Raises
    ------
    TimeoutExpired
        If the run's remaining budget expires during the handshake.
    RuntimeError
        If the handshake times out or the control channel fails.
    """  # ruff: ignore[docstring-extraneous-exception] - TimeoutExpired is raised by _raise_timeout_expired.
    budget = _START_TIMEOUT_S
    if startup_timeout is not None:
        budget = min(_START_TIMEOUT_S, max(0.0, startup_timeout))
    try:
        return await asyncio.wait_for(reader.next_message(), budget)
    except TimeoutError as error:
        if startup_timeout is not None and startup_timeout <= _START_TIMEOUT_S:
            _raise_timeout_expired(
                _TimeoutContext(
                    cmd_argv=argv,
                    timeout=(
                        configured_timeout
                        if configured_timeout is not None
                        else startup_timeout
                    ),
                    stdout=None,
                    stderr=None,
                ),
                error,
            )
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor did not "
            "report a started command"
        )
        raise RuntimeError(msg) from error
    except (_ProtocolError, OSError) as error:
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor control "
            f"channel failed: {error}"
        )
        raise RuntimeError(msg) from error


def _require_started(message: dict[str, object] | None) -> _Started | _Failure:
    """Decode the first record and require a started announcement or failure.

    Returns
    -------
    _Started | _Failure
        The started record naming the command, or the pre-spawn failure the
        supervisor reported. The failure is returned rather than raised so the
        caller can record whether the supervisor confirmed that no command
        existed before it maps the record to the caller's exception.

    Raises
    ------
    RuntimeError
        If the supervisor exited early or the record is not a started
        announcement or a failure.
    """
    if message is None:
        msg = (
            "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor exited "
            "before reporting a started command"
        )
        raise RuntimeError(msg)
    try:
        record = decode_record(message)
    except _ProtocolError as error:
        msg = "ProcessGroupPolicy.SUPERVISE_DESCENDANTS sent an invalid control record"
        raise RuntimeError(msg) from error
    if isinstance(record, (_Started, _Failure)):
        return record
    msg = (
        "ProcessGroupPolicy.SUPERVISE_DESCENDANTS supervisor reported a "
        "terminal record before starting a command"
    )
    raise RuntimeError(msg)


async def _read_started(
    reader: _AsyncFrameReader,
    argv: tuple[str, ...],
    *,
    startup_timeout: float | None,
    configured_timeout: float | None,
) -> _Started | _Failure:
    """Read the supervisor's first record and require a started command.

    Returns
    -------
    _Started | _Failure
        The started record naming the command, or the failure record the
        supervisor sent before creating one.

    Raises
    ------
    RuntimeError
        If the channel failed, the supervisor exited early, or the record is
        not a started announcement or a failure.
    """  # ruff: ignore[docstring-extraneous-exception] - RuntimeError propagates from the readers.
    message = await _read_first_message(
        reader,
        argv,
        startup_timeout=startup_timeout,
        configured_timeout=configured_timeout,
    )
    return _require_started(message)


__all__ = [
    "_read_first_message",
    "_read_started",
]
