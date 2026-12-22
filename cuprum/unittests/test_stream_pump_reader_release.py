"""Reader-release contract for the inter-stage pump's early-close path.

After a downstream close, the pump drains the upstream reader for a bounded
window. These tests pin what happens when that window expires: the reader's
transport is closed exactly once so a still-writing producer fails on a broken
pipe instead of blocking on a pipe nobody reads, while a drain that reaches EOF
or a transport that is already closing is left untouched.
"""

from __future__ import annotations

import asyncio
import logging
import typing as typ

import pytest

from cuprum._streams import _POST_CLOSE_DRAIN_TIMEOUT_S, _pump_stream
from cuprum._streams_pump import (
    _relay_chunks,
    _release_stream_reader_transport,
    _settle_downstream_close,
)
from cuprum.stream_events import StreamOperationOutcome
from cuprum.unittests._stream_pump_support import (
    _RecordingTransport,
    _StallingPumpReader,
    _StubPumpReader,
    _StubPumpWriter,
)

# The outer bound each exercise runs under. A release returns promptly; a pump
# that tried to drain the stalling reader to EOF would never return.
_EXERCISE_TIMEOUT_S = _POST_CLOSE_DRAIN_TIMEOUT_S * 8


def _stalling_reader(transport: _RecordingTransport) -> asyncio.StreamReader:
    """Return a stalling reader double carrying *transport*."""
    reader = _StallingPumpReader(b"first", transport=transport)
    return typ.cast("asyncio.StreamReader", reader)


def _closed_writer() -> asyncio.StreamWriter:
    """Return a writer double that reports downstream closure on first drain."""
    return typ.cast("asyncio.StreamWriter", _StubPumpWriter(fail_on_drain_call=1))


def test_post_close_drain_timeout_releases_upstream_reader() -> None:
    """A timed-out post-close drain closes the upstream reader exactly once."""

    async def exercise() -> tuple[StreamOperationOutcome, _RecordingTransport]:
        """Relay into a closed downstream and report the outcome and transport."""
        transport = _RecordingTransport()
        outcome = await _relay_chunks(_stalling_reader(transport), _closed_writer())
        return outcome, transport

    outcome, transport = asyncio.run(
        asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S)
    )

    assert outcome is StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT, (
        f"a timed-out drain must keep reporting its own outcome, got {outcome}"
    )
    assert transport.close_calls == 1, (
        "the upstream reader must be released exactly once, got "
        f"{transport.close_calls} close calls"
    )


def test_post_close_drain_to_eof_keeps_reader_open() -> None:
    """A bounded drain that reaches EOF leaves the reader to asyncio."""

    async def exercise() -> tuple[StreamOperationOutcome, _RecordingTransport]:
        """Relay a finite upstream through a writer that closes immediately."""
        transport = _RecordingTransport()
        reader = typ.cast(
            "asyncio.StreamReader",
            _StubPumpReader([b"a", b"b"], transport=transport),
        )
        outcome = await _relay_chunks(reader, _closed_writer())
        return outcome, transport

    outcome, transport = asyncio.run(
        asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S)
    )

    assert outcome is StreamOperationOutcome.DOWNSTREAM_CLOSED, (
        f"a completed drain must report downstream closure, got {outcome}"
    )
    assert transport.close_calls == 0, (
        "a reader drained to EOF must not be closed, got "
        f"{transport.close_calls} close calls"
    )


def test_release_skips_a_reader_transport_already_closing() -> None:
    """An already-closing transport is not closed again."""

    async def exercise() -> _RecordingTransport:
        """Relay from a reader whose transport is already closing."""
        transport = _RecordingTransport(is_closing=True)
        outcome = await _relay_chunks(_stalling_reader(transport), _closed_writer())
        assert outcome is StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT, (
            f"the drain must still time out, got {outcome}"
        )
        return transport

    transport = asyncio.run(asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S))

    assert transport.close_calls == 0, (
        "an already-closing transport must be left alone, got "
        f"{transport.close_calls} close calls"
    )


@pytest.mark.parametrize("error", [OSError("already closed"), RuntimeError("loop")])
def test_release_suppresses_transport_close_errors(
    error: OSError | RuntimeError,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing transport close is logged and cannot displace writer teardown."""
    transport = _RecordingTransport(error=error)
    writer = _StubPumpWriter(fail_on_drain_call=1)

    async def exercise() -> None:
        """Pump through a failing reader transport and a closed writer."""
        await _pump_stream(
            _stalling_reader(transport),
            typ.cast("asyncio.StreamWriter", writer),
        )

    with caplog.at_level(logging.WARNING, logger="cuprum._streams_pump"):
        asyncio.run(asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S))

    assert transport.close_calls == 1, (
        f"the release must still attempt the close once, got {transport.close_calls}"
    )
    assert writer.closed is True, "a suppressed reader error must not skip writer close"
    assert writer.wait_closed_calls == 1, "writer closure must still be awaited once"
    suppressed = [
        record
        for record in caplog.records
        if "stream_reader_release_suppressed" in record.message
    ]
    assert len(suppressed) == 1, (
        "a failed reader close must emit one WARNING record, got "
        f"{[record.message for record in suppressed]}"
    )
    record = suppressed[0]
    assert record.levelno == logging.WARNING, (
        f"a failed release must be visible at WARNING, got level {record.levelno}"
    )
    fields = vars(record)
    assert fields["cuprum_reason"] == "close_failed", (
        "the failed release must name its fixed failure reason"
    )
    assert fields["cuprum_timeout_s"] == _POST_CLOSE_DRAIN_TIMEOUT_S, (
        "the failed release must carry the bounded window length"
    )
    assert isinstance(fields["cuprum_discarded_bytes"], int), (
        "the failed release must report the discarded byte count, got "
        f"{fields['cuprum_discarded_bytes']!r}"
    )
    assert fields["cuprum_error_type"] == type(error).__name__, (
        "the failed release must name the exception type"
    )


def test_release_tolerates_a_reader_without_transport() -> None:
    """A reader double with no transport completes without error."""

    async def exercise() -> StreamOperationOutcome:
        """Relay a stalling reader that exposes no transport at all."""
        reader = typ.cast("asyncio.StreamReader", _StallingPumpReader(b"first"))
        return await _relay_chunks(reader, _closed_writer())

    outcome = asyncio.run(asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S))

    assert outcome is StreamOperationOutcome.POST_CLOSE_DRAIN_TIMEOUT, (
        f"a transport-less reader must still report the timeout, got {outcome}"
    )


def test_release_reports_a_forced_close_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A forced reader close is diagnosable without raising the log level."""

    async def exercise() -> _RecordingTransport:
        """Relay through a stalling reader with the window's outcome discarded."""
        transport = _RecordingTransport()
        await _relay_chunks(_stalling_reader(transport), _closed_writer())
        return transport

    with caplog.at_level(logging.WARNING, logger="cuprum._streams_pump"):
        transport = asyncio.run(
            asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S)
        )

    assert transport.close_calls == 1, (
        f"the forced close must still happen once, got {transport.close_calls}"
    )
    released = [
        record
        for record in caplog.records
        if "stream_reader_released" in record.message
    ]
    assert len(released) == 1, (
        "a forced close must emit exactly one WARNING record, got "
        f"{[record.message for record in released]}"
    )
    fields = vars(released[0])
    assert fields["cuprum_operation"] == "close", (
        "the release record must name the operation it forced"
    )
    assert fields["cuprum_timeout_s"] == _POST_CLOSE_DRAIN_TIMEOUT_S, (
        "the release record must name the window that expired"
    )
    assert isinstance(fields["cuprum_discarded_bytes"], int), (
        "the release record must report the bytes the window discarded, got "
        f"{fields['cuprum_discarded_bytes']!r}"
    )


def test_release_reports_a_skipped_close_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An open transport that cannot be closed is reported, not lost."""
    reader = typ.cast("asyncio.StreamReader", _StallingPumpReader(b"first"))

    with caplog.at_level(logging.WARNING, logger="cuprum._streams_pump"):
        _release_stream_reader_transport(reader, discarded_bytes=3)

    skipped = [
        record
        for record in caplog.records
        if "stream_reader_release_skipped" in record.message
    ]
    assert len(skipped) == 1, (
        "a release with no transport must be reported at WARNING, got "
        f"{[record.message for record in skipped]}"
    )
    assert vars(skipped[0])["cuprum_reason"] == "no_transport", (
        "the skipped release must name why it could not close the reader"
    )


class _SignallingStallReader:
    """Reader that emits one chunk, then signals once its next read stalls."""

    def __init__(self, transport: _RecordingTransport) -> None:
        """Attach *transport* and prepare the stall signal."""
        self.transport = transport
        self.stalled = asyncio.Event()
        self.read_calls = 0

    async def read(self, _: int) -> bytes:
        """Return one chunk, then announce the stall before waiting forever."""
        self.read_calls += 1
        if self.read_calls == 1:
            return b"prefix"
        self.stalled.set()
        await asyncio.sleep(3600)
        return b"more"


def test_cancelled_post_close_drain_releases_upstream_reader() -> None:
    """Cancellation during the bounded drain still releases the reader."""

    async def exercise() -> _RecordingTransport:
        """Cancel a stalled settle and report the transport it released."""
        transport = _RecordingTransport()
        reader = _SignallingStallReader(transport)
        task = asyncio.create_task(
            _settle_downstream_close(
                typ.cast("asyncio.StreamReader", reader),
                read_size=64,
            )
        )
        try:
            await asyncio.wait_for(reader.stalled.wait(), timeout=_EXERCISE_TIMEOUT_S)
        finally:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return transport

    transport = asyncio.run(asyncio.wait_for(exercise(), timeout=_EXERCISE_TIMEOUT_S))

    assert transport.close_calls == 1, (
        "cancellation must release the upstream reader exactly once, got "
        f"{transport.close_calls} close calls"
    )
