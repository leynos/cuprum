"""The post-exit phase of a streamed single-command run.

Split from ``cuprum._subprocess_stream_run`` because the boundary between the
child's exit and its completed gather is a phase of its own with its own
hazards, and it is the part of that module whose correctness is least obvious
from reading a run loop top to bottom.

Every await in this phase can be cancelled and each needs the same aftermath,
so each one is written to hand its failure to a coordinator rather than to
repair it locally. Two of them are here:

- :func:`_settle_owned_group_before_draining` terminates a group the run owns,
  because the direct child exiting is not settlement while a descendant still
  holds the write end of the run's pipes.
- :func:`_await_stdin_writer` waits for the writer that closes the child's
  stdin, which must finish before the consumers are gathered.

The third, the exit wait itself, lives in
``cuprum._subprocess_stream_exit`` and this module does not restate it. A
second copy here would be a binding no call path resolves, and the run module
imports the one from the exit module.

``cuprum._subprocess_stream_run`` re-imports both helpers, and that re-import is
load-bearing rather than cosmetic: the callers of ``_await_stdin_writer`` and
``_settle_owned_group_before_draining`` remained behind in the run module, so
it is *its* globals those callers read. Re-importing keeps the names bound
there, which is what lets the teardown-boundary tests keep patching them on the
run module — where the production call path still resolves them.

This module is a leaf with respect to the run module: it imports nothing from
it, so the re-export direction is one-way and no cycle is introduced.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import time
import typing as typ

from cuprum._process_lifecycle import _terminate_all_shielded
from cuprum._subprocess_deadline import _deadline_for_collection
from cuprum._subprocess_stdin_reclaim import (
    _await_task_to_completion,
    _settle_stdin_writer,
)
from cuprum._subprocess_timeout import _handle_stream_timeout
from cuprum._subprocess_wait import _drain_context
from cuprum._teardown_policy import _TeardownPolicy

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import (
        _CollectionContext,
        _CollectionExpiry,
        _DrainPair,
        _Reconcile,
        _RunTaskOwnership,
    )


async def _settle_owned_group_before_draining(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> None:
    """Terminate the run's owned group so the drain that follows can reach EOF.

    Once the direct child has exited, this module still has stream consumers to
    collect. For an owning run that exit is not settlement: a descendant the
    child left behind is still in the group, still holds the write end of the
    run's pipes, and no signal aimed at the leader can reach it. Draining first
    would spend the bounded capture grace on readers that cannot reach EOF and
    then discard output the descendant was still producing.

    So the group is settled on every teardown that would otherwise be blocked
    by it, and it lives here rather than beside any one run shape because
    three of them call it: the streamed run before its gather, the line stream
    before its post-exit drain, and the direct run's teardown — which reclaims
    its writer first and settles the group second, hence the ordering note
    below. Two neighbouring shapes answer the same question without calling
    it. The owned handle has its own helper in
    :mod:`cuprum._process_handle.coordinator`, which takes the handle's record
    rather than a bundle; pipelines reach the capped wait through
    ``_terminate_all_shielded``, because they own several stage groups rather
    than one.

    Only the exit paths that are already tearing a run down settle. The
    success path of a direct run, whose child exited within its budget and
    whose writer finished, does not: descendants a caller deliberately left
    running are the caller's to manage, and killing the group there would
    contradict what ``run()`` promises. The direct run's own teardown reclaims
    the writer *first* and settles the group second, so the pair shares one
    shield; that order is the opposite of the gather-based paths, where
    settlement must precede a drain that would otherwise wait for EOF the
    descendant never provides.

    The teardown is shielded like every other one on a failure path, so a
    cancellation arriving during its grace period cannot skip the escalation.

    A run that does not own its group has nothing to do here — its only
    teardown target is the direct child, which has already exited on every path
    reaching this helper — so the call is skipped rather than made a no-op.
    """
    if not execution.owns_process_group:
        return
    await _terminate_all_shielded(
        (process,),
        _TeardownPolicy(
            execution.ctx.cancel_grace,
            owns_group=True,
        ),
        observations=(execution.observation,),
    )


async def _await_stdin_writer(tasks: _RunTaskOwnership) -> None:
    """Await the stdin writer, letting a failure reach the run's cleanup.

    The writer must finish before the consumers are gathered: it is what closes
    the child's stdin, and a consumer waiting on a child still blocked reading
    is a consumer waiting for a write that has not happened. A failure or
    cancellation here propagates to the caller's post-exit boundary, which owns
    the whole cleanup — group teardown included. Cleaning up here instead would
    be the narrower repair that leaves the group unsettled.

    The wait is shielded. Awaiting the writer task makes it this await's
    ``_fut_waiter``, and ``Task.cancel()`` forwards — so without the shield the
    boundary is woken only after the writer has finished dying, including the
    close grace it bounds. The shield returns the cancellation at once instead.
    It is a latency improvement and *not* what makes the run terminate: the
    writer's own bounded settle does that (ADR 021 records the measurements).

    The shielded await is a *settle* rather than a bare await of the task, and
    that is what supplies the bound the shield only protects. The writer's
    ``_close_stdin`` grace bounds a write already in flight, but it is reached
    only once the producer has finished producing; a producer parked in
    ``anext`` never gets there, so a bare await would sit on this line with the
    child already reaped and outlast the run's own deadline. The settle window
    plus the cancel it falls back to is what makes the wait terminate in that
    case, and it reclaims the task rather than leaving it parked.

    The settle is wrapped in a task this frame keeps, rather than handed to
    ``asyncio.shield`` as a bare coroutine, and the wrapper is what keeps a
    late failure from being reported against no one. A bare
    ``asyncio.shield(coro)`` creates the task itself and holds no reference to
    it, and once the outer future is cancelled ``shield``'s done callback is
    removed from the inner task — CPython does that deliberately, so that a
    cancelled shield stops propagating the inner result. A settle that then
    finishes with a failure, which is exactly what happens when the writer
    fails inside the grace window, is left with nothing to retrieve it, and the
    loop reports ``Task exception was never retrieved`` against a run that has
    already ended.

    The await itself therefore goes through
    :func:`~cuprum._subprocess_stdin_reclaim._await_task_to_completion` rather
    than ``asyncio.shield``, which retrieves the outcome whichever side of the
    cancellation it lands on. That is not merely tidier than retaining the
    settle and shielding it: from Python 3.14 ``shield`` re-registers its own
    reporter on a still-pending inner task when the awaiting future is
    cancelled, and the report it produces cannot be prevented by retrieving the
    outcome first. A failure that arrives *before* the cancellation still
    propagates as before.
    """
    if tasks.stdin_task is None:
        return
    settle = asyncio.ensure_future(_settle_stdin_writer(tasks.stdin_task))
    await _await_task_to_completion(settle)


# A run with no configured timeout is unbounded, so an incomplete cleanup
# bounds the post-exit drain itself to keep a stuck pipe from hanging it.
_INCOMPLETE_CLEANUP_DRAIN_S = 1.0
# A cleanup that outlasted the run's deadline still releases the pipes its
# descendants held. Readers woken by that release have already spent the I/O
# budget, but they need a brief settle window to finish; a consumer that is
# genuinely slow cannot finish inside it.
_EXPIRED_DEADLINE_SETTLE_S = 0.5


type _CompletionTimes = dict[asyncio.Future[typ.Any], float]


@dc.dataclass(frozen=True, slots=True)
class _PostExitDrain:
    """The facts the post-exit drain bound is decided from."""

    remaining: float | None
    bounded_drain: bool
    tasks: _RunTaskOwnership
    completions: _CompletionTimes


async def _reconcile_collection_timeout(
    ctx: _CollectionContext,
    exc: TimeoutError,
    reconcile: _Reconcile,
    expiry: _CollectionExpiry,
) -> _DrainPair | None:
    """Reconcile a collection expiry, returning only a bounded drain."""
    if expiry.deadline is None or not expiry.deadline.expired():
        # Not this scope's expiry, so an ordinary failure wearing a
        # ``TimeoutError``. Reconcile without capturing, then re-raise it
        # unchanged for the same reason every other failure route does.
        await reconcile(
            ctx.process,
            ctx.execution,
            ctx.tasks,
            _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=False),
        )
        raise exc
    # Capture-aware, matching the exit-wait route: a capturing run's text is
    # what the resulting ``TimeoutExpired`` reports, so discarding it here
    # would lose output the caller was explicitly promised.
    stdout_drain, stderr_drain = await reconcile(
        ctx.process,
        ctx.execution,
        ctx.tasks,
        _drain_context(ctx.execution, ctx.tasks, ctx.pid, preserve=True),
    )
    if expiry.bounded_drain:
        return stdout_drain, stderr_drain
    _handle_stream_timeout(
        exc,
        stdout_text=stdout_drain.payload,
        stderr_text=stderr_drain.payload,
        timeout=ctx.execution.timeout,
    )
    return None


def _collection_deadline(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> tuple[float | None, bool]:
    """Return the collection deadline and whether it is a synthetic bound."""
    if getattr(process, "cleanup_incomplete", False):
        # A survivor may hold a pipe; expiry preserves the recorded result. A
        # configured run deadline still owns the outcome: once it has passed,
        # pending I/O is a timeout even though cleanup could not be proven.
        remaining = _deadline_for_collection(execution)
        if remaining is not None and remaining <= 0:
            return 0.0, False
        return _INCOMPLETE_CLEANUP_DRAIN_S, True
    # The I/O deadline is the run's own, measured where it is used: the
    # consumers were running while the run held the budget, so cleanup time is
    # not granted back to them. Cleanup-only waiting stays outside this bound
    # because settlement is awaited before the deadline is applied.
    return _deadline_for_collection(execution), False


def _io_tasks(tasks: _RunTaskOwnership) -> list[asyncio.Future[typ.Any]]:
    """Return the run's stream consumers and stdin writer."""
    owned: list[asyncio.Future[typ.Any]] = [
        consumer for consumer in tasks.consumers if consumer is not None
    ]
    if tasks.stdin_task is not None:
        owned.append(tasks.stdin_task)
    return owned


def _io_tasks_settled(tasks: _RunTaskOwnership) -> bool:
    """Return whether every stream consumer and the stdin writer finished."""
    return all(task.done() for task in _io_tasks(tasks))


def _record_completion_times(
    tasks: _RunTaskOwnership,
    execution: _SubprocessExecution,
) -> _CompletionTimes:
    """Record when each run-owned I/O task finishes, from now on."""
    clock: cabc.Callable[[], float] = getattr(
        getattr(execution, "observation", None),
        "monotonic_clock",
        time.monotonic,
    )
    times: _CompletionTimes = {}
    for task in _io_tasks(tasks):
        if task.done():
            # It finished before this watch started, so its completion cannot
            # be late relative to a deadline that is checked after it.
            times[task] = 0.0
            continue
        task.add_done_callback(
            lambda finished: times.setdefault(finished, clock()),
        )
    return times


def _deadline_expired(remaining: float | None) -> bool:
    """Return whether a configured collection deadline has no time left."""
    return remaining is not None and remaining <= 0


def _line_consumer_tasks(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
) -> list[asyncio.Future[typ.Any]]:
    """Return the consumers that run caller-visible per-line work."""
    owned: list[asyncio.Future[typ.Any]] = []
    for index, consumer in enumerate(tasks.consumers):
        if consumer is None:
            continue
        echoed = execution.echo_stdout if index == 0 else execution.echo_stderr
        if execution.on_line is not None or echoed:
            owned.append(consumer)
    return owned


def _line_work_finished_late(
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    completions: _CompletionTimes,
) -> bool:
    """Return whether line-driven I/O finished after the run's deadline."""
    if execution.timeout is None:
        return False
    deadline = execution.started_at + execution.timeout
    for task in _line_consumer_tasks(execution, tasks):
        if not task.done():
            return True
        if completions.get(task, 0.0) > deadline:
            return True
    return False


def _drain_bound_after_cleanup(
    execution: _SubprocessExecution,
    drain: _PostExitDrain,
) -> float | None:
    """Return the drain bound to apply once cleanup has settled.

    When cleanup outlasted the run's deadline, line-driven I/O that finished
    late - or is still pending - is a timeout, because that consumer spent the
    budget while working. Finished I/O needs no bound at all, and a capture
    with no line work was waiting only for pipes the cleanup released, so it
    gets the brief settle window instead. Policies that never had cleanup
    accommodation keep the deadline exactly as it was.

    Returns
    -------
    float | None
        The seconds to allow the drain, or ``None`` when it cannot block.
    """
    if drain.bounded_drain:
        return drain.remaining
    if not _deadline_expired(drain.remaining):
        return drain.remaining
    if not execution.supervises_descendants:
        return drain.remaining
    if _line_work_finished_late(execution, drain.tasks, drain.completions):
        return 0.0
    if _io_tasks_settled(drain.tasks):
        return None
    return _EXPIRED_DEADLINE_SETTLE_S


def _post_exit_drain_bound(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    tasks: _RunTaskOwnership,
    completions: _CompletionTimes,
) -> tuple[float | None, bool]:
    """Return the drain bound and whether its expiry preserves the result."""
    remaining, bounded = _collection_deadline(process, execution)
    bound = _drain_bound_after_cleanup(
        execution,
        _PostExitDrain(
            remaining=remaining,
            bounded_drain=bounded,
            tasks=tasks,
            completions=completions,
        ),
    )
    return bound, bounded


__all__ = [
    "_await_stdin_writer",
    "_collection_deadline",
    "_drain_bound_after_cleanup",
    "_post_exit_drain_bound",
    "_reconcile_collection_timeout",
    "_record_completion_times",
    "_settle_owned_group_before_draining",
]
