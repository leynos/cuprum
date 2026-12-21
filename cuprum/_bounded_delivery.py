"""Deliver bounded presentation on the run-owned daemon and report categorical loss."""

from __future__ import annotations

import collections
import dataclasses as dc
import threading
import typing as typ
from concurrent import futures

from cuprum._delivery_admission import (
    _DELIVERY_POOL,
    _DeliveryCapacityError,
    _payload_size,
    _reserve_payload,
    _transfer_payload,
)
from cuprum._delivery_counters import _saturating_add
from cuprum._delivery_payload import (
    _bind_write,
    _DeliveryCloseResult,
    _DeliveryFailure,
    _DeliveryItem,
    _DeliveryPayload,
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


@dc.dataclass(frozen=True, slots=True)
class BoundedDelivery:
    """Select byte-bounded, off-loop delivery for echoed output.

    Parameters
    ----------
    max_queued_bytes : int
        Positive upper bound for payload bytes waiting in the run's shared
        stdout/stderr delivery queue. A chunk that does not fit is dropped
        from presentation and reported independently of capture. A chunk
        larger than this bound is dropped even when the queue is empty, so
        choose a bound at least as large as the largest chunk to deliver.
        The same number limits data items. Each dynamic text decoder also
        reserves one zero-byte EOF record. Text costs four bytes per
        character against a separate retained-payload limit. Worker capacity
        is shared across runs. Exhaustion raises ``RuntimeError`` for required
        opening and drops optional presentation.
    drain_grace_s : float | None, default=None
        One allowance for drain and close. A custom policy omitting this
        value uses 250 ms. Values cannot exceed ``threading.TIMEOUT_MAX``.
        A blocked call may finish later on the original daemon worker.

    Examples
    --------
    >>> delivery = BoundedDelivery(max_queued_bytes=256 * 1024)
    >>> delivery.max_queued_bytes
    262144
    """

    max_queued_bytes: int
    drain_grace_s: float | None = None


@dc.dataclass(slots=True, init=False)
class _DeliveryWorker:
    """One run-owned daemon worker with a bounded shared stream queue."""

    destinations: dict[EchoStream, _DeliveryDestination]
    max_queued_bytes: int
    _queue: collections.deque[_DeliveryItem]
    _condition: threading.Condition
    _thread: threading.Thread | None
    _pool: _WorkerPool
    _operation_lock: threading.Lock
    _queued_bytes: int
    _retained_bytes: int
    _active_item: _DeliveryItem | None
    _closing: bool
    _abandoned: bool
    _disabled: bool
    _failures: list[_DeliveryFailure]
    _undelivered_by_target: list[_UndeliveredBytes]
    _close_result: _DeliveryCloseResult | None
    _budget: _DeliverySettlement
    _drained: futures.Future[None]
    settlement: _DeliverySettlement | None
    _startup: cabc.Callable[[], bool] | None
    _diagnostics_reported: bool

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
        self._queue = collections.deque()
        self._condition = threading.Condition(threading.Lock())
        self._operation_lock = threading.Lock()
        self._queued_bytes = 0
        self._retained_bytes = 0
        self._active_item = None
        self._closing = False
        self._abandoned = False
        self._disabled = False
        self._failures = []
        self._undelivered_by_target = []
        self._close_result = None
        self._diagnostics_reported = False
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
                self._thread = self._pool.start(self._run)

    @property
    def queued_bytes(self) -> int:
        """The number of retained payload bytes awaiting delivery."""
        with self._condition:
            return self._queued_bytes

    @property
    def failures(self) -> tuple[_DeliveryFailure, ...]:
        """The destination failures recorded by the worker."""
        with self._condition:
            return tuple(self._failures)

    @property
    def undelivered_bytes(self) -> tuple[_UndeliveredBytes, ...]:
        """The accumulated unconfirmed output grouped by stream drain."""
        with self._condition:
            return self._undelivered_snapshot()

    def enqueue(
        self,
        stream: EchoStream,
        payload: _DeliveryPayload,
        *,
        flush: bool,
        diagnostics: _RelayDiagnostics | None = None,
    ) -> int:
        """Queue one write without blocking and return bytes rejected by load."""
        byte_count = payload.source_bytes
        if not payload.claim_work():
            return 0
        try:
            self.start()
        except _DeliveryCapacityError:
            return payload.loss_bytes
        with self._condition:
            if self._disabled or self._closing:
                self._add_undelivered(stream, payload.loss_bytes, diagnostics)
                return 0
            totals = _reserve_payload(
                self.max_queued_bytes,
                (self._queued_bytes, self._retained_bytes),
                (byte_count, _payload_size(payload.value)),
                0 if payload.final else len(self._queue),
            )
            if totals is None:
                return payload.loss_bytes
            payload.reserve_terminal()
            self._queue.append(
                _DeliveryItem(stream, payload, flush, diagnostics),
            )
            self._queued_bytes, self._retained_bytes = totals
            self._condition.notify()
        return 0

    @property
    def thread(self) -> threading.Thread:
        """Expose the owned thread for termination checks in controlled trials."""
        if self._thread is None:
            msg = "delivery worker has not started"
            raise RuntimeError(msg)
        return self._thread

    def close(self, grace: float = _DELIVERY_DRAIN_GRACE_S) -> _DeliveryCloseResult:
        """Drain for at most *grace*, then abandon a still-blocked daemon."""
        with self._condition:
            if self._close_result is not None:
                return self._close_result
            self._closing = True
            self._condition.notify_all()
        if self._thread is not None:
            self._wait_drain(grace)
        with self._condition:
            pending = self._thread is not None and not self._drained.done()
            if pending or self._active_item is not None:
                self._abandoned = True
                if self._active_item is not None:
                    self._add_undelivered(
                        self._active_item.stream,
                        self._active_item.payload.loss_bytes,
                        self._active_item.diagnostics,
                    )
                    self._active_item = None
            self._discard_queued()
            self._condition.notify_all()
            self._close_result = _DeliveryCloseResult(
                failures=tuple(self._failures),
                undelivered_bytes=self._undelivered_snapshot(),
            )
            return self._close_result

    def _wait_drain(self, grace: float) -> None:
        """Share the drain allowance with any outstanding session close."""
        remaining = self._budget.start_or_remaining(grace)
        if not remaining:
            return
        if self.settlement is None:
            self.thread.join(remaining)
        else:
            self.settlement.drained.wait(remaining)

    def take_close_result(self) -> _DeliveryCloseResult | None:
        """Return close diagnostics once, after close has completed."""
        with self._condition:
            if self._close_result is None or self._diagnostics_reported:
                return None
            self._diagnostics_reported = True
            return self._close_result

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

    def _drain(self) -> None:
        """Deliver data until settlement or a sink failure."""
        while (item := self._next_item()) is not None:
            try:
                self._deliver(item)
            except BaseException:  # ruff: ignore[blind-except] - contain sink exits.
                with self._condition:
                    if self._abandoned:
                        return
                    self._failures.append(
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
                if self._abandoned:
                    return
                self._condition.notify_all()
            del item

    def _next_item(self) -> _DeliveryItem | None:
        """Take the next FIFO item or stop after a drained close."""
        with self._condition:
            while not self._queue and not self._closing:
                self._condition.wait()
            if self._abandoned or not self._queue:
                return None
            item = self._queue.popleft()
            self._queued_bytes, self._retained_bytes = _transfer_payload(
                (self._queued_bytes, self._retained_bytes),
                (item.payload.source_bytes, _payload_size(item.payload.value)),
            )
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
            return not self._abandoned

    def _discard_queued(self) -> None:
        """Forget every pending item and account for its bytes as undelivered."""
        while self._queue:
            item = self._queue.popleft()
            self._add_undelivered(
                item.stream,
                item.payload.loss_bytes,
                item.diagnostics,
            )
        self._queued_bytes = 0
        self._retained_bytes = 0

    def _add_undelivered(
        self,
        stream: EchoStream,
        byte_count: int,
        diagnostics: _RelayDiagnostics | None,
    ) -> None:
        """Accumulate unconfirmed bytes for the stream that produced them."""
        if byte_count == 0:
            return
        byte_count = _saturating_add(0, byte_count)
        for index, entry in enumerate(self._undelivered_by_target):
            if entry.stream is stream and entry.diagnostics is diagnostics:
                self._undelivered_by_target[index] = dc.replace(
                    entry,
                    byte_count=_saturating_add(entry.byte_count, byte_count),
                )
                return
        self._undelivered_by_target.append(
            _UndeliveredBytes(stream, byte_count, diagnostics),
        )

    def _undelivered_snapshot(self) -> tuple[_UndeliveredBytes, ...]:
        """Return stable queue order for result and event emission."""
        return tuple(self._undelivered_by_target)
