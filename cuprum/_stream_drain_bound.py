"""Settling a drain's readers inside a bounded window.

Cancelling a reader is a request, not a guarantee. A reader that suppresses
cancellation — a fragment callback parked on an external release, say — would
otherwise hold the settling gather, and through it the caller, for ever. This
module owns that bound and the two things it must decide: which readers a drain
keeps when the window closes, and how an abandonment is reported.

It sits apart from :mod:`cuprum._stream_drain` because the abandonment rules and
the drain that applies them are each large enough to need their own module, and
apart from :mod:`cuprum._stream_drain_finish` because that module owns what a
drain *reports*, not how long it waits to report it.
"""

from __future__ import annotations

import asyncio
import typing as typ

from cuprum._cleanup_windows import _READER_SETTLE_S, _retrieve_task_outcome
from cuprum._timeout_reporting import _report_teardown_drain_failure

if typ.TYPE_CHECKING:
    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum._subprocess_wait_types import (
        _Consumer,
        _DrainContext,
        _StreamConsumerTask,
    )
    from cuprum.capture_policy import CaptureStreamName

# The two streams in the order every drain pair uses, so an abandoned reader is
# reported against the stream whose policy it was reading for.
_STREAM_NAMES: tuple[CaptureStreamName, CaptureStreamName] = ("stdout", "stderr")


def _stream_names_for(
    consumers: tuple[_Consumer, ...],
) -> tuple[CaptureStreamName, ...]:
    """Return the default stream identity for a consumer tuple.

    A direct run's pair is stdout then stderr; a lone consumer is treated as
    stdout, as the direct drain's single-reader test cases expect. A pipeline
    carries its own names, because it has one stderr reader per stage plus a
    final stdout reader and so cannot be labelled by position here.

    Returns
    -------
    tuple[CaptureStreamName, ...]
        The stream identities in direct-run order.

    Raises
    ------
    ValueError
        If the consumer tuple has more readers than the fixed two streams.
    """
    if len(consumers) == 1:
        return ("stdout",)
    if len(consumers) > len(_STREAM_NAMES):
        msg = "a drain with more than two readers must supply its own stream names"
        raise ValueError(msg)
    return _STREAM_NAMES[: len(consumers)]


def _consumer_awaitable(
    task: _Consumer,
) -> asyncio.Task[_CapturedDrain] | asyncio.Future[None]:
    """Return a settled stand-in for a stream that has no consumer task.

    :func:`_gather_within_window` returns one result slot per input, in input
    order, so a stream cuprum holds no pipe for must still contribute a slot
    rather than being filtered out, which would shift a sibling result into its
    place. A future resolved to ``None`` is indistinguishable from a consumer
    that captured nothing, which is what such a stream reports anyway.

    Returns
    -------
    asyncio.Task[_CapturedDrain] | asyncio.Future[None]
        The task itself when there is one, otherwise a future already settled
        to ``None`` so the wait still sees a slot for this stream.
    """
    if task is None:
        settled: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        settled.set_result(None)
        return settled
    return task


async def _gather_within_window(
    consumers: tuple[_Consumer, ...],
    context: _DrainContext | None,
    stream_names: tuple[CaptureStreamName, ...] | None = None,
) -> list[_CapturedDrain | BaseException | None]:
    """Gather the consumers, abandoning any the cleanup window cannot settle.

    Parameters
    ----------
    consumers:
        The reader tasks to settle, in whatever order the caller owns them.
    context:
        The drain context an abandonment is reported against, or ``None`` to
        settle without reporting.
    stream_names:
        Each reader's stream identity, parallel to *consumers*. ``None``
        uses the direct run's stdout-then-stderr order and is only valid for
        a pair of readers.

    Returns
    -------
    list[_CapturedDrain | BaseException | None]
        One entry per input, in input order; an abandoned reader contributes
        ``None``, which the caller decodes to its stream's empty capture.

    Raises
    ------
    ValueError
        If the stream names do not match the consumers one for one.
    """
    names = _stream_names_for(consumers) if stream_names is None else stream_names
    if len(names) != len(consumers):
        msg = f"expected {len(consumers)} stream names, got {len(names)}"
        raise ValueError(msg)
    gathered = asyncio.ensure_future(
        asyncio.gather(
            *(_consumer_awaitable(task) for task in consumers),
            return_exceptions=True,
        )
    )
    done, _ = await asyncio.wait({gathered}, timeout=_READER_SETTLE_S)
    if gathered in done:
        return list(gathered.result())
    # Abandoned rather than awaited: the readers suppressing cancellation are
    # exactly the ones holding this gather, so cancelling it changes nothing
    # and awaiting it is the hang the bound exists to break. The outcome is
    # still retrieved, so an abandoned gather cannot later report as an
    # unhandled exception the run had already decided to stop waiting for.
    gathered.cancel()
    gathered.add_done_callback(_retrieve_task_outcome)
    _report_abandoned_readers(consumers, names, context)
    # An abandoned gather is not a failed drain: the readers that finished
    # inside the window captured real output, and discarding it because a
    # sibling would not stop is exactly the outcome this bound exists to
    # avoid. Only the readers still pending contribute ``None``, which the
    # caller decodes to each stream's empty capture.
    return [_settled_outcome(task) for task in consumers]


def _settled_outcome(
    task: _Consumer,
) -> _CapturedDrain | BaseException | None:
    """Return one reader's own result, or ``None`` when it never settled.

    A cancelled reader owes the empty capture its policy provides rather than
    the cancellation it absorbed, so it reports ``None`` exactly as an
    unfinished one does.

    Returns
    -------
    _CapturedDrain | BaseException | None
        The reader's own capture, the exception it raised, or ``None``.
    """
    if task is None or _reader_owes_nothing(task):
        return None
    failure = task.exception()
    return task.result() if failure is None else failure


def _reader_owes_nothing(task: _StreamConsumerTask) -> bool:
    """Whether a present reader contributes no result, being unfinished or cancelled.

    Returns
    -------
    bool
        ``True`` when the reader never settled or absorbed a cancellation.
    """
    return task.cancelled() or not task.done()


def _report_abandoned_readers(
    consumers: tuple[_Consumer, ...],
    stream_names: tuple[CaptureStreamName, ...],
    context: _DrainContext | None,
) -> None:
    """Report a drain whose readers outlived the cleanup window.

    Reported on the drain channel rather than as a new category, because it is
    the same fact the other drain failures carry — a reader the teardown could
    not settle — and the ``ConsumerAbandoned`` class is what distinguishes it
    from one that raised.
    """
    if context is not None:
        _report_pending_readers(consumers, stream_names, context)


def _report_pending_readers(
    consumers: tuple[_Consumer, ...],
    stream_names: tuple[CaptureStreamName, ...],
    context: _DrainContext,
) -> None:
    """Report the readers that outlived the drain's window by their own stream."""
    pending = tuple(
        (stream_name, "ConsumerAbandoned")
        for stream_name, task in zip(stream_names, consumers, strict=True)
        if task is not None and not task.done()
    )
    if pending:
        _report_teardown_drain_failure(
            context.observation,
            pid=context.pid,
            failures=pending,
        )


__all__ = [
    "_consumer_awaitable",
    "_gather_within_window",
]
