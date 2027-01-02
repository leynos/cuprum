"""Process termination and the shared cancellation-safe cleanup primitive.

Termination sends SIGTERM, waits out a grace period, then escalates to SIGKILL
and reaps the exit, for one process or a pipeline. ``_shielded_cleanup``
underlies all of it: it retries a shielded wait until the owned task finishes,
so a cancellation cannot abandon cleanup.

What a signal reaches belongs to ``cuprum._process_signal``; this module
decides *when*. A supervised run is the one route that does not signal its
direct child: the supervisor is asked to clean up instead.
"""

from __future__ import annotations

import asyncio
import signal
import typing as typ

from cuprum._process_exit import _await_process_exit
from cuprum._process_signal import (
    _escalate_after_grace,
    _members_remain_to_signal,
    _settlement,
    _SettlementTarget,
)
from cuprum._shielded_cleanup import (
    _run_shielded_step as _run_shielded_step,
)
from cuprum._shielded_cleanup import (
    _settle_shielded as _settle_shielded,
)
from cuprum._shielded_cleanup import (
    _shielded_cleanup as _shielded_cleanup,
)
from cuprum._shielded_cleanup import (
    _ShieldedStepFailure as _ShieldedStepFailure,
)
from cuprum._signal_reporting import SignalDelivery, signal_or_publish_refusal
from cuprum._supervisor_process import terminate_supervised_process
from cuprum._supervisor_teardown import supervised_view

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._pipeline_types import _StageObservation
    from cuprum._teardown_policy import _TeardownPolicy


async def _terminate_process(
    process: asyncio.subprocess.Process,
    policy: _TeardownPolicy,
    *,
    observation: _StageObservation | None = None,
) -> _TerminationOutcome:
    """Terminate a running process, escalating to kill after the grace period."""
    return await _terminate_process_with_wait(
        process,
        policy=policy,
        target=_SettlementTarget(
            is_done=lambda: process.returncode is not None,
            wait_for_exit=lambda: _await_process_exit(process),
        ),
        observation=observation,
    )


class _TerminationOutcome(typ.NamedTuple):
    """What a cooperative stop did to the child, and how the wait for it ended.

    Three facts that a single ``bool`` used to flatten, kept apart because they
    answer different questions and can disagree. ``delivered`` is about the
    child: whether any signal was actually sent to it. ``escalated`` is about
    the grace window: whether it closed with the child still running. And
    ``waiter_completed`` is about the caller's own waiter: whether it returned
    rather than being left pending.

    They disagree at the edges. A forced signal that raises
    ``ProcessLookupError`` — the child died in the instant between the window
    closing and the kill — leaves ``delivered`` and ``escalated`` both true
    while ``waiter_completed`` is false, because the SIGTERM that started the
    window did reach a child, and the waiter that was watching it may still be
    the caller's to await. Reporting one ``bool`` here would have to pick one
    of those questions and silently answer the others wrong.

    ``refused`` is the fourth fact and the only one this module never sets. The
    stop helpers cannot tell a delivery the platform would not make from a
    child that had already gone, because both reach them as the same
    ``ProcessLookupError``; only the child's own status separates them, and the
    handle reads that. It defaults to ``False`` so the helpers keep reporting
    exactly what they observed, and the one caller that can weigh the two
    against each other rewrites it.
    """

    delivered: bool
    escalated: bool
    waiter_completed: bool
    refused: bool = False


_NO_STOP = _TerminationOutcome(
    delivered=False,
    escalated=False,
    waiter_completed=False,
)
"""What a stop reports when it sent nothing to the child.

Both of this module's early returns mean the same thing — the child was not
running, or the signal never reached it — and neither the grace window nor the
waiter was ever engaged.
"""

_TERMINATED_IN_GRACE = _TerminationOutcome(
    delivered=True,
    escalated=False,
    waiter_completed=True,
)
"""The cooperative ending: the child took the graceful signal and exited in time."""

_KILLED_AFTER_GRACE = _TerminationOutcome(
    delivered=True,
    escalated=True,
    waiter_completed=True,
)
"""The escalated ending: the grace window ran out with the child alive."""

_KILLED_AFTER_GRACE_UNWAITED = _TerminationOutcome(
    delivered=True,
    escalated=True,
    waiter_completed=False,
)
"""The escalated ending whose reaping wait never returned.

The graceful signal reached the child and the window did run out, but the
forced signal's own ``ProcessLookupError`` means the exit this caller would
have waited for was collected elsewhere — see the class docstring for why the
three facts disagree here.
"""


async def _terminate_process_with_wait(
    process: asyncio.subprocess.Process,
    *,
    policy: _TeardownPolicy,
    target: _SettlementTarget,
    observation: _StageObservation | None = None,
) -> _TerminationOutcome:
    """Terminate a process and report what the stop did to it.

    The two-phase grace is unchanged whether the run owns the child's group or
    not: the first phase asks every member of the target to exit, the second
    compels whichever of them outlived the grace period. Only the target of
    those signals, and of the settlement they wait on, differs.
    :func:`~cuprum._signal_reporting.signal_or_publish_refusal` delivers to it and
    :func:`~cuprum._process_signal._settlement` waits on it, so those are the
    two places that decide which target this run has.

    *observation* is the execution this teardown is acting for, so a target
    that could not be reached is reported against the span and the metric of
    the run it belongs to. It defaults to ``None`` because several teardown
    routes have no execution to correlate with.

    Returns
    -------
    _TerminationOutcome
        What the stop did to the target. The group route adds a second way to
        deliver nothing: a probe that reports the group settled vetoes the
        signal before it is sent, and one that finds the group unsignalable
        leaves a refusal to report. Both are ``delivered=False`` without being
        a ``refused=True``, which only a raising delivery sets.
    """
    if policy.supervised:
        return await _terminate_supervised(process, policy)
    grace_period = max(0.0, policy.grace_period)
    owns_group = policy.owns_group_for(0)
    if not _members_remain_to_signal(
        process,
        target,
        observation=observation,
        owns_group=owns_group,
    ):
        return _NO_STOP
    if (
        signal_or_publish_refusal(
            process,
            observation=observation,
            owns_group=owns_group,
            group_signal=signal.SIGTERM,
        )
        is not SignalDelivery.DELIVERED
    ):
        return _NO_STOP
    # Past this point the graceful signal reached the child, whatever happens
    # to the waiter below.
    try:
        await asyncio.wait_for(
            _settlement(
                process,
                target,
                observation=observation,
                owns_group=owns_group,
            ),
            grace_period,
        )
    except asyncio.TimeoutError:  # ruff: ignore[timeout-error-alias] - explicit asyncio timeout needed
        return await _escalate_after_grace_outcome(
            process,
            target,
            observation=observation,
            owns_group=owns_group,
        )
    return _TERMINATED_IN_GRACE


async def _terminate_supervised(
    process: asyncio.subprocess.Process,
    policy: _TeardownPolicy,
) -> _TerminationOutcome:
    """Ask a supervised run to clean up its subtree, bounded by the allowance.

    Returns
    -------
    _TerminationOutcome
        What the request achieved; ``escalated`` when it had to be compelled.
    """
    if process.returncode is not None:
        return _NO_STOP
    supervised = supervised_view(process)
    if supervised is None:
        # The policy says supervised but the process carries no cleanup record:
        # an inconsistent bundle, reported as an undelivered stop.
        return _NO_STOP
    settled = await terminate_supervised_process(
        supervised, policy.grace_period, clock=asyncio.get_running_loop().time
    )
    # The supervisor reports whether its own cleanup compelled a descendant
    # with SIGKILL; the host-side `settled` says only whether the supervisor
    # itself stayed within the allowance. A command that ignored SIGTERM can
    # therefore settle the wrapper while still having been escalated.
    escalated = supervised.cleanup_escalated
    return _TerminationOutcome(
        delivered=True,
        escalated=escalated or not settled,
        waiter_completed=process.returncode is not None,
    )


async def _escalate_after_grace_outcome(
    process: asyncio.subprocess.Process,
    target: _SettlementTarget,
    *,
    observation: _StageObservation | None,
    owns_group: bool,
) -> _TerminationOutcome:
    """Compel a target that outlived its grace, and report that as an outcome.

    :func:`~cuprum._process_signal._escalate_after_grace` already answers the
    only question a signal can be refused over — whether the escalation was
    delivered — so this adds the two facts an outcome carries and that answer
    does not. The graceful signal that opened the window reached the child, and
    the window did run out; what remains is whether the escalation's own reap
    returned, which is exactly the distinction between the two forced endings
    an outcome names.

    Returns
    -------
    _TerminationOutcome
        ``_KILLED_AFTER_GRACE`` when the escalation was delivered and its reap
        returned, or ``_KILLED_AFTER_GRACE_UNWAITED`` when the signal could not
        be delivered, so no wait was ever started to return.
    """
    delivered = await _escalate_after_grace(
        process,
        target,
        observation=observation,
        owns_group=owns_group,
    )
    if not delivered:
        return _KILLED_AFTER_GRACE_UNWAITED
    return _KILLED_AFTER_GRACE


async def _await_teardown_shielded(
    teardowns: cabc.Iterable[cabc.Awaitable[object]],
) -> tuple[object, ...]:
    """Complete teardown and return its outcomes after caller cancellation."""
    outcomes = await _shielded_cleanup(
        asyncio.gather(*teardowns, return_exceptions=True)
    )
    return tuple(outcomes)


async def _terminate_all_shielded(
    processes: cabc.Iterable[asyncio.subprocess.Process],
    policy: _TeardownPolicy,
    *,
    observations: cabc.Sequence[_StageObservation] = (),
) -> None:
    """Terminate every process before re-raising caller cancellation.

    *policy* carries the per-process ownership flags, so each process is
    signalled the way it was spawned. A policy whose sequence is shorter than
    ``processes`` leaves the rest on the direct-child route.

    *observations* carries the executions these processes belong to, in the
    same order, so each termination is reported against the execution whose
    process it signalled. Pairing is by index and the sequence is not passed
    on whole: a run-level report drawn from the front of the sequence would
    attribute every stage's refusal to the first execution, which is a
    different run from the one that was signalled. The default is empty for
    the routes with no execution to correlate with; those keep the log record
    alone.
    """
    await _await_teardown_shielded(
        _terminate_process(
            process,
            policy.for_index(index),
            observation=observations[index] if index < len(observations) else None,
        )
        for index, process in enumerate(processes)
    )
