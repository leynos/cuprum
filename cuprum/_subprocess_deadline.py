"""Waiting for a child's exit, and the one deadline that bounds the whole run.

The rules for *ending* a run divide in three, and this module owns the first
part: how long to wait for a child to exit, what a deadline expiry does to the
child, and which exception a cancelled wait raises.
``cuprum._subprocess_wait`` owns the reconciliation that follows — cancelling
the stdin writer and settling the run's consumer tasks — and
``cuprum._stream_drain`` owns the drain rules that reconciliation runs.

**One budget, one start.** A configured ``timeout`` is a budget for the run, not
for each wait inside it. The run samples one monotonic instant immediately
before it spawns and carries it on the execution bundle as ``started_at``; every
phase from that instant on — the spawn itself, the exit wait, and the post-exit
drains — then spends *the remainder measured from it* and never a fresh relative
duration. The exit wait is the phase that most easily gets this wrong, because
it runs first and an ``asyncio.timeout(execution.timeout)`` there looks correct
in isolation: it is not, because it refunds every millisecond the spawn already
cost. :func:`_deadline_for_collection` is therefore the single expression of the
remainder, used by the exit wait and by the post-exit boundaries alike, so no
two phases can disagree about when the run started or how much of its budget is
left.

The start is sampled *after* the preparation that precedes it — the allowlist
and catalogue checks, the ``plan`` event, the before hooks, and building the
execution bundle — so that work is not part of this budget and a slow
preparation is not bounded by ``timeout``. That is the deliberate boundary: the
budget covers everything from just before the spawn onwards, and this module
neither claims nor implements a bound on the preparation that runs before the
clock starts.

The separation from the other two modules is not arbitrary either. Everything
here is about the *child*: it awaits a process, terminates it when the wait
cannot finish, and translates the result into the public timeout surface.
Nothing here touches the parent's stream tasks or the run's observability,
which is what keeps a reader wedged on a pipe from being able to delay the
termination that lets it reach EOF.

A deadline expiry and an external cancellation both arrive as
:class:`asyncio.CancelledError`, and both need identical teardown: terminate
the child so the caller's drain can reach EOF, then re-raise. Termination goes
through ``_terminate_all_shielded`` rather than ``_terminate_process``
directly, so a caller cancelling during the grace period cannot skip the
``SIGKILL`` escalation and strand a child.
"""

from __future__ import annotations

import asyncio
import time
import typing as typ

from cuprum._process_exit import _await_process_exit
from cuprum._process_lifecycle import _terminate_all_shielded
from cuprum._subprocess_timeout import _require_timeout
from cuprum._teardown_policy import _TeardownPolicy
from cuprum._timeout_reporting import _report_timeout_expiry

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _StageObservation
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum.events import TimeoutMode
    from cuprum.sh import ExecutionContext

# The two exhausted routes this module can take, named once so the possibility
# sets in the helpers below and in ``_timeout_reporting`` cannot drift. The
# public definition is ``cuprum.events.TimeoutMode``; this is an alias, not a
# second declaration, so a value emitted here is a value a consumer can match.
type _ExitExpiryMode = TimeoutMode


async def _wait_for_exit_code(
    process: asyncio.subprocess.Process,
    ctx: ExecutionContext,
    *,
    owns_group: bool,
    observation: _StageObservation | None = None,
) -> tuple[int, float]:
    """Wait for a subprocess exit code, terminating it on expiry or cancel.

    Waiting for the exit code is this helper's sole responsibility. Any stream
    consumers belong to the caller, which drains them exactly once when the wait
    fails (see :func:`~cuprum._subprocess_wait._reconcile_run_tasks`);
    terminating the process here lets those consumers reach EOF during that
    drain.

    *observation* is the run being waited on, carried through to that teardown
    so a group it could not reach publishes the ``group_teardown`` event
    against the execution it belongs to. One process is waited on, so one
    execution is named; the default is ``None`` for the callers with no
    execution in hand, which keep the log record alone.

    Callers also own the deadline: wrap the call in ``async with
    asyncio.timeout(...)`` to bound the wait. A deadline expiry cancels this
    task, so it arrives here as :class:`asyncio.CancelledError` and is torn
    down identically to an externally requested cancellation. The enclosing
    ``asyncio.timeout`` block re-raises expiry as :class:`TimeoutError` once the
    teardown re-raises, while a genuine external cancellation propagates
    unchanged.

    Returns
    -------
    tuple[int, float]
        The process exit code and the ``perf_counter`` timestamp of exit.

    Raises
    ------
    asyncio.CancelledError
        If the wait is cancelled, whether by a caller's deadline expiring or
        by an external cancellation. The process is terminated first.
    """
    try:
        exit_code = await _await_process_exit(process)
    except asyncio.CancelledError:
        # A deadline expiry (via asyncio.timeout) and an external cancellation
        # both surface here as CancelledError and need the same teardown:
        # terminate the process so the caller's drain can reach EOF, then
        # re-raise so the cancellation can propagate.
        #
        # Shielded, because this teardown is itself interruptible. A deadline
        # expiry has already consumed one cancellation, so the caller's next
        # ``cancel()`` lands on the grace-period wait here and would skip the
        # ``SIGKILL`` escalation, leaving a ``SIGTERM``-immune child running.
        # ``_Wait4Process`` holds its pipes even once it exits, so the group
        # teardown is what lets a descendant release the drain this wait is
        # unwinding from.
        await _terminate_all_shielded(
            (process,),
            _TeardownPolicy(ctx.cancel_grace, owns_group=owns_group),
            observations=(observation,) if observation is not None else (),
        )
        raise
    exited_at = time.perf_counter()
    return exit_code, exited_at


async def _wait_for_exit_code_within_timeout(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
) -> tuple[int, float]:
    """Await the exit code on what is left of the run's budget.

    The budget is ``execution.timeout`` measured from ``execution.started_at``,
    not from this call. That distinction is the whole point of this helper: the
    run has already spent part of its budget spawning the child before this wait
    begins, and scheduling a fresh full timeout here refunds that. The remainder
    comes from :func:`_deadline_for_collection`, the same expression the
    post-exit boundaries use, so every phase from the spawn onwards debits one
    start. The preparation *before* the start is sampled — the catalogue checks
    and before hooks — is outside this budget, and the module docstring records
    that boundary.

    A non-positive timeout denotes an already-elapsed deadline. So does a
    positive timeout whose budget the spawn consumed before this wait was
    reached — :func:`_deadline_for_collection` returns the same non-positive
    remainder for both, and both are handled here rather than being left to
    ``asyncio.timeout``. ``asyncio.timeout`` would only schedule its
    cancellation for the next event-loop iteration, so a fast, already-exited
    process whose ``wait()`` never suspends would race past it and return
    successfully. To keep ``run(timeout=0)`` deterministic — and to preserve the
    behaviour of the ``asyncio.wait_for`` implementation this replaced — an
    exhausted budget expires immediately: no wait is started, so the process is
    never given the chance to exit on its own, but terminating it still awaits
    its actual exit before :class:`TimeoutError` is raised.

    Stream consumers belong to the caller, which drains them exactly once via
    :func:`cuprum._subprocess_wait._reconcile_run_tasks`; terminating the
    process here lets those consumers reach EOF during that drain.

    Both expiry routes emit a structured ``cuprum.timeout`` log record and a
    best-effort ``timeout`` observe event tagged with the timeout mode
    (``"non_positive_immediate"`` versus ``"elapsed_deadline"``) before the
    :class:`TimeoutError` propagates; both are best-effort and cannot mask the
    timeout. The ``configured_timeout`` they report is always
    ``execution.timeout`` — the value the caller set — never the remainder,
    because a caller reading a diagnostic has to be able to match it to the
    argument they passed.

    Returns
    -------
    tuple[int, float]
        The process exit code and the ``perf_counter`` timestamp of exit,
        as produced by :func:`_wait_for_exit_code`.

    Raises
    ------
    TimeoutError
        If ``execution.timeout`` is non-positive, or if the run's budget was
        already spent before this wait began; the process is terminated first.
    """
    timeout = execution.timeout
    # ``None`` for a run with no configured timeout, which stays unbounded here
    # exactly as it is everywhere else; otherwise it is the run's remainder.
    remaining: float | None = None
    if timeout is not None:
        # A configured non-positive timeout is answered without reading the
        # clock. That is deliberate rather than incidental: the route is already
        # decided by the configuration, so consulting a clock could only make a
        # decision the caller already made depend on scheduling. It is also the
        # property the unconfigured case asserts, and it keeps `timeout=0`
        # deterministic.
        if timeout <= 0:
            await _expire_exit_wait(
                process,
                execution,
                configured_timeout=timeout,
                mode="non_positive_immediate",
            )
        # A positive timeout is a *run* budget, so the wait gets what the setup
        # has not already spent. Measuring here, rather than when the run
        # started, is the point: the remainder is only meaningful at the
        # instant it bounds.
        remaining = _deadline_for_collection(execution)
        if remaining is not None and remaining <= 0:
            await _expire_exit_wait(
                process,
                execution,
                configured_timeout=timeout,
                mode="elapsed_deadline",
            )
    try:
        async with asyncio.timeout(remaining):
            return await _wait_for_exit_code(
                process,
                execution.ctx,
                owns_group=execution.owns_process_group,
                observation=execution.observation,
            )
    except TimeoutError as exc:
        # Reached only on asyncio.timeout expiry (a positive remainder elapsed);
        # _wait_for_exit_code has already terminated the process, and the caller
        # drains the stream consumers exactly once.
        _report_timeout_expiry(
            execution.observation,
            pid=process.pid,
            configured_timeout=_require_timeout(timeout, exc),
            mode="elapsed_deadline",
        )
        raise


async def _expire_exit_wait(
    process: asyncio.subprocess.Process,
    execution: _SubprocessExecution,
    *,
    configured_timeout: float,
    mode: _ExitExpiryMode,
) -> typ.NoReturn:
    """Terminate a child the run has no budget left to wait for, then expire.

    Both exhausted routes do the same two things in the same order — reap the
    child so the caller's drain can reach end-of-file, then report and raise —
    and the only difference between them is the mode the diagnostic carries.
    Sharing the frame is what keeps the two from drifting apart, which matters
    because a route that reported but did not reap would strand the very child
    the drain is waiting on.

    ``configured_timeout`` is the value the caller configured, never the
    remainder, so an operator can match the diagnostic to the argument.

    The termination is shielded for the same reason the cancellation branch is:
    a caller cancelling here would otherwise skip the reap.

    Raises
    ------
    TimeoutError
        Always. The raise is the point of the helper, and ``NoReturn`` states
        that so a caller cannot fall through to a wait it has no budget for.
    """
    await _terminate_all_shielded(
        (process,),
        _TeardownPolicy(
            execution.ctx.cancel_grace,
            owns_group=execution.owns_process_group,
        ),
        observations=(execution.observation,),
    )
    _report_timeout_expiry(
        execution.observation,
        pid=process.pid,
        configured_timeout=configured_timeout,
        mode=mode,
    )
    raise TimeoutError


def _deadline_for_collection(execution: _SubprocessExecution) -> float | None:
    """Return the seconds left in the run's budget, or ``None`` unbounded.

    This is the one expression of "how much of the run's timeout is left", and
    every phase the timeout covers reads it: the exit wait that runs first, the
    streamed post-exit boundary, and the line-stream collect. A phase that
    computed its own duration instead would restart the budget, which is exactly
    the defect this function exists to prevent.

    It is a remainder from the run's ``started_at`` — sampled once, before the
    spawn — and it is measured where it is used rather than earlier on purpose:
    a duration computed before the awaits it bounds would let them spend part of
    the budget and still hand the whole of it to what follows. Returning ``None``
    for an unconfigured timeout keeps a run without a deadline unbounded here,
    exactly as it is everywhere else.

    The clock is the execution's own ``monotonic_clock`` rather than a direct
    read, so a test can hold the deadline still and assert the remainder each
    boundary is actually given instead of racing a real one. It is the same
    callable the run's ``started_at`` was sampled from, which is what makes the
    subtraction a duration rather than a difference between two clocks.

    A non-positive result is not an error: it means the budget is spent, and
    every caller treats it as the deterministic immediate expiry that a
    non-positive configured timeout already has.

    Returns
    -------
    float | None
        The seconds remaining before the run's deadline, possibly negative or
        zero if the budget is spent, or ``None`` when no timeout is configured.
    """
    if execution.timeout is None:
        return None
    return _remaining_budget(
        configured_timeout=execution.timeout,
        started_at=execution.started_at,
        now=execution.observation.monotonic_clock(),
    )


def _remaining_budget(
    *,
    configured_timeout: float,
    started_at: float,
    now: float,
) -> float:
    """Return how much of a run's budget is left at monotonic instant *now*.

    The pure arithmetic behind :func:`_deadline_for_collection`, extracted so it
    can be checked symbolically rather than only sampled. The property that
    matters is exactness: the result is the timeout less the elapsed time, and
    nothing else. Monotonicity alone is too weak to state it, which is worth
    recording because the obvious contract gets it wrong. A kernel that
    returned a *constant* full budget — the defect this work removed — is still
    bounded by the timeout and still non-increasing, so a monotonicity-only
    contract passes on it. Only equality against ``timeout - (now - started_at)``
    distinguishes a spent budget from a refunded one; a re-based budget, which
    measures from a later phase boundary, an equality also rejects.

    The three arguments are keyword-only because two of them are floats that
    mean different things; a positional call would let ``started_at`` and
    ``now`` be swapped silently, which is the same defect in a different guise.

    Parameters
    ----------
    configured_timeout : float
        The timeout the caller configured. Not necessarily positive here: a
        non-positive value yields the same non-positive remainder that the
        callers already treat as an exhausted budget.
    started_at : float
        The monotonic instant the run's budget is measured from, sampled once
        before the spawn.
    now : float
        The monotonic instant to measure against, from the same clock as
        ``started_at``.

    Returns
    -------
    float
        ``configured_timeout - (now - started_at)``, which is positive while
        budget remains and zero or negative once it is spent.
    """
    return configured_timeout - (now - started_at)


__all__ = [
    "_deadline_for_collection",
    "_remaining_budget",
    "_wait_for_exit_code",
    "_wait_for_exit_code_within_timeout",
]
