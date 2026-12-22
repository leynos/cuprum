"""Represent source chunks and worker-only text decoding.

The stream echo renderer creates these payloads and the bounded worker resolves
and writes them on the admitted worker, including reserved end-of-stream
finalization. The FIFO applies _delivery_admission reducers under the worker
condition. Its report freezes categorical loss for _delivery_lifecycle without
retaining per-drop records.
"""

from __future__ import annotations

import collections
import dataclasses as dc
import functools
import logging
import typing as typ

from cuprum._delivery_admission import (
    _payload_size,
    _reserve_payload,
    _transfer_payload,
    _WorkerUsage,
)
from cuprum._delivery_counters import _saturating_add
from cuprum._fail_open_logging import _emit_record

if typ.TYPE_CHECKING:
    import codecs
    import collections.abc as cabc

    from cuprum._stream_drain_state import _RelayDiagnostics
    from cuprum.echo_events import EchoErrorCategory, EchoStream


@dc.dataclass(frozen=True, slots=True)
class _DeliveryOffer:
    """Preserve the refusal reason at the point of admission."""

    lost_bytes: int
    category: EchoErrorCategory | None


_ACCEPTED = _DeliveryOffer(0, None)


@dc.dataclass(slots=True)
class _TextFallback:
    """One incremental decoder per drain, accessed only on its delivery worker."""

    decoder: codecs.IncrementalDecoder
    limit: int
    # The producer owns this flag. Only the worker touches the decoder.
    terminal_reserved: bool = False

    def decode(self, value: bytes, *, final: bool) -> str:
        """Bound incomplete sequences even when a binary descriptor returns None."""
        text = self.decoder.decode(value, final=final)
        if len(self.decoder.getstate()[0]) > self.limit:
            self.decoder.reset()
            msg = "presentation decoder exceeded one read"
            raise UnicodeError(msg)
        return text


@dc.dataclass(frozen=True, slots=True)
class _DeliveryPayload:
    """Prepared presentation data with its original byte accounting."""

    value: str | bytes
    source_bytes: int
    fallback: _TextFallback | None = None
    final: bool = False

    def claim_work(self) -> bool:
        """Consume the drain's reserved EOF slot once or require actual data."""
        if not self.final:
            return bool(self.source_bytes or self.value)
        if self.fallback is None or not self.fallback.terminal_reserved:
            return False
        self.fallback.terminal_reserved = False
        return True

    def reserve_terminal(self) -> None:
        """Reserve one control record on the first admitted descriptor chunk."""
        if self.fallback is not None and not self.final:
            self.fallback.terminal_reserved = True

    @property
    def loss_bytes(self) -> int:
        """Charge a generated decoder tail by its retained size on loss."""
        return self.source_bytes or _payload_size(self.value)


def _resolve_payload(
    destination: typ.IO[str] | typ.BinaryIO, payload: _DeliveryPayload
) -> tuple[typ.IO[str] | typ.BinaryIO, str | bytes]:
    """Resolve the actual binary view on the worker before checking abandonment."""
    value = payload.value
    if isinstance(value, str):
        return destination, value
    binary = getattr(destination, "buffer", destination)
    if binary is None and payload.fallback is not None:
        return destination, payload.fallback.decode(value, final=payload.final)
    return binary, value


def _bind_write(
    target: typ.IO[str] | typ.BinaryIO, value: str | bytes
) -> cabc.Callable[[], int]:
    """Resolve potentially blocking write descriptors before operation admission."""
    if isinstance(value, bytes):
        return functools.partial(typ.cast("typ.BinaryIO", target).write, value)
    return functools.partial(typ.cast("typ.IO[str]", target).write, value)


@dc.dataclass(frozen=True, slots=True)
class _DeliveryItem:
    """One ordered sink operation waiting for the delivery worker."""

    stream: EchoStream
    payload: _DeliveryPayload
    flush: bool
    diagnostics: _RelayDiagnostics | None


@dc.dataclass(frozen=True, slots=True)
class _DeliveryFailure:
    """A destination failure without its exception or payload details."""

    stream: EchoStream
    diagnostics: _RelayDiagnostics | None


@dc.dataclass(frozen=True, slots=True)
class _UndeliveredBytes:
    """Unconfirmed output grouped by the drain that queued it."""

    stream: EchoStream
    byte_count: int
    diagnostics: _RelayDiagnostics | None


@dc.dataclass(frozen=True, slots=True)
class _DeliveryCloseResult:
    """Diagnostics collected when a run closes its delivery worker."""

    failures: tuple[_DeliveryFailure, ...]
    undelivered_bytes: tuple[_UndeliveredBytes, ...]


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
        payload.reserve_terminal()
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


class _DeliveryReport:
    """Collect bounded losses under the worker condition and freeze once."""

    def __init__(self) -> None:
        """Keep the live counters separate from the public close snapshot."""
        self.failures: list[_DeliveryFailure] = []
        self.losses: list[_UndeliveredBytes] = []
        self.result: _DeliveryCloseResult | None = None
        self.reported = False

    def warn_on_exit(self, *, abandoned: bool) -> None:
        """Log on the retiring daemon, after any owned session has closed."""
        if not (abandoned or self.failures):
            return
        category = "delivery_error" if self.failures else "undelivered"
        _emit_record(
            logging.getLogger("cuprum.delivery"),
            logging.WARNING,
            ("presentation_delivery_failed", ()),
            extra={"operation": "drain", "error_category": category},
        )

    def freeze(self) -> _DeliveryCloseResult:
        """Preserve the first settlement decision for repeated close calls."""
        if self.result is None:
            self.result = _DeliveryCloseResult(
                failures=tuple(self.failures), undelivered_bytes=tuple(self.losses)
            )
        return self.result

    def take(self) -> _DeliveryCloseResult | None:
        """Publish the snapshot at most once."""
        if self.result is None or self.reported:
            return None
        self.reported = True
        return self.result

    def record_loss(
        self,
        stream: EchoStream,
        byte_count: int,
        diagnostics: _RelayDiagnostics | None,
    ) -> None:
        """Accumulate unconfirmed bytes for the stream that produced them."""
        if byte_count == 0:
            return
        byte_count = _saturating_add(0, byte_count)
        for index, entry in enumerate(self.losses):
            if entry.stream is stream and entry.diagnostics is diagnostics:
                self.losses[index] = dc.replace(
                    entry,
                    byte_count=_saturating_add(entry.byte_count, byte_count),
                )
                return
        self.losses.append(
            _UndeliveredBytes(stream, byte_count, diagnostics),
        )
