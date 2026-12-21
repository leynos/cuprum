"""How a stopped command is settled, and what the stop is reported as.

Stopping and settling are two steps because a cancellation arriving during the
first must not skip the second. ``_shielded_cleanup`` finishes the teardown and
then re-raises the caller's cancellation, so awaiting a stop and settling on the
following line leaves a handle whose child was reaped but whose result stays
``None`` forever — reaping without settling is the half-owned state the handle
exists to prevent, and every later ``wait``, ``terminate``, or ``kill`` would
report it.

Both the public stop operations and :meth:`RunningCommand.__aexit__` need that
ordering, so the rule is stated once here rather than repeated on each of them.
The functions take the stop as an awaitable and the settle as a factory rather
than a handle, so the weighing can be exercised without constructing a run.

``_settle_teardown_bounded`` is the same pair under a caller-facing ceiling. A
reap has no natural bound — a child in uninterruptible sleep keeps its reaper
waiting — so an opted-in caller can say how long it will wait. Only that await
is bounded; the surplus continues under :mod:`cuprum._teardown_supervisor`. The
bound is one absolute deadline, so a cancellation cannot renew it.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum._process_lifecycle import (
    _run_shielded_step,
    _ShieldedStepFailure,
    _TerminationOutcome,
)
from cuprum._result_types import _AnyCommandResult
from cuprum._teardown_supervisor import (
    _adopt_teardown,
    _report_supervised_failure,
    _report_teardown_handoff,
    _TeardownBound,
)
from cuprum.control_events import ControlOutcome
from cuprum.control_observation import _complete_control

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum.control_observation import _ControlMeasurement

__all__ = [
    "_settle_after_stop",
    "_settle_teardown",
    "_settle_teardown_bounded",
    "_stop_outcome_from",
]

type _StopRecord = tuple[_ControlMeasurement | None, _TerminationOutcome]
"""A stop's control measurement paired with the outcome it produced.

The measurement is ``None`` for the unobserved case, where ``_start_control``
allocated nothing because no hook had opted in.
"""


def _stop_outcome_from(measured: _StopRecord | None) -> ControlOutcome:
    """Classify what a stop did to the child, when it produced a measurement.

    ``None`` means the stop never reached its measurement — the step was
    cancelled or failed before it began. No delivery is then known to have
    happened, and the alternatives are worse: ``delivered`` would invent a
    signal never sent and ``escalated`` a grace window never run out of. The
    caller is then raising its own cancellation, not reading this, so the
    classification only has to be honest for an observer.

    Refusal is read from the outcome rather than inferred from a missing
    delivery: a stop the platform's grace path cannot start on and one that
    found the child already gone both deliver nothing, and those are different
    facts for whoever is watching.

    Returns
    -------
    ControlOutcome
        The closed outcome naming what the stop did, or what is known about it
        when no measurement was produced.
    """
    if measured is None:
        return ControlOutcome.REFUSED_EXITED
    _, outcome = measured
    if outcome.escalated:
        return ControlOutcome.ESCALATED
    if outcome.delivered:
        return ControlOutcome.DELIVERED
    if outcome.refused:
        return ControlOutcome.REFUSED_UNSUPPORTED
    return ControlOutcome.REFUSED_EXITED


async def _settle_after_stop[ResultT: _AnyCommandResult](
    stop: cabc.Awaitable[_StopRecord],
    settle: cabc.Callable[[], cabc.Awaitable[ResultT]],
) -> ResultT:
    """Run a public stop and settle the run however that stop ended.

    The stop's control measurement is completed before the settle is awaited,
    and in every case the stop completed one: a stop cancelled after it
    delivered still stopped the child, and the event has to say so. Holding the
    completion until the settle returned would lose it whenever the settle
    raised, which is exactly when an operator most needs to know it happened.

    The stop's failure outranks the settle's, and a cancellation outranks both.

    The settle runs even when the stop was cancelled or failed, because reaping
    without settling is the half-owned state the handle exists to prevent.

    Returns
    -------
    CommandResult
        The outcome the settle recorded once the child was reaped.
    """
    stop_step = await _run_shielded_step(stop)
    if stop_step.value is not None:
        measurement, _outcome = stop_step.value
        _complete_control(measurement, _stop_outcome_from(stop_step.value))
    settle_step = await _run_shielded_step(settle())
    return await _weigh(stop_step, settle_step, settle)


async def _settle_teardown[T, ResultT: _AnyCommandResult](
    stop: cabc.Awaitable[T],
    settle: cabc.Callable[[], cabc.Awaitable[ResultT]],
    exc: BaseException | None,
) -> None:
    """Settle the child on every exit from an ``async with`` block.

    Never suppresses: the block's own exception reaches the caller unchanged. A
    teardown failure is reported only when the block itself succeeded, since it
    would otherwise replace the error that caused the exit.

    Cancellation is the exception, and the reason is not stylistic.
    ``_shielded_cleanup`` finishes the teardown and re-raises the
    ``CancelledError`` it absorbed, so swallowing it because the block already
    failed would lose the cancel request: the caller handles its own error and
    keeps going, while the task told to stop never sees the cancellation. From
    3.11 on it stays marked cancelled with no matching ``CancelledError``, and
    an enclosing ``asyncio.timeout`` then misreports a task never cancelled.

    The teardown drives no control measurement. It is the library's own stop
    rather than one the caller asked for, and the ``settled`` event already
    describes how the run ended; reporting it again as a control operation
    would attribute to the caller an intervention it never made.

    The stop's value is deliberately left unconstrained: this only cancels the
    step's outcome, which it never reads. Pinning it to a particular record
    would force every teardown caller to build one it does not need.
    """
    stop_step = await _run_shielded_step(stop)
    settle_step = await _run_shielded_step(settle())
    _arbitrate(stop_step, settle_step, pending=exc)


@dc.dataclass(frozen=True, slots=True)
class _TeardownWait:
    """How waiting for a bounded teardown ended, for the caller to act on.

    ``handed_off`` means the bound expired and the task is supervised, so the
    caller owes nothing further; otherwise the caller reads the task's outcome
    as the unbounded path would. ``cancellation`` travels either way, because it
    outranks whatever the task produced — a request to stop, not a failure.
    """

    cancellation: asyncio.CancelledError | None
    handed_off: bool


async def _await_or_adopt(
    task: asyncio.Task[None],
    bound: _TeardownBound,
    deadline: float,
) -> _TeardownWait:
    """Wait for *task* until *deadline*, adopting it if the clock runs out.

    ``asyncio.wait`` returns the pending set without touching the task, so a
    cancellation never reaches the teardown it drives and the loop re-enters
    rather than unwinding. That is the shield
    :func:`~cuprum._process_lifecycle._settle_shielded` gives, plus a clock taken
    once, so a cancellation cannot renew the budget.

    Returns
    -------
    _TeardownWait
        Whether the task was handed off, and the first cancellation absorbed
        while waiting (``None`` when none arrived).
    """
    loop = asyncio.get_running_loop()
    absorbed: asyncio.CancelledError | None = None
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            _report_teardown_handoff(bound)
            _adopt_teardown(task, bound)
            return _TeardownWait(absorbed, handed_off=True)
        try:
            await asyncio.wait((task,), timeout=remaining)
        except asyncio.CancelledError as cancelled:
            # Absorbed rather than propagated: the task is the only thing
            # reaping the child, so unwinding here would abandon it. The first
            # cancellation is kept and re-raised once the task has finished or
            # the bound has fired, so the request is honoured without being
            # served by deserting the teardown.
            if absorbed is None:
                absorbed = cancelled
    return _TeardownWait(absorbed, handed_off=False)


def _retired_failure(task: asyncio.Task[None]) -> BaseException | None:
    """Return the failure a finished task carries, retrieving it either way.

    Reading ``exception()`` also stops a failed task being reported at garbage
    collection as one whose exception was never retrieved. A running task has
    no outcome yet, and a cancelled one has none — ``exception()`` raises the
    cancellation — so only a task finished another way is asked.

    Returns
    -------
    BaseException | None
        The failure the task ended with, or ``None`` when it is still running,
        succeeded, or was cancelled.
    """
    if not task.done() or task.cancelled():
        return None
    return task.exception()


def _abandon_running(task: asyncio.Task[None], bound: _TeardownBound) -> None:
    """Hand a teardown past its caller to the supervisor, or retire its failure.

    The single place a caller stops waiting for the pair. None of its routes may
    abandon the task, because the task is the only thing that reaps the child. A
    task that already finished is not adopted; its failure is retrieved and
    recorded, rather than left to be reported at collection.
    """
    if task.done():
        failure = _retired_failure(task)
        if failure is not None:
            _report_supervised_failure(bound, failure)
        return
    _report_teardown_handoff(bound)
    _adopt_teardown(task, bound)


async def _await_bounded_pair(
    task: asyncio.Task[None],
    bound: _TeardownBound,
) -> _TeardownWait:
    """Await the pair under *bound*, adopting it if this frame fails.

    The single place the deadline is taken: a failure here belongs to this
    frame, so the pair is adopted before the error propagates.

    Returns
    -------
    _TeardownWait
        Whether the pair was handed off, and the first cancellation absorbed.
    """
    try:
        return await _await_or_adopt(
            task,
            bound,
            asyncio.get_running_loop().time() + bound.timeout,
        )
    except BaseException:
        _abandon_running(task, bound)
        raise


def _raise_teardown_outcome(
    task: asyncio.Task[None],
    waited: _TeardownWait,
    bound: _TeardownBound,
    *,
    pending: BaseException | None,
) -> None:
    """Raise what the finished teardown owes, reading its outcome once.

    A cancellation the caller absorbed outranks the task's failure: it is a
    request to stop, not a wait to finish, and a failure the caller cannot be
    handed is recorded rather than abandoned. A handed-off pair owes nothing
    and is never adopted twice: ``_await_or_adopt`` already retained it. A
    task that finished cancelled owes its cancellation, as the unbounded
    path's ``_arbitrate`` re-raises it, so a caller that cancelled the pair is
    not told the teardown succeeded.

    Suppression is applied here rather than by the task's own arbitration
    because the two cases need opposite answers. A failure inside the bound must
    not replace the exception that caused the exit. A failure *after* the
    handoff has no caller left to suppress for, so the task runs with no pending
    exception and the supervisor reports whatever it raised; passing ``pending``
    into the task would make ``_arbitrate`` swallow that failure.
    """
    if waited.cancellation is not None:
        if not waited.handed_off:
            # Retired before the cancellation propagates: a caller owed its
            # cancellation cannot be handed the teardown's failure as well, but
            # the failure still happened and must not disappear with the task.
            _abandon_running(task, bound)
        raise waited.cancellation
    if waited.handed_off:
        return
    failure = task.exception()
    if failure is not None and pending is None:
        raise failure


async def _settle_teardown_bounded[T, ResultT](
    stop: cabc.Awaitable[T],
    settle: cabc.Callable[[], cabc.Awaitable[ResultT]],
    exc: BaseException | None,
    *,
    bound: _TeardownBound,
) -> None:
    """Settle the child, but return to the caller within *bound* seconds.

    The supervised work is :func:`_settle_teardown` itself, run in the task
    this caller stops waiting for. Reusing it is what guarantees the bounded
    and unbounded paths arbitrate identically: cancellation outranks an
    ordinary failure, and a stop's failure outranks the settle's. One task and
    not two, because a bound expiring between the steps would skip the settle —
    the half-owned state this module exists to prevent.

    The task is started with no block exception, so its own arbitration raises
    whatever the teardown produced and the supervisor can report a failure found
    after the caller has gone. The block's exception is applied instead at the
    waiting caller, suppressing an ordinary failure without hiding a late one.

    A teardown that outlives the bound is adopted and the caller released: the
    child is still reaped, but a later failure reaches an operator through the
    handoff event and the log record, not the frame that already returned.
    """
    task: asyncio.Task[None] = asyncio.ensure_future(
        _settle_teardown(stop, settle, None)
    )
    waited = await _await_bounded_pair(task, bound)
    _raise_teardown_outcome(task, waited, bound, pending=exc)


def _arbitrate[U, V](
    stop_step: _ShieldedStepFailure[U],
    settle_step: _ShieldedStepFailure[V],
    *,
    pending: BaseException | None,
) -> None:
    """Raise the error the stop and settle steps owe the caller, if any.

    The rule both callers share: a cancellation outranks an ordinary failure,
    and the stop's failure outranks the settle's. A cancellation always
    propagates — it is a request that the task stop, not a failure to report,
    and swallowing it would leave the task marked cancelled with no matching
    ``CancelledError`` for an enclosing timeout or task group to observe.

    ``pending`` is the exception that already caused this exit, or ``None``
    when nothing is in flight. It is the state, not a mode: a teardown calls
    with the block's own exception and so defers an ordinary teardown failure
    to it, while a public stop has nothing in flight and raises what it owes.
    Reading the presence here rather than at the call site keeps the rule in
    one place, and passing the exception itself means a caller cannot select
    suppression without one — the flag could say "suppress" while the caller
    had nothing to suppress for.

    The failure is not returned: every caller raises it or leaves it to the
    caller above, and a returned exception invites one to be dropped.
    """
    cancellation = stop_step.cancellation or settle_step.cancellation
    failure = (
        stop_step.failure if stop_step.failure is not None else settle_step.failure
    )
    if cancellation is not None:
        raise cancellation
    if failure is not None and pending is None:
        raise failure


async def _weigh[T, U, ResultT: _AnyCommandResult](
    stop_step: _ShieldedStepFailure[T],
    settle_step: _ShieldedStepFailure[U],
    settle: cabc.Callable[[], cabc.Awaitable[ResultT]],
) -> ResultT:
    """Raise the error the two steps owe the caller, or read the outcome.

    Both errors are held for the whole of both steps rather than raised as they
    arrive, because abandoning the settle would leave the half-owned handle the
    module docstring describes: a child reaped with no result recorded.

    Returns
    -------
    CommandResult
        The outcome the settle recorded. It is re-read from the settlement
        rather than taken from the step report, because a report's value may be
        absent while the caller is still owed a settled result.
    """
    _arbitrate(stop_step, settle_step, pending=None)
    return await settle()
