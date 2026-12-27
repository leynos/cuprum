"""Report private synchronous callback lifecycle outcomes without raising."""

from __future__ import annotations

import logging
import typing as typ

if typ.TYPE_CHECKING:
    import asyncio

    from cuprum._sync_callback_loop import _SettlementOutcome

from cuprum._fail_open_logging import _emit_record

_LOGGER = logging.getLogger("cuprum._sync_callbacks")


def _report_abandoned(
    count: int, allowance_s: float, *, generators: bool = False
) -> None:
    """Report abandoned private-loop work without replacing the command outcome."""
    action = (
        "sync_asyncgen_shutdown_abandoned"
        if generators
        else "sync_callback_shutdown_abandoned"
    )
    _emit_record(
        _LOGGER,
        logging.WARNING,
        (
            "synchronous line callback shutdown abandoned pending tasks count=%s",
            (count,),
        ),
        extra={
            "cuprum_action": action,
            "cuprum_outcome": "abandoned",
            "cuprum_pending_tasks": count,
            "cuprum_callback_allowance_s": allowance_s,
        },
    )


def _report_executor_expiry(allowance_s: float) -> None:
    """Report an expired executor allowance at the lifecycle boundary."""
    _emit_record(
        _LOGGER,
        logging.WARNING,
        ("synchronous callback executor shutdown allowance expired", ()),
        extra={
            "cuprum_action": "sync_executor_shutdown_expired",
            "cuprum_outcome": "expired",
            "cuprum_executor_allowance_s": allowance_s,
        },
    )


def _report_skipped() -> None:
    """Record one suppressed hook decision for its callback scope."""
    _emit_record(
        _LOGGER,
        logging.DEBUG,
        ("synchronous line callback skipped during cancellation", ()),
        extra={"cuprum_action": "sync_callback_skipped", "cuprum_outcome": "cancelled"},
    )


def _report_settlement(
    result: _SettlementOutcome, allowance_s: float, *, generators: bool = False
) -> None:
    """Publish each explicit settlement outcome at the shutdown boundary."""
    for task, error in result.unowned_failures:
        task.get_loop().call_exception_handler({
            "message": "unhandled exception during synchronous callback shutdown",
            "exception": error,
            "task": task,
        })
    if result.abandoned_count:
        _report_abandoned(result.abandoned_count, allowance_s, generators=generators)


def _report_late_failure(callback: asyncio.Future[None], error: BaseException) -> None:
    """Publish the original callback failure to its owning event loop."""
    callback.get_loop().call_exception_handler({
        "message": "line callback failed after reader cancellation",
        "exception": error,
        "future": callback,
    })


class _CallbackReporter:
    """Default diagnostic sink, replaceable at synchronous scope composition."""

    report_settlement = staticmethod(_report_settlement)
    report_expiry = staticmethod(_report_executor_expiry)
    report_skipped = staticmethod(_report_skipped)
    report_late_failure = staticmethod(_report_late_failure)
