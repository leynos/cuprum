"""Hold an unproven supervised run's stdin writer to its work window.

The unproven supervised drain bounds the writer with its own work window, so
the fixed writer settle would cancel a producer the enclosing window still has
time for. This module owns that unbounded hold; it is separate so the settle
module keeps its budget arithmetic under the source ceiling.
"""

from __future__ import annotations

import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import asyncio


async def _hold_stdin_writer(stdin_task: asyncio.Task[None] | None) -> None:
    """Wait for a writer to finish without bounding it.

    The unproven supervised drain already bounds this wait with its own work
    window, so a second fixed settle here would cancel a producer that the
    enclosing window still has time for. The drain cancels the writer when
    that window expires.

    A producer failure is swallowed here because it is already published: the
    writer puts it in its log and the post-exit check reports it, exactly as
    the bounded settle's cancelling route does. Cancelling the writer during
    the drain surfaces as the same swallowed failure, because the drain's
    timeout is what the caller is owed.
    """
    if stdin_task is None:
        return
    with contextlib.suppress(Exception):
        await stdin_task


__all__ = ["_hold_stdin_writer"]
