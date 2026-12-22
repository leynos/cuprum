"""The shared post-close window releases a stalled upstream reader.

Both pumps settle an early downstream close through
``_streams_pump._settle_downstream_close``: one bounded window decides the
outcome, and an expired window closes the reader transport so a still-writing
producer meets a broken pipe. These cases drive the helper directly with the
stream-pump doubles, so the outcome and the release are pinned without a
subprocess and without depending on wall-clock timing.

The public-pipeline regression that exercises the Rust backend lives in
``test_native_pump_early_close_release_extension.py``, beside the other
extension-gated modules, because it skips without the compiled wheel.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

from cuprum._streams_pump import (
    _POST_CLOSE_DRAIN_TIMEOUT_S,
    _settle_downstream_close,
    _settle_native_hop,
)
from cuprum.stream_events import (
    StreamOperation,
    StreamOperationEvent,
    StreamOperationOutcome,
)
from cuprum.stream_observation import observe_stream_operation
from cuprum.unittests._stream_pump_support import (
    _RecordingTransport,
    _StallingPumpReader,
    _StubPumpReader,
)

if typ.TYPE_CHECKING:
    import pytest

# The settle window is bounded, so a generous multiple keeps a slow host from
# failing on scheduling delay while still proving the drain did not run to the
# producer's end of input.
_SETTLE_DEADLINE_S = _POST_CLOSE_DRAIN_TIMEOUT_S * 8


def _settle(
    reader: _StallingPumpReader | _StubPumpReader,
) -> StreamOperationOutcome:
    """Run the shared window against ``reader`` under a watchdog."""

    async def run() -> StreamOperationOutcome:
        """Await the shared window over the cast reader."""
        # The doubles implement `read`; the cast presents them at the seam's
        # parameter type, as every other stream-double test in the suite does.
        return await _settle_downstream_close(
            typ.cast("asyncio.StreamReader", reader),
            read_size=64,
        )

    return asyncio.run(asyncio.wait_for(run(), timeout=_SETTLE_DEADLINE_S))


def test_a_stalled_reader_is_released_when_the_window_expires() -> None:
    """A reader stopped short of EOF closes its transport and reports timeout."""
    transport = _RecordingTransport()
    reader = _StallingPumpReader(b"prefix", transport=transport)

    outcome = _settle(reader)

    assert outcome is StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT, (
        f"a reader that never reaches end of input must time out, got {outcome!r}"
    )
    assert transport.close_calls == 1, (
        "the expired window must close the reader transport exactly once, got "
        f"{transport.close_calls}"
    )


def test_a_finished_reader_is_not_released() -> None:
    """A reader already at EOF completes the window without a close."""
    transport = _RecordingTransport()
    reader = _StubPumpReader([], transport=transport)

    outcome = _settle(reader)

    assert outcome is StreamOperationOutcome.DOWNSTREAM_CLOSED, (
        f"a reader at end of input must finish the window, got {outcome!r}"
    )
    assert transport.close_calls == 0, (
        f"a finished reader must not be closed, got {transport.close_calls} close calls"
    )


def test_the_native_hop_reports_one_settle_operation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The native hop's settle is measured as its own completed operation."""
    events: list[StreamOperationEvent] = []
    transport = _RecordingTransport()
    reader = _StallingPumpReader(b"prefix", transport=transport)

    async def run() -> StreamOperationOutcome:
        """Settle a stalled reader under an observing hook."""
        with observe_stream_operation(events.append):
            return await _settle_native_hop(
                typ.cast("asyncio.StreamReader", reader),
                read_size=64,
            )

    with caplog.at_level(logging.WARNING, logger="cuprum._streams_pump"):
        outcome = asyncio.run(asyncio.wait_for(run(), timeout=_SETTLE_DEADLINE_S))

    assert outcome is StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT, (
        f"the observed settle must keep its outcome, got {outcome!r}"
    )
    assert len(events) == 1, (
        f"one native hop must emit exactly one completion, emitted {len(events)}"
    )
    event = events[0]
    assert event.operation is StreamOperation.NATIVE_HOP_SETTLE, (
        "a native hop's settle must not be reported as a Python pipeline transfer, "
        f"got {event.operation!r}"
    )
    assert event.outcome is StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT, (
        f"the completion must carry the timeout outcome, got {event.outcome!r}"
    )
    assert transport.close_calls == 1, (
        "the observed settle must still release the reader once, got "
        f"{transport.close_calls} close calls"
    )
    released = [
        record
        for record in caplog.records
        if "stream_reader_released" in record.message
    ]
    assert released, "a forced close must be reported at WARNING, not only DEBUG"
    assert vars(released[-1])["cuprum_timeout_s"] == _POST_CLOSE_DRAIN_TIMEOUT_S, (
        "the release record must name the window that expired"
    )
