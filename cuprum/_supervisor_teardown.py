"""Bounded teardown of a supervised run.

The wrapper owns the process handle; this module owns the wait and escalation
policy applied when a run is being stopped, so neither module exceeds the size
ceiling and the allowance arithmetic has one home.

Only the standard library is used.
"""

from __future__ import annotations

import asyncio
import contextlib

from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
)
from cuprum._supervisor_errors import (
    _FORCED_EXIT_WAIT_S,
    _SUPERVISED_CLEANUP_ALLOWANCE_S,
    _SupervisedStatusMissingError,
)


async def _settle_cleanup(process: asyncio.subprocess.Process) -> None:
    """Await a supervised wrapper's cleanup settlement when it exposes one."""
    settle = getattr(process, "settle_cleanup", None)
    if callable(settle):
        await settle()


async def terminate_supervised_process(
    process: asyncio.subprocess.Process,
    grace_period: float,
) -> bool:
    """Clean up a supervised run within its documented allowance.

    Parameters
    ----------
    process:
        The supervised process handle.
    grace_period:
        The run's ``cancel_grace``, which the supervisor applies to its own
        graceful phase.

    Returns
    -------
    bool
        ``True`` when the supervisor settled within the allowance, ``False``
        when the host had to escalate beyond it.
    """
    if process.returncode is not None:
        return True
    process.terminate()
    allowance = max(0.0, grace_period) + _SUPERVISED_CLEANUP_ALLOWANCE_S
    try:
        await asyncio.wait_for(process.wait(), allowance)
    except _SupervisedStatusMissingError:
        await _settle_cleanup(process)
        return False
    except TimeoutError:
        process.kill()
        try:
            await asyncio.wait_for(process.wait(), _FORCED_EXIT_WAIT_S)
        except _SupervisedStatusMissingError:
            await _settle_cleanup(process)
            return False
        except TimeoutError:
            hard_kill = getattr(process, "hard_kill", None)
            if callable(hard_kill):
                hard_kill()
            with contextlib.suppress(TimeoutError, _SupervisedStatusMissingError):
                await asyncio.wait_for(process.wait(), _FORCED_EXIT_WAIT_S)
            report_supervised_cleanup(
                getattr(process, "observation", None),
                SupervisedCleanupReport.allowance_expired(
                    process.pid,
                    allowance_s=allowance,
                ),
            )
            return False
        return False
    return True


__all__ = ["terminate_supervised_process"]
