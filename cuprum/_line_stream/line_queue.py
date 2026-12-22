"""The bounded queue and run record behind one ``SafeCmd.lines()`` iteration.

Part of the ``cuprum._line_stream`` package. This module owns the queue item
type, its capacity, the spawned-run record every coordinator step reads and
updates, and the sink/hook wrappers that feed the queue from the stream
consumers.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ

from cuprum._line_stream.telemetry import _LineStreamEventDetails
from cuprum.line_stream_events import LineStreamPhase

if typ.TYPE_CHECKING:
    from cuprum._line_stream.telemetry import _LineStreamTelemetry
    from cuprum._subprocess_execution import _SubprocessExecution
    from cuprum._subprocess_wait_types import _RunTaskOwnership
    from cuprum.line_stream_events import LineStreamSink
    from cuprum.lines import LineEvent, _LineHookFn
    from cuprum.sh import CommandResult

__all__ = [
    "_LINE_QUEUE_CAPACITY",
    "_LineQueueItem",
    "_LineStreamRun",
    "_line_event_queue",
    "_observed_line_hook",
    "_queue_line_sink",
]

# The queue item is a line event while the run streams, and the run's
# ``CommandResult`` exactly once, when the coordinator finishes; the result
# doubles as the sentinel that ends iteration.
type _LineQueueItem = LineEvent | CommandResult

# Finite on purpose. The sink awaits ``queue.put``, so a caller iterating
# slowly stops the consumers reading the pipe instead of letting a chatty child
# grow the queue without bound.
_LINE_QUEUE_CAPACITY = 256


@dc.dataclass(frozen=True, slots=True)
class _LineStreamRun:
    """The spawned pieces one ``lines()`` iteration coordinates.

    Attributes
    ----------
    process:
        The subprocess whose stdout and stderr feed the queue.
    tasks:
        Ownership of the stdin writer and the stream consumers, so the shared
        reconciliation cancels and drains each exactly once.
    queue:
        The queue every ``LineEvent`` is posted to; the sentinel ends
        iteration.
    execution:
        The bundle stamped with the run's monotonic start reference and wired
        with the queue sink. It travels with the run rather than being handed
        alongside it because the two are only meaningful together: the
        post-exit deadline is a remainder from this bundle's ``started_at``,
        so a coordinator holding the process without the stamping would
        measure the child against whatever ``0.0`` default the caller's bundle
        was built with.
    wall_clock_started_at:
        Wall-clock instant sampled immediately before the child was spawned.
        The completed run publishes it as ``CommandResult.started_at``, the
        same field every other execution path reports from its spawn.

    """

    process: asyncio.subprocess.Process
    tasks: _RunTaskOwnership
    queue: asyncio.Queue[_LineQueueItem]
    settlement_started: asyncio.Event
    execution: _SubprocessExecution
    telemetry: _LineStreamTelemetry
    wall_clock_started_at: float


def _line_event_queue() -> asyncio.Queue[_LineQueueItem]:
    """Return the finite queue one ``lines()`` iteration consumes."""
    return asyncio.Queue(maxsize=_LINE_QUEUE_CAPACITY)


def _queue_line_sink(
    queue: asyncio.Queue[_LineQueueItem],
    telemetry: _LineStreamTelemetry | None = None,
    *,
    settlement_started: asyncio.Event | None = None,
) -> _LineHookFn:
    """Return an asynchronous hook that posts each ``LineEvent`` to the queue.

    Asynchronous rather than a synchronous ``put_nowait`` because the queue is
    finite: a full queue parks the stream consumer until the iterator drains a
    slot, so ``lines()`` applies backpressure to the child instead of dropping
    events or retaining them without limit. A synchronous sink could only
    raise ``asyncio.QueueFull`` out of the drain loop.

    Returns
    -------
    _LineHookFn
        The hook that posts one event to *queue*, awaiting a free slot when the
        queue is full.
    """

    async def enqueue(event: LineEvent) -> None:
        """Post one stamped line to the consumer queue."""
        if telemetry is not None:
            telemetry.report_queue_saturation(queue, event)
        if settlement_started is None:
            await queue.put(event)
        else:
            await _put_line_or_settlement(
                queue,
                event,
                settlement_started,
            )
        if telemetry is not None:
            telemetry.is_queue_saturated = queue.full()

    return enqueue


async def _put_line_or_settlement(
    queue: asyncio.Queue[_LineQueueItem],
    event: LineEvent,
    settlement_started: asyncio.Event,
) -> bool:
    """Publish a line unless teardown begins while the bounded queue is full."""
    if settlement_started.is_set():
        return False
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:
        return await _wait_for_line_slot_or_settlement(
            queue,
            event,
            settlement_started,
        )
    return True


async def _wait_for_line_slot_or_settlement(
    queue: asyncio.Queue[_LineQueueItem],
    event: LineEvent,
    settlement_started: asyncio.Event,
) -> bool:
    """Wait for capacity or teardown, retrieving both helper task outcomes."""
    put_task = asyncio.create_task(queue.put(event))
    settlement_task = asyncio.create_task(settlement_started.wait())
    tasks = (put_task, settlement_task)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if put_task.done():
            await put_task
            return True
        return False
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _observed_line_hook(
    hook: _LineHookFn,
    sink: LineStreamSink,
    telemetry: _LineStreamTelemetry,
) -> _LineHookFn:
    """Wrap one delivery hook so its failure is correlated before it escapes."""

    async def deliver(event: LineEvent) -> None:
        """Deliver one event while preserving the hook's failure semantics."""
        try:
            outcome = hook(event)
            if outcome is not None:
                await outcome
        except asyncio.CancelledError:
            telemetry.emit(
                LineStreamPhase.CANCELLED,
                _LineStreamEventDetails(stream=event.stream, sink=sink),
            )
            raise
        except BaseException as error:
            telemetry.emit(
                LineStreamPhase.SINK_FAILED,
                _LineStreamEventDetails(
                    stream=event.stream,
                    sink=sink,
                    error=error,
                ),
            )
            raise

    return deliver
