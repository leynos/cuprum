"""Owning a teardown the caller has stopped waiting for.

A live byte handle's context exit stops, reaps, and settles one child. That
work is normally awaited to completion, because a consumer that started the
next generation of a child before the previous one was reaped would be a
supervisor leaking processes. The reap itself, though, has no ceiling: a child
that does not act on ``SIGKILL`` — one the kernel is holding in
uninterruptible sleep — keeps its reaper waiting for as long as that wait
lasts, and the grace window does not bound it.

An opted-in caller-facing bound resolves that without trading the guarantee
away. When the bound expires the caller proceeds, and the *same* stop and
settlement keep running in a task this module retains, so the child is still
reaped and no waiter is leaked. What changes is who hears about the ending: a
run that finishes after the bound has returned reports through the
``teardown_error`` observe event and the ``cuprum.lifecycle`` log record
instead of raising into a frame that has already gone.

The asymmetry is deliberate and is the whole reason the option is opt-in. The
default remains wait-through cleanup, because a caller that is not supervising
generations usually wants the failure raised where it can act on it.

Nothing here reaps anything itself. The settlement task that already exists is
the reaper — created once, shielded from every waiter's cancellation, and
retained on the handle's settlement record — so this module's job is only to
keep a task alive and to say what happened to it. Two channels carry that: a
structured log record naming a bounded action, and the observe event the rest
of the teardown vocabulary already uses.

Every emission is best-effort. A misconfigured handler must not replace the
exception the caller is unwinding, nor stop the supervised task from finishing.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import typing as typ

from cuprum._fail_open_logging import _emit_record
from cuprum._pipeline_types import _EventDetails
from cuprum._timeout_reporting import _safe_emit

if typ.TYPE_CHECKING:
    from cuprum._pipeline_types import _StageObservation

__all__ = [
    "_REAP_OPERATION",
    "_TeardownBound",
    "_adopt_teardown",
    "_report_supervised_failure",
    "_report_teardown_handoff",
    "_supervised_teardown_count",
]

# The same logger a cleanup failure behind a cancellation uses: both record a
# teardown that ended without its caller, and an operator filters for one name.
_LOGGER = logging.getLogger("cuprum.lifecycle")

#: The bounded teardown operation the metrics adapter labels its counter with.
#: A literal here rather than a caller-supplied string is what keeps that label
#: low-cardinality; ``_TEARDOWN_OPERATIONS`` lists every value a consumer may
#: see, and this is the only emitter of this one.
_REAP_OPERATION = "reap"

#: Tasks whose teardown outlived the caller's bound.
#:
#: The event loop holds only a weak reference to a task, so a task nothing
#: awaits can be garbage-collected mid-flight — taking the reap with it, which
#: is exactly the leak this module exists to prevent. Retaining a strong
#: reference until the task finishes is what makes the supervision real rather
#: than nominal. The set is module-level because the task outlives the handle
#: that started it, and it drains itself through the done callback below.
_SUPERVISED: set[asyncio.Task[None]] = set()


@dc.dataclass(frozen=True, slots=True)
class _TeardownBound:
    """A caller-facing teardown bound, and what a handoff is reported against.

    The three travel together because a handoff is not meaningful without all
    of them: the bound is the fact being reported, and the observation and pid
    are what an operator correlates it with. Bundling them also keeps the
    bounded teardown helper inside the repository's argument limit without
    inventing a mode flag.
    """

    #: Seconds the caller is willing to wait for the teardown.
    timeout: float
    #: The execution the teardown acts for; receives the handoff event.
    observation: _StageObservation
    #: The child being reaped, or ``None`` when the transport never reported one.
    pid: int | None


def _log_supervised(action: str, bound: _TeardownBound, error_type: str | None) -> None:
    """Record one supervised-teardown transition without displacing anything."""
    _emit_record(
        _LOGGER,
        logging.WARNING if error_type is not None else logging.INFO,
        (
            "teardown_%s pid=%s timeout_s=%s error_type=%s",
            (action, bound.pid, bound.timeout, error_type),
        ),
        extra={
            "cuprum_action": f"teardown_{action}",
            "cuprum_pid": bound.pid,
            "cuprum_teardown_timeout_s": bound.timeout,
            "cuprum_error_type": error_type,
            "cuprum_exec_id": str(bound.observation.exec_id),
        },
    )


def _report_teardown_handoff(bound: _TeardownBound) -> None:
    """Report that a teardown outlived its caller's bound and continues.

    One event per handoff, and one log record beside it, so an operator can see
    both that the bound fired and how the teardown eventually ended. The event
    reuses the ``teardown_error`` phase because this *is* the teardown
    channel's subject; its bounded ``operation`` is what separates it from a
    drain failure or a reclaim step. ``error_type`` names the category of the
    overrun rather than an exception that was raised, which is why it is a
    literal here.
    """
    _log_supervised("supervised", bound, None)
    _safe_emit(
        bound.observation,
        "teardown_error",
        _EventDetails(
            pid=bound.pid,
            operation=_REAP_OPERATION,
            error_type=TimeoutError.__name__,
            note=(
                f"teardown exceeded {bound.timeout:g}s; the stop, reap, and "
                "settlement continue under supervision"
            ),
        ),
    )


def _report_supervised_failure(
    bound: _TeardownBound,
    failure: BaseException,
) -> None:
    """Record a teardown failure its caller cannot be handed.

    Reached when the caller is owed its own cancellation and the teardown also
    failed: the cancellation wins, but the failure still happened, and a caller
    that never learns of it would be told its teardown was clean. Both channels
    carry it — the ``teardown_error`` observe event and the log record — so an
    event-driven diagnostic sees it as well as an operator reading logs. Only
    the class name travels, so no message carrying a path or command payload
    reaches either channel.
    """
    _log_supervised("failed", bound, type(failure).__name__)
    _safe_emit(
        bound.observation,
        "teardown_error",
        _EventDetails(
            pid=bound.pid,
            operation=_REAP_OPERATION,
            error_type=type(failure).__name__,
        ),
    )


def _teardown_finished(task: asyncio.Task[None], bound: _TeardownBound) -> None:
    """Retire a supervised teardown and report how it ended.

    Retrieving the outcome here is what keeps a failure from surfacing later as
    an unretrieved task exception, which would blame the loop's shutdown for a
    teardown that failed. ``cancelled()`` is checked before ``exception()``
    because the latter raises on a cancelled task.

    A cancelled task is the loop shutting down under it, not a teardown
    failure: the child's reap is abandoned by the runtime, and there is no
    caller left to tell. That case is log-only, because a done callback has
    nobody to raise to and the ``teardown_error`` vocabulary describes a
    failure rather than a runtime shutdown.
    """
    _SUPERVISED.discard(task)
    if task.cancelled():
        _log_supervised("abandoned", bound, asyncio.CancelledError.__name__)
        return
    failure = task.exception()
    if failure is None:
        _log_supervised("completed", bound, None)
        return
    _report_supervised_failure(bound, failure)


def _adopt_teardown(task: asyncio.Task[None], bound: _TeardownBound) -> None:
    """Keep *task* alive past its caller and report its ending.

    Called only after the bound has expired, so the task is still running and
    nothing else awaits it. The retention and the callback are one decision:
    retaining without reporting would leak a failure silently, and reporting
    without retaining could report a task that was collected before it ran.
    """
    _SUPERVISED.add(task)
    task.add_done_callback(lambda finished: _teardown_finished(finished, bound))


def _supervised_teardown_count() -> int:
    """Return how many teardowns are currently running past their caller.

    Query only: a test asserts the default path adopts nothing, which is what
    distinguishes "the bound never fired" from "it fired and was cleaned up
    before the assertion could see it".

    Returns
    -------
    int
        The number of adopted teardowns still running.
    """
    return len(_SUPERVISED)
