"""Drain a run's FIFO and serialize blocking sink calls on its owner.

The daemon in _bounded_delivery runs this loop to keep sink I/O off the
event loop. It takes _DeliveryItem records from _delivery_queue's shared
_DeliveryQueue, resolves byte or text payloads and serializes write and
flush using the sink bracket's lock. The queue condition orders each operation
against abandonment without holding up settlement during a blocked call.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._delivery_payload import _bind_write, _resolve_payload
from cuprum._delivery_report import _DeliveryFailure
from cuprum._delivery_standard import _write_standard

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import threading

    from cuprum._bounded_delivery import _DeliveryDestination
    from cuprum._delivery_payload import _DeliveryItem
    from cuprum._delivery_queue import _DeliveryQueue
    from cuprum._delivery_report import _DeliveryCloseResult
    from cuprum.echo_events import EchoStream


@dc.dataclass(slots=True)
class _DeliveryWriter:
    """Share the queue condition with admission, never across sink I/O."""

    destinations: dict[EchoStream, _DeliveryDestination]
    _queue: _DeliveryQueue
    _condition: threading.Condition
    _operation_lock: threading.Lock
    active: _DeliveryItem | None = None

    def run(self) -> None:
        """Deliver data until settlement or a sink failure."""
        while (item := self.take_next()) is not None:
            try:
                self._deliver(item)
            except BaseException:  # ruff: ignore[blind-except] - contain sink exits.
                with self._condition:
                    if self._queue.usage.abandoned:
                        return
                    self._queue.report.failures.append(
                        _DeliveryFailure(
                            stream=item.stream,
                            diagnostics=item.diagnostics,
                        ),
                    )
                    self._queue.disabled = True
                    self.active = None
                    self._queue.discard()
                    self._condition.notify_all()
                return
            with self._condition:
                self.active = None
                # An in-flight write may finish after close reports it as UNDELIVERED.
                if self._queue.usage.abandoned:
                    return
                self._condition.notify_all()
            del item

    def settle_locked(self, *, opening: bool) -> _DeliveryCloseResult:
        """Freeze outstanding work while the caller holds the queue condition."""
        # A drained writer can still be waking up to observe closure.
        pending_output = bool(self._queue.items) or self.active is not None
        if opening or pending_output:
            self._queue.usage.abandoned = True
        if self.active is not None:
            self._queue.report.record_loss(
                self.active.stream,
                self.active.payload.loss_bytes,
                self.active.diagnostics,
            )
            self.active = None
        self._queue.discard()
        self._condition.notify_all()
        return self._queue.report.freeze()

    def take_next(self) -> _DeliveryItem | None:
        """Take the next FIFO item or stop after a drained close."""
        with self._condition:
            while not self._queue.items and not self._queue.closing:
                self._condition.wait()
            if self._queue.usage.abandoned or not self._queue.items:
                return None
            item = self._queue.take()
            self.active = item
            return item

    def _deliver(self, item: _DeliveryItem) -> None:
        """Perform one blocking destination write and its optional flush."""
        destination = self.destinations[item.stream]
        with self._operation_lock:
            if not self._admit_operation():
                return
            if _write_standard(destination, item.payload.value, self._admit_operation):
                return
            self._deliver_adapter(destination, item)

    def _deliver_adapter(
        self, destination: _DeliveryDestination, item: _DeliveryItem
    ) -> None:
        """Resolve application adapters under the operation lock."""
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
            return not self._queue.usage.abandoned
