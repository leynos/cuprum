"""Finalization of capture handles for a late-I/O streamed run.

When line or stdin work overran the work window after a supervised drain, the
capture spills must be finalized before the timeout leaves this frame: the
normal finalization after a completed drain is unreachable once the late check
raises. The shielded finalization and the timeout report live together here so
the ordering is visible at the one call site that performs both.
"""

from __future__ import annotations

import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_late_io import _late_io_after_drain, _reported_timeout
from cuprum._subprocess_timeout import _handle_stream_timeout

if typ.TYPE_CHECKING:
    from cuprum._capture_types import CaptureSink
    from cuprum._stream_writer_completion import _WriterCompletion
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _DrainPair


async def _finalize_captures_and_raise_if_io_finished_late(
    execution: _SubprocessExecution,
    writer: _WriterCompletion,
    drains: _DrainPair,
    captures: tuple[CaptureSink | None, CaptureSink | None],
) -> None:
    """Finalize capture handles, then raise the run timeout for late I/O.

    The name states both effects because the order matters: a capture spill
    must be finalized before the timeout leaves this frame, since the normal
    finalization after a completed drain is unreachable once the late-I/O
    check raises.
    """
    if not _late_io_after_drain(execution, writer):
        return
    await _shielded_cleanup(_finalize_capture_handles(drains, captures))
    _handle_stream_timeout(
        TimeoutError(),
        stdout_text=drains[0].payload,
        stderr_text=drains[1].payload,
        timeout=_reported_timeout(execution),
    )


__all__ = [
    "_finalize_captures_and_raise_if_io_finished_late",
]
