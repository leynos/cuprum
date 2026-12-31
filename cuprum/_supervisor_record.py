"""Publish command facts and settle the supervisor on the same channel.

The record stores the command exit, usage, observation and cleanup state.
Only publication makes the exit report available to the settlement owner.
The process handle wires the two together. Settlement reads any outstanding
final record, waits for the supervisor and publishes the cleanup state before
reporting diagnostics. Forced cleanup remains visible across repeated waits.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum._cleanup_windows import _observation_clock
from cuprum._rusage import ChildResourceUsage
from cuprum._supervised_cleanup_report import (
    deliver_supervised_reports,
    report_supervised_final,
)
from cuprum._supervisor_diagnostics import _has_cleanup_diagnostics
from cuprum._supervisor_errors import (
    _SUPERVISED_CLEANUP_ALLOWANCE_S,
    _SupervisedStatusMissingError,
)
from cuprum._supervisor_protocol import _Exited, _Failure, _Final
from cuprum._supervisor_record_reader import (
    _Record,
    _SupervisorRecordReader,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import socket

    from cuprum._pipeline_types import _StageObservation
    from cuprum._supervisor_channel import _AsyncFrameReader


@dc.dataclass(frozen=True, slots=True)
class _ExitReport:
    """One read exit-channel result, not yet published on the record owner."""

    record: _Record
    error: BaseException | None
    read_at: float

    def exit_status(self, pid: int) -> int:
        """Return the reported status without publishing command or cleanup state.

        Returns
        -------
        int
            The exit status supplied by the supervisor.

        Raises
        ------
        _SupervisedStatusMissingError
            If the supervisor supplied no command exit status.
        """
        if (
            isinstance(self.record, (_Final, _Exited))
            and self.record.exit_code is not None
        ):
            return self.record.exit_code
        msg = f"the supervisor did not record the exit status of command {pid}"
        raise _SupervisedStatusMissingError(msg) from self.error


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
        clock: cabc.Callable[[], float],
    ) -> None:
        """Start with no record read and no cleanup observed."""
        self.pid = pid
        self.observation: _StageObservation | None = None
        self.clock = clock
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
        self.exit_report: _ExitReport | None = None
        self.escalated = False
        self.cleanup_incomplete = False
        self.final_error: BaseException | None = None
        self._record_reader = _SupervisorRecordReader(pid=pid, reader=reader)

    def attach_observation(self, observation: _StageObservation | None) -> None:
        """Attach the observation cleanup reports against.

        The observation also supplies the monotonic clock, so the exit stamp is
        measured on the same clock the run's deadline is.
        """
        self.observation = observation
        if observation is not None:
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
        result = await self._record_reader.read_next()
        return _ExitReport(
            record=result.record,
            error=result.error,
            read_at=self.clock(),
        )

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
        """  # ruff: ignore[docstring-extraneous-exception] - exit_status propagates the documented missing-status error.
        self.exit_report = report
        self.final_error = report.error
        record = report.record
        if isinstance(record, (_Final, _Exited)):
            self._publish_exit(record)
        if self.returncode is None:
            return report.exit_status(self.pid)
        return self.returncode

    def _publish_exit(self, record: _Exited | _Final) -> None:
        """Record the command fields both exit and final records carry."""
        if record.usage is not None:
            self.usage = ChildResourceUsage(
                max_rss_bytes=record.usage.max_rss_bytes,
                user_cpu_seconds=record.usage.user_cpu_seconds,
                system_cpu_seconds=record.usage.system_cpu_seconds,
            )
        self.returncode = record.exit_code

    async def next_record(self) -> _Record:
        """Read one record and retain channel or decode failures on this owner."""
        result = await self._record_reader.read_next()
        if result.error is not None:
            self.final_error = result.error
        return result.record

    async def read_final(self) -> _Final | None:
        """Read records until the final cleanup record or end of stream."""
        while True:
            record = await self.next_record()
            match record:
                case None | _Failure():
                    return None
                case _Final():
                    return record


@dc.dataclass(frozen=True, slots=True)
class _CleanupSettlement:
    """Schedule one channel consumer after the command exit is published.

    Read the observation from the shared state at completion. The process
    can attach it after construction, while the supervisor is still running.
    """

    state: _SupervisorRecord
    control: socket.socket
    delegate: asyncio.subprocess.Process

    def start(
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
        if self.state.exit_report is None:
            return None
        if self.state.cleanup_task is None:
            final = (
                self.state.exit_report.record
                if isinstance(self.state.exit_report.record, _Final)
                else None
            )
            self.state.cleanup_task = asyncio.create_task(
                self._settle_and_report(final, read_final)
            )
        return self.state.cleanup_task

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
        supervisor_status = await self.delegate.wait()
        # Record the cleanup state before the caller reports it. A logging
        # handler that raises would otherwise abort the reporting frame with
        # the wrapper still claiming the cleanup was complete — and the drain
        # reads that claim to decide how long a survivor may hold a pipe.
        # A missing final record leaves cleanup unproven, not settled; once
        # settlement has forced the supervisor, that stays true even if a late
        # record arrives.
        self.state.cleanup_incomplete = (
            self.state.cleanup_incomplete
            or final is None
            or _has_cleanup_diagnostics(final)
        )
        if final is not None:
            self.state.escalated = final.escalated
        return _CleanupOutcome(
            observation=self.state.observation,
            command_pid=self.state.pid,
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
            self.control.close()

    @staticmethod
    def report_cleanup(outcome: _CleanupOutcome) -> None:
        """Publish a settled outcome, reporting only what was found."""
        deliver_supervised_reports(
            outcome.observation,
            report_supervised_final(
                outcome.command_pid, outcome.final, outcome.supervisor_status
            ),
        )


__all__ = ["_CleanupSettlement", "_SupervisorRecord"]
