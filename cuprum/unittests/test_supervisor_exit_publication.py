"""Contracts for reading and publishing a supervised command's exit report."""

from __future__ import annotations

import asyncio
import socket
import typing as typ

import pytest

from cuprum._supervisor_process import _SupervisedProcess
from cuprum._supervisor_protocol import _Exited, _ProtocolError
from cuprum._supervisor_record import _SupervisorRecord
from cuprum._supervisor_record_reader import _SupervisorRecordReader
from cuprum.unittests._supervisor_review_support import (
    _COMMAND_PID,
    _FinalReader,
    _SettledDelegate,
    _SplitReader,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum._supervisor_channel import _AsyncFrameReader


@pytest.fixture
def socket_pair() -> cabc.Iterator[tuple[socket.socket, socket.socket]]:
    """Provide two sockets that are closed after each report contract."""
    pair = socket.socketpair()
    try:
        yield pair
    finally:
        for endpoint in pair:
            endpoint.close()


def test_read_exit_report_does_not_publish_command_or_cleanup_state() -> None:
    """A channel read only returns the decoded report and observation time."""
    record = _SupervisorRecord(
        pid=_COMMAND_PID,
        reader=typ.cast("_AsyncFrameReader", _SplitReader()),
    )
    record.clock = lambda: 12.5

    report = asyncio.run(record.read_exit_report())

    assert report.read_at == pytest.approx(12.5), (
        f"the report must carry its observation time, got {report.read_at!r}"
    )
    assert isinstance(report.record, _Exited), (
        f"the report must carry an exit record, got {report.record!r}"
    )
    assert report.record.exit_code == 3, (
        f"the report must retain the decoded exit code, got {report.record!r}"
    )
    assert report.error is None, (
        f"a decoded exit record must carry no read error, got {report.error!r}"
    )
    assert record.returncode is None, (
        "reading a report must not publish the command's return code"
    )
    assert record.usage is None, "reading a report must not publish resource usage"
    assert record.final_error is None, (
        "reading a report must not publish a channel error on the record owner"
    )
    assert record.cleanup_task is None, (
        "reading a report must not start supervisor cleanup"
    )
    assert record.exit_report is None, (
        "reading a report must not mark the exit as available for cleanup"
    )


def test_explicit_process_exit_publication_and_generic_adapter_share_one_read(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The named command and compatibility adapter publish one shared result."""
    parent, _child = socket_pair
    reader = _SplitReader()
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", reader),
        _COMMAND_PID,
    )

    async def read_both_names() -> tuple[int, int]:
        """Read through both names after the first one publishes the report."""
        explicit = await process.read_and_publish_exit()
        compatible = await process.wait_for_exit()
        return explicit, compatible

    explicit, compatible = asyncio.run(read_both_names())

    assert explicit == 3, f"the named command must return the exit code, got {explicit}"
    assert compatible == explicit, (
        "the compatibility adapter must return the same published exit code"
    )
    assert process.returncode == explicit, (
        "the process handle must expose the published command exit code"
    )
    assert process.cleanup_task is None, (
        "publishing an exit report must leave cleanup settlement explicit"
    )
    assert reader.reads == 1, (
        f"both entry points must share one channel read, got {reader.reads!r}"
    )


def test_channel_reader_returns_decode_errors_without_record_state() -> None:
    """The reading unit reports decode failures for its owner to publish."""

    class _MalformedReader:
        """Return a malformed exit object from the supervisor channel."""

        async def next_message(self) -> dict[str, object]:
            """Provide a message rejected by the wire protocol decoder."""
            return {"type": "exited", "exit_code": "three"}

    reader = _SupervisorRecordReader(
        pid=_COMMAND_PID,
        reader=typ.cast("_AsyncFrameReader", _MalformedReader()),
    )

    result = asyncio.run(reader.read_next())

    assert result.record is None, (
        f"a malformed message must not produce a record, got {result.record!r}"
    )
    assert isinstance(result.error, _ProtocolError), (
        f"a malformed message must return its protocol error, got {result.error!r}"
    )


@pytest.mark.parametrize("malformed", ["exited", "final", "neither"])
def test_malformed_record_preserves_only_a_published_exit(
    socket_pair: tuple[socket.socket, socket.socket],
    malformed: str,
) -> None:
    """A bad terminal record cannot invent a status or erase a valid exit."""

    class _RecordReader(_SplitReader):
        """Keep valid wire fields except for the selected record's exit code."""

        async def next_message(self) -> dict[str, object]:
            """Damage the exit code while keeping the message type intact."""
            message = await super().next_message()
            if message["type"] == "final":
                message = await _FinalReader.next_message()
            if message["type"] == malformed:
                message["exit_code"] = "three"
            return message

    reader = _RecordReader()
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", reader),
        _COMMAND_PID,
    )
    if malformed == "exited":
        with pytest.raises(RuntimeError, match="did not record the exit status") as exc:
            asyncio.run(process.wait())
        assert isinstance(exc.value.__cause__, _ProtocolError), (
            f"expected the original decode failure, got {exc.value.__cause__!r}"
        )
        assert process.returncode is None, "a malformed exit must not invent a status"
        return

    result = asyncio.run(process.wait())
    assert result == 3, (
        f"the valid exit must survive final decode failure, got {result}"
    )
    assert reader.reads == 2, f"expected both records to be read, got {reader.reads}"
    assert process.cleanup_incomplete is (malformed == "final"), (
        f"only a malformed final leaves cleanup unproven, got {malformed=}"
    )
