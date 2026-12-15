"""The host side of the supervisor startup handshake.

The supervisor reports its command on a control channel; this module owns the
bounded read of that first record and the reclamation of a supervisor whose
startup did not produce a command. Keeping it separate from the spawn call
leaves both modules inside the project's size ceiling.

Only the standard library and the protocol codec are used.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

from cuprum._subprocess_timeout import _raise_timeout_expired, _TimeoutContext
from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
    report_supervised_final,
)
from cuprum._supervisor_channel import _AsyncFrameReader, send_terminate_request
from cuprum._supervisor_failures import _raise_failure
from cuprum._supervisor_protocol import (
    _Failure,
    _Final,
    _ProtocolError,
    _Started,
    decode_record,
)

if typ.TYPE_CHECKING:
    import socket

    from cuprum._pipeline_types import _StageObservation

# The supervisor is a fresh interpreter that imports two small stdlib-only
# modules. Ten seconds admits a loaded host without hanging a broken one.
_START_TIMEOUT_S = 10.0
_RECLAIM_TIMEOUT_S = 2.0


def _request_termination(control: socket.socket) -> None:
    """Ask a supervisor to clean up, ignoring a channel that is already gone.

    The frame is buffered if the supervisor is still starting, so it is read
    once the supervisor reaches its wait loop and cleans up the command it may
    already have created.
    """
    with contextlib.suppress(OSError):
        send_terminate_request(control, force=True)


async def _reclaim_supervisor(
    delegate: asyncio.subprocess.Process,
    control: socket.socket | None = None,
    *,
    observation: _StageObservation | None = None,
    reader: _AsyncFrameReader | None = None,
) -> int | None:
    """Stop and reap a supervisor whose startup did not produce a command.

    A forced terminate request is sent before the wait, so a supervisor that
    already created the command cleans it up instead of being killed with the
    command still running. ``SIGKILL`` remains the last resort for a supervisor
    that does not settle.

    *reader* lets the reclaim recover the supervisor's own final record within
    the same budget. That record is the only evidence of whether the command it
    had already created was cleaned up, so dropping it would leave a startup
    failure reporting no cleanup outcome at all — not even the survivors the
    supervisor named.

    Returns
    -------
    int | None
        The supervisor's status, or ``None`` when it could not be reaped.
    """
    if control is not None:
        _request_termination(control)
    status, final = await _reap_within_budget(delegate, reader)
    if final is not None:
        # A startup failure can still leave descendants behind, and the final
        # record is the only place the supervisor names them. The report is
        # silent when the record carries no cleanup diagnostics.
        report_supervised_final(observation, delegate.pid, final, status)
    if status is not None:
        return status
    report_supervised_cleanup(
        observation,
        SupervisedCleanupReport.reclaim_failed(delegate.pid),
    )
    return None


async def _reap_within_budget(
    delegate: asyncio.subprocess.Process,
    reader: _AsyncFrameReader | None,
) -> tuple[int | None, _Final | None]:
    """Reap the supervisor, collecting its final record while it settles.

    Returns
    -------
    tuple[int | None, _Final | None]
        The supervisor's status and the final record it published, either of
        which may be missing.
    """
    status = await _reap_or_kill(delegate)
    if status is None or reader is None:
        return status, None
    return status, await _drain_final(reader)


async def _reap_or_kill(delegate: asyncio.subprocess.Process) -> int | None:
    """Reap the supervisor, killing it once if the first wait expires.

    Returns
    -------
    int | None
        The supervisor's status, or ``None`` when even the forced wait expired.
    """
    try:
        return await asyncio.wait_for(delegate.wait(), _RECLAIM_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(OSError):
            delegate.kill()
    try:
        return await asyncio.wait_for(delegate.wait(), _RECLAIM_TIMEOUT_S)
    except TimeoutError:
        return None


async def _drain_final(reader: _AsyncFrameReader) -> _Final | None:
    """Read the supervisor's remaining records, keeping only its final one.

    The channel may hold a started announcement the handshake never consumed,
    so records are read until the stream ends rather than assuming the next one
    is final. A channel that fails or ends early simply yields no record; the
    reclaim's own report covers that case.

    Returns
    -------
    _Final | None
        The final record, when the supervisor published one.
    """
    final: _Final | None = None
    while (message := await _next_message(reader)) is not None:
        record = decode_record(message)
        if isinstance(record, _Final):
            final = record
    return final


async def _next_message(
    reader: _AsyncFrameReader,
) -> dict[str, object] | None:
    """Read one remaining record, or ``None`` at end of stream or on failure.

    Returns
    -------
    dict[str, object] | None
        The next raw record, or ``None`` when the channel ended or failed.
    """
    try:
        return await asyncio.wait_for(reader.next_message(), _RECLAIM_TIMEOUT_S)
    except (TimeoutError, OSError, _ProtocolError):
        return None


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


def _require_started(
    message: dict[str, object] | None,
    argv: tuple[str, ...],
) -> _Started:
    """Decode the first record and require a started announcement.

    Returns
    -------
    _Started
        The started record naming the command.

    Raises
    ------
    OSError
        If the supervisor could not create the command.
    RuntimeError
        If the supervisor exited early or the record is not a started
        announcement.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError is raised by _raise_failure.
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
    if isinstance(record, _Started):
        return record
    if isinstance(record, _Failure):
        _raise_failure(record, argv)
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
) -> _Started:
    """Read the supervisor's first record and require a started command.

    Returns
    -------
    _Started
        The started record naming the command.

    Raises
    ------
    OSError
        If the supervisor could not create the command.
    RuntimeError
        If the channel failed, the supervisor exited early, or the record is
        not a started announcement.
    """  # ruff: ignore[docstring-extraneous-exception] - OSError and RuntimeError propagate from the readers.
    message = await _read_first_message(
        reader,
        argv,
        startup_timeout=startup_timeout,
        configured_timeout=configured_timeout,
    )
    return _require_started(message, argv)
