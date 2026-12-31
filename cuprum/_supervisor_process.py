"""Host-side process handle for the supervised-descendant policy.

The wrapper exposes the *command's* identifier, exit status, and resource
usage, which the supervisor reports on its control channel. Every event, log
record, and result field that reports a pid then reports the process the caller
asked for, without a second identity threaded through the execution layer.

The handle and the record reader are separate units. This module owns the
handle: it implements ``asyncio.subprocess.Process``, owns the stdio pipes, and
delivers termination as requests on the control channel rather than as signals.
``cuprum._supervisor_record`` owns what the supervisor's replies mean. The
delegations below are the whole interface between them.

Signals a teardown sends are requests on the control channel, not signals to
the supervisor, until the cleanup allowance expires; only then does the last
resort ``SIGKILL`` target the supervisor itself, which the ordinary ``wait4``
owner still reaps.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal as signal_module
import typing as typ

from cuprum._supervisor_errors import (
    _SUPERVISED_CLEANUP_ALLOWANCE_S as _SUPERVISED_CLEANUP_ALLOWANCE_S,
)
from cuprum._supervisor_errors import (
    _SupervisedStatusMissingError as _SupervisedStatusMissingError,
)
from cuprum._supervisor_pipes import (
    _close_output_transports,
    _communicate_pipes,
)
from cuprum._supervisor_record import _CleanupSettlement, _ExitReport, _SupervisorRecord
from cuprum._supervisor_signal_routing import _route_supervisor_signal
from cuprum._supervisor_teardown import (
    settle_cleanup,
)
from cuprum._supervisor_teardown import (
    terminate_supervised_process as terminate_supervised_process,
)

if typ.TYPE_CHECKING:
    import socket

    from cuprum._pipeline_types import _StageObservation
    from cuprum._rusage import ChildResourceUsage
    from cuprum._supervisor_protocol import _Final


class _SupervisedProcess(asyncio.subprocess.Process):
    """A command handle whose direct child is a supervising process.

    ``pid``, ``returncode``, and ``resource_usage`` describe the command, not
    the supervisor. The delegated process remains the host's direct child and
    supplies the stdio pipes and the reap.
    """

    def __init__(
        self,
        delegate: asyncio.subprocess.Process,
        control: socket.socket,
        record: _SupervisorRecord,
    ) -> None:
        """Wrap a started supervisor with its explicit command-record owner."""
        self._delegate = delegate
        self._control = control
        self._record = record
        self._settlement = _CleanupSettlement(record, control, delegate)
        self._exit_task: asyncio.Task[_ExitReport] | None = None
        self.pid = record.pid
        self.stdin = delegate.stdin
        self.stdout = delegate.stdout
        self.stderr = delegate.stderr

    @property
    @typ.override
    def returncode(self) -> int | None:
        """The command's exit code once its final record has arrived."""
        return self._record.returncode

    @property
    def resource_usage(self) -> ChildResourceUsage | None:
        """The command's own ``wait4`` usage, or ``None`` until reported."""
        return self._record.usage

    @property
    def observation(self) -> _StageObservation | None:
        """The execution observation cleanup reports against."""
        return self._record.observation

    def configure(
        self,
        *,
        observation: _StageObservation | None,
        grace: float,
    ) -> None:
        """Finish the handle's setup: the run's observation and its grace.

        These are one step because a handle handed to a caller must already
        carry both: a record stamped on a foreign clock, or one still bounding
        cleanup by the default allowance, is a half-configured run. A ``None``
        observation leaves the record on its own clock, and a negative grace
        clamps to zero, so a caller's arithmetic cannot shrink the allowance
        below nothing.
        """
        self._record.attach_observation(observation)
        self._record.set_cleanup_grace(max(0.0, grace))

    @property
    def cleanup_escalated(self) -> bool:
        """Whether the supervisor compelled a descendant with ``SIGKILL``."""
        return self._record.escalated

    @property
    def cleanup_incomplete(self) -> bool:
        """Whether cleanup is known or believed to be incomplete.

        That covers a final record naming survivors or failures, a supervisor
        that ended without a final record, and settlement that exhausted its
        allowance. The stream drain reads it as "a survivor may still hold a
        pipe", so an unproven cleanup must be bounded like a reported one.
        """
        return self._record.cleanup_incomplete

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record how cleanup ended, so the drain stays bounded.

        Both flags are monotonic: once cleanup is unproven or the allowance is
        spent, a later caller cannot restore either claim.
        """
        if incomplete or allowance_expired:
            self._record.mark_cleanup(
                incomplete=incomplete,
                allowance_expired=allowance_expired,
            )

    @property
    def cleanup_task(self) -> asyncio.Task[None] | None:
        """The task that reads the final record and reaps the supervisor."""
        return self._record.cleanup_task

    @property
    def cleanup_allowance(self) -> float:
        """How long the host waits for cleanup before forcing it."""
        return self._record.cleanup_allowance

    @property
    def allowance_expired(self) -> bool:
        """Whether an earlier settlement had to force the supervisor."""
        return self._record.allowance_expired

    def close_output_transports(self) -> None:
        """Release this run's parent-side output descriptors.

        The ``wait4`` owner closes its own; the asyncio streams are asked.
        """
        _close_output_transports(self._delegate)

    def start_cleanup(self) -> None:
        """Ensure the supervisor's cleanup settlement task is running.

        Cleanup is requested explicitly by the teardown and settlement
        boundaries rather than by an exit read, so a caller that needs only
        the exit status does not start reaping the supervisor. Repeated calls
        observe the same task.
        """
        self._settlement.start(self._read_final)

    async def _read_exit_report(self) -> _ExitReport:
        """Read the shared exit report without publishing command facts."""
        if self._exit_task is None:
            self._exit_task = asyncio.create_task(self._record.read_exit_report())
        return await asyncio.shield(self._exit_task)

    async def wait_for_exit(self) -> int:
        """Read the command exit status without publishing status or usage."""
        report = await self._read_exit_report()
        return report.exit_status(self.pid)

    async def _read_and_publish_exit(self) -> int:
        """Read the exit channel and explicitly publish the command facts."""
        return self._record.publish_exit_report(await self._read_exit_report())

    @typ.override
    async def wait(self) -> int:
        """Await the command's exit and the supervisor's cleanup."""
        exit_code = await self._read_and_publish_exit()
        await settle_cleanup(self, clock=self._record.clock)
        return exit_code

    @typ.override
    async def communicate(
        self,
        input: bytes | bytearray | memoryview | None = None,
    ) -> tuple[bytes, bytes]:
        """Write *input*, read the captured streams, and settle the command.

        The inherited method expects this object to own an asyncio transport,
        but the delegate owns the pipes here; reading them directly keeps
        :meth:`wait` as the one place that settles the command's status.

        Returns
        -------
        tuple[bytes, bytes]
            The captured stdout and stderr.

        Supplying input without a stdin pipe raises ValueError.
        """
        stdout, stderr = await _communicate_pipes(
            self.stdin, self.stdout, self.stderr, input
        )
        await self.wait()
        return stdout, stderr

    async def _read_final(self) -> _Final | None:
        """Read records until the final cleanup record or end of stream.

        Kept on the handle because it is the seam a test replaces to simulate a
        supervisor that dies without a final record; the record unit is handed
        this callable rather than resolving it itself.

        Returns
        -------
        _Final | None
            The final record, or ``None`` if the stream ended without one.
        """
        return await self._record.read_final()

    @typ.override
    def send_signal(self, signal: int) -> None:
        """Ask the supervisor to clean up, or to escalate immediately.

        ``SIGKILL`` asks for the forced phase and ``SIGTERM`` for the graceful
        phase. The control protocol carries no other signal, so mapping one
        onto termination would silently deliver something the caller did not
        ask for; such a request is refused instead. If the request cannot be
        written, the supervisor process itself is signalled so the run still
        ends.

        Raises
        ------
        ValueError
            If *signal* is neither ``SIGTERM`` nor ``SIGKILL``.
        """  # ruff: ignore[docstring-extraneous-exception] - the routing unit validates it.
        _route_supervisor_signal(
            signal,
            control=self._control,
            delegate=self._delegate,
        )

    @typ.override
    def terminate(self) -> None:
        """Ask the supervisor for its graceful descendant cleanup."""
        self.send_signal(signal_module.SIGTERM)

    @typ.override
    def kill(self) -> None:
        """Ask the supervisor for immediate forced descendant cleanup."""
        self.send_signal(signal_module.SIGKILL)

    def hard_kill(self) -> None:
        """SIGKILL the supervisor itself when it cannot be made to respond."""
        with contextlib.suppress(OSError):
            self._delegate.kill()


__all__ = [
    "_SupervisedProcess",
    # Re-exported from :mod:`cuprum._supervisor_teardown`, which owns the
    # allowance policy, so this module's historical import path still resolves.
    "terminate_supervised_process",
]
