"""The supervised run's records, and the cleanup bookkeeping they imply.

The wrapper in ``cuprum._supervisor_process`` is two things at once: a process
handle that callers wait on and signal, and the reader of the supervisor's
control channel that turns its records into the command's status, usage, and
cleanup outcome. They change for different reasons — the handle follows
``asyncio.subprocess.Process``, while the record reader follows the wire
protocol — so they are separate units here.

This module owns the second one. Channel reading, exit publication, and cleanup
settlement have separate names and effects: :meth:`_SupervisorRecord.read_exit_report`
reads without publishing fields, :meth:`_SupervisorRecord.publish_exit_report`
records the exit outcome, and :meth:`_SupervisorRecord.start_cleanup` starts
settlement on request, :meth:`_SupervisorRecord.read_final` stops at end
of stream, :meth:`_SupervisorRecord.settle_and_record_cleanup` reaps the
supervisor and records whether its cleanup can be trusted, and
:meth:`_SupervisorRecord.mark_cleanup` records an outcome a *caller* forced.
The allowance the host spent is recorded here too, because a later settlement
in the same run must not start a second one.

Only the standard library and the stdlib-only cleanup windows leaf are
imported, and nothing here signals a process: the handle owns delivery, this
unit only records what the replies mean.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum._cleanup_windows import _observation_clock
from cuprum._rusage import ChildResourceUsage
from cuprum._supervised_cleanup_report import report_supervised_final
from cuprum._supervisor_diagnostics import (
    _has_cleanup_diagnostics,
    _log_supervisor_failed,
)
from cuprum._supervisor_errors import (
    _SUPERVISED_CLEANUP_ALLOWANCE_S,
    _SupervisedStatusMissingError,
)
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

# One decoded record, or ``None`` at end of stream or after a decode failure.
type _Record = _Exited | _Failure | _Final | _Started | None


@dc.dataclass(frozen=True, slots=True)
class _ExitReport:
    """One read exit-channel result, not yet published on the record owner."""

    record: _Record
    error: BaseException | None
    read_at: float


@dc.dataclass(frozen=True, slots=True)
class _CleanupOutcome:
    """What a settlement found, for the caller that reports it.

    ``final`` is ``None`` when the supervisor was stopped before publishing a
    cleanup record; ``supervisor_status`` is its own exit status.
    """

    observation: _StageObservation | None
    command_pid: int
    final: _Final | None
    supervisor_status: int


class _SupervisorRecord:
    """Read a supervisor's records and keep the state they establish.

    The fields are the command-facing facts a caller reads — status, resource
    usage, and exit instant — plus the cleanup bookkeeping a teardown asks
    about. They live here rather than on the handle so the handle can stay a
    plain ``asyncio.subprocess.Process`` implementation.
    """

    def __init__(
        self,
        *,
        pid: int,
        reader: _AsyncFrameReader,
        control: socket.socket,
        delegate: asyncio.subprocess.Process,
    ) -> None:
        """Start with no record read and no cleanup observed."""
        self.pid = pid
        self.observation: _StageObservation | None = None
        self.clock: cabc.Callable[[], float] = time.monotonic
        self.cleanup_task: asyncio.Task[None] | None = None
        self.cleanup_allowance = _SUPERVISED_CLEANUP_ALLOWANCE_S
        # Once the allowance has expired the supervisor was force-killed, so a
        # later settlement in the same run must not start a second allowance.
        # Repeating it would spend roughly twice the documented overshoot.
        self.allowance_expired = False
        self.returncode: int | None = None
        self.usage: ChildResourceUsage | None = None
        # Publication is the ordering point that permits cleanup settlement.
        # Reading the channel alone leaves command and cleanup state untouched.
        self._exit_report: _ExitReport | None = None
        self.escalated = False
        self.cleanup_incomplete = False
        self.final_error: BaseException | None = None
        self._reader = reader
        self._control = control
        self._delegate = delegate

    def attach_observation(self, observation: _StageObservation | None) -> None:
        """Attach the observation cleanup reports against.

        The observation also supplies the monotonic clock, so the exit stamp is
        measured on the same clock the run's deadline is.
        """
        self.observation = observation
        self.clock = _observation_clock(observation)

    def set_cleanup_grace(self, grace: float) -> None:
        """Bound cleanup settlement by the run's grace plus the allowance."""
        self.cleanup_allowance = max(0.0, grace) + _SUPERVISED_CLEANUP_ALLOWANCE_S

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record how cleanup ended, so the drain stays bounded."""
        if incomplete:
            self.cleanup_incomplete = True
        if allowance_expired:
            self.allowance_expired = True

    async def read_exit_report(self) -> _ExitReport:
        """Read an exit record and its timestamp without publishing state.

        Returns
        -------
        _ExitReport
            The decoded record, any read or decode error, and its observation
            time. No command status, usage, cleanup state, or retained exit
            report is changed.
        """
        record, error = await self._read_next_record()
        return _ExitReport(record=record, error=error, read_at=self.clock())

    def publish_exit_report(self, report: _ExitReport) -> int:
        """Publish a previously read exit report on this record owner.

        Returns
        -------
        int
            The command's recorded exit status.

        Raises
        ------
        _SupervisedStatusMissingError
            If the supervisor did not record the command's exit status.
        """
        self._exit_report = report
        self.final_error = report.error
        record = report.record
        if isinstance(record, (_Final, _Exited)):
            self._publish_exit(record)
        if self.returncode is None:
            msg = f"the supervisor did not record the exit status of command {self.pid}"
            raise _SupervisedStatusMissingError(msg) from report.error
        return self.returncode

    async def read_and_publish_exit(self) -> int:
        """Read the exit channel and publish its status and resource usage."""
        return self.publish_exit_report(await self.read_exit_report())

    def start_cleanup(
        self,
        read_final: cabc.Callable[[], cabc.Awaitable[_Final | None]],
    ) -> asyncio.Task[None] | None:
        """Start cleanup settlement once and return its task.

        *read_final* is the handle's own seam, supplied rather than resolved
        here so a test that replaces it on the handle still changes what
        cleanup reads. The record unit never looks the handle up itself.

        The task is created only on the first request after the exit record
        has been read, so repeated settlement calls observe the same task. It
        does not start before the exit read completes because both the exit
        read and settlement consume the same control channel. When the exit
        read consumed a final record it is passed directly rather than read
        from an exhausted channel.

        Returns
        -------
        asyncio.Task[None] | None
            The task that settles cleanup and reports its outcome, or ``None``
            when the exit record has not been read yet.
        """
        if self._exit_report is None:
            return None
        if self.cleanup_task is None:
            final = (
                self._exit_report.record
                if isinstance(self._exit_report.record, _Final)
                else None
            )
            self.cleanup_task = asyncio.create_task(
                self._settle_and_report(final, read_final)
            )
        return self.cleanup_task

    def _publish_exit(self, record: _Exited | _Final) -> None:
        """Record the command fields both exit and final records carry."""
        if record.usage is not None:
            self.usage = ChildResourceUsage(
                max_rss_bytes=record.usage.max_rss_bytes,
                user_cpu_seconds=record.usage.user_cpu_seconds,
                system_cpu_seconds=record.usage.system_cpu_seconds,
            )
        self.returncode = record.exit_code

    async def settle_and_record_cleanup(
        self,
        final: _Final | None,
        read_final: cabc.Callable[[], cabc.Awaitable[_Final | None]],
    ) -> _CleanupOutcome:
        """Wait for the supervisor, read its final record, and record cleanup.

        *read_final* is supplied by the handle rather than called here so the
        handle's own seam stays the one a test can replace: the record unit
        never resolves a name the handle does not publish.

        Publishing the outcome is the caller's, so a settlement can be asserted
        without a reporting double, and closing the control socket belongs to
        the handle that owns it.

        Returns
        -------
        _CleanupOutcome
            The final record, the supervisor's status, and the observation the
            outcome is reported against.
        """
        if final is None:
            final = await read_final()
        supervisor_status = await self._delegate.wait()
        # Record the cleanup state before the caller reports it. A logging
        # handler that raises would otherwise abort the reporting frame with
        # the wrapper still claiming the cleanup was complete — and the drain
        # reads that claim to decide how long a survivor may hold a pipe.
        # A missing final record leaves cleanup unproven, not settled; once
        # settlement has forced the supervisor, that stays true even if a late
        # record arrives.
        self.cleanup_incomplete = (
            self.cleanup_incomplete or final is None or _has_cleanup_diagnostics(final)
        )
        if final is not None:
            self.escalated = final.escalated
        return _CleanupOutcome(
            observation=self.observation,
            command_pid=self.pid,
            final=final,
            supervisor_status=supervisor_status,
        )

    async def _settle_and_report(
        self,
        final: _Final | None,
        read_final: cabc.Callable[[], cabc.Awaitable[_Final | None]],
    ) -> None:
        """Settle the cleanup, report it, and release the control socket."""
        try:
            outcome = await self.settle_and_record_cleanup(final, read_final)
            self.report_cleanup(outcome)
        finally:
            self._control.close()

    @staticmethod
    def report_cleanup(outcome: _CleanupOutcome) -> None:
        """Publish a settled outcome, reporting only what was found."""
        report_supervised_final(
            outcome.observation,
            outcome.command_pid,
            outcome.final,
            outcome.supervisor_status,
        )

    async def next_record(self) -> _Record:
        """Read one record and retain channel or decode failures on this owner."""
        record, error = await self._read_next_record()
        if error is not None:
            self.final_error = error
        return record

    async def _read_next_record(self) -> tuple[_Record, BaseException | None]:
        """Decode one channel message without changing record-owner state."""
        try:
            message = await self._reader.next_message()
        except (_ProtocolError, OSError) as error:
            return None, error
        if message is None:
            return None, None
        try:
            record = decode_record(message)
        except _ProtocolError as error:
            return None, error
        if isinstance(record, _Failure):
            _log_supervisor_failed(
                self.pid,
                stage=record.stage,
                errno=record.errno,
                message=record.message,
            )
        return record, None

    async def read_final(self) -> _Final | None:
        """Read records until the final cleanup record or end of stream."""
        while True:
            record = await self.next_record()
            match record:
                case None | _Failure():
                    return None
                case _Final():
                    return record


__all__ = ["_SupervisorRecord"]
