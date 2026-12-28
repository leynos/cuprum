"""Reclamation of a supervisor whose startup did not complete.

The host starts a supervisor and reads its first record; when that never
arrives — a refused spawn, a timeout, a cancellation — this module stops the
supervisor, reaps it under one shared budget, and reports what it recovered.
The budget covers the graceful wait, the forced wait after ``SIGKILL``, and
draining any records left on the control channel; the first two each take at
most half of it and the drain takes whatever remains. The bounded handshake
read lives in ``cuprum._supervisor_handshake``; the two are separate so each
stays inside the project's size ceiling.

Only the standard library and the protocol codec are used.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
    report_supervised_final,
)
from cuprum._supervisor_channel import send_terminate_request
from cuprum._supervisor_protocol import (
    _Exited,
    _Failure,
    _Final,
    _ProtocolError,
    _Started,
    decode_record,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socket

    from cuprum._pipeline_types import _StageObservation
    from cuprum._supervisor_channel import _AsyncFrameReader

# A supervisor is a fresh interpreter that imports two small stdlib-only
# modules. Two seconds admits a loaded host without hanging a broken one.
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

    ``pre_command_failure`` is the one fact that confirms no command was ever
    created: the handshake read a failure record from a pre-command stage. A
    silent exit without that confirmation is an unknown startup outcome, not a
    clean one, because the supervisor may have died after creating the command
    and before announcing it.
    """

    observation: _StageObservation | None = None
    reader: _AsyncFrameReader | None = None
    command_existed: bool = True
    pre_command_failure: bool = False


async def _reclaim_supervisor(
    delegate: asyncio.subprocess.Process,
    control: socket.socket | None = None,
    *,
    context: _ReclaimContext | None = None,
    clock: cabc.Callable[[], float],
) -> _ReclaimResult:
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
    _ReclaimResult
        The supervisor's status, the records recovered, and whether the
        reclamation itself failed. Reporting is the caller's, so a reclaim can
        be asserted without a reporting double.
    """
    facts = context if context is not None else _ReclaimContext()
    if control is not None:
        _request_termination(control)
    status, records = await _reap_within_budget(delegate, facts.reader, clock=clock)
    return _ReclaimResult(
        status=status,
        records=records,
        facts=facts,
        supervisor_pid=delegate.pid,
    )


def report_reclaim(result: _ReclaimResult) -> None:
    """Publish what a reclaim recovered, or that the reclamation failed.

    A reclaim that could not reap the supervisor reports that instead of a
    record outcome: there is no attempt to judge when the supervisor survived.
    """
    if result.status is not None:
        _report_reclaim(result.facts, result.records, result.status)
        return
    report_supervised_cleanup(
        result.facts.observation,
        SupervisedCleanupReport.reclaim_failed(result.supervisor_pid),
    )


async def _reclaim_and_report(
    delegate: asyncio.subprocess.Process,
    control: socket.socket,
    *,
    context: _ReclaimContext,
) -> None:
    """Reclaim *delegate* and report the outcome as one shielded operation.

    Reporting is inside the shield so a cancellation arriving while the
    reclaim runs cannot skip it: the cleanup result exists either way, and the
    cancellation is re-raised once the report has been published.
    """
    result = await _reclaim_supervisor(
        delegate, control, context=context, clock=asyncio.get_running_loop().time
    )
    report_reclaim(result)


def _report_reclaim(
    facts: _ReclaimContext,
    records: _ReclaimedRecords,
    status: int | None,
) -> None:
    """Publish what the reclaim recovered, or that it recovered nothing.

    Only a confirmed pre-command failure publishes nothing, because there is
    then no subtree whose cleanup could be unproven. A pre-command failure is
    confirmed by a failure record at a pre-command stage — either the one the
    handshake read or one this reclaim drained — with no started record
    alongside it.

    ``command_existed`` alone does not establish that. The host sets it only
    once the handshake has read the started record, so a handshake that times
    out or is cancelled leaves it false even when the supervisor had already
    created the command — and the reclaim's own drain is exactly what recovers
    the started record proving it did. Equally, a silent exit with neither a
    started record nor a failure record may have happened after the command was
    created and before it was announced, so that unknown outcome is reported as
    unproven cleanup rather than suppressed.
    """
    if facts.reader is None:
        return
    if _is_confirmed_pre_command_failure(facts, records):
        return
    report_supervised_final(
        facts.observation,
        records.command_pid,
        records.final,
        status,
    )


def _is_confirmed_pre_command_failure(
    facts: _ReclaimContext,
    records: _ReclaimedRecords,
) -> bool:
    """Whether startup has been proven to fail before any command existed."""
    if facts.command_existed or records.command_pid is not None:
        return False
    return facts.pre_command_failure or records.pre_command_failure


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
    pre_command_failure: bool = False


@dc.dataclass(frozen=True, slots=True)
class _ReclaimResult:
    """What a reclamation found, for the caller that reports it.

    ``status`` is the supervisor's own exit status, or ``None`` when it could
    not be reaped; ``records`` is whatever its channel yielded.
    """

    status: int | None
    records: _ReclaimedRecords
    facts: _ReclaimContext
    supervisor_pid: int


async def _reap_within_budget(
    delegate: asyncio.subprocess.Process,
    reader: _AsyncFrameReader | None,
    *,
    clock: cabc.Callable[[], float],
) -> tuple[int | None, _ReclaimedRecords]:
    """Reap the supervisor and read its records under one shared budget.

    The graceful wait, the forced wait after ``SIGKILL``, and the record drain
    all draw on one deadline. The first two take at most half the budget each,
    so a supervisor that ignores both signals cannot spend more than the total
    budget before the drain starts; a supervisor that settles early leaves the
    rest for the drain. Whatever has been recovered when the budget expires is
    returned, and the caller reports the rest as unproven.

    Returns
    -------
    tuple[int | None, _ReclaimedRecords]
        The supervisor's status and the records it published, either of which
        may be missing.
    """
    deadline = clock() + _RECLAIM_TIMEOUT_S
    # The budget is split evenly between the graceful wait and the forced wait
    # after SIGKILL, so the two together never exceed the one deadline. A
    # supervisor that settles early leaves the rest of the budget to the
    # record drain below.
    half = _RECLAIM_TIMEOUT_S / 2
    status = await _reap_or_kill(
        delegate,
        share_s=half,
        clock=clock,
        deadline=deadline,
    )
    if status is None or reader is None:
        return status, _ReclaimedRecords()
    # The drain gets only what the reap left of the shared budget, so a channel
    # that stays open cannot extend the reclaim past the bound it documents.
    # A reaped supervisor keeps its status even when its records went unread.
    # The reap may already have spent the whole budget; a negative remainder
    # then expires at once, which is the intended "no time left to read" case.
    remaining = max(0.0, deadline - clock())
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


async def _reap_or_kill(
    delegate: asyncio.subprocess.Process,
    *,
    share_s: float,
    clock: cabc.Callable[[], float],
    deadline: float,
) -> int | None:
    """Reap the supervisor, killing it once if the graceful wait expires.

    *share_s* bounds each of the shares of the reclaim budget each wait
    may spend, capped by the absolute *deadline* so a late first wait cannot
    leave the forced wait a fresh half-budget.

    Returns
    -------
    int | None
        The supervisor's status, or ``None`` when even the forced wait expired.
    """
    grace_timeout = max(0.0, min(share_s, deadline - clock()))
    try:
        return await asyncio.wait_for(delegate.wait(), grace_timeout)
    except TimeoutError:
        with contextlib.suppress(OSError):
            delegate.kill()
    forced_timeout = max(0.0, min(share_s, deadline - clock()))
    if forced_timeout <= 0.0:
        return None
    try:
        return await asyncio.wait_for(delegate.wait(), forced_timeout)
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
            case _Failure() as failure:
                records.pre_command_failure = (
                    records.pre_command_failure or failure.is_pre_command
                )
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


__all__ = [
    "_RECLAIM_TIMEOUT_S",
    "_ReclaimContext",
    "_ReclaimResult",
    "_ReclaimedRecords",
    "_reclaim_and_report",
    "_reclaim_supervisor",
    "report_reclaim",
]
