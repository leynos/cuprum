"""Bound private-loop task settlement and CPython executor shutdown.

Only synchronous line callback scopes use these policies. Callback ownership
and failure reporting are supplied by the scope so this module owns no tasks.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._fail_open_logging import _emit_record

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_CALLBACK_SETTLE_S = 0.25
_EXECUTOR_SETTLE_S = 0.25
_LOGGER = logging.getLogger("cuprum._sync_callbacks")


async def _shutdown_callbacks(
    callbacks: set[asyncio.Future[None]],
    report_failure: cabc.Callable[
        [asyncio.Future[object], set[asyncio.Future[None]]], None
    ],
) -> None:
    """Cancel private-loop tasks and observe them for one shared allowance."""
    current = asyncio.current_task()
    pending = asyncio.all_tasks() - {current}
    # Detached line hooks already report late failures via _retrieve_callback.
    for task in pending:
        task.cancel()
    if not pending:
        return
    done, pending = await asyncio.wait(pending, timeout=_CALLBACK_SETTLE_S)
    for task in done - callbacks:
        report_failure(task, callbacks)
    if pending:
        _emit_record(
            _LOGGER,
            logging.WARNING,
            (
                "synchronous line callback shutdown abandoned pending tasks count=%s",
                (len(pending),),
            ),
            extra={
                "cuprum_action": "sync_callback_shutdown_abandoned",
                "cuprum_outcome": "abandoned",
                "cuprum_pending_tasks": len(pending),
                "cuprum_callback_allowance_s": _CALLBACK_SETTLE_S,
            },
        )


def _is_executor_timeout_warning(error: RuntimeWarning, allowance_s: float) -> bool:
    """Recognize only CPython's two executor join timeout diagnostics."""
    return str(error) in {
        f"The executor did not {verb} joining its threads within {allowance_s} seconds."
        for verb in ("finishing", "finish")
    }


async def _join_legacy_executor(loop: asyncio.BaseEventLoop) -> None:
    """Bound the await that precedes the timed join on early Python 3.12."""
    deadline = asyncio.timeout(_EXECUTOR_SETTLE_S)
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
        _report_executor_expiry()


async def _shutdown_executor(
    loop: asyncio.BaseEventLoop,
    python_version: tuple[int, int, int],
) -> None:
    """Bound executor joining while preserving a pending command outcome."""
    if python_version < (3, 12, 3):
        await _join_legacy_executor(loop)
        return
    try:
        await loop.shutdown_default_executor(timeout=_EXECUTOR_SETTLE_S)
    except RuntimeWarning as error:
        # CPython warns before its non-waiting executor shutdown. If warning
        # policy raises that warning, loop.close() still performs the release.
        # Only this known diagnostic defers to the pending command outcome.
        if not _is_executor_timeout_warning(error, _EXECUTOR_SETTLE_S):
            raise
        _report_executor_expiry()


def _report_executor_expiry() -> None:
    """Keep the deadline visible even when the caller promotes warnings."""
    _emit_record(
        _LOGGER,
        logging.WARNING,
        ("synchronous callback executor shutdown allowance expired", ()),
        extra={
            "cuprum_executor_allowance_s": _EXECUTOR_SETTLE_S,
            "cuprum_action": "sync_executor_shutdown_expired",
            "cuprum_outcome": "expired",
        },
    )
