"""Bounded teardown of a supervised run.

The wrapper owns the process handle; this module owns the wait and escalation
policy applied when a run is being stopped, so neither module exceeds the size
ceiling and the allowance arithmetic has one home.

Only the standard library is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation

from cuprum._shielded_cleanup import _shielded_cleanup
from cuprum._supervised_cleanup_report import (
    SupervisedCleanupReport,
    report_supervised_cleanup,
)
from cuprum._supervisor_errors import (
    _FORCED_EXIT_WAIT_S,
    _SUPERVISED_CLEANUP_ALLOWANCE_S,
    _SupervisedStatusMissingError,
)


@typ.runtime_checkable
class _SupervisedView(typ.Protocol):
    """The wrapper members this module's settlement reads and records.

    A protocol rather than a cast: the settlement genuinely works on anything
    that carries the cleanup record, and this is the complete list of what it
    may touch. Every member is declared, so a call the wrapper does not
    support fails type checking here rather than at run time.

    Every data member is declared as a read-only property so a plain instance
    attribute satisfies it, which is what the wrapper and the test doubles both
    provide. Being runtime-checkable is what lets the boundary below narrow a
    general process to this view with an explicit ``isinstance`` test instead
    of an unchecked cast.
    """

    @property
    def pid(self) -> int:
        """The command's identifier."""

    @property
    def returncode(self) -> int | None:
        """The command's exit status, or ``None`` while it runs."""

    @property
    def cleanup_task(self) -> asyncio.Task[None] | None:
        """The task that reads the final record and reaps the supervisor."""

    @property
    def cleanup_incomplete(self) -> bool:
        """Whether cleanup is known or believed to be incomplete."""

    @property
    def cleanup_escalated(self) -> bool:
        """Whether the supervisor compelled a descendant with ``SIGKILL``."""

    @property
    def cleanup_allowance(self) -> float:
        """How long the host waits for cleanup before forcing it."""

    @property
    def allowance_expired(self) -> bool:
        """Whether an earlier settlement had to force the supervisor."""

    @property
    def observation(self) -> _StageObservation | None:
        """The execution observation cleanup reports against."""

    def terminate(self) -> None:
        """Ask the supervisor for its graceful cleanup."""

    def kill(self) -> None:
        """Ask the supervisor for its forced cleanup."""

    def hard_kill(self) -> None:
        """Kill the supervisor as a last resort."""

    def mark_cleanup(
        self,
        *,
        incomplete: bool = False,
        allowance_expired: bool = False,
    ) -> None:
        """Record how cleanup ended."""

    def start_cleanup(self) -> None:
        """Ensure cleanup settlement has started for this wrapper."""

    async def wait(self) -> int:
        """Await the supervisor's own exit."""


def supervised_view(process: asyncio.subprocess.Process) -> _SupervisedView | None:
    """Return *process* as a supervised wrapper, or ``None`` when it is not one.

    The exit-expiry, startup-abandonment, and streamed-run routes may be handed
    any process the library starts, so each asks this question once at its
    boundary instead of casting. ``None`` means "not a supervised run", and the
    caller's route then behaves exactly as it does for every other policy.

    Returns
    -------
    _SupervisedView | None
        The wrapper behind the process protocol, or ``None``.
    """
    if isinstance(process, _SupervisedView):
        return process
    return None


async def settle_cleanup(process: asyncio.subprocess.Process) -> None:
    """Await cleanup outside the run's deadline, bounded by its allowance.

    Once the allowance has expired the supervisor was force-killed, so a later
    settlement in the same run must not start a second allowance: repeating it
    would spend roughly twice the documented overshoot. The wrapper keeps the
    state this reads and the report it emits; the bound lives here with the
    rest of the allowance policy.

    A process that is not a supervised wrapper owes no settlement, so the
    streamed run can call this on every policy's exit path without asking
    first.
    """
    supervised = supervised_view(process)
    if supervised is None:
        return
    await _settle_cleanup(supervised, clock=asyncio.get_running_loop().time)


def _escalation_wait(
    teardown_deadline: float | None, *, clock: cabc.Callable[[], float]
) -> float:
    """Return how long an escalation wait may run inside *teardown_deadline*.

    When a caller supplies the whole teardown's deadline, an escalation wait
    draws on what remains of it rather than starting a fresh forced wait, so a
    lost status cannot push the teardown past its documented bound.

    Returns
    -------
    float
        The bounded wait in seconds.
    """
    if teardown_deadline is None:
        return _FORCED_EXIT_WAIT_S
    remaining = max(0.0, teardown_deadline - clock())
    return min(_FORCED_EXIT_WAIT_S, remaining)


async def _settle_cleanup(
    supervised: _SupervisedView,
    *,
    remaining: float | None = None,
    teardown_deadline: float | None = None,
    clock: cabc.Callable[[], float],
) -> None:
    """Settle one wrapper's cleanup within its allowance.

    *remaining* is what a caller has left of the run's allowance; ``None``
    means the full allowance is still available. *teardown_deadline*, when
    supplied, is the absolute instant the whole teardown must finish by; the
    escalation waits are capped by what is left before it.
    """
    if supervised.allowance_expired:
        return
    supervised.start_cleanup()
    task = supervised.cleanup_task
    if task is None:
        return
    # The run's allowance and the wait's bound are different figures. The
    # report below names the allowance the run documented, because that is what
    # an operator needs to explain the expiry; the wait uses whatever is left,
    # which on the forced-wait branch is normally nothing at all.
    full_allowance = supervised.cleanup_allowance
    allowance = full_allowance
    if remaining is not None:
        allowance = max(0.0, min(allowance, remaining))
    try:
        await asyncio.wait_for(asyncio.shield(task), allowance)
    except TimeoutError:
        # Settlement outlived its allowance, so whether the supervisor
        # finished cannot be assumed. Mark it unproven before forcing it,
        # because a guarded drain must bound a pipe a survivor may hold.
        supervised.mark_cleanup(incomplete=True)
        with contextlib.suppress(OSError):
            supervised.kill()
        try:
            await asyncio.wait_for(
                asyncio.shield(task),
                _escalation_wait(teardown_deadline, clock=clock),
            )
        except TimeoutError:
            supervised.hard_kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(task),
                    _escalation_wait(teardown_deadline, clock=clock),
                )
            supervised.mark_cleanup(allowance_expired=True)
            report_supervised_cleanup(
                supervised.observation,
                SupervisedCleanupReport.allowance_expired(
                    supervised.pid,
                    allowance_s=full_allowance,
                ),
            )


async def terminate_supervised_process(
    process: _SupervisedView,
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
    loop = asyncio.get_running_loop()
    clock = loop.time
    deadline = clock() + allowance
    # The documented bound covers the graceful allowance plus the forced wait
    # and the hard-kill wait; every escalation draws on this one deadline so a
    # late status error cannot add fresh waits past it.
    teardown_deadline = deadline + 2 * _FORCED_EXIT_WAIT_S
    try:
        await asyncio.wait_for(process.wait(), allowance)
    except _SupervisedStatusMissingError:
        # The status error can arrive late in this graceful wait, so the
        # settlement draws on what the wait left. The whole teardown, not each
        # phase, is what the documented bound covers.
        await _settle_cleanup(
            process,
            remaining=max(0.0, deadline - clock()),
            teardown_deadline=teardown_deadline,
            clock=clock,
        )
        return False
    except TimeoutError:
        process.kill()
        try:
            await asyncio.wait_for(
                process.wait(),
                _escalation_wait(teardown_deadline, clock=clock),
            )
        except _SupervisedStatusMissingError:
            # The graceful wait already spent the allowance before this branch
            # was reached, so the settlement must not start a second one; it
            # draws on whatever is left, which is normally nothing and makes it
            # escalate at once rather than wait out another full allowance.
            await _settle_cleanup(
                process,
                remaining=max(0.0, deadline - clock()),
                teardown_deadline=teardown_deadline,
                clock=clock,
            )
            return False
        except TimeoutError:
            process.hard_kill()
            with contextlib.suppress(TimeoutError, _SupervisedStatusMissingError):
                await asyncio.wait_for(
                    process.wait(),
                    _escalation_wait(teardown_deadline, clock=clock),
                )
            # The host has now spent this run's allowance, so a later
            # settlement in the same run must not start another one.
            process.mark_cleanup(incomplete=True, allowance_expired=True)
            report_supervised_cleanup(
                process.observation,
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
    "supervised_view",
    "terminate_supervised_process",
]


async def settle_supervised_cleanup(
    process: asyncio.subprocess.Process,
) -> None:
    """Await a supervised wrapper's cleanup, shielded from cancellation."""
    await _shielded_cleanup(settle_cleanup(process))
