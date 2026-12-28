"""Shared reclaim-and-report helper for the supervisor contract suites."""

from __future__ import annotations

import asyncio
import time

from cuprum._supervisor_reclaim import (
    _reclaim_supervisor,
    _ReclaimContext,
    report_reclaim,
)


def _reclaim_and_report(
    delegate: asyncio.subprocess.Process,
    *,
    context: _ReclaimContext | None = None,
) -> int | None:
    """Reclaim a supervisor, report the outcome, and return its status."""
    result = asyncio.run(
        _reclaim_supervisor(delegate, context=context, clock=time.monotonic)
    )
    report_reclaim(result)
    return result.status
