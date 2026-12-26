"""Releasing what an abandoned supervised settlement still holds.

When a settlement is abandoned at its cleanup window it never reaches the
teardown that would normally close the run's spill files and output
descriptors. This module owns that release, and the parked-writer close a
*completed* reconciliation still owes.

Both are descriptor work rather than settlement policy: nothing here decides
how long to wait, only what to close once the waiting is over. Keeping them
apart from ``cuprum._subprocess_stream_settlement`` means the settlement module
reads as its timer and bounds, and this one as the closes it can no longer
avoid.

Only the standard library and the package's own release primitives are used.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._capture_cleanup import _finalize_capture_handles
from cuprum._fail_open_logging import _log_guarded, _LogOptions
from cuprum._shielded_cleanup import _shielded_cleanup
from cuprum._subprocess_startup_abandon import _release_output_transports

_LOGGER = logging.getLogger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._subprocess_wait_types import _CollectionContext, _DrainPair


async def _release_after_drain(
    drains: cabc.Awaitable[_DrainPair],
    ctx: _CollectionContext,
) -> _DrainPair:
    """Return a reconciliation's drains, releasing a parked writer first.

    Every completed-reconciliation route ends here, because each of them can
    finish while `_cancel_stdin_writer` has already spent its budget on a
    producer that is still parked: the first bounded wait, a settlement that
    finishes during the cleanup window, and the direct routes' allowance. The
    release is shielded and bounded so it cannot replace the drains the caller
    is owed.

    Returns
    -------
    _DrainPair
        The drains the reconciliation produced.
    """
    try:
        return await drains
    finally:
        await _shielded_cleanup(_release_parked_stdin(ctx))


async def _release_parked_stdin(ctx: _CollectionContext) -> None:
    """Close stdin when the reconciliation finished but its writer did not.

    `_cancel_stdin_writer` returns once its bounded wait expires even though the
    writer is still parked inside the producer, so the writer's own stdin close
    — which lives in the frame that finishes the write — never runs. The
    reconciliation can then finish on its consumers alone and report a clean
    drain while the parent-side pipe stays open to a descendant.

    Only the supervised policy is affected: the other policies keep the
    contract they have always had, and issue #779 requires that.

    A cancellation arriving during the close is re-raised once the close has
    been attempted, so the caller's request is never replaced by the drain.
    """
    if not getattr(ctx.execution, "supervises_descendants", False):
        return
    writer = getattr(ctx.tasks, "stdin_task", None)
    if writer is None or writer.done():
        return
    cancelled = await _run_release(
        "stdin close",
        ctx.pid,
        lambda: _close_child_stdin(ctx),
    )
    if cancelled is not None:
        raise cancelled


async def _release_abandoned_run(ctx: _CollectionContext) -> None:
    """Release an abandoned run's captures and parent-side output pipes.

    A settlement abandoned at the cleanup window never reaches its own
    teardown, which is where the spill files and output descriptors are
    normally closed. Neither close depends on the readers, so both run here
    rather than waiting for a reader that will not stop. Their failures are
    suppressed: the caller is already owed the timeout this route reports, and
    a cleanup failure must not replace it.
    """
    # Both releases are attempted even when the first fails, and neither is
    # allowed to swallow the caller's cancellation: an ordinary release failure
    # defers to the timeout this route reports, but a cancellation is a request
    # that the task stop and must still reach the caller.
    #
    # The capture close is shielded because it is not restartable: a spill
    # handle marks itself closed before it awaits the file close, so a
    # cancellation landing inside that await would skip the unlink and leave
    # the file behind with no retry left. The transport close needs no shield —
    # closing a descriptor twice is a no-op — so it is attempted afterwards
    # either way.
    cancelled: asyncio.CancelledError | None = None
    stdin, captures, transports = _release_steps(ctx)
    error = await _run_release(
        "capture finalization",
        ctx.pid,
        lambda: _shielded_cleanup(captures()),
    )
    cancelled = cancelled or error
    error = await _run_release("stdin close", ctx.pid, stdin)
    cancelled = cancelled or error
    error = await _run_release("transport release", ctx.pid, transports)
    cancelled = cancelled or error
    if cancelled is not None:
        raise cancelled


async def _run_release(
    step: str,
    pid: int | None,
    release: cabc.Callable[[], cabc.Awaitable[object]],
) -> asyncio.CancelledError | None:
    """Run one release step; report a cancellation without abandoning the rest.

    An ordinary failure does not replace the timeout this route reports, but it
    is still a cleanup defect an operator needs to see, so it is logged at
    WARNING with the failed step, the run's pid, and the error type instead of
    vanishing at DEBUG.

    Returns
    -------
    asyncio.CancelledError | None
        The cancellation that arrived during the step, or ``None`` when no
        cancellation did.
    """
    try:
        await release()
    except asyncio.CancelledError as error:
        return error
    except Exception as error:  # ruff: ignore[blind-except] - arbitrary release failures must defer to the pending run failure.
        _log_guarded(
            _LOGGER,
            logging.WARNING,
            (
                "abandoned-run release failed step=%s pid=%s error=%s",
                (step, pid, type(error).__name__),
            ),
            _LogOptions(extra={}, exc_info=True),
        )
    return None


def _release_steps(
    ctx: _CollectionContext,
) -> tuple[
    cabc.Callable[[], cabc.Awaitable[object]],
    cabc.Callable[[], cabc.Awaitable[object]],
    cabc.Callable[[], cabc.Awaitable[object]],
]:
    """Return the abandonment's release steps: stdin, captures, transports."""
    return (
        lambda: _close_child_stdin(ctx),
        lambda: _finalize_capture_handles((), ctx.tasks.captures),
        lambda: _release_output_transports(ctx.process, ctx.execution),
    )


async def _close_child_stdin(ctx: _CollectionContext) -> None:
    """Close the child's stdin, releasing the pipe if the close stalls.

    A stream that is already closing is *forced* rather than skipped. That
    state is an in-progress close owned by another frame — the shielded one
    `_release_after_drain` runs — and a graceful close can still be waiting for
    buffered bytes to reach a reader end that never drains. Skipping it would
    leave the descriptor to that other frame, which may not run again before
    the run returns.

    A writer that finished cleanly has already released its transport, so the
    forced release there is the same best-effort abort a completed close makes
    of an already-closed pipe.
    """
    # Imported here to keep the stdin module off the load path of the pipeline
    # internals; a module-level import would cycle at load time.
    from cuprum._subprocess_stdin import _abort_stdin_transport, _close_stdin

    stdin = getattr(ctx.process, "stdin", None)
    if stdin is None:
        return
    if stdin.is_closing():
        _abort_stdin_transport(ctx.process, stdin)
        return
    await _close_stdin(ctx.process, stdin, ctx.execution.observation)


__all__ = [
    "_close_child_stdin",
    "_release_abandoned_run",
    "_release_parked_stdin",
    "_run_release",
]
