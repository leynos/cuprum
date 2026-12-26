"""Keep run-owned, byte-bounded presentation off the event loop.

One daemon writes prepared stdout and stderr to blocking destinations in shared
FIFO order. On close the run receives categorical failures and lost byte counts.

_delivery_admission.py supplies interpreter-wide permits and admission rules.
_delivery_payload.py owns chunks and _delivery_queue.py owns the FIFO.
_delivery_report.py freezes diagnostics with saturating loss
counters from _delivery_counters.py. _bounded_opening.py opens the sink.
_delivery_lifecycle.py drives closure from the run side. Drain and close share
the deadline in _delivery_settlement.py.
"""

from __future__ import annotations

import dataclasses as dc
import threading
import typing as typ

from cuprum._delivery_admission import (
    _DELIVERY_POOL,
    _DeliveryCapacityError,
    _WorkerLease,
)
from cuprum._delivery_options import BoundedDelivery
from cuprum._delivery_payload import (
    _ACCEPTED,
    _DeliveryItem,
    _DeliveryOffer,
    _DeliveryPayload,
)
from cuprum._delivery_queue import _DeliveryQueue
from cuprum._delivery_report import (
    _DeliveryCloseResult,
    _DeliveryFailure,
    _DeliveryReport,
    _UndeliveredBytes,
)
from cuprum._delivery_settlement import _DeliverySettlement
from cuprum._delivery_writer import _DeliveryWriter
from cuprum.echo_events import EchoErrorCategory

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from concurrent import futures

    from cuprum._delivery_admission import _WorkerPool
    from cuprum._stream_drain_state import _RelayDiagnostics
    from cuprum.echo_events import EchoStream

__all__ = ["BoundedDelivery", "_DeliveryPayload", "_DeliveryWorker"]

_DELIVERY_DRAIN_GRACE_S = 0.25

type _DeliveryDestination = typ.IO[str] | typ.BinaryIO


@dc.dataclass(frozen=True, slots=True)
class _DeliveryResources:
    """Share only admission capacity and create fresh run state per worker."""

    pool: _WorkerPool
    operation_lock: threading.Lock | None = None
    queue: cabc.Callable[[int, _DeliveryReport], _DeliveryQueue] = _DeliveryQueue
    writer: type[_DeliveryWriter] = _DeliveryWriter
    settlement: cabc.Callable[[], _DeliverySettlement] = _DeliverySettlement


@dc.dataclass(slots=True, init=False)
class _DeliveryWorker:
    """Serialize admission and operations for one run-owned daemon.

    The same condition must order thread start, FIFO publication and the last
    abandonment check. Capacity decisions, loss arithmetic and deadline policy
    live in the injected queue, report and settlement collaborators. The
    operation lock serializes sink entry without holding that condition.
    """

    max_queued_bytes: int
    _queue: _DeliveryQueue
    _report: _DeliveryReport
    _condition: threading.Condition
    _lease: _WorkerLease
    _writer: _DeliveryWriter
    _settlement: _DeliverySettlement
    _opening_pending: bool
    _startup: cabc.Callable[[], bool] | None

    def __init__(
        self,
        destinations: cabc.Mapping[EchoStream, _DeliveryDestination],
        max_queued_bytes: int,
        *,
        resources: _DeliveryResources | None = None,
        startup: cabc.Callable[[], bool] | None = None,
    ) -> None:
        """Prepare the routes without reserving or starting a thread."""
        if resources is None:
            resources = _DeliveryResources(_DELIVERY_POOL)
        self.max_queued_bytes = max_queued_bytes
        self._report = _DeliveryReport()
        self._queue = resources.queue(max_queued_bytes, self._report)
        self._condition = threading.Condition(threading.Lock())
        self._writer = resources.writer(
            dict(destinations),
            self._queue,
            self._condition,
            resources.operation_lock or threading.Lock(),
        )
        self._settlement = resources.settlement()
        self._opening_pending = startup is not None
        self._startup = startup
        self._lease = _WorkerLease(resources.pool)

    @property
    def destinations(self) -> dict[EchoStream, _DeliveryDestination]:
        """The routes selected for this run."""
        return self._writer.destinations

    def adopt_opening(
        self, routes: dict[EchoStream, _DeliveryDestination] | None
    ) -> None:
        """Record a claimed opening even when the adapter declined a session."""
        with self._condition:
            self._opening_pending = False
            if routes is not None:
                self._writer.destinations = routes
                self._settlement.adopt_session()

    def begin_drain(self, grace: float) -> tuple[futures.Future[None] | None, float]:
        """Stop admission and hand the asynchronous waiter its remaining time."""
        with self._condition:
            self._queue.closing = True
            self._condition.notify_all()
            completion = self._settlement.completion if self.has_worker else None
        return completion, self._settlement.start_or_consume(grace)

    @property
    def has_worker(self) -> bool:
        """Distinguish queue refusal from missing worker capacity."""
        return self._lease.thread is not None

    def start(self) -> None:
        """Admit the worker before opening or retaining queued work."""
        with self._condition:
            if not self._queue.closing:
                self._lease.start_once(self._run, self._queue.usage)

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

    def admit_and_enqueue(
        self,
        stream: EchoStream,
        payload: _DeliveryPayload,
        *,
        flush: bool,
        diagnostics: _RelayDiagnostics | None = None,
    ) -> _DeliveryOffer:
        """Start lazily and report the exact outcome of this offer."""
        if not payload.has_work():
            return _ACCEPTED
        try:
            self.start()
        except _DeliveryCapacityError:
            return _DeliveryOffer(
                payload.loss_bytes, EchoErrorCategory.CAPACITY_EXHAUSTED
            )
        with self._condition:
            refused = self._queue.enqueue(
                _DeliveryItem(stream, payload, flush, diagnostics)
            )
            if refused is not None:
                return _DeliveryOffer(refused, EchoErrorCategory.DROPPED)
            self._condition.notify()
            return _ACCEPTED

    def require_settlement(self) -> _DeliverySettlement:
        """Require a session owner before scheduling its finalizer."""
        if not self._settlement.owns_session:
            msg = "bounded session has no settlement owner"
            raise RuntimeError(msg)
        return self._settlement

    def require_thread(self) -> threading.Thread:
        """Require a started thread for the synchronous drain join."""
        owner = self._lease.thread
        if owner is None:
            msg = "delivery worker has not started"
            raise RuntimeError(msg)
        return owner

    def close(self, grace: float = _DELIVERY_DRAIN_GRACE_S) -> _DeliveryCloseResult:
        """Drain for at most *grace*, then abandon a still-blocked daemon."""
        with self._condition:
            if self._report.result is not None:
                return self._report.result
            self._queue.closing = True
            self._condition.notify_all()
        if self.has_worker:
            self._settlement.wait_drain(self.require_thread(), grace)
        with self._condition:
            opening = self.has_worker and self._opening_pending
            return self._writer.settle_locked(opening=opening)

    def take_close_result(self) -> _DeliveryCloseResult | None:
        """Return close diagnostics once, after close has completed."""
        with self._condition:
            return self._report.take()

    def _run(self) -> None:
        """Write queued items in FIFO order until close or permanent failure."""
        # start holds the condition through publication. A launcher that raised
        # after launch must leave neither an orphan nor a second startup owner.
        with self._condition:
            if not self._lease.owns_current_thread():
                return
        try:
            if self._startup is None or self._startup():
                self._startup = None
                self._writer.run()
        finally:
            with self._condition:
                self._opening_pending = False
            self._startup = None
            self._settlement.finish_drain()
            self._report.warn_on_exit(abandoned=self._queue.usage.abandoned)
