"""Retain ordered source chunks and any worker-only text fallback."""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from cuprum._delivery_admission import _payload_size

if typ.TYPE_CHECKING:
    import codecs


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


def _write_payload(target: typ.IO[str] | typ.BinaryIO, value: str | bytes) -> None:
    """Write a resolved view without probing the destination a second time."""
    if isinstance(value, bytes):
        typ.cast("typ.BinaryIO", target).write(value)
    elif value:
        typ.cast("typ.IO[str]", target).write(value)
