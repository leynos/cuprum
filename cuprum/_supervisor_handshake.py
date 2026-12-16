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
import dataclasses as dc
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
    _Exited,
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


@dc.dataclass(frozen=True, slots=True)
class _ReclaimContext:
    """The host-side facts a reclaim reports against.

    ``command_existed`` is the host's own knowledge: it turns true only once
    the handshake has read the supervisor's started record. The reclaim pairs it
    with the records it recovers, because a handshake that timed out or was
    cancelled leaves the flag false for a command the supervisor had in fact
    created.
    """

    observation: _StageObservation | None = None
    reader: _AsyncFrameReader | None = None
    command_existed: bool = True


async def _reclaim_supervisor(
    delegate: asyncio.subprocess.Process,
    control: socket.socket | None = None,
    *,
    context: _ReclaimContext | None = None,
) -> int | None:
    """Stop and reap a supervisor whose startup did not produce a command.

    A forced terminate request is sent before the wait, so a supervisor that
    already created the command cleans it up instead of being killed with the
    command still running. ``SIGKILL`` remains the last resort for a supervisor
    that does not settle.

    *context* carries the host-side facts the report is written from: the
    observation it is emitted against, the channel its records are read from,
    and what the host already knew when it started. The records are the
    command's own identifier and its final cleanup record, which is the only
    place the supervisor names the survivors it left — so an absent record is
    *reported* as unproven rather than silently passing, unless neither the
    host nor the recovered records show that a command ever existed.

    Returns
    -------
    int | None
        The supervisor's status, or ``None`` when it could not be reaped.
    """
    facts = context if context is not None else _ReclaimContext()
    if control is not None:
        _request_termination(control)
    status, records = await _reap_within_budget(delegate, facts.reader)
    _report_reclaim(facts, records, status)
    if status is not None:
        return status
    report_supervised_cleanup(
        facts.observation,
        SupervisedCleanupReport.reclaim_failed(delegate.pid),
    )
    return None


def _report_reclaim(
    facts: _ReclaimContext,
    records: _ReclaimedRecords,
    status: int | None,
) -> None:
    """Publish what the reclaim recovered, or that it recovered nothing.

    Only a failure that never let a command exist publishes nothing, because
    there is then no subtree whose cleanup could be unproven.

    ``command_existed`` alone does not establish that. The host sets it only
    once the handshake has read the started record, so a handshake that times
    out or is cancelled leaves it false even when the supervisor had already
    created the command — and the reclaim's own drain is exactly what recovers
    the started record proving it did. A recovered command identifier therefore
    overrides the flag: the missing final record is unproven cleanup either way.
    """
    if facts.reader is None:
        return
    if not facts.command_existed and records.command_pid is None:
        return
    report_supervised_final(
        facts.observation,
        records.command_pid,
        records.final,
        status,
    )


@dc.dataclass(slots=True)
class _ReclaimedRecords:
    """What a reclaim recovered from the supervisor's channel.

    ``command_pid`` is the command the supervisor reported starting, or
    ``None`` when it never got that far; ``final`` is its cleanup record, or
    ``None`` when it was stopped before publishing one.

    The record is mutable on purpose: the drain fills one in place while it
    reads, so a deadline that cancels the drain still leaves everything
    recovered up to that point with the caller.
    """

    command_pid: int | None = None
    final: _Final | None = None


async def _reap_within_budget(
    delegate: asyncio.subprocess.Process,
    reader: _AsyncFrameReader | None,
) -> tuple[int | None, _ReclaimedRecords]:
    """Reap the supervisor and read its records under one shared budget.

    The reap and the record reads are one operation with one deadline: the
    reclaim is startup cleanup on a failure path, so letting each read start a
    fresh timeout would let a channel that stays open extend the whole reclaim
    past the bound the reclaim documents. Whatever has been recovered when the
    shared budget expires is returned, and the caller reports the rest as
    unproven.

    Returns
    -------
    tuple[int | None, _ReclaimedRecords]
        The supervisor's status and the records it published, either of which
        may be missing.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _RECLAIM_TIMEOUT_S
    status = await _reap_or_kill(delegate)
    if status is None or reader is None:
        return status, _ReclaimedRecords()
    # The drain gets only what the reap left of the shared budget, so a channel
    # that stays open cannot extend the reclaim past the bound it documents.
    # A reaped supervisor keeps its status even when its records went unread.
    # The reap may already have spent the whole budget; a negative remainder
    # then expires at once, which is the intended "no time left to read" case.
    remaining = max(0.0, deadline - loop.time())
    # The drain writes into a record the caller owns, so whatever it recovered
    # before the deadline expires survives the cancellation of its coroutine.
    # Replacing the result with an empty one would discard a started record the
    # drain had already read — which is the only evidence a command existed, and
    # so the difference between reporting unproven cleanup and suppressing it.
    records = _ReclaimedRecords()
    try:
        async with asyncio.timeout(remaining):
            await _drain_records(reader, records)
    except TimeoutError:
        pass
    return status, records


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


async def _drain_records(
    reader: _AsyncFrameReader,
    records: _ReclaimedRecords,
) -> _ReclaimedRecords:
    """Read the supervisor's remaining records, keeping the two that matter.

    The channel may hold a started announcement the handshake never consumed,
    so records are read until the stream ends rather than assuming the next one
    is final. A channel that fails or ends early simply yields what it had; the
    reclaim's own report covers the rest.

    *records* is filled in place rather than returned, so a cancellation
    arriving between two reads keeps whatever was already recovered.

    Returns
    -------
    _ReclaimedRecords
        The command identifier and final record the supervisor published.
    """
    while (record := await _next_record(reader)) is not None:
        match record:
            case _Started(pid=pid):
                records.command_pid = pid
            case _Final() as final_record:
                records.final = final_record
    return records


async def _next_record(
    reader: _AsyncFrameReader,
) -> _Started | _Exited | _Failure | _Final | None:
    """Read and decode one remaining record, or ``None`` when it cannot be.

    A malformed frame is a channel failure like any other, so the decode is
    inside the same guard as the read: an escaping ``_ProtocolError`` would
    replace the startup error the reclaim is unwinding past. Whatever was
    recovered before the bad frame is still returned by the caller.

    Returns
    -------
    _Started | _Exited | _Failure | _Final | None
        The next decoded record, or ``None`` at end of stream or on failure.
    """
    try:
        message = await asyncio.wait_for(reader.next_message(), _RECLAIM_TIMEOUT_S)
    except (TimeoutError, OSError, _ProtocolError):
        return None
    if message is None:
        return None
    try:
        return decode_record(message)
    except _ProtocolError:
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
