"""Bounded teardown of a supervised run.

The wrapper owns the process handle; this module owns the wait and escalation
policy applied when a run is being stopped, so neither module exceeds the size
ceiling and the allowance arithmetic has one home.

Only the standard library is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import typing as typ

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _StageObservation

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
    """Await the supervised wrapper's cleanup settlement."""
    await settle_cleanup(process)


class _SupervisedView(typ.Protocol):
    """The wrapper members this module's settlement reads and records."""

    cleanup_task: asyncio.Task[None] | None
    cleanup_allowance: float
    allowance_expired: bool
    observation: _StageObservation | None

    def hard_kill(self) -> None:
        """Kill the supervisor as a last resort."""

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record how cleanup ended."""


def _supervised(process: asyncio.subprocess.Process) -> _SupervisedView:
    """Return the supervised wrapper hidden behind the process protocol."""
    return typ.cast("_SupervisedView", process)


async def settle_cleanup(process: asyncio.subprocess.Process) -> None:
    """Await cleanup outside the run's deadline, bounded by its allowance.

    Once the allowance has expired the supervisor was force-killed, so a later
    settlement in the same run must not start a second allowance: repeating it
    would spend roughly twice the documented overshoot. The wrapper keeps the
    state this reads and the report it emits; the bound lives here with the
    rest of the allowance policy.
    """
    supervised = _supervised(process)
    task = getattr(supervised, "cleanup_task", None)
    allowance = getattr(supervised, "cleanup_allowance", None)
    if task is None or allowance is None:
        return
    if getattr(supervised, "allowance_expired", False):
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), allowance)
    except TimeoutError:
        # Settlement outlived its allowance, so whether the supervisor
        # finished cannot be assumed. Mark it unproven before forcing it,
        # because a guarded drain must bound a pipe a survivor may hold.
        supervised.mark_cleanup(incomplete=True)
        with contextlib.suppress(OSError):
            process.send_signal(signal.SIGKILL)
        try:
            await asyncio.wait_for(asyncio.shield(task), _FORCED_EXIT_WAIT_S)
        except TimeoutError:
            supervised.hard_kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(task),
                    _FORCED_EXIT_WAIT_S,
                )
            supervised.mark_cleanup(allowance_expired=True)
            report_supervised_cleanup(
                supervised.observation,
                SupervisedCleanupReport.allowance_expired(
                    process.pid,
                    allowance_s=allowance,
                ),
            )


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
            # The host has now spent this run's allowance, so a later
            # settlement in the same run must not start another one. Raw
            # supervisor handles have no flags to record it on.
            mark_cleanup = getattr(process, "mark_cleanup", None)
            if callable(mark_cleanup):
                mark_cleanup(incomplete=True, allowance_expired=True)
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


__all__ = [
    "settle_cleanup",
    "settle_supervised_cleanup",
    "terminate_supervised_process",
]


async def settle_supervised_cleanup(
    process: asyncio.subprocess.Process,
) -> None:
    """Await a supervised wrapper's cleanup, shielded from cancellation.

    The import is deferred because the lifecycle module imports the signal
    reporting that this package's group teardown exposes; a module-level import
    would close that cycle at load time.
    """
    from cuprum._process_lifecycle import _shielded_cleanup

    await _shielded_cleanup(settle_cleanup(process))
