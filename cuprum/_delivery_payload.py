"""Represent source chunks and worker-only text decoding.

The stream echo renderer creates these payloads and the bounded worker resolves
and writes them on the admitted worker, including reserved end-of-stream
finalization. The offer records admission without retaining rejected payloads.
"""

from __future__ import annotations

import dataclasses as dc
import functools
import typing as typ

from cuprum._delivery_admission import _payload_size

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

    def has_work(self) -> bool:
        """Require actual data or a previously reserved decoder tail."""
        if self.final:
            return self.fallback is not None and self.fallback.terminal_reserved
        return bool(self.source_bytes or self.value)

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
    binary = getattr(
        destination, "buffer", None if payload.fallback is not None else destination
    )
    if binary is None and payload.fallback is not None:
        return destination, payload.fallback.decode(value, final=payload.final)
    return destination if binary is None else binary, value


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
