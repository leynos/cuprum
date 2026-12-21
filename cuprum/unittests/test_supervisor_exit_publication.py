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


def test_read_exit_report_does_not_publish_command_or_cleanup_state(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """A channel read only returns the decoded report and observation time."""
    parent, _child = socket_pair
    record = _SupervisorRecord(
        pid=_COMMAND_PID,
        reader=typ.cast("_AsyncFrameReader", _SplitReader()),
        control=parent,
        delegate=typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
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
    assert record._exit_report is None, (
        "reading a report must not mark the exit as available for cleanup"
    )


def test_explicit_process_exit_publication_and_generic_adapter_share_one_read(
    socket_pair: tuple[socket.socket, socket.socket],
) -> None:
    """The named command and compatibility adapter publish one shared result."""
    parent, _child = socket_pair
    process = _SupervisedProcess(
        typ.cast("asyncio.subprocess.Process", _SettledDelegate()),
        parent,
        typ.cast("_AsyncFrameReader", _SplitReader()),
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
