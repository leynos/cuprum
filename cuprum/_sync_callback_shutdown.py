"""Settle explicitly supplied private-loop work within injected allowances."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import enum

_CALLBACK_SETTLE_S = 0.25
_EXECUTOR_SETTLE_S = 0.25


@dc.dataclass(frozen=True, slots=True)
class _TaskSettlement:
    """Completed and abandoned work observed at the shared deadline."""

    done: set[asyncio.Task[object]]
    pending: set[asyncio.Task[object]]


class _ExecutorOutcome(enum.Enum):
    """Bounded outcomes of the executor join."""

    SETTLED = "settled"
    EXPIRED = "expired"


async def _shutdown_callbacks(
    pending: set[asyncio.Task[object]],
    *,
    deadline: float,
) -> _TaskSettlement:
    """Request cancellation once and observe the supplied tasks until deadline."""
    for task in pending:
        if task.cancelling() == 0:
            task.cancel()
    return await _settle_tasks(pending, deadline=deadline)


async def _settle_tasks(
    pending: set[asyncio.Task[object]],
    *,
    deadline: float,
) -> _TaskSettlement:
    """Observe tasks without extending an absolute monotonic loop deadline."""
    if not pending:
        return _TaskSettlement(set(), set())
    done, abandoned = await asyncio.wait(
        pending, timeout=max(0.0, deadline - asyncio.get_running_loop().time())
    )
    return _TaskSettlement(done, abandoned)


def _is_executor_timeout_warning(error: RuntimeWarning, allowance_s: float) -> bool:
    """Recognize only CPython's two executor join timeout diagnostics."""
    return str(error) in {
        f"The executor did not {verb} joining its threads within {allowance_s} seconds."
        for verb in ("finishing", "finish")
    }


async def _join_legacy_executor(
    loop: asyncio.BaseEventLoop,
    allowance_s: float,
) -> _ExecutorOutcome:
    """Bound the await that precedes the timed join on early Python 3.12."""
    deadline = asyncio.timeout(allowance_s)
    try:
        async with deadline:
            # These releases join in finally, even on cancellation. The await
            # has already spent the allowance, so the join must be non-blocking.
            await loop.shutdown_default_executor(timeout=0)
    except RuntimeWarning as error:
        # The shutdown future can complete just before its thread exits. A
        # zero-time join then warns even though the executor has finished.
        if not _is_executor_timeout_warning(error, 0):
            raise
    except TimeoutError:
        if not deadline.expired():
            raise
        return _ExecutorOutcome.EXPIRED

    return _ExecutorOutcome.SETTLED


async def _shutdown_executor(
    loop: asyncio.BaseEventLoop,
    python_version: tuple[int, int, int],
    *,
    allowance_s: float = _EXECUTOR_SETTLE_S,
) -> _ExecutorOutcome:
    """Bound executor joining while preserving a pending command outcome."""
    if python_version < (3, 12, 3):
        return await _join_legacy_executor(loop, allowance_s)
    # A normal return can mean either completion or a non-fatal timeout
    # warning. Observe the same deadline on the private loop without changing
    # warning filters shared with the caller or other threads.
    expired = asyncio.Event()
    timer = loop.call_later(allowance_s, expired.set)
    try:
        await loop.shutdown_default_executor(timeout=allowance_s)
    except RuntimeWarning as error:
        # CPython warns before its non-waiting executor shutdown. If warning
        # policy raises that warning, loop.close() still performs the release.
        # Only this known diagnostic defers to the pending command outcome.
        if not _is_executor_timeout_warning(error, allowance_s):
            raise
        return _ExecutorOutcome.EXPIRED
    finally:
        timer.cancel()

    return _ExecutorOutcome.EXPIRED if expired.is_set() else _ExecutorOutcome.SETTLED
