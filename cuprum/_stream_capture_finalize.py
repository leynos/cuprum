"""Finalization of capture handles for a late-I/O streamed run.

When line or stdin work overran the work window after a supervised drain, the
capture spills must be finalized before the timeout leaves this frame: the
normal finalization after a completed drain is unreachable once the late check
raises. The shielded finalization and the timeout report live together here so
the ordering is visible at the one call site that performs both.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_late_io import _late_io_after_drain, _reported_timeout
from cuprum._subprocess_timeout import _handle_stream_timeout, _timeout_timestamp
from cuprum._timeout_reporting import _report_timeout_expiry

if typ.TYPE_CHECKING:
    from cuprum._capture_types import CaptureSink
    from cuprum._stream_writer_completion import _WriterCompletion
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _CollectionContext, _DrainPair


@dc.dataclass(frozen=True, slots=True)
class _LateIoFinalization:
    """The run state one late-I/O capture finalization acts on."""

    execution: _SubprocessExecution
    writer: _WriterCompletion
    drains: _DrainPair
    captures: tuple[CaptureSink | None, CaptureSink | None]
    exited_at: float | None = None

    @classmethod
    def from_context(
        cls,
        ctx: _CollectionContext,
        writer: _WriterCompletion,
        drains: _DrainPair,
    ) -> _LateIoFinalization:
        """Build the finalization request for one collection context."""
        return cls(
            typ.cast("_SubprocessExecution", ctx.execution),
            writer,
            drains,
            ctx.tasks.captures,
            exited_at=ctx.exited_at,
        )


async def _finalize_captures_and_raise_if_io_finished_late(
    request: _LateIoFinalization,
) -> None:
    """Finalize capture handles, then raise the run timeout for late I/O.

    The name states both effects because the order matters: a capture spill
    must be finalized before the timeout leaves this frame, since the normal
    finalization after a completed drain is unreachable once the late-I/O
    check raises.
    """
    if not _late_io_after_drain(request.execution, request.writer):
        return
    await _shielded_cleanup(_finalize_capture_handles(request.drains, request.captures))
    timeout = _reported_timeout(request.execution)
    _report_timeout_expiry(
        request.execution.observation,
        pid=request.execution.observation.started_pid,
        configured_timeout=timeout,
        mode="elapsed_deadline",
    )
    _handle_stream_timeout(
        TimeoutError(),
        payloads=(request.drains[0].payload, request.drains[1].payload),
        timeout=timeout,
        exited_at=_timeout_timestamp(
            request.exited_at, clock=request.execution.observation.monotonic_clock
        ),
    )


__all__ = [
    "_LateIoFinalization",
    "_finalize_captures_and_raise_if_io_finished_late",
]
