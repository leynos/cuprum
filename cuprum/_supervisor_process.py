"""Host-side process handle for the supervised-descendant policy.

The wrapper exposes the *command's* identifier, exit status, and resource
usage, which the supervisor reports on its control channel. Every event, log
record, and result field that reports a pid then reports the process the caller
asked for, without a second identity threaded through the execution layer.

Signals a teardown sends are requests on the control channel, not signals to
the supervisor, until the cleanup allowance expires. Only then does the last
resort ``SIGKILL`` target the supervisor process itself. The supervisor remains
the host's direct child and is reaped by the ordinary ``wait4`` owner.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal as signal_module
import time
import typing as typ

from cuprum._rusage import ChildResourceUsage
from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
    report_supervised_final,
)
from cuprum._supervisor_channel import send_terminate_request
from cuprum._supervisor_diagnostics import (
    _has_cleanup_diagnostics,
    _log_supervisor_failed,
)
from cuprum._supervisor_errors import (
    _FORCED_EXIT_WAIT_S,
    _SUPERVISED_CLEANUP_ALLOWANCE_S,
    _SupervisedStatusMissingError,
)
from cuprum._supervisor_pipes import (
    _close_stream_transports,
    _feed_stdin,
    _read_stream,
)
from cuprum._supervisor_protocol import (
    _Exited,
    _Failure,
    _Final,
    _ProtocolError,
    _Started,
    decode_record,
)
from cuprum._supervisor_teardown import terminate_supervised_process

if typ.TYPE_CHECKING:
    import socket

    from cuprum._pipeline_types import _StageObservation
    from cuprum._supervisor_channel import _AsyncFrameReader

_LOGGER = logging.getLogger(__name__)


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
        reader: _AsyncFrameReader,
        command_pid: int,
    ) -> None:
        """Wrap a started supervisor and the command it reported."""
        self._delegate = delegate
        self.observation: _StageObservation | None = None
        self._transport = delegate
        self._control = control
        self._reader = reader
        self._exit_task: asyncio.Task[int] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_allowance = _SUPERVISED_CLEANUP_ALLOWANCE_S
        self._returncode: int | None = None
        self._usage: ChildResourceUsage | None = None
        self._escalated = False
        self._cleanup_incomplete = False
        self._exit_at: float | None = None
        self._final_error: BaseException | None = None
        self.pid = command_pid
        self.stdin = delegate.stdin
        self.stdout = delegate.stdout
        self.stderr = delegate.stderr

    @property
    @typ.override
    def returncode(self) -> int | None:
        """The command's exit code once its final record has arrived."""
        return self._returncode

    @property
    def resource_usage(self) -> ChildResourceUsage | None:
        """The command's own ``wait4`` usage, when reported.

        Returns
        -------
        ChildResourceUsage | None
            The command's usage, or ``None`` until the final record arrives.
        """
        return self._usage

    @property
    def exit_at(self) -> float | None:
        """The monotonic reading when the command's exit record arrived."""
        return self._exit_at

    def attach_observation(
        self,
        observation: _StageObservation | None,
    ) -> None:
        """Attach the execution observation cleanup reports against."""
        self.observation = observation

    @property
    def cleanup_escalated(self) -> bool:
        """Whether the supervisor compelled a descendant with ``SIGKILL``."""
        return self._escalated

    def set_cleanup_grace(self, grace: float) -> None:
        """Bound cleanup settlement by the run's grace plus the allowance."""
        self._cleanup_allowance = max(0.0, grace) + _SUPERVISED_CLEANUP_ALLOWANCE_S

    @property
    def cleanup_incomplete(self) -> bool:
        """Whether cleanup is known or believed to be incomplete.

        That covers a final record naming survivors or failures, a supervisor
        that ended without a final record, and settlement that exhausted its
        allowance. The stream drain reads it as "a survivor may still hold a
        pipe", so an unproven cleanup must be bounded like a reported one.
        """
        return self._cleanup_incomplete

    def close_output_transports(self) -> None:
        """Release this run's parent-side output descriptors.

        The ``wait4`` owner closes its own; the asyncio delegate's streams own
        the transports, which must be asked to close explicitly.
        """
        close = getattr(self._delegate, "close_output_transports", None)
        if callable(close):
            close()
            return
        _close_stream_transports(self._delegate.stdout, self._delegate.stderr)

    async def wait_for_exit(self) -> int:
        """Await the command's own exit, before cleanup settles."""
        if self._exit_task is None:
            self._exit_task = asyncio.create_task(self._await_exit())
        return await asyncio.shield(self._exit_task)

    @typ.override
    async def wait(self) -> int:
        """Await the command's exit and the supervisor's cleanup."""
        exit_code = await self.wait_for_exit()
        await self.settle_cleanup()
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

        Raises
        ------
        ValueError
            If *input* is given while stdin is not a pipe.
        """
        if input is not None and self.stdin is None:
            msg = "stdin is not a pipe"
            raise ValueError(msg)
        stdout_task = asyncio.create_task(_read_stream(self.stdout))
        stderr_task = asyncio.create_task(_read_stream(self.stderr))
        try:
            if self.stdin is not None:
                await _feed_stdin(self.stdin, input)
            stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
        finally:
            tasks = (stdout_task, stderr_task)
            for task in tasks:
                if not task.done():
                    task.cancel()
            # Retrieve both outcomes so a pending reader is joined even when
            # the other one raised; the original error still propagates.
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.wait()
        return typ.cast("bytes", stdout), typ.cast("bytes", stderr)

    async def _await_exit(self) -> int:
        """Read the command's exit record and start cleanup settlement.

        Returns
        -------
        int
            The command's recorded exit status.

        Raises
        ------
        _SupervisedStatusMissingError
            If the supervisor did not record the command's exit status.
        """
        record = await self._next_record()
        self._exit_at = time.monotonic()
        match record:
            case _Final():
                self._publish_exit(record)
                self._cleanup_task = asyncio.create_task(self._finish_cleanup(record))
            case _Exited():
                self._publish_exit(record)
                self._cleanup_task = asyncio.create_task(self._finish_cleanup(None))
            case _:
                self._cleanup_task = asyncio.create_task(self._finish_cleanup(None))
        if self._returncode is None:
            msg = f"the supervisor did not record the exit status of command {self.pid}"
            raise _SupervisedStatusMissingError(msg) from self._final_error
        return self._returncode

    def _publish_exit(self, record: _Exited | _Final) -> None:
        """Record the command fields both exit and final records carry."""
        if record.usage is not None:
            self._usage = ChildResourceUsage(
                max_rss_bytes=record.usage.max_rss_bytes,
                user_cpu_seconds=record.usage.user_cpu_seconds,
                system_cpu_seconds=record.usage.system_cpu_seconds,
            )
        self._returncode = record.exit_code

    async def _finish_cleanup(self, final: _Final | None) -> None:
        """Read the final record, reap the supervisor, and log diagnostics."""
        try:
            if final is None:
                final = await self._read_final()
            supervisor_status = await self._delegate.wait()
            report_supervised_final(
                self.observation,
                self.pid,
                final,
                supervisor_status,
            )
            # A missing final record leaves cleanup unproven, not settled; once
            # settlement has forced the supervisor, that stays true even if a
            # late record arrives.
            self._cleanup_incomplete = (
                self._cleanup_incomplete
                or final is None
                or _has_cleanup_diagnostics(final)
            )
            if final is not None:
                self._escalated = final.escalated
        finally:
            self._control.close()

    async def settle_cleanup(self) -> None:
        """Await cleanup outside the run's deadline, bounded by its allowance."""
        if self._cleanup_task is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(self._cleanup_task),
                self._cleanup_allowance,
            )
        except TimeoutError:
            # Settlement outlived its allowance, so whether the supervisor
            # finished cannot be assumed. Mark it unproven before forcing it,
            # because a guarded drain must bound a pipe a survivor may hold.
            self._cleanup_incomplete = True
            with contextlib.suppress(OSError):
                self.send_signal(signal_module.SIGKILL)
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._cleanup_task),
                    _FORCED_EXIT_WAIT_S,
                )
            except TimeoutError:
                self.hard_kill()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        asyncio.shield(self._cleanup_task),
                        _FORCED_EXIT_WAIT_S,
                    )
                report_supervised_cleanup(
                    self.observation,
                    SupervisedCleanupReport.allowance_expired(
                        self.pid,
                        allowance_s=self._cleanup_allowance,
                    ),
                )

    async def _next_record(
        self,
    ) -> _Exited | _Failure | _Final | _Started | None:
        """Read one record, converting channel and decode failures to ``None``."""
        try:
            message = await self._reader.next_message()
        except (_ProtocolError, OSError) as error:
            self._final_error = error
            return None
        if message is None:
            return None
        try:
            record = decode_record(message)
        except _ProtocolError as error:
            self._final_error = error
            return None
        if isinstance(record, _Failure):
            _log_supervisor_failed(
                self.pid,
                stage=record.stage,
                errno=record.errno,
                message=record.message,
            )
        return record

    async def _read_final(self) -> _Final | None:
        """Read records until the final cleanup record or end of stream."""
        while True:
            record = await self._next_record()
            match record:
                case None | _Failure():
                    return None
                case _Final():
                    return record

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
        """
        if signal not in {signal_module.SIGTERM, signal_module.SIGKILL}:
            msg = (
                "ProcessGroupPolicy.SUPERVISE_DESCENDANTS can deliver only "
                f"SIGTERM and SIGKILL, not signal {signal}"
            )
            raise ValueError(msg)
        force = signal == signal_module.SIGKILL
        try:
            send_terminate_request(self._control, force=force)
        except OSError:
            with contextlib.suppress(OSError):
                if force:
                    self._delegate.kill()
                else:
                    self._delegate.terminate()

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
    "terminate_supervised_process",
]
