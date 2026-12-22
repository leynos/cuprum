"""A successful native hop observes its post-close settle.

The Rust worker writes the hop's bytes, so the Python coordinator cannot report
a ``pipeline_transfer`` for a native hop: the transfer already happened, and
counting the settle as one would both understate it and double-count the
reader. The settle therefore runs as its own observed operation, and these
tests pin that the dispatcher actually drives it. They also pin that a real
buffered-prefix close releases its descriptor pair without submitting a worker
and still runs the bounded settlement. They are the wiring half of the contract
whose outcome and release are pinned directly in
``test_native_pump_early_close_release.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import (
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
from cuprum._testing import set_rust_availability_for_testing
from cuprum.pump_events import PumpEvent, RustPumpHandoffOutcome
from cuprum.pump_observation import observe_pump
from cuprum.stream_events import (
    StreamOperation,
    StreamOperationEvent,
    StreamOperationOutcome,
)
from cuprum.stream_observation import observe_stream_operation
from cuprum.unittests._pump_stream_dispatch_support import (
    _assert_fds_closed,
    _nonblocking_pipe_pair,
    _record_acquired_worker_fds,
    _run_with_inline_executor_returning,
    bypass_reader_drain,
    clear_backend_caches,
    closing_rust_pump_backend,
)
from cuprum.unittests._pump_stream_dispatch_transport_support import (
    _ClosedPrefixWriter,
    _FdTransport,
    _FinishedReader,
)

if typ.TYPE_CHECKING:
    from cuprum._pipeline_pump_entry import PipelinePumpBackend

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


def _force_rust_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Select the Rust dispatcher so the hop reaches the native hand-off."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    set_rust_availability_for_testing(is_available=True)


def _settled_native_hop(
    monkeypatch: pytest.MonkeyPatch,
    reader: asyncio.StreamReader,
) -> tuple[bool, list[StreamOperationEvent]]:
    """Dispatch one native hop and return its result and observed events."""
    # The worker reports a downstream close, which is the only case that
    # warrants a post-close window: a clean transfer has nothing left to
    # settle and must not be reported as a close.
    _force_rust_backend(monkeypatch)
    backend, _received = closing_rust_pump_backend(downstream_closed=True)
    bypass_reader_drain(monkeypatch)
    events: list[StreamOperationEvent] = []

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        writer = mock.MagicMock(spec=asyncio.StreamWriter)
        writer.wait_closed = mock.AsyncMock()
        dependencies = _PumpStreamDispatchDependencies(
            raw_fd_extractor=lambda stream: read_fd if stream is reader else write_fd,
        )

        async def dispatch() -> bool:
            """Run the dispatcher under an observing hook."""
            with observe_stream_operation(events.append):
                await _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend, dependencies=dependencies
                    ),
                )
            return True

        handled = asyncio.run(_run_with_inline_executor_returning(dispatch()))

        # The settle must not disturb the transport's own descriptor.
        os.fstat(read_fd)

    return typ.cast("bool", handled), events


def test_a_successful_native_hop_observes_its_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dispatcher measures the settle of a hop the worker carried."""
    reader = typ.cast(
        "asyncio.StreamReader",
        _FinishedReader([b"payload"]),
    )

    handled, events = _settled_native_hop(monkeypatch, reader)

    assert handled is True, "the dispatcher must complete the native hop"
    settles = [
        event
        for event in events
        if event.operation is StreamOperation.NATIVE_HOP_SETTLE
    ]
    assert len(settles) == 1, (
        "a successful native hop must emit exactly one settle completion, got "
        f"{[event.operation for event in events]}"
    )
    settle = settles[0]
    assert settle.outcome is StreamOperationOutcome.DOWNSTREAM_CLOSED, (
        "a reader already at end of input must settle as an ordinary close, got "
        f"{settle.outcome!r}"
    )
    assert settle.bytes_consumed == len(b"payload"), (
        "the settle must count the bytes its own window read, got "
        f"{settle.bytes_consumed}"
    )
    assert settle.read_operations == 2, (
        "the settle must count the chunk read and the EOF read, got "
        f"{settle.read_operations}"
    )


def test_a_native_hop_is_not_reported_as_a_python_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native hop emits no ``pipeline_transfer`` the worker did not perform."""
    reader = typ.cast(
        "asyncio.StreamReader",
        _FinishedReader([b"payload"]),
    )

    _, events = _settled_native_hop(monkeypatch, reader)

    transfers = [
        event
        for event in events
        if event.operation is StreamOperation.PIPELINE_TRANSFER
    ]
    assert not transfers, (
        "the native worker wrote the hop's bytes, so the coordinator must not "
        f"report a Python transfer, got {[event.operation for event in events]}"
    )


def test_a_clean_transfer_is_not_reported_as_a_downstream_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that reached EOF needs no settle and reports no close.

    The dispatcher must not run the post-close window for an ordinary
    transfer: draining an exhausted reader settles nothing, and reporting
    ``downstream_closed`` for it would be a false record an operator would
    read as a consumer that hung up.
    """
    _force_rust_backend(monkeypatch)
    backend, _received = closing_rust_pump_backend()
    bypass_reader_drain(monkeypatch)
    events: list[StreamOperationEvent] = []
    reader = typ.cast("asyncio.StreamReader", _FinishedReader([b"payload"]))

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        writer = mock.MagicMock(spec=asyncio.StreamWriter)
        writer.wait_closed = mock.AsyncMock()
        dependencies = _PumpStreamDispatchDependencies(
            raw_fd_extractor=lambda stream: read_fd if stream is reader else write_fd,
        )

        async def dispatch() -> None:
            """Run the dispatcher under an observing hook."""
            with observe_stream_operation(events.append):
                await _pipeline_streams._pump_stream_dispatch(
                    reader,
                    writer,
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend, dependencies=dependencies
                    ),
                )

        asyncio.run(_run_with_inline_executor_returning(dispatch()))

    settles = [
        event
        for event in events
        if event.operation is StreamOperation.NATIVE_HOP_SETTLE
    ]
    assert not settles, (
        "a clean transfer must not run the post-close window, got "
        f"{[event.outcome for event in settles]}"
    )


def _make_buffered_reader(
    read_fd: int,
) -> tuple[asyncio.StreamReader, _FdTransport]:
    """Build a reader with a buffered payload and a recording transport."""
    reader = asyncio.StreamReader()
    transport = _FdTransport(read_fd)
    reader.set_transport(typ.cast("asyncio.BaseTransport", transport))
    reader.feed_data(b"payload")
    reader.feed_eof()
    return reader, transport


@dc.dataclass(slots=True)
class _PrefixCloseCase:
    """Inputs and observations for one buffered-prefix close dispatch."""

    backend: PipelinePumpBackend
    writer: _ClosedPrefixWriter
    read_fd: int
    write_fd: int
    events: list[StreamOperationEvent] = dc.field(default_factory=list)
    pump_events: list[PumpEvent] = dc.field(default_factory=list)


async def _dispatch_buffered_prefix_close(
    case: _PrefixCloseCase,
) -> _FdTransport:
    """Dispatch one buffered-prefix hop and return its reader transport."""
    reader, transport = _make_buffered_reader(case.read_fd)
    dependencies = _PumpStreamDispatchDependencies(
        raw_fd_extractor=lambda stream: (
            case.read_fd if stream is reader else case.write_fd
        ),
    )
    with (
        observe_stream_operation(case.events.append),
        observe_pump(case.pump_events.append),
    ):
        await _pipeline_streams._pump_stream_dispatch(
            reader,
            typ.cast("asyncio.StreamWriter", case.writer),
            dispatch=make_pump_dispatch_plan(
                pipeline_backend=case.backend,
                dependencies=dependencies,
            ),
        )
    return transport


def _run_buffered_prefix_close(case: _PrefixCloseCase) -> _FdTransport:
    """Run the buffered-prefix close dispatch and return its reader transport."""
    result = asyncio.run(
        _run_with_inline_executor_returning(_dispatch_buffered_prefix_close(case))
    )
    return typ.cast("_FdTransport", result)


def _assert_acquired_pair_closed(acquired: list[int]) -> None:
    """Assert the acquired worker pair was closed before the test continues."""
    assert len(acquired) == 2, (
        "the hand-off must acquire both worker descriptors before the drain"
    )
    _assert_fds_closed(acquired)


def _assert_prefix_written(
    writer: _ClosedPrefixWriter,
    received: object,
) -> None:
    """Assert the buffered prefix was written and no worker was submitted."""
    assert not received, (
        "a prefix close must release the pair without submitting a native "
        f"worker, but the pump double received {received!r}"
    )
    assert writer.writes == [b"payload"], (
        "the real buffered drain must offer the buffered prefix downstream"
    )
    assert writer.drain_calls == 1, (
        f"the real drain must attempt one downstream drain, got {writer.drain_calls}"
    )
    assert writer.closed, "the failed hand-off must still close the writer transport"


def _assert_reader_balanced(transport: _FdTransport) -> None:
    """Assert the released reader was paused and resumed exactly once."""
    assert transport.pause_calls == 1, "the reader must be paused once"
    assert transport.resume_calls == 1, "the released reader must resume once"


def _assert_prefix_close_outcome(pump_events: list[PumpEvent]) -> None:
    """Assert the prefix-close hand-off outcome was recorded."""
    expected = PumpEvent(
        phase="handoff",
        outcome=RustPumpHandoffOutcome.PREFIX_DOWNSTREAM_CLOSED,
    )
    assert expected in pump_events, (
        f"expected the prefix-close hand-off outcome, got {pump_events!r}"
    )


def _assert_single_bounded_settle(events: list[StreamOperationEvent]) -> None:
    """Assert a prefix close ran exactly one bounded settlement at EOF."""
    settles = [
        event
        for event in events
        if event.operation is StreamOperation.NATIVE_HOP_SETTLE
    ]
    assert len(settles) == 1, (
        "a prefix close must still run exactly one bounded settle, got "
        f"{[event.outcome for event in settles]}"
    )
    assert settles[0].outcome is StreamOperationOutcome.DOWNSTREAM_CLOSED, (
        f"the drained reader must settle at EOF, got {settles[0].outcome!r}"
    )


@pytest.mark.parametrize(
    "error_type",
    [BrokenPipeError, ConnectionResetError],
    ids=["broken-pipe", "connection-reset"],
)
def test_a_real_buffered_prefix_close_releases_the_pair_and_settles(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[OSError],
) -> None:
    """The real drain's close verdict releases the pair without a worker."""
    _force_rust_backend(monkeypatch)
    backend, received = closing_rust_pump_backend()
    acquired = _record_acquired_worker_fds(monkeypatch)
    writer = _ClosedPrefixWriter(error_type)

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        case = _PrefixCloseCase(
            backend=backend,
            writer=writer,
            read_fd=read_fd,
            write_fd=write_fd,
        )
        transport = _run_buffered_prefix_close(case)
        _assert_acquired_pair_closed(acquired)

    _assert_prefix_written(case.writer, received)
    _assert_reader_balanced(transport)
    _assert_prefix_close_outcome(case.pump_events)
    _assert_single_bounded_settle(case.events)
