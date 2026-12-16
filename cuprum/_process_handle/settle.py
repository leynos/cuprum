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
reap has no natural bound — a child the kernel is holding in uninterruptible
sleep keeps its reaper waiting — so an opted-in caller can name how long it is
willing to wait. The pair still runs to completion; only the caller's await of
it is bounded, and the surplus continues under
:mod:`cuprum._teardown_supervisor`. The bound is taken as one absolute deadline
rather than per step, because two clock readings would let the budget be
renewed by a cancellation arriving between them.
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
    happened, and the alternative readings are worse: claiming ``delivered``
    would invent a signal the handle never saw sent, and claiming ``escalated``
    would invent a grace window it never ran out of. The caller is at that
    moment raising its own cancellation rather than reading this, so the
    classification only has to be honest for an observer, not actionable.

    Refusal is read from the outcome rather than inferred from a missing
    delivery: a stop that reached a child the platforms's grace path cannot
    start on, and one that found the child already gone, both deliver nothing,
    and the two are different facts for whoever is watching.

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
    and in every case the stop completed one: a stop that was cancelled after
    it delivered still stopped the child, and the event has to say so. Holding
    the completion until the settle returned would lose it whenever the settle
    raised — a deadline that expired, a cancellation, a teardown failure —
    which is exactly when an operator most needs to know a stop happened.

    The stop's failure outranks the settle's, because the stop is what the
    caller asked for while the settle is what this call does on its way out. A
    cancellation outranks both, so a cancelled caller sees its own cancellation
    rather than a teardown error it never asked about.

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
    teardown failure is reported only when the block itself succeeded —
    otherwise it would replace the error that caused the exit.

    Cancellation is the exception to that rule, and the reason is not
    stylistic. ``_shielded_cleanup`` finishes the teardown and then re-raises
    the ``CancelledError`` it absorbed, so holding it as an ordinary teardown
    failure and swallowing it because the block already failed would lose the
    cancel request: the caller handles its own error and keeps going, while the
    task that was told to stop never sees the cancellation. From 3.11 on it
    stays marked cancelled with no matching ``CancelledError``, and an
    enclosing ``asyncio.timeout`` or task-group shutdown then waits on, or
    misreports, a task that was never actually cancelled. So cancellation
    always propagates; only ordinary teardown failures defer to the block's
    error.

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

    Three outcomes and they are not interchangeable. ``handed_off`` means the
    bound expired and the task is now supervised, so the caller owes nothing
    further. Otherwise the task finished, and the caller must read its outcome
    exactly as the unbounded path would. ``cancellation`` is carried in both
    cases because a cancellation the caller absorbed while waiting outranks
    whatever the task produced — it is a request that the task stop, not a
    failure to report.
    """

    cancellation: asyncio.CancelledError | None
    handed_off: bool


async def _await_or_adopt(
    task: asyncio.Task[None],
    bound: _TeardownBound,
    deadline: float,
) -> _TeardownWait:
    """Wait for *task* until *deadline*, adopting it if the clock runs out.

    ``asyncio.wait`` is what makes this a supervision rather than a
    cancellation. It returns the pending set without touching the task, so a
    caller's cancellation never reaches the teardown the task is driving, and
    the loop below re-enters instead of unwinding. That is the shield
    :func:`~cuprum._process_lifecycle._settle_shielded` gives, with one
    addition: a clock. The deadline is absolute and taken once by the caller,
    so a cancellation that arrives and resumes cannot renew the budget.

    Two things end the wait. The task finishes, and the caller reads its
    outcome. Or the clock runs out, and the task is adopted and the handoff
    reported before the caller is released.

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

    Reading ``exception()`` is also what stops a failed task being reported at
    garbage collection as one whose exception was never retrieved. A task that
    is still running has no outcome to read yet and is supervised instead, and
    a cancelled task has none — ``exception()`` raises the cancellation it
    ended with — so only a task that finished some other way is asked.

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

    The single place a caller stops waiting for the pair. Every route reaches
    it — the bound expiring, a cancellation arriving first, and a failure in
    this frame — and none may abandon the task without retaining it, because
    the task is the only thing that reaps the child.

    A task that has already finished is not adopted: there is nothing left to
    supervise, and its failure is retrieved and recorded rather than left for
    the runtime to report at collection as a task whose exception was never
    retrieved.
    """
    if task.done():
        failure = _retired_failure(task)
        if failure is not None:
            _report_supervised_failure(bound, failure)
        return
    _report_teardown_handoff(bound)
    _adopt_teardown(task, bound)


async def _settle_teardown_bounded[T, ResultT: _AnyCommandResult](
    stop: cabc.Awaitable[T],
    settle: cabc.Callable[[], cabc.Awaitable[ResultT]],
    exc: BaseException | None,
    *,
    bound: _TeardownBound,
) -> None:
    """Settle the child, but return to the caller within *bound* seconds.

    The supervised work is :func:`_settle_teardown` itself, run in the task
    this caller stops waiting for. Reusing it rather than restating its two
    steps is what guarantees the bounded and unbounded paths arbitrate
    identically: a cancellation still outranks an ordinary failure, a stop's
    failure still outranks the settle's, and a block's own exception still
    suppresses an ordinary teardown failure. One task and not two, because a
    bound expiring between the stop and the settle would skip the settle — the
    half-owned state this module exists to prevent.

    A teardown that outlives the bound is adopted and the caller is released
    without an error of its own. That is the documented trade: the child is
    still reaped and no waiter is leaked, but a failure discovered after the
    bound reaches an operator through the handoff event and the log record
    rather than being raised into a frame that has already returned.

    A cancellation the caller absorbed while waiting is raised before the
    handoff is considered, because it is a request that this task stop rather
    than a wait to be finished. The pair is then adopted exactly as an expired
    bound would adopt it, and a failure the caller can no longer be handed is
    recorded instead of abandoned.
    """
    task: asyncio.Task[None] = asyncio.ensure_future(
        _settle_teardown(stop, settle, exc)
    )
    try:
        waited = await _await_or_adopt(
            task,
            bound,
            asyncio.get_running_loop().time() + bound.timeout,
        )
    except BaseException:
        # A failure here is this frame's, not the teardown's, so the pair must
        # still finish on the same terms the bound uses.
        _abandon_running(task, bound)
        raise
    if waited.cancellation is not None:
        # Retired before the cancellation propagates: a caller owed its
        # cancellation cannot be handed the teardown's failure as well, but the
        # failure still happened and must not disappear with the task.
        _abandon_running(task, bound)
        raise waited.cancellation
    if waited.handed_off or task.cancelled():
        # A cancelled task has no exception to read: ``exception()`` raises the
        # cancellation it ended with. Nothing here cancels the pair, so that
        # state means the loop is shutting down under it.
        return
    failure = task.exception()
    if failure is not None:
        raise failure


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

    The failure is not returned. Every caller either raises it or leaves it to
    the caller above, and a returned exception invites one to be dropped.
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
