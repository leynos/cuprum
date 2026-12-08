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
import typing as typ

from cuprum._rusage import ChildResourceUsage
from cuprum._stream_transport import _stream_transport
from cuprum._supervisor_channel import send_terminate_request
from cuprum._supervisor_protocol import (
    _Failure,
    _Final,
    _ProtocolError,
    decode_record,
)

if typ.TYPE_CHECKING:
    import socket

    from cuprum._supervisor_channel import _AsyncFrameReader

_LOGGER = logging.getLogger(__name__)


class _SupervisedStatusMissingError(RuntimeError):
    """The supervisor ended without recording the command's exit status."""


# What the host allows a supervisor to spend cleaning up beyond the run's own
# graceful window. It covers the supervisor's shared SIGTERM grace plus its
# one-second forced-settlement bound and scheduling overhead.
_SUPERVISED_CLEANUP_ALLOWANCE_S = 2.0
# The last-resort wait after SIGKILLing the supervisor itself.
_FORCED_EXIT_WAIT_S = 1.0


async def _read_stream(stream: asyncio.StreamReader | None) -> bytes:
    """Return every byte from *stream*, or nothing when it is absent."""
    if stream is None:
        return b""
    return await stream.read()


def _close_stream_transports(
    stdout: asyncio.StreamReader | None,
    stderr: asyncio.StreamReader | None,
) -> None:
    """Close the asyncio transports behind two output streams."""
    for stream in (stdout, stderr):
        if stream is None:
            continue
        transport = _stream_transport(stream)
        close_transport = getattr(transport, "close", None)
        if callable(close_transport):
            close_transport()


def _release_failed_startup(delegate: asyncio.subprocess.Process) -> None:
    """Close the pipes a failed startup's supervisor delegate still holds."""
    stdin = delegate.stdin
    if stdin is not None and not stdin.is_closing():
        stdin.close()
    close_outputs = getattr(delegate, "close_output_transports", None)
    if callable(close_outputs):
        close_outputs()
        return
    _close_stream_transports(delegate.stdout, delegate.stderr)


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
        self._transport = delegate
        self._control = control
        self._reader = reader
        self._wait_task: asyncio.Task[int] | None = None
        self._returncode: int | None = None
        self._usage: ChildResourceUsage | None = None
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

    @typ.override
    async def wait(self) -> int:
        """Await the command's result and the supervisor's exit."""
        if self._wait_task is None:
            self._wait_task = asyncio.create_task(self._settle())
        return await asyncio.shield(self._wait_task)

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
        if input is not None:
            stdin = self.stdin
            if stdin is None:
                msg = "stdin is not a pipe"
                raise ValueError(msg)
            stdin.write(input)
            await stdin.drain()
            stdin.close()
        stdout, stderr = await asyncio.gather(
            _read_stream(self.stdout),
            _read_stream(self.stderr),
        )
        await self.wait()
        return stdout, stderr

    async def _settle(self) -> int:
        """Read the final record, reap the supervisor, and publish the result.

        Returns
        -------
        int
            The command's recorded exit status.

        Raises
        ------
        _SupervisedStatusMissingError
            If the supervisor did not record the command's exit status. The
            supervisor's own status is never substituted for it: a normal
            supervisor exit is zero, and reporting that as the command's status
            would turn an unproven supervision failure into success.
        """
        try:
            final = await self._await_final()
            supervisor_status = await self._delegate.wait()
            _log_final(self.pid, final, supervisor_status)
            if final is None or final.exit_code is None:
                msg = (
                    f"the supervisor did not record the exit status of "
                    f"command {self.pid}"
                )
                raise _SupervisedStatusMissingError(msg)
            if final.usage is not None:
                self._usage = ChildResourceUsage(
                    max_rss_bytes=final.usage.max_rss_bytes,
                    user_cpu_seconds=final.usage.user_cpu_seconds,
                    system_cpu_seconds=final.usage.system_cpu_seconds,
                )
            self._returncode = final.exit_code
            return final.exit_code
        finally:
            self._control.close()

    async def _await_final(self) -> _Final | None:
        """Read the terminal record, converting a broken channel to ``None``.

        Returns
        -------
        _Final | None
            The final record, or ``None`` when the supervisor did not send one.
        """
        try:
            message = await self._reader.next_message()
        except (_ProtocolError, OSError):
            return None
        if message is None:
            return None
        try:
            record = decode_record(message)
        except _ProtocolError:
            return None
        if isinstance(record, _Failure):
            _LOGGER.warning(
                "cuprum.supervised_supervisor_failed pid=%s stage=%s errno=%r "
                "message=%s; the supervisor ended without a final record",
                self.pid,
                record.stage,
                record.errno,
                record.message,
            )
            return None
        return record if isinstance(record, _Final) else None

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


_DIAGNOSTIC_FIELDS = (
    "survivors",
    "signals_failed",
    "reap_failures",
    "budget_expired",
)


def _has_cleanup_diagnostics(final: _Final) -> bool:
    """Report whether a final record carries an incomplete-cleanup fact."""
    return any(getattr(final, field) for field in _DIAGNOSTIC_FIELDS)


def _log_final(
    command_pid: int,
    final: _Final | None,
    supervisor_status: int | None,
) -> None:
    """Report a cleanup that left descendants or lost its record."""
    if final is None:
        _LOGGER.warning(
            "cuprum.supervised_record_missing pid=%s supervisor_status=%r; the "
            "supervisor ended without a final record, so descendant cleanup "
            "and the command's reported usage are unproven",
            command_pid,
            supervisor_status,
        )
        return
    if not _has_cleanup_diagnostics(final):
        return
    _LOGGER.warning(
        "cuprum.supervised_cleanup_incomplete pid=%s survivors=%s "
        "signals_failed=%s reap_failures=%s budget_expired=%s elapsed_s=%.3f; "
        "descendants of the supervised command outlived its cleanup",
        command_pid,
        final.survivors,
        final.signals_failed,
        final.reap_failures,
        final.budget_expired,
        final.elapsed_s,
    )


async def terminate_supervised_process(
    process: asyncio.subprocess.Process,
    grace_period: float,
) -> bool:
    """Clean up a supervised run within its documented allowance.

    Parameters
    ----------
    process:
        The supervised process handle.
    grace_period:
        The run's ``cancel_grace``, which the supervisor applies to its own
        graceful phase.

    Returns
    -------
    bool
        ``True`` when the supervisor settled within the allowance, ``False``
        when the host had to escalate beyond it.
    """
    if process.returncode is not None:
        return True
    process.terminate()
    allowance = max(0.0, grace_period) + _SUPERVISED_CLEANUP_ALLOWANCE_S
    try:
        await asyncio.wait_for(process.wait(), allowance)
    except _SupervisedStatusMissingError:
        return False
    except TimeoutError:
        process.kill()
        try:
            await asyncio.wait_for(process.wait(), _FORCED_EXIT_WAIT_S)
        except _SupervisedStatusMissingError:
            return False
        except TimeoutError:
            hard_kill = getattr(process, "hard_kill", None)
            if callable(hard_kill):
                hard_kill()
            with contextlib.suppress(TimeoutError, _SupervisedStatusMissingError):
                await asyncio.wait_for(process.wait(), _FORCED_EXIT_WAIT_S)
            _LOGGER.warning(
                "cuprum.supervised_cleanup_allowance_expired pid=%s "
                "allowance_s=%.3f; the supervisor did not settle and was "
                "force-killed, so its subtree may have outlived the run",
                process.pid,
                allowance,
            )
            return False
        return False
    return True


__all__ = [
    "_SupervisedProcess",
    "terminate_supervised_process",
]
