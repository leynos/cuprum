"""Bounded presentation diagnostics retain categories and saturating counts."""

from __future__ import annotations

import dataclasses as dc
import io

import pytest

from cuprum._bounded_delivery import _DeliveryWorker
from cuprum._delivery_counters import _DELIVERY_COUNTER_MAX, _saturating_add
from cuprum._delivery_lifecycle import _record_delivery_event
from cuprum._echo_truncation import _EchoLineLimiter
from cuprum._stream_config import _StreamConfig
from cuprum._stream_drain_loop import _build_drain_state
from cuprum._stream_drain_state import _RelayDiagnostics
from cuprum._stream_echo import _echo_chunk, _flush_echo_decoder
from cuprum.echo_events import (
    EchoErrorCategory,
    EchoEvent,
    EchoStream,
    RelayFallback,
)
from cuprum.echo_observation import observe_echo


def _fallback(
    stream: EchoStream,
    category: EchoErrorCategory,
) -> RelayFallback:
    """Build the categorical result projected by bounded delivery."""
    return RelayFallback(stream=stream, error_category=category)


def test_bounded_losses_coalesce_by_stream_and_category() -> None:
    """Repeated bounded losses retain one result record per category key."""
    diagnostics = _RelayDiagnostics()
    diagnostics.record(
        _fallback(EchoStream.STDOUT, EchoErrorCategory.DROPPED),
        dropped_bytes=4,
    )
    diagnostics.record(
        _fallback(EchoStream.STDOUT, EchoErrorCategory.DROPPED),
        dropped_bytes=7,
    )
    diagnostics.record(
        _fallback(EchoStream.STDERR, EchoErrorCategory.DROPPED),
        dropped_bytes=3,
    )
    diagnostics.record(
        _fallback(EchoStream.STDOUT, EchoErrorCategory.DELIVERY_ERROR),
    )
    diagnostics.settle()

    assert diagnostics.snapshot() == (
        _fallback(EchoStream.STDOUT, EchoErrorCategory.DROPPED),
        _fallback(EchoStream.STDERR, EchoErrorCategory.DROPPED),
        _fallback(EchoStream.STDOUT, EchoErrorCategory.DELIVERY_ERROR),
    ), "bounded diagnostics should retain only one fallback per stream/category"
    key = (EchoStream.STDOUT, EchoErrorCategory.DROPPED)
    assert diagnostics._coalesced_counts[key] == 2, (
        "repeated dropped chunks should increment the retained occurrence count"
    )
    assert diagnostics._coalesced_dropped_bytes[key] == 11, (
        "dropped source-byte counts should be accumulated per diagnostic key"
    )


def test_delivery_events_remain_per_drop_and_payload_free() -> None:
    """Coalescing results does not coalesce categorical observer events."""
    diagnostics = _RelayDiagnostics()
    events: list[EchoEvent] = []
    with observe_echo(events.append):
        for size in (5, 9):
            _record_delivery_event(
                EchoStream.STDOUT,
                EchoErrorCategory.DROPPED,
                dropped_bytes=size,
                diagnostics=diagnostics,
            )
    diagnostics.settle()

    expected_event = EchoEvent(
        stream=EchoStream.STDOUT,
        error_category=EchoErrorCategory.DROPPED,
    )
    assert diagnostics.snapshot() == (
        _fallback(EchoStream.STDOUT, EchoErrorCategory.DROPPED),
    ), "repeated queue drops should retain one categorical result record"
    key = (EchoStream.STDOUT, EchoErrorCategory.DROPPED)
    assert diagnostics._coalesced_dropped_bytes[key] == 14, (
        "internal diagnostics should retain the total rejected source bytes"
    )
    assert events == [
        dc.replace(expected_event, dropped_bytes=5),
        dc.replace(expected_event, dropped_bytes=9),
    ], "each dropped chunk should still emit its own categorical event"
    assert {field.name for field in dc.fields(EchoEvent)} == {
        "stream",
        "error_category",
        "dropped_bytes",
    }, "observer events should not grow a payload-bearing field"


def test_delivery_lifecycle_coalesces_records_but_emits_each_event() -> None:
    """Deferred diagnostics share bounded result keys while preserving events."""
    diagnostics = _RelayDiagnostics()
    events: list[EchoEvent] = []

    with observe_echo(events.append):
        _record_delivery_event(
            EchoStream.STDERR,
            EchoErrorCategory.UNDELIVERED,
            dropped_bytes=2,
            diagnostics=diagnostics,
        )
        _record_delivery_event(
            EchoStream.STDERR,
            EchoErrorCategory.UNDELIVERED,
            dropped_bytes=3,
            diagnostics=diagnostics,
        )
    diagnostics.settle()

    assert diagnostics.snapshot() == (
        _fallback(EchoStream.STDERR, EchoErrorCategory.UNDELIVERED),
    ), "deferred worker loss should coalesce in the run result"
    assert [event.dropped_bytes for event in events] == [2, 3], (
        "deferred events should preserve each loss amount"
    )


@pytest.mark.parametrize(
    ("current", "increment", "expected"),
    [
        (0, 0, 0),
        (4, 7, 11),
        (_DELIVERY_COUNTER_MAX - 1, 1, _DELIVERY_COUNTER_MAX),
        (_DELIVERY_COUNTER_MAX, 1, _DELIVERY_COUNTER_MAX),
        (_DELIVERY_COUNTER_MAX, _DELIVERY_COUNTER_MAX, _DELIVERY_COUNTER_MAX),
    ],
)
def test_delivery_counter_saturates_without_wrapping(
    current: int,
    increment: int,
    expected: int,
) -> None:
    """Internal byte and occurrence totals saturate at an unsigned 64-bit cap."""
    assert _saturating_add(current, increment) == expected, (
        "delivery counters should add below the cap and saturate at the cap"
    )


@pytest.mark.parametrize("values", [(-1, 0), (0, -1)])
def test_delivery_counter_rejects_negative_state(values: tuple[int, int]) -> None:
    """Invalid negative accounting state fails instead of obscuring loss."""
    with pytest.raises(ValueError, match="non-negative"):
        _saturating_add(*values)


def test_coalesced_delivery_counters_saturate_independently() -> None:
    """Occurrence and dropped-byte counters each stop at the fixed ceiling."""
    diagnostics = _RelayDiagnostics()
    key = (EchoStream.STDOUT, EchoErrorCategory.DROPPED)
    diagnostics._coalesced_counts[key] = _DELIVERY_COUNTER_MAX
    diagnostics._coalesced_dropped_bytes[key] = _DELIVERY_COUNTER_MAX - 1

    diagnostics.record(
        _fallback(*key),
        dropped_bytes=9,
    )

    assert diagnostics._coalesced_counts[key] == _DELIVERY_COUNTER_MAX, (
        "occurrence count should saturate without integer wrap"
    )
    assert diagnostics._coalesced_dropped_bytes[key] == _DELIVERY_COUNTER_MAX, (
        "dropped-byte count should saturate without integer wrap"
    )


def test_unterminated_line_saturates_through_a_discarded_ending() -> None:
    """An oversized line and discarded CRLF cannot overflow either count."""
    limiter = _EchoLineLimiter(1)
    limiter.bound_line(b"x")
    limiter._source_line_bytes = _DELIVERY_COUNTER_MAX - 1
    limiter.bound_line(b"more")
    assert limiter._source_line_bytes == _DELIVERY_COUNTER_MAX, (
        "an unterminated line must retain only a fixed-size source count"
    )
    line = limiter.finish_line(
        ending=b"\r\n", encoding="utf-8", errors="replace", is_text_sink=True
    )
    assert line.source_bytes == _DELIVERY_COUNTER_MAX, "the ending must not wrap"
    assert line.dropped_bytes == _DELIVERY_COUNTER_MAX, "loss must also saturate"
    assert not limiter.has_line_bytes, "the next line must start empty"


def test_incomplete_shift_sequence_cannot_grow_across_reads() -> None:
    """Stop only presentation when UTF-7 retains more than one read."""
    sink = io.StringIO()
    worker = _DeliveryWorker({EchoStream.STDOUT: sink}, 4)
    try:
        config = _StreamConfig(
            capture=None,
            echo_output=True,
            sink=sink,
            encoding="utf-7",
            errors="strict",
            read_size=4,
            delivery=worker,
        )
        state = _build_drain_state(config, on_chunk=None, relay_diagnostics=None)
        _echo_chunk(state, b"+AAA")
        assert not state.echo_guard.disabled, "one complete read may stay pending"
        _echo_chunk(state, b"AAAA")
        assert state.echo_guard.disabled, "the second incomplete read exceeds the bound"
        assert state.echo_decoder is not None, "a text sink needs a decoder"
        assert not state.echo_decoder.getstate()[0], "release the oversized sequence"
        _echo_chunk(state, b"-later")
        _flush_echo_decoder(state)
        assert state.relay_diagnostics.fallbacks == [
            _fallback(EchoStream.STDOUT, EchoErrorCategory.DROPPED)
        ], "report the disabled mirror once"
    finally:
        worker.close()
    assert not sink.getvalue(), "never restart decoding in the middle of a sequence"
