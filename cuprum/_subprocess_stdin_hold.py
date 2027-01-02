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

from cuprum._subprocess_task_outcomes import (
    _consumer_failure,
    _published_writer_failure,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_task_outcomes import _StdinWriterLog

type _HoldTask = asyncio.Task[object] | asyncio.Task[None]


def _pending_tasks(
    stdin_task: asyncio.Task[None],
    consumers: cabc.Sequence[asyncio.Task[object] | None],
) -> set[_HoldTask]:
    """Return the writer and consumers that have not settled yet."""
    return {
        task
        for task in (stdin_task, *consumers)
        if task is not None and not task.done()
    }


def _still_pending(tasks: set[_HoldTask]) -> set[_HoldTask]:
    """Drop the tasks that have settled."""
    return {task for task in tasks if not task.done()}


def _raise_first_consumer_failure(
    consumers: cabc.Sequence[asyncio.Task[object] | None],
    stdin_log: _StdinWriterLog | None,
) -> None:
    """Raise a consumer failure only while the writer has published none."""
    if _published_writer_failure(stdin_log) is not None:
        return
    failure = _consumer_failure(consumers)
    if failure is not None:
        raise failure


def _record_writer_failure(
    stdin_task: asyncio.Task[None],
    stdin_log: _StdinWriterLog | None,
) -> None:
    """Retrieve a finished writer's outcome into its log if it is owned."""
    # Retrieve the outcome whichever side of the cancellation the writer
    # landed on, so a failure inside the window is not reported against a
    # task nobody reads.
    if stdin_log is not None and stdin_task.done():
        with contextlib.suppress(BaseException):
            error = stdin_task.exception()
            if stdin_log.error is None:
                stdin_log.error = error


async def _hold_stdin_writer(
    stdin_task: asyncio.Task[None] | None,
    stdin_log: _StdinWriterLog | None = None,
    *,
    consumers: cabc.Sequence[asyncio.Task[object] | None] = (),
) -> None:
    """Wait for a writer to finish without bounding it.

    The unproven supervised drain already bounds this wait with its own work
    window, so a second fixed settle here would cancel a producer that the
    enclosing window still has time for. The drain cancels the writer when
    that window expires.

    Consumer tasks are watched alongside the writer so the first consumer
    failure is raised while the writer is still held rather than becoming a
    timeout when the enclosing bound expires. A writer failure is still left
    to the caller's writer-first check, which runs as soon as the hold
    returns. Cancelling the writer during the drain surfaces as the same
    swallowed failure, because the drain's timeout is what the caller is owed
    in that case.
    """
    if stdin_task is None:
        return
    try:
        if stdin_task.done():
            return
        _raise_first_consumer_failure(consumers, stdin_log)
        pending = _pending_tasks(stdin_task, consumers)
        while True:
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if stdin_task.done():
                return
            _raise_first_consumer_failure(consumers, stdin_log)
            pending = _still_pending(pending)
    finally:
        _record_writer_failure(stdin_task, stdin_log)


__all__ = ["_hold_stdin_writer"]
