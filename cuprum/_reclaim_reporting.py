"""Diagnostics for a startup reclaim that could not finish a step.

The reclaim suppresses an ordinary cleanup failure so the error the caller is
already unwinding still reaches it, and so the steps after the failed one still
run. Suppressing without reporting would make a child, descriptor, task, or
spill file that survived the reclaim invisible, so each failure is recorded on
the two channels this package already uses: a structured ``cuprum.reclaim`` log
record and a ``teardown_error`` observe event.

Both channels carry the same bounded operation category, which is what lets an
operator tell a termination that failed from a descriptor that could not be
released. Every category is a literal in the reclaim module — or, for the
timeout reporter's ``drain``, a literal in that module — rather than a
caller-supplied string, so the ``operation`` label of
``cuprum_teardown_errors_total`` stays low-cardinality. The complete set is
exported as :data:`_TEARDOWN_OPERATIONS` so a consumer, such as the metrics
adapter, can bound a label by it rather than by an open string.

Every emission here is best-effort and must never displace the exception it
describes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import typing as typ

from cuprum._pipeline_types import _EventDetails
from cuprum._timeout_reporting import _safe_emit

if typ.TYPE_CHECKING:
    from cuprum._subprocess_execution import _SubprocessExecution

# Reclaim diagnostics ride their own logger, mirroring the ``cuprum.timeout``
# and ``cuprum.stdin`` conventions: structured ``cuprum_*`` extra fields let an
# observability integration key on stable attributes rather than parse the
# human-readable message. A separate name keeps a degraded reclaim
# distinguishable from a timeout, which is a different failure.
_LOGGER = logging.getLogger("cuprum.reclaim")

#: The reclaim steps a failure can be attributed to. Every value is a literal
#: in the reclaim module rather than a caller-supplied string, which is what
#: makes the ``operation`` label of ``cuprum_teardown_errors_total`` bounded.
type _ReclaimOperation = typ.Literal[
    "terminate",
    "task_settle",
    "stdin_close",
    "output_discard",
    "transport_close",
    "capture_cleanup",
]

#: Every ``teardown_error`` operation this package emits: the reclaim's own
#: categories above, plus the two categories that are not reclaim steps. The
#: timeout reporter's ``drain`` names a stream consumer that could not finish,
#: and ``reap`` names a teardown that outlived its caller's bound and continues
#: under supervision — reported by ``cuprum._teardown_supervisor``, which owns
#: the literal. Kept beside the type that defines most of them so a consumer
#: that bounds a label by this set — the metrics adapter does — has one place
#: to read it from. A test asserts the reclaim type and this set agree, so
#: adding a category to one and not the other fails rather than silently
#: degrading a label.
_TEARDOWN_OPERATIONS: frozenset[str] = frozenset({
    "terminate",
    "task_settle",
    "stdin_close",
    "output_discard",
    "transport_close",
    "capture_cleanup",
    "drain",
    "reap",
})


#: Label used when an event names a teardown step this package does not emit.
#: A hand-built event must not be able to shatter the series by choosing its own
#: string, so an unrecognized operation is still counted, under one bounded
#: value, rather than being dropped or repeated verbatim.
_TEARDOWN_OPERATION_FALLBACK = "unknown"


def _teardown_operation_label(operation: object) -> str:
    """Fold *operation* into the bounded label set, or the fallback."""
    rendered = str(operation)
    if rendered in _TEARDOWN_OPERATIONS:
        return rendered
    return _TEARDOWN_OPERATION_FALLBACK


class _ReclaimFailure(typ.NamedTuple):
    """One suppressed reclaim failure, as reported on both channels.

    The five facts travel together because every report needs all of them and
    none is meaningful alone: which run and child, which step failed, the
    failure itself, and — when the caller has one — the public start operation
    being reclaimed. Bundling them keeps both reporting functions inside the
    repository's argument limit without inventing a generic utility.
    """

    process: asyncio.subprocess.Process
    execution: _SubprocessExecution
    operation: _ReclaimOperation
    error: BaseException
    start_operation: str | None = None


def _emit_reclaim_log(failure: _ReclaimFailure) -> None:
    """Emit the structured log record for a suppressed reclaim failure.

    Telemetry is strictly best-effort: a misconfigured handler that raises must
    not replace the error the caller is already unwinding, nor abort the steps
    still to run. ``CancelledError`` is suppressed alongside ``Exception``
    because it derives from ``BaseException``; this body has no ``await``, so
    the reachable case is a handler that raises it.

    ``start_operation`` names the public operation whose start was being
    reclaimed when the step failed (``start_bytes`` for a byte handle). It is a
    bounded literal at every call site, like the reclaim categories, and it
    travels only on the log record: the ``teardown_error`` event keeps its
    existing step vocabulary.
    """
    exec_id = str(failure.execution.observation.exec_id)
    error_type = type(failure.error).__name__
    with contextlib.suppress(Exception, asyncio.CancelledError):
        _LOGGER.warning(
            "subprocess_reclaim_failed exec_id=%s pid=%s operation=%s "
            "start_operation=%s error=%s",
            exec_id,
            failure.process.pid,
            failure.operation,
            failure.start_operation,
            error_type,
            extra={
                "cuprum_exec_id": exec_id,
                "cuprum_pid": failure.process.pid,
                "cuprum_operation": failure.operation,
                "cuprum_start_operation": failure.start_operation,
                "cuprum_error_type": error_type,
            },
        )


def _report_reclaim_failure(failure: _ReclaimFailure) -> None:
    """Report one suppressed reclaim failure without displacing the caller's.

    Parameters
    ----------
    failure : _ReclaimFailure
        The run, child, stage, error, and optional start operation to report.
        Only the error's class name is recorded, so a message carrying a path
        or command payload never reaches a log.
    """
    _emit_reclaim_log(failure)
    _safe_emit(
        failure.execution.observation,
        "teardown_error",
        _EventDetails(
            pid=failure.process.pid,
            operation=failure.operation,
            error_type=type(failure.error).__name__,
        ),
    )


__all__ = [
    "_TEARDOWN_OPERATIONS",
    "_ReclaimFailure",
    "_ReclaimOperation",
    "_report_reclaim_failure",
    "_teardown_operation_label",
]
