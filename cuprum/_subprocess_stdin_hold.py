"""Hold an unproven supervised run's stdin writer to its work window.

The unproven supervised drain bounds the writer with its own work window, so
the fixed writer settle would cancel a producer the enclosing window still has
time for. This module owns that unbounded hold; it is separate so the settle
module keeps its budget arithmetic under the source ceiling.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._subprocess_task_outcomes import _StdinWriterLog


async def _hold_stdin_writer(
    stdin_task: asyncio.Task[None] | None,
    stdin_log: _StdinWriterLog | None = None,
) -> None:
    """Wait for a writer to finish without bounding it.

    The unproven supervised drain already bounds this wait with its own work
    window, so a second fixed settle here would cancel a producer that the
    enclosing window still has time for. The drain cancels the writer when
    that window expires.

    A producer failure is swallowed here only because the caller reports it:
    the drain reads the writer's own outcome after this hold returns and
    raises it before the drains are handed back. Cancelling the writer during
    the drain surfaces as the same swallowed failure, because the drain's
    timeout is what the caller is owed in that case.
    """
    if stdin_task is None:
        return
    try:
        await asyncio.wait({stdin_task})
    finally:
        # Retrieve the outcome whichever side of the cancellation the writer
        # landed on, so a failure inside the window is not reported against a
        # task nobody reads.
        if stdin_log is not None and stdin_task.done():
            with contextlib.suppress(BaseException):
                stdin_log.error = stdin_task.exception()


__all__ = ["_hold_stdin_writer"]
