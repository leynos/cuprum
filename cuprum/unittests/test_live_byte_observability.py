"""Observability records for the live byte path's failure boundaries.

Two boundaries gained a structured record in this change: the stop that a
failed consumer asks for, and settlement that discards live bytes a reader did
not receive. Both records are bounded — an execution id, a stream, and either
an error class or a byte count — and neither carries a payload or a raw error
message. A writer-only stop keeps its existing record and must not produce the
consumer-stop one.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import logging
import typing as typ

from cuprum import StreamClosure
from cuprum._byte_stream import settlement as settlement_module
from cuprum._byte_stream.settlement import _stop_failed_child
from cuprum._byte_stream.wiring import build_byte_streams
from cuprum.unittests._adapter_test_support import capturing_logger
from cuprum.unittests._running_command_support import _handle, _StubProcess
from cuprum.unittests._stream_drain_support import captured

if typ.TYPE_CHECKING:
    import asyncio as asyncio_typing
    import collections.abc as cabc

    import pytest

    from cuprum._stream_drain_finish import _CapturedDrain
    from cuprum.sh import BytesCommandResult


def test_fail_live_retains_the_failed_stream_for_the_stop() -> None:
    """A live consumer failure records its stream and cause on the stop."""
    streams = build_byte_streams(8)
    cause = RuntimeError("drain failed")
    streams.fail_live(1, cause)
    assert streams.stop.consumer_failure == (1, cause), (
        "the stop must retain the first failed stream and its cause"
    )
    assert streams.stderr.closure is StreamClosure.FAILED, (
        "the failing reader must publish FAILED"
    )


class _RaisingHandler(logging.Handler):
    """A handler that fails, as a misconfigured observability sink would."""

    def emit(self, record: logging.LogRecord) -> None:
        """Fail instead of recording *record*."""
        message = "the sink is misconfigured"
        raise RuntimeError(message)


@contextlib.contextmanager
def _raising_handler(logger_name: str) -> cabc.Generator[None, None, None]:
    """Install a raising handler on *logger_name* for the block."""
    logger = logging.getLogger(logger_name)
    handler = _RaisingHandler()
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)


def test_finalize_settlement_records_discarded_bytes() -> None:
    """Settlement logs the bytes a reader did not receive."""
    streams = dc.replace(build_byte_streams(4), exec_id="exec-1")
    streams.begin_settlement()
    asyncio.run(streams.stdout_queue.put(b"abcdef"))
    with capturing_logger("cuprum.stream") as capture:
        streams.finalize_settlement()
    assert len(capture.records) == 1, (
        f"one truncated stream must produce one record, got {capture.records!r}"
    )
    fields = vars(capture.records[0])
    assert fields["cuprum_exec_id"] == "exec-1", (
        "the record must correlate with the run that discarded the bytes"
    )
    assert fields["cuprum_stream"] == "stdout", (
        "the record must name the stream that was truncated"
    )
    assert fields["cuprum_discarded_bytes"] == 2, (
        "the record must report the discarded byte count"
    )
    assert "abcdef" not in capture.records[0].getMessage(), (
        "payload bytes must not reach the log"
    )


def test_finalize_settlement_is_silent_without_discard() -> None:
    """A queue that lost nothing produces no truncation record."""
    streams = dc.replace(build_byte_streams(4), exec_id="exec-1")
    streams.begin_settlement()
    asyncio.run(streams.stdout_queue.put(b"abcd"))
    with capturing_logger("cuprum.stream") as capture:
        streams.finalize_settlement()
    assert capture.records == [], (
        f"a clean queue must not log truncation, got {capture.records!r}"
    )


def test_a_consumer_stop_records_the_stream_and_category(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop records which stream failed and the failure's class."""

    async def fake_terminate(
        _process: asyncio_typing.subprocess.Process,
        _grace: float,
        *,
        owns_group: bool,
        observation: object,
    ) -> None:
        """Complete the stop without signalling a real child."""

    async def stop() -> str:
        """Stop a child whose consumer failed, inside the handle's loop."""
        run = _handle(_StubProcess())._run
        streams = build_byte_streams(8)
        streams.stop.note_consumer_failure(0, RuntimeError("drain failed"))
        await _stop_failed_child(run, streams)
        return str(run.execution.observation.exec_id)

    monkeypatch.setattr(settlement_module, "_terminate_shielded", fake_terminate)
    with capturing_logger("cuprum.stream") as capture:
        exec_id = asyncio.run(stop())
    assert len(capture.records) == 1, (
        f"one consumer stop must produce one record, got {capture.records!r}"
    )
    fields = vars(capture.records[0])
    assert fields["cuprum_exec_id"] == exec_id, (
        "the record must correlate with the run whose child was stopped"
    )
    assert fields["cuprum_stream"] == "stdout", "the record must name the failed stream"
    assert fields["cuprum_error_type"] == "RuntimeError", (
        "only the failure's class may be recorded"
    )
    assert "drain failed" not in capture.records[0].getMessage(), (
        "the failure message must not reach the log"
    )


def test_a_writer_stop_does_not_produce_a_consumer_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop requested only by the writer keeps its existing record."""

    async def fake_terminate(
        _process: asyncio_typing.subprocess.Process,
        _grace: float,
        *,
        owns_group: bool,
        observation: object,
    ) -> None:
        """Complete the stop without signalling a real child."""

    async def stop() -> None:
        """Stop a child whose writer failed, inside the handle's loop."""
        run = _handle(_StubProcess())._run
        streams = build_byte_streams(8)
        streams.stop.request(RuntimeError("writer failed"))
        await _stop_failed_child(run, streams)

    monkeypatch.setattr(settlement_module, "_terminate_shielded", fake_terminate)
    with capturing_logger("cuprum.stream") as capture:
        asyncio.run(stop())
    assert capture.records == [], (
        f"a writer-only stop must not log a consumer failure, got {capture.records!r}"
    )


def test_a_raising_handler_does_not_stop_queue_finalization() -> None:
    """A truncation record that raises still finalizes the second queue."""
    streams = dc.replace(build_byte_streams(4), exec_id="exec-1")
    streams.begin_settlement()
    asyncio.run(streams.stdout_queue.put(b"abcdef"))
    asyncio.run(streams.stderr_queue.put(b"abcdef"))
    with _raising_handler("cuprum.stream"):
        streams.finalize_settlement()
    assert streams.stdout.closure is StreamClosure.TRUNCATED_BY_SETTLEMENT, (
        "the first queue must publish truncation despite the raising handler"
    )
    assert streams.stderr.closure is StreamClosure.TRUNCATED_BY_SETTLEMENT, (
        "the second queue must still be finalized after the first record raised"
    )


def test_a_raising_handler_does_not_skip_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consumer-stop record that raises cannot replace the stop's work."""
    terminated: list[str] = []

    async def fake_terminate(  # ruff: ignore[unused-async] - the stop helper under test awaits it.
        _process: asyncio_typing.subprocess.Process,
        _grace: float,
        *,
        owns_group: bool,
        observation: object,
    ) -> None:
        """Record that the stop ran."""
        terminated.append("stopped")

    async def stop() -> None:
        """Run a consumer stop under a raising stream handler."""
        run = _handle(_StubProcess())._run
        streams = build_byte_streams(8)
        streams.stop.note_consumer_failure(0, RuntimeError("drain failed"))
        with _raising_handler("cuprum.stream"):
            await _stop_failed_child(run, streams)

    monkeypatch.setattr(settlement_module, "_terminate_shielded", fake_terminate)
    asyncio.run(stop())
    assert terminated == ["stopped"], (
        f"the stop must run even when its record raises, got {terminated!r}"
    )


class _ByteStubProcess(_StubProcess):
    """A stub with the output transports the reconcile hook inspects."""

    stdout = None
    stderr = None


async def _byte_consumer() -> _CapturedDrain:
    """Return an empty byte capture as a completed byte drain does."""
    await asyncio.sleep(0)
    return captured(b"")


def test_a_raising_handler_does_not_stop_byte_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A truncation record that raises still settles to the command result."""

    async def scenario() -> BytesCommandResult:
        """Settle a byte run whose truncation record raises."""
        process = _ByteStubProcess()
        run = _handle(process)._run
        run = dc.replace(
            run,
            ownership=dc.replace(
                run.ownership,
                consumers=(
                    asyncio.ensure_future(_byte_consumer()),
                    asyncio.ensure_future(_byte_consumer()),
                ),
            ),
        )
        streams = dc.replace(build_byte_streams(4), exec_id="exec-1")
        streams.begin_settlement()
        await streams.stdout_queue.put(b"abcdef")
        process.exit_with(0)
        with _raising_handler("cuprum.stream"):
            return await settlement_module._settle_bytes_handle_run(run, streams)

    result = asyncio.run(scenario())
    assert result.exit_code == 0, (
        f"settlement must return the command result, got exit {result.exit_code}"
    )
    assert result.stdout == b"", (
        f"the settled capture must be preserved, got {result.stdout!r}"
    )
