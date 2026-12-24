"""Freeze delivery diagnostics and emit categorical warnings at worker exit.

The queue and writer accumulate bounded losses here under their shared
condition. The worker publishes the result once and logs outside the lock.
"""

from __future__ import annotations

import dataclasses as dc
import logging
import typing as typ

from cuprum._delivery_counters import _saturating_add
from cuprum._fail_open_logging import _emit_record

if typ.TYPE_CHECKING:
    from cuprum._stream_drain_state import _RelayDiagnostics
    from cuprum.echo_events import EchoStream


# An unconfigured logger would let logging.lastResort hold stderr's buffer
# and handler locks during interpreter shutdown. Propagate to application
# handlers normally, without implicitly opening a second presentation path.
_DELIVERY_LOGGER = logging.getLogger("cuprum.delivery")
_DELIVERY_LOGGER.addHandler(logging.NullHandler())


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
            _DELIVERY_LOGGER,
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
