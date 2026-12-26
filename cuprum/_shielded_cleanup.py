"""Cancellation-safe cleanup: the shield every teardown route runs under.

``_shielded_cleanup`` is the package's one answer to "finish this, even if the
caller is being cancelled". It retries a shielded awaitable until the owned task
finishes, so a cancellation cannot abandon a child that is being stopped or a
descriptor that is being closed.

It lives in its own module because it is the *seam* between two layers that
must not import each other: process termination, capture finalization, stream
settlement, and the supervisor teardown all owe it, and none of them owns it.
The caller supplies the work as a coroutine; nothing here knows what is being
cleaned up, which is what keeps every route's cancellation policy in one place.

Only the standard library and the cleanup-failure reporter are used.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

from cuprum._cleanup_reporting import _report_discarded_cleanup

if typ.TYPE_CHECKING:
    import collections.abc as cabc


async def _settle_shielded[T](task: asyncio.Task[T]) -> T | None:
    """Wait out a shielded task after cancellation; report what it produced.

    Retrieving the outcome here keeps a task failure from surfacing later as an
    unretrieved task exception. ``asyncio.wait`` is what does that waiting: it
    returns when the task finishes without raising the task's own exception, so
    a cleanup that fails while the caller is cancelled cannot replace the
    cancellation the caller is owed.

    A cancelled task is silent; a failed one is recorded rather than discarded
    with the task, so every cleanup call site has an explicit failure record.

    Returns
    -------
    T | None
        What the task produced, or ``None`` when it produced nothing or failed.
    """
    while not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait((task,))
    if task.cancelled():
        return None
    failure = task.exception()
    if failure is not None:
        _report_discarded_cleanup(failure)
        return None
    return task.result()


async def _shielded_cleanup[T](cleanup: cabc.Awaitable[T]) -> T:
    """Complete cleanup before re-raising any caller cancellation."""
    task = asyncio.ensure_future(cleanup)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _settle_shielded(task)
        raise


class _ShieldedStepFailure[T](typ.NamedTuple):
    """How one shielded cleanup step ended, for the caller to weigh.

    A cancellation is reported separately from an ordinary failure because the
    two are owed different treatment: a cancellation must always reach the
    caller — it is a request that the task stop, not a failure to report — while
    an ordinary failure may legitimately defer to an error the caller is
    already raising. Reporting both in one value keeps that distinction visible
    to the caller instead of flattening it here.

    The value is carried alongside the failure rather than only returned on
    success, because a step's *outcome* and its *completion* are independent
    facts. A stop that delivered what it was asked to and then had its caller
    cancelled has still stopped the child, and a caller describing that stop
    needs to say so; a report that dropped the value whenever anything went
    wrong would leave it unable to.
    """

    cancellation: asyncio.CancelledError | None
    failure: BaseException | None
    value: T | None


async def _run_shielded_step[T](
    cleanup: cabc.Awaitable[T],
) -> _ShieldedStepFailure[T]:
    """Run a shielded cleanup, reporting rather than raising how it ended.

    The step is shielded exactly as ``_shielded_cleanup`` shields it, so a
    cancellation arriving mid-step still completes it. What differs is only
    what happens to the outcome: it is returned, because a caller running two
    steps has to weigh the first against the second before it can say which
    failure, if any, the caller is owed. Absorbing the failure here would
    decide that too early; raising it here would abandon the second step.

    Returns
    -------
    _ShieldedStepFailure
        How the step ended — the cancellation it absorbed, the failure it
        raised, or neither — together with whatever the step produced. The
        value is absent only when the step failed or was cancelled.
    """
    task = asyncio.ensure_future(cleanup)
    try:
        value = await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        # The step's own value survives the cancellation rather than being
        # dropped: a stop that delivered its signal and was cancelled while the
        # delivery was finishing has still stopped the child, and the control
        # event describing it has to be emitted.
        return _ShieldedStepFailure(cancelled, None, await _settle_shielded(task))
    except BaseException as failed:  # ruff: ignore[blind-except] - reported, not handled: the caller weighs it against a later step's failure
        return _ShieldedStepFailure(None, failed, None)
    return _ShieldedStepFailure(None, None, value)


__all__ = [
    "_ShieldedStepFailure",
    "_run_shielded_step",
    "_settle_shielded",
    "_shielded_cleanup",
]
