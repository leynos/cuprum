"""Admit, transfer and discard ordered presentation payloads.

The worker and writer hold the same condition across all FIFO operations.
Admission reducers account for source and retained bytes together. Discard
transfers the loss to the run's delivery report.
"""

from __future__ import annotations

import collections
import typing as typ

from cuprum._delivery_admission import (
    _payload_size,
    _reserve_payload,
    _transfer_payload,
    _WorkerUsage,
)

if typ.TYPE_CHECKING:
    from cuprum._delivery_payload import _DeliveryItem
    from cuprum._delivery_report import _DeliveryReport


class _DeliveryQueue:
    """Account for the shared FIFO under the owning worker's condition."""

    def __init__(self, capacity: int, report: _DeliveryReport) -> None:
        """Start with no charged payloads."""
        self.report = report
        self.usage = _WorkerUsage()
        self.closing = False
        self.disabled = False
        self.capacity = capacity
        self.items: collections.deque[_DeliveryItem] = collections.deque()
        self.source_bytes = 0
        self.retained = 0

    def discard(self) -> None:
        """Forget every pending item and account for its bytes as undelivered."""
        while self.items:
            item = self.take()
            self.report.record_loss(
                item.stream,
                item.payload.loss_bytes,
                item.diagnostics,
            )

    def enqueue(self, item: _DeliveryItem) -> int | None:
        """Return None on admission or bytes still to report after refusal."""
        if self.disabled or self.closing:
            self.report.record_loss(
                item.stream, item.payload.loss_bytes, item.diagnostics
            )
            return 0
        if not self.admit(item):
            return item.payload.loss_bytes
        return None

    def admit(self, item: _DeliveryItem) -> bool:
        """Reserve all dimensions together, including the decoder's EOF slot."""
        payload = item.payload
        totals = _reserve_payload(
            self.capacity,
            (self.source_bytes, self.retained),
            (payload.source_bytes, _payload_size(payload.value)),
            0 if payload.final else len(self.items),
        )
        if totals is None:
            return False
        # Only admission changes the producer's one EOF credit per decoder.
        # A refused chunk must neither create nor consume that credit.
        if payload.fallback is not None:
            payload.fallback.terminal_reserved = not payload.final
        self.items.append(item)
        self.source_bytes, self.retained = totals
        self.usage.queued_bytes = self.source_bytes
        return True

    def take(self) -> _DeliveryItem:
        """Transfer one charge to the active operation or loss report."""
        item = self.items.popleft()
        self.source_bytes, self.retained = _transfer_payload(
            (self.source_bytes, self.retained),
            (item.payload.source_bytes, _payload_size(item.payload.value)),
        )
        self.usage.queued_bytes = self.source_bytes
        return item
