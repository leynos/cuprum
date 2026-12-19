"""The bounded windows a run's cleanup waits inside.

These figures are shared by modules that cannot import one another: the drain
that settles readers, the post-exit path that bounds a survivor-held pipe, and
the deadline that re-decides a window mid-wait. Keeping them in a leaf module
with no ``cuprum`` imports is what lets each of those read one definition
without the importers forming a cycle, and it means a change to a window moves
every route that honours it rather than only the one that was edited.
"""

from __future__ import annotations

import contextlib
import time
import typing as typ

# A run with no configured timeout is unbounded, so settled cleanup bounds its
# wait for a survivor-held pipe; the window keeps a stuck pipe from hanging it.
# It also bounds a drain's wait for readers that suppress cancellation, because
# a reader that refuses to stop would otherwise hold the caller for ever.
if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

_INCOMPLETE_CLEANUP_DRAIN_S = 2.0

# Readers get half of that window, and the settlement that owns the window
# spends the rest. The split matters: the outer allowance must outlast the
# gather it wraps, or the wrapper expires at the same instant the gather would
# have reported its own abandonment, and which of the two an operator sees
# depends on scheduling.
_READER_SETTLE_S = _INCOMPLETE_CLEANUP_DRAIN_S / 2


def _observation_clock(observation: object) -> cabc.Callable[[], float]:
    """Return *observation*'s monotonic clock, or the process clock.

    Observations injected by tests and production runs alike may publish a
    ``monotonic_clock``; falling back to :func:`time.monotonic` keeps the one
    extraction shared by the stdin writer, the writer watch, and the drain.

    Returns
    -------
    collections.abc.Callable[[], float]
        The callable that reads the relevant monotonic clock.
    """
    clock = getattr(observation, "monotonic_clock", None)
    if callable(clock):
        return typ.cast("cabc.Callable[[], float]", clock)
    return time.monotonic


def _retrieve_task_outcome(task: asyncio.Future[typ.Any]) -> None:
    """Mark a settled task's outcome as observed so the loop never reports it.

    ``asyncio.wait`` reports *whether* a task finished, never *how*; a task
    nobody reports on would otherwise keep its exception attached and be
    reported by the loop as an unretrieved task exception, attributing a
    failure to a reader or a gather cuprum has already stopped waiting for.
    Calling ``exception()`` is the only way to say the outcome was seen.

    Registered as a done callback rather than called from the waiting paths,
    because the outcome this exists for is the one no waiting path reaches: a
    task that fails *after* its waiter was cancelled, or after the helper that
    bounded it has already returned. On the paths that do go on to await the
    task, retrieval changes nothing the caller sees — ``exception()`` marks the
    traceback as logged without consuming the exception, so a later ``await``
    still raises it.

    It lives in this leaf module because two unrelated owners need it — the
    stdin reclaim and the bounded drain — and neither may import the other.
    """
    if task.cancelled():
        return
    with contextlib.suppress(BaseException):
        task.exception()


__all__ = [
    "_INCOMPLETE_CLEANUP_DRAIN_S",
    "_READER_SETTLE_S",
    "_observation_clock",
    "_retrieve_task_outcome",
]
