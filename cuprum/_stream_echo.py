"""The bounded echo renderer for a subprocess stream.

Mirroring a child's bytes to the parent is more than a write. Each logical line
is bounded before it reaches the sink (see ``cuprum._echo_truncation``), a sink
whose encoding cannot represent the child's bytes disables echo for that stream
alone, and the cursor recording whether the sink is mid-line advances only on a
write that actually landed. A disablement is also recorded on the drain's
caller-owned relay diagnostics, so the owning command can surface it as a
result record without going through the process-wide echo hook registry. The
drain loop in ``cuprum._streams`` reads the bytes and owns the state this
module renders.

An inline sink whose destination has closed reports ``BrokenPipeError``. That is the
second recoverable failure, but unlike an unencodable payload it is not always
the caller's to accept, so it is handled only when the stream config names
:data:`~cuprum.echo_events.BrokenPipePolicy.BEST_EFFORT`; the default
propagates it unchanged. Both recoveries share :func:`_disable_echo`, so the
guard flip and its three bounded projections cannot drift apart.
"""

from __future__ import annotations

import codecs
import inspect
import logging
import typing as typ

from cuprum._bounded_delivery import _DeliveryPayload, _DeliveryWorker
from cuprum._delivery_lifecycle import _record_delivery_event
from cuprum._delivery_payload import _ACCEPTED, _DeliveryOffer, _TextFallback
from cuprum._echo_truncation import _split_echo_segments
from cuprum.echo_events import (
    BrokenPipePolicy,
    EchoErrorCategory,
    EchoEvent,
    RelayFallback,
)
from cuprum.echo_observation import _emit_echo_event

if typ.TYPE_CHECKING:
    from cuprum._echo_truncation import _EchoLineLimiter
    from cuprum._streams import _DrainState, _StreamConfig


_LOGGER = logging.getLogger("cuprum.stream")


def _write_chunk(
    state: _DrainState,
    chunk: bytes,
    *,
    final: bool = False,
    source_bytes: int | None = None,
) -> _DeliveryOffer:
    """Write a bytes chunk synchronously or enqueue it for bounded delivery.

    A text-only sink is given a decoded *view*. In a byte-exact run an
    undecodable byte is replaced rather than left to raise, because a mirror is
    not where the capture is reported and the bytes the caller asked for must
    not be stranded by a display decode. A text run keeps the caller's policy,
    so echo under ``errors="strict"`` raises exactly as it did before byte mode
    existed. See :data:`cuprum._constants.OBSERVER_ERROR_POLICY`.

    A configured delivery worker receives the prepared payload without a
    blocking loop-side destination call. The result identifies any refusal.

    Returns
    -------
    _DeliveryOffer
        Loss count and category for this operation.
    """
    config = state.config
    delivery = config.delivery
    accounted_bytes = len(chunk) if source_bytes is None else source_bytes
    if delivery is not None and state.echo_decoder is None:
        return delivery.admit_and_enqueue(
            config.stream,
            _DeliveryPayload(chunk, accounted_bytes, state.text_fallback, final),
            flush=True,
            diagnostics=state.relay_diagnostics,
        )
    buffer = getattr(config.sink, "buffer", None) if delivery is None else None
    if buffer is not None:
        buffer.write(chunk)
        buffer.flush()
        return _ACCEPTED
    text = (
        chunk.decode(config.encoding, errors=config.view_errors)
        if state.echo_decoder is None
        else state.echo_decoder.decode(chunk, final=final)
    )
    if delivery is not None:
        return _enqueue_delivery(delivery, state, text, accounted_bytes)
    if text:
        config.sink.write(text)
    config.sink.flush()
    return _ACCEPTED


def _discard_oversized_sequence(state: _DrainState) -> int:
    """Stop the mirror if an incomplete sequence outgrows one source read."""
    decoder = state.echo_decoder
    if decoder is None:
        return 0
    pending = len(decoder.getstate()[0])
    if pending <= state.config.read_size:
        return 0
    # Resuming mid-sequence could reinterpret subsequent bytes as plain text.
    state.echo_guard.disabled = True
    decoder.reset()
    return pending


def _enqueue_delivery(
    delivery: _DeliveryWorker,
    state: _DrainState,
    value: str | bytes,
    source_bytes: int,
) -> _DeliveryOffer:
    """Queue a prepared echo payload while preserving source-byte accounting."""
    overflow = _discard_oversized_sequence(state)
    if overflow:
        return _DeliveryOffer(max(overflow, source_bytes), EchoErrorCategory.DROPPED)
    return delivery.admit_and_enqueue(
        state.config.stream,
        _DeliveryPayload(value=value, source_bytes=source_bytes),
        flush=True,
        diagnostics=state.relay_diagnostics,
    )


def _incremental_decoder(config: _StreamConfig) -> codecs.IncrementalDecoder:
    """Create a view decoder for the echo channel.

    Echo renders a *view* of the child's bytes. In a byte-exact run it replaces
    undecodable bytes whatever policy the caller chose, so a display decode
    cannot strand the bytes the caller asked for; a text run keeps the caller's
    configured policy, in step with its capture, as
    :data:`cuprum._constants.OBSERVER_ERROR_POLICY` records.

    Returns
    -------
    codecs.IncrementalDecoder
        A decoder that replaces undecodable bytes in byte mode, and one that
        keeps the caller's policy otherwise.
    """
    decoder_factory = codecs.getincrementaldecoder(config.encoding)
    return decoder_factory(errors=config.view_errors)


def _text_fallback(config: _StreamConfig) -> _TextFallback | None:
    """Leave a possible descriptor fallback to the worker owning the stream."""
    if config.delivery is None or not config.echo_output:
        return None
    view = inspect.getattr_static(config.sink, "buffer", None)
    if inspect.getattr_static(type(view), "__get__", None) is None:
        return None
    return _TextFallback(_incremental_decoder(config), config.read_size)


def _echo_decoder(config: _StreamConfig) -> codecs.IncrementalDecoder | None:
    """Create the decoder needed by a text-only echo sink, if any."""
    if not config.echo_output:
        return None
    # Discover declared binary views without entering arbitrary sink descriptors.
    lookup = getattr if config.delivery is None else inspect.getattr_static
    if lookup(config.sink, "buffer", None) is not None:
        return None
    return _incremental_decoder(config)


def _echo_chunk(state: _DrainState, chunk: bytes) -> None:
    """Echo *chunk* to the sink, honouring the per-line byte bound when set."""
    if state.echo_guard.disabled:
        return
    limiter = state.echo_limiter
    if limiter is None:
        _echo_write(state, chunk)
        return
    data = _prepend_pending_carriage_return(limiter, chunk)
    for body, ending in _split_echo_segments(data):
        _echo_bounded_segment(state, limiter, body, ending)


def _prepend_pending_carriage_return(
    limiter: _EchoLineLimiter,
    chunk: bytes,
) -> bytes:
    """Hold a chunk-final CR until its line-ending role is known."""
    prefix = b"\r" if limiter.has_pending_carriage_return else b""
    limiter.has_pending_carriage_return = False
    data = prefix + chunk
    if data.endswith(b"\r"):
        limiter.has_pending_carriage_return = True
        return data[:-1]
    return data


def _echo_bounded_segment(
    state: _DrainState,
    limiter: _EchoLineLimiter,
    body: bytes,
    ending: bytes | None,
) -> None:
    """Accumulate one segment and mirror its completed line within the bound."""
    limiter.bound_line(body)
    if ending is None:
        return
    _write_finished_echo_line(state, limiter, ending)


def _write_finished_echo_line(
    state: _DrainState,
    limiter: _EchoLineLimiter,
    ending: bytes,
) -> None:
    """Write one finalized bounded echo line and observe a successful trim.

    The limiter keeps the caller's error policy, which is safe rather than
    merely conventional: bounded echo is gated by
    :func:`cuprum._echo_truncation._validate_bounded_echo_encoding` to an
    ASCII-compatible stateless codec, and every encode on this path — the
    truncation marker and its ASCII fallback — carries ASCII-only text. A
    strict policy therefore has nothing to refuse, in either mode. The decode
    that can meet the child's own bytes is the one in :func:`_write_chunk`,
    and that one renders a view, so it consults the mode-scoped
    :attr:`cuprum._streams._StreamConfig.view_errors` rather than this
    policy — replacing undecodable input in byte mode while a strict text run
    still raises, exactly as it always did.
    """
    finished = limiter.finish_line(
        ending=ending,
        encoding=state.config.encoding,
        errors=state.config.errors,
        is_text_sink=state.echo_decoder is not None,
    )
    was_written = _echo_write(
        state,
        finished.payload,
        source_bytes=finished.source_bytes,
    )
    if was_written and finished.dropped_bytes:
        _emit_echo_event(
            EchoEvent(
                stream=state.config.stream,
                error_category=EchoErrorCategory.TRUNCATED,
                dropped_bytes=finished.dropped_bytes,
            ),
        )


def _echo_write(
    state: _DrainState,
    chunk: bytes,
    *,
    final: bool = False,
    source_bytes: int | None = None,
) -> bool:
    """Write one echo payload and report whether the sink accepted it."""
    if state.echo_guard.disabled:
        return False
    try:
        offer = _write_chunk(
            state,
            chunk,
            final=final,
            source_bytes=source_bytes,
        )
        if offer.category is not None and offer.lost_bytes:
            _record_delivery_event(
                state.config.stream,
                offer.category,
                dropped_bytes=offer.lost_bytes,
                diagnostics=state.relay_diagnostics,
            )
            return False
        mirror = state.config.mirror
        if mirror is not None:
            # Only a chunk that reached the sink moves the cursor: a write that
            # raised left the sink where it was.
            mirror.note(chunk)
    except UnicodeEncodeError:
        return _disable_echo(
            state,
            error_category=EchoErrorCategory.UNICODE_ENCODE,
        )
    except BrokenPipeError:
        # A broken pipe is the one sink failure whose meaning depends on the
        # caller's intent: a destination that went away is worth tolerating, a
        # genuinely unreachable device is not, and this clause cannot tell them
        # apart. So the policy decides, and the default keeps propagating.
        # ``BrokenPipeError`` is caught by name rather than as ``OSError``,
        # because widening it here would swallow every other device failure.
        if state.config.broken_pipe_policy is not BrokenPipePolicy.BEST_EFFORT:
            raise
        return _disable_echo(
            state,
            error_category=EchoErrorCategory.BROKEN_PIPE,
        )
    return True


def _disable_echo(state: _DrainState, *, error_category: EchoErrorCategory) -> bool:
    """Stop echoing for this drain and report the transition once.

    Every recoverable echo failure is handled identically — the guard stops
    later chunks and the final decoder flush from re-entering the failed write,
    and the three projections below carry the same bounded vocabulary — so the
    recovery lives here once rather than beside each ``except`` clause. Only
    the category differs, and the caller supplies it.

    The child's bytes and the sink's identity stay out of the log: the record
    names the transition, the stream, and the category, which is what a caller
    needs to react, and nothing a caller could not already see on its own
    result.

    Returns
    -------
    bool
        Always ``False``: nothing was accepted by the sink.
    """
    state.echo_guard.disabled = True
    # The first failure emits both projections; the guard prevents retries.
    state.relay_diagnostics.fallbacks.append(
        RelayFallback(
            stream=state.config.stream,
            error_category=error_category,
        ),
    )
    _emit_echo_event(
        EchoEvent(
            stream=state.config.stream,
            error_category=error_category,
        ),
    )
    _LOGGER.warning(
        "echo_disabled_stream_rejected_output",
        extra={
            "cuprum_operation": "echo_chunk",
            "cuprum_stream": str(state.config.stream),
            "cuprum_transition": "echo_disabled",
            "cuprum_error_category": error_category.value,
        },
    )
    return False


def _flush_echo_decoder(state: _DrainState) -> None:
    """Flush a text-only echo decoder at end of stream."""
    limiter = state.echo_limiter
    if limiter is not None:
        if limiter.has_pending_carriage_return:
            limiter.bound_line(b"\r")
            limiter.has_pending_carriage_return = False
        if limiter.has_line_bytes:
            _write_finished_echo_line(state, limiter, b"")
    if state.echo_decoder is not None or state.text_fallback is not None:
        _echo_write(state, b"", final=True)


__all__ = [
    "_echo_chunk",
    "_echo_decoder",
    "_flush_echo_decoder",
    "_incremental_decoder",
    "_write_chunk",
]
