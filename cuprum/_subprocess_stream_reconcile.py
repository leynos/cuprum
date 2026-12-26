"""Reconciliation of a streamed collection timeout under an explicit policy.

When the post-exit drain's collection expires, the streams must still be
reconciled so the timeout carries whatever text was captured. Which join that
reconciliation uses differs by policy: a supervised run bounds it by the work
window, while ``INHERIT`` and ``OWN_GROUP`` keep their historical unbounded
joining wait. This unit owns the expiry reconciliation and receives the join
policy as an explicit argument, so the shared timeout handler makes no policy
choice of its own.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._process_lifecycle import _shielded_cleanup
from cuprum._stream_late_io import _reported_timeout
from cuprum._subprocess_stream_direct import (
    _reconcile_unbounded,
    _reconcile_within_allowance,
)
from cuprum._subprocess_stream_recovery import (
    _cancel_and_collect_settled_payloads,
    _settled_consumer_failure,
)
from cuprum._subprocess_stream_settlement import _reconcile_bounded
from cuprum._subprocess_timeout import _handle_stream_timeout, _timeout_timestamp
from cuprum._subprocess_wait_types import (
    _CollectionContext,
    _CollectionExpiredError,
    _CollectionExpiry,
)
from cuprum._timeout_reporting import _report_timeout_expiry

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc

    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import (
        _DrainContext,
        _DrainPair,
        _RunTaskOwnership,
    )

type _Reconcile = cabc.Callable[
    [
        asyncio.subprocess.Process,
        _SubprocessExecution,
        _RunTaskOwnership,
        _DrainContext,
    ],
    cabc.Awaitable[_DrainPair],
]

type _ExpiryReconciler = cabc.Callable[
    [_CollectionContext, _Reconcile],
    cabc.Awaitable[_DrainPair | None],
]


@dc.dataclass(frozen=True, slots=True)
class _ReconcilePolicy:
    """The explicit join a collection expiry uses for its captured text."""

    reconcile_expiry: _ExpiryReconciler


@dc.dataclass(frozen=True, slots=True)
class _CollectionTimeout:
    """The timeout exception and the policy that governs its reconciliation."""

    exc: TimeoutError
    expiry: _CollectionExpiry
    policy: _ReconcilePolicy

    @classmethod
    def classify(
        cls, exc: TimeoutError, execution: _SubprocessExecution
    ) -> _CollectionTimeout:
        """Choose the join policy and preserve only a collection's own expiry."""
        preserve = isinstance(exc, _CollectionExpiredError) and exc.preserve
        return cls(
            exc, _CollectionExpiry(preserve=preserve), _reconcile_policy(execution)
        )


async def _reconcile_supervised_expiry(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile an expiry under the supervised route's work window."""
    return await _reconcile_bounded(ctx, reconcile)


async def _reconcile_legacy_expiry(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
) -> _DrainPair | None:
    """Reconcile an expiry under the legacy unbounded preserving join."""
    return await _reconcile_unbounded(ctx, reconcile, preserve=True)


def _reconcile_policy(execution: _SubprocessExecution) -> _ReconcilePolicy:
    """Select the expiry join policy from the run's execution policy.

    Returns
    -------
    _ReconcilePolicy
        The supervised bounded join or the legacy preserving join.
    """
    if execution.supervises_descendants:
        return _ReconcilePolicy(_reconcile_supervised_expiry)
    return _ReconcilePolicy(_reconcile_legacy_expiry)


def _raise_stream_timeout(
    ctx: _CollectionContext,
    exc: TimeoutError,
    *,
    stdout_text: str | bytes | None,
    stderr_text: str | bytes | None,
) -> typ.NoReturn:
    """Raise the stream timeout carrying the collected payloads."""
    timeout = _reported_timeout(ctx.execution)
    _report_timeout_expiry(
        ctx.execution.observation,
        pid=ctx.execution.observation.started_pid,
        configured_timeout=timeout,
        mode="elapsed_deadline",
    )
    _handle_stream_timeout(
        exc,
        payloads=(stdout_text, stderr_text),
        timeout=timeout,
        exited_at=_timeout_timestamp(
            ctx.exited_at, clock=ctx.execution.observation.monotonic_clock
        ),
    )


async def _reconcile_collection_timeout(
    ctx: _CollectionContext,
    reconcile: _Reconcile,
    request: _CollectionTimeout,
) -> _DrainPair:
    """Reconcile a collection expiry, or raise the run's timeout.

    A non-expiry ``TimeoutError`` is reconciled and re-raised unchanged. This
    scope's own expiry always raises through :func:`_handle_stream_timeout`,
    returning the preserving drain only when the caller asked for it.

    *request* carries the exception, the expiry facts, and the join policy the
    caller selected, so this helper makes no process-group policy choice.

    Returns
    -------
    _DrainPair
        The drained streams when the expiry asked to preserve them.
    """
    exc = request.exc
    expiry = request.expiry
    if not isinstance(exc, _CollectionExpiredError):
        # Not this scope's expiry, so an ordinary failure wearing a
        # ``TimeoutError``. Reconcile without capturing, then re-raise it
        # unchanged for the same reason every other failure route does. The
        # reconciliation is bounded for a supervised run: a consumer that
        # suppresses cancellation must not replace the task's own error with an
        # endless wait.
        await _reconcile_within_allowance(ctx, reconcile)
        raise exc
    # Capture-aware, matching the exit-wait route: a capturing run's text is
    # what the resulting ``TimeoutExpired`` reports, so discarding it here
    # would lose output the caller was explicitly promised. The policy passed
    # in by the caller is what chooses between the bounded and legacy joins.
    drains = await request.policy.reconcile_expiry(ctx, reconcile)
    if drains is None:
        # The reconciliation window expired, but a stream that already
        # settled still holds text the caller was promised: report it from
        # the settled consumers instead of discarding the completed capture.
        stdout_text, stderr_text = _cancel_and_collect_settled_payloads(ctx)
        _raise_stream_timeout(
            ctx,
            exc,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
        )
    stdout_drain, stderr_drain = drains
    if expiry.preserve:
        # The join can finish a consumer after the round captured its done set.
        # Its exception must remain an error even though reconciliation supplies
        # an empty capture for that stream. A run deadline still takes precedence
        # on the non-preserving branch below.
        failure = _settled_consumer_failure(ctx.tasks.consumers)
        if failure is not None:
            await _shielded_cleanup(
                _finalize_capture_handles(drains, ctx.tasks.captures)
            )
            raise failure
        return stdout_drain, stderr_drain
    await _shielded_cleanup(
        _finalize_capture_handles(
            (stdout_drain, stderr_drain),
            ctx.tasks.captures,
        )
    )
    _raise_stream_timeout(
        ctx,
        exc,
        stdout_text=stdout_drain.payload,
        stderr_text=stderr_drain.payload,
    )


__all__ = [
    "_CollectionTimeout",
    "_Reconcile",
    "_ReconcilePolicy",
    "_reconcile_collection_timeout",
    "_reconcile_policy",
]
