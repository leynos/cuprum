"""Keep run-owned, byte-bounded presentation off the event loop.

One daemon writes prepared stdout and stderr to blocking destinations in shared
FIFO order. On close the run receives categorical failures and lost byte counts.

_delivery_admission.py supplies interpreter-wide permits and admission rules.
_delivery_payload.py owns chunks and the FIFO. Its report uses saturating loss
counters from _delivery_counters.py. _bounded_opening.py opens the sink.
_delivery_lifecycle.py drives closure from the run side. Drain and close share
the deadline in _delivery_settlement.py.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import typing as typ
from concurrent import futures

from cuprum._delivery_admission import (
    _DELIVERY_POOL,
    _DeliveryCapacityError,
    _WorkerUsage,
)
from cuprum._delivery_options import BoundedDelivery
from cuprum._delivery_payload import (
    _bind_write,
    _DeliveryCloseResult,
    _DeliveryFailure,
    _DeliveryItem,
    _DeliveryPayload,
    _DeliveryQueue,
    _DeliveryReport,
    _resolve_payload,
    _UndeliveredBytes,
)
from cuprum._delivery_settlement import _DeliverySettlement

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._delivery_admission import _WorkerPool
    from cuprum._stream_drain_state import _RelayDiagnostics
    from cuprum.echo_events import EchoStream

__all__ = ["BoundedDelivery", "_DeliveryPayload", "_DeliveryWorker"]

_DELIVERY_DRAIN_GRACE_S = 0.25

type _DeliveryDestination = typ.IO[str] | typ.BinaryIO


@dc.dataclass(slots=True, init=False)
class _DeliveryWorker:
    """One run-owned daemon worker with a bounded shared stream queue."""

    destinations: dict[EchoStream, _DeliveryDestination]
    max_queued_bytes: int
    _queue: _DeliveryQueue
    _report: _DeliveryReport
    _condition: threading.Condition
    _thread: threading.Thread | None
    _pool: _WorkerPool
    _operation_lock: threading.Lock
    _active_item: _DeliveryItem | None
    _closing: bool
    _usage: _WorkerUsage
    _disabled: bool
    _budget: _DeliverySettlement
    _drained: futures.Future[None]
    settlement: _DeliverySettlement | None
    _startup: cabc.Callable[[], bool] | None

    def __init__(
        self,
        destinations: cabc.Mapping[EchoStream, _DeliveryDestination],
        max_queued_bytes: int,
        *,
        pool: _WorkerPool = _DELIVERY_POOL,
        startup: cabc.Callable[[], bool] | None = None,
    ) -> None:
        """Start one daemon worker for the resolved per-stream destinations."""
        self.destinations = dict(destinations)
        self.max_queued_bytes = max_queued_bytes
        self._queue = _DeliveryQueue(max_queued_bytes)
        self._report = _DeliveryReport()
        self._condition = threading.Condition(threading.Lock())
        self._operation_lock = threading.Lock()
        self._active_item = None
        self._closing = False
        self._usage = _WorkerUsage()
        self._disabled = False
        self._budget = _DeliverySettlement()
        self._drained = futures.Future()
        self.settlement = None
        self._startup = startup
        self._pool = pool
        self._thread = None
        if startup is None:
            self.start()

    def bind_operation_lock(self, lock: threading.Lock) -> None:
        """Share the bracket's serialization lock before worker startup."""
        self._operation_lock = lock

    def bind_destinations(
        self, destinations: dict[EchoStream, _DeliveryDestination]
    ) -> None:
        """Install the worker-resolved routes before the first enqueue."""
        self.destinations = destinations

    def own_session(self) -> None:
        """Reserve this worker for finalization after drain."""
        self.settlement = self._budget

    def begin_drain(self, grace: float) -> tuple[futures.Future[None] | None, float]:
        """Stop admission and hand the asynchronous waiter its remaining time."""
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            completion = self._drained if self._thread is not None else None
        return completion, self._budget.start_or_remaining(grace)

    @property
    def has_worker(self) -> bool:
        """Distinguish queue refusal from missing worker capacity."""
        return self._thread is not None

    def start(self) -> None:
        """Admit the worker before opening or retaining queued work."""
        with self._condition:
            if self._thread is None and not self._closing:
                self._thread = self._pool.start(self._run, usage=self._usage)

    @property
    def queued_bytes(self) -> int:
        """The number of retained payload bytes awaiting delivery."""
        with self._condition:
            return self._queue.source_bytes

    @property
    def failures(self) -> tuple[_DeliveryFailure, ...]:
        """The destination failures recorded by the worker."""
        with self._condition:
            return tuple(self._report.failures)

    @property
    def undelivered_bytes(self) -> tuple[_UndeliveredBytes, ...]:
        """The accumulated unconfirmed output grouped by stream drain."""
        with self._condition:
            return tuple(self._report.losses)

    def enqueue(
        self,
        stream: EchoStream,
        payload: _DeliveryPayload,
        *,
        flush: bool,
        diagnostics: _RelayDiagnostics | None = None,
    ) -> int:
        """Queue one write without blocking and return bytes rejected by load."""
        if not payload.claim_work():
            return 0
        try:
            self.start()
        except _DeliveryCapacityError:
            return payload.loss_bytes
        with self._condition:
            if self._disabled or self._closing:
                self._report.record_loss(stream, payload.loss_bytes, diagnostics)
                return 0
            if not self._queue.admit(
                _DeliveryItem(stream, payload, flush, diagnostics)
            ):
                return payload.loss_bytes
            self._usage.queued_bytes = self._queue.source_bytes
            self._condition.notify()
        return 0

    def require_thread(self) -> threading.Thread:
        """Expose the owned thread for termination checks in controlled trials."""
        if self._thread is None:
            msg = "delivery worker has not started"
            raise RuntimeError(msg)
        return self._thread

    def close(self, grace: float = _DELIVERY_DRAIN_GRACE_S) -> _DeliveryCloseResult:
        """Drain for at most *grace*, then abandon a still-blocked daemon."""
        with self._condition:
            if self._report.result is not None:
                return self._report.result
            self._closing = True
            self._condition.notify_all()
        if self._thread is not None:
            self._wait_drain(grace)
        with self._condition:
            pending = self._thread is not None and not self._drained.done()
            if pending or self._active_item is not None:
                self._usage.abandoned = True
                if self._active_item is not None:
                    self._report.record_loss(
                        self._active_item.stream,
                        self._active_item.payload.loss_bytes,
                        self._active_item.diagnostics,
                    )
                    self._active_item = None
            self._discard_queued()
            self._condition.notify_all()
            return self._report.freeze()

    def _wait_drain(self, grace: float) -> None:
        """Share the drain allowance with any outstanding session close."""
        remaining = self._budget.start_or_remaining(grace)
        if not remaining:
            return
        if self.settlement is None:
            self.require_thread().join(remaining)
        else:
            self.settlement.drained.wait(remaining)

    def take_close_result(self) -> _DeliveryCloseResult | None:
        """Return close diagnostics once, after close has completed."""
        with self._condition:
            return self._report.take()

    def _run(self) -> None:
        """Write queued items in FIFO order until close or permanent failure."""
        try:
            if self._startup is None or self._startup():
                self._startup = None
                self._drain()
        finally:
            self._startup = None
            self._drained.set_result(None)
            if self.settlement is not None:
                self.settlement.run()
            self._report.warn_on_exit(abandoned=self._usage.abandoned)

    def _drain(self) -> None:
        """Deliver data until settlement or a sink failure."""
        while (item := self._next_item()) is not None:
            try:
                self._deliver(item)
            except BaseException:  # ruff: ignore[blind-except] - contain sink exits.
                with self._condition:
                    if self._usage.abandoned:
                        return
                    self._report.failures.append(
                        _DeliveryFailure(
                            stream=item.stream,
                            diagnostics=item.diagnostics,
                        ),
                    )
                    self._disabled = True
                    self._active_item = None
                    self._discard_queued()
                    self._condition.notify_all()
                return
            with self._condition:
                self._active_item = None
                # An in-flight write may finish after close reports it as UNDELIVERED.
                if self._usage.abandoned:
                    return
                self._condition.notify_all()
            del item

    def _next_item(self) -> _DeliveryItem | None:
        """Take the next FIFO item or stop after a drained close."""
        with self._condition:
            while not self._queue.items and not self._closing:
                self._condition.wait()
            if self._usage.abandoned or not self._queue.items:
                return None
            item = self._queue.take()
            self._usage.queued_bytes = self._queue.source_bytes
            self._active_item = item
            return item

    def _deliver(self, item: _DeliveryItem) -> None:
        """Perform one blocking destination write and its optional flush."""
        destination = self.destinations[item.stream]
        with self._operation_lock:
            if not self._admit_operation():
                return
            target, value = _resolve_payload(destination, item.payload)
            if item.payload.final and isinstance(value, bytes):
                return
            if value and self._admit_operation():
                self._invoke(_bind_write(target, value))
            if item.flush and self._admit_operation():
                self._invoke(destination.flush)

    def _invoke(self, operation: cabc.Callable[[], object]) -> None:
        """Check again after arbitrary application code in descriptor lookup."""
        if self._admit_operation():
            operation()

    def _admit_operation(self) -> bool:
        """Linearize one descriptor lookup or bound call against abandonment."""
        with self._condition:
            return not self._usage.abandoned

    def _discard_queued(self) -> None:
        """Forget every pending item and account for its bytes as undelivered."""
        self._usage.queued_bytes = 0
        while self._queue.items:
            item = self._queue.take()
            self._report.record_loss(
                item.stream,
                item.payload.loss_bytes,
                item.diagnostics,
            )
