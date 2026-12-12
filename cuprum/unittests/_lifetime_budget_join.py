"""Shield-retry joins and cancellation accounting for the lifetime-budget recipe.

The composition must join a watchdog or interaction without abandoning it when
the caller cancels, and it must distinguish a caller's cancellation from a
teardown that merely surfaced as ``CancelledError``. These helpers own that
accounting; the race orchestration lives in
:mod:`cuprum.unittests._lifetime_budget_race` and the published composition in
:mod:`cuprum.unittests._lifetime_budget_support`.
"""

from __future__ import annotations

import asyncio


def _cancellation_count() -> int:
    """Return the current task's outstanding cancellation count.

    Returns
    -------
    int
        ``Task.cancelling()`` for the running task, or ``0`` when there is no
        running task to ask.
    """
    current = asyncio.current_task()
    return 0 if current is None else current.cancelling()


def _is_new_caller_cancellation(baseline: int) -> bool:
    """Whether a caller cancellation arrived after *baseline* was sampled.

    The baseline is taken before the join. A count above it is a cancellation
    delivered during this join; a count already at or above it is history the
    caller has kept, not a fresh request. ``Task.cancelling()`` is the only
    witness when the awaited task finishes as cancelled at the same instant the
    caller's cancellation is delivered, because the surfaced ``CancelledError``
    alone cannot say which source it came from.

    Returns
    -------
    bool
        ``True`` when the running task has been cancelled since *baseline*.
    """
    return _cancellation_count() > baseline


async def _absorb_shielded[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
    *,
    baseline: int | None = None,
) -> asyncio.CancelledError | None:
    """Wait for *task* through cancellation without abandoning it.

    The loop re-enters ``asyncio.shield`` after every cancellation, so a second
    request cannot leave the task unobserved while it is still unwinding. A
    caller cancellation delivered during this join is recorded even when the
    task finishes as cancelled at the same instant; a count the caller kept
    from before the join, and the task's own cancellation, are not recorded. A
    failure the task itself raised ends the loop; the caller reads it from the
    task rather than receiving it here, because the documented precedence has
    to weigh it against the block's error.

    Parameters
    ----------
    baseline : int | None, default=None
        The cancellation count sampled before the work that is being joined.
        ``None`` samples it here. A caller that may have requested its own
        cancellation before the join must pass an earlier count, or that
        request is mistaken for history.

    Returns
    -------
    asyncio.CancelledError | None
        The first caller cancellation absorbed.
    """
    if baseline is None:
        baseline = _cancellation_count()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if _is_new_caller_cancellation(baseline):
                cancellation = cancellation or exc
            if task.cancelled():
                break
        except BaseException:  # ruff: ignore[blind-except] - the task's own outcome is read by the caller
            break
    return cancellation


async def _join_task[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
    *,
    baseline: int | None = None,
) -> tuple[asyncio.CancelledError | None, BaseException | None]:
    """Wait for *task* through cancellation and report its own outcome.

    A failure the task itself raised is returned rather than raised, because
    the caller has to weigh it against the block's error.

    Parameters
    ----------
    baseline : int | None, default=None
        The cancellation count sampled before the work being joined. See
        :func:`_absorb_shielded`.

    Returns
    -------
    tuple[asyncio.CancelledError | None, BaseException | None]
        The first caller cancellation absorbed, and the task's own failure, if
        it had one. A cancelled task reports a fresh ``CancelledError`` rather
        than raising from ``exception()``.
    """
    cancellation = await _absorb_shielded(task, cancellation, baseline=baseline)
    if task.cancelled():
        return cancellation, asyncio.CancelledError()
    return cancellation, task.exception()


async def _reap_task[T](
    task: asyncio.Task[T],
    cancellation: asyncio.CancelledError | None,
) -> tuple[asyncio.CancelledError | None, BaseException | None]:
    """Join an interaction the composition has already cancelled.

    The task was cancelled before the ownership context was left, and the
    context exit is what lets its cleanup finish. Cancelling it again here
    would interrupt that cleanup, so this only joins it and absorbs further
    caller cancellations. The shield-retry loop keeps a cancellation from
    abandoning the task while it is still unwinding.

    A failure raised while the task unwinds is returned rather than discarded.
    A ``finally`` block that raises during cancellation ends the task with that
    failure, and the documented precedence has to rank it as the block's error.

    Returns
    -------
    tuple[asyncio.CancelledError | None, BaseException | None]
        The first caller cancellation absorbed, and the failure the task raised
        while unwinding, if any. A task that was merely cancelled reports no
        failure.
    """
    cancellation = await _absorb_shielded(task, cancellation)
    if task.cancelled():
        return cancellation, None
    return cancellation, task.exception()
