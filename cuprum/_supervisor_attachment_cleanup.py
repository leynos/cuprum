"""Bound and report raw-supervisor settlement after pipe attachment fails."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import typing as typ

from cuprum import _supervised_cleanup_report as reporting
from cuprum._supervisor_reclaim import (
    _ReclaimContext,
    _ReclaimedRecords,
    _ReclaimResult,
    read_reclaim_records,
    report_reclaim,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum._supervisor_channel import _AsyncFrameReader


@dc.dataclass(frozen=True, slots=True)
class _AttachmentSettlement:
    """The observation, channel and shared bound for failed attachment cleanup."""

    observation: _StageObservation | None
    reader: _AsyncFrameReader | None
    clock: cabc.Callable[[], float]
    allowance_s: float
    forced_wait_s: float


async def settle_attachment_supervisor(
    process: asyncio.subprocess.Process,
    context: _AttachmentSettlement,
) -> None:
    """Reap and recover control records without extending the cleanup deadline."""
    deadline = context.clock() + context.allowance_s
    allowance_expired = False
    try:
        status = await asyncio.wait_for(process.wait(), context.allowance_s)
    except TimeoutError:
        allowance_expired = True
        deadline += context.forced_wait_s
        with contextlib.suppress(OSError):
            process.kill()
        try:
            status = await asyncio.wait_for(
                process.wait(),
                max(0.0, min(context.forced_wait_s, deadline - context.clock())),
            )
        except TimeoutError:
            status = None
    if allowance_expired:
        _report_settlement(
            context,
            reporting.SupervisedCleanupReport.allowance_expired(
                process.pid, allowance_s=context.allowance_s
            ),
        )
    if status is None:
        _report_settlement(
            context, reporting.SupervisedCleanupReport.reclaim_failed(process.pid)
        )
    elif context.reader is not None:
        records = _ReclaimedRecords()
        with contextlib.suppress(Exception):
            records = await read_reclaim_records(
                context.reader,
                deadline=deadline,
                clock=context.clock,
                stop_at_terminal=True,
            )
        result = _ReclaimResult(
            status=status,
            records=records,
            facts=_ReclaimContext(
                observation=context.observation,
                reader=context.reader,
                command_existed=False,
            ),
            supervisor_pid=process.pid,
        )
        with contextlib.suppress(Exception, asyncio.CancelledError):
            report_reclaim(result)


def _report_settlement(
    context: _AttachmentSettlement,
    report: reporting.SupervisedCleanupReport,
) -> None:
    """Keep one warning failure from replacing primary failure or later reports."""
    with contextlib.suppress(Exception, asyncio.CancelledError):
        reporting.deliver_supervised_reports(
            context.observation, reporting.report_supervised_cleanup(report)
        )
