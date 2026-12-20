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
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import (
    _pipeline_stream_native_cleanup,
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
    _nonblocking_pipe_pair,
    _run_with_inline_executor_returning,
    bypass_reader_drain,
    clear_backend_caches,
    closing_rust_pump_backend,
)
from cuprum.unittests._pump_stream_dispatch_transport_support import _FdTransport

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


def _force_rust_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Select the Rust dispatcher so the hop reaches the native hand-off."""
    monkeypatch.setenv("CUPRUM_STREAM_BACKEND", "rust")
    set_rust_availability_for_testing(is_available=True)


class _FinishedReader:
    """Reader double whose only chunk is already delivered, then EOF."""

    def __init__(self, chunks: list[bytes]) -> None:
        """Queue ``chunks`` for successive reads."""
        self._chunks = chunks

    async def read(self, size: int) -> bytes:
        """Return the next queued chunk, then end of input."""
        del size
        return self._chunks.pop(0) if self._chunks else b""


class _ClosedPrefixWriter:
    """Writer whose drain reports an already-closed downstream."""

    def __init__(self, error_type: type[OSError]) -> None:
        """Record the exception a closed downstream raises on drain."""
        self.error_type = error_type
        self.writes: list[bytes] = []
        self.drain_calls = 0
        self.eof = False
        self.closed = False

    def write(self, data: bytes) -> None:
        """Record the buffered prefix offered downstream."""
        self.writes.append(bytes(data))

    async def drain(self) -> None:
        """Raise the configured broken-downstream error."""
        self.drain_calls += 1
        raise self.error_type

    def write_eof(self) -> None:
        """Record that downstream EOF was signalled."""
        self.eof = True

    def close(self) -> None:
        """Record that the writer transport was closed."""
        self.closed = True

    async def wait_closed(self) -> None:
        """Complete immediately; the double owns no transport to wait for."""
        await asyncio.sleep(0)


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


@pytest.mark.parametrize(
    "error_type",
    [BrokenPipeError, ConnectionResetError],
    ids=["broken-pipe", "connection-reset"],
)
def test_a_real_buffered_prefix_close_releases_the_pair_and_settles(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[OSError],
) -> None:
    """The real drain's broken-pipe verdict releases the pair without a worker.

    Submitting a worker after the buffered prefix has already seen the
    downstream close would leave it blocked on a read nothing can satisfy: the
    settle could not start until the worker settled, which is the hang this
    path exists to prevent. The real ``_drain_reader_buffer`` must translate
    ``BrokenPipeError`` and ``ConnectionResetError`` into that verdict, close
    the acquired worker pair, skip submission, and let the dispatcher settle.
    """
    _force_rust_backend(monkeypatch)
    backend, received = closing_rust_pump_backend()
    original_open = _pipeline_stream_native_cleanup._open_native_pump_worker_fds
    acquired: list[int] = []

    def record_open(**kwargs: int) -> object:
        """Record the worker pair acquired before the real buffered drain."""
        worker_fds = original_open(**kwargs)
        if worker_fds is not None:
            acquired.extend([worker_fds.reader_fd, worker_fds.writer_fd])
        return worker_fds

    monkeypatch.setattr(
        _pipeline_stream_native_cleanup,
        "_open_native_pump_worker_fds",
        record_open,
    )
    writer = _ClosedPrefixWriter(error_type)
    events: list[StreamOperationEvent] = []
    pump_events: list[PumpEvent] = []

    with _nonblocking_pipe_pair() as (
        read_fd,
        read_write_fd,
        write_read_fd,
        write_fd,
    ):
        del read_write_fd, write_read_fd
        reader_transport_holder: list[_FdTransport] = []

        async def dispatch() -> None:
            """Run the dispatcher under stream and pump observers."""
            reader = asyncio.StreamReader()
            reader_transport = _FdTransport(read_fd)
            reader_transport_holder.append(reader_transport)
            reader.set_transport(typ.cast("asyncio.BaseTransport", reader_transport))
            reader.feed_data(b"payload")
            reader.feed_eof()
            dependencies = _PumpStreamDispatchDependencies(
                raw_fd_extractor=lambda stream: (
                    read_fd if stream is reader else write_fd
                ),
            )
            with (
                observe_stream_operation(events.append),
                observe_pump(pump_events.append),
            ):
                await _pipeline_streams._pump_stream_dispatch(
                    reader,
                    typ.cast("asyncio.StreamWriter", writer),
                    dispatch=make_pump_dispatch_plan(
                        pipeline_backend=backend, dependencies=dependencies
                    ),
                )

        asyncio.run(_run_with_inline_executor_returning(dispatch()))
        reader_transport = reader_transport_holder[0]

        assert len(acquired) == 2, (
            "the hand-off must acquire both worker descriptors before the drain"
        )
        for fd in acquired:
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)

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
    assert reader_transport.pause_calls == 1, "the reader must be paused once"
    assert reader_transport.resume_calls == 1, "the released reader must resume once"
    assert (
        PumpEvent(
            phase="handoff",
            outcome=RustPumpHandoffOutcome.PREFIX_DOWNSTREAM_CLOSED,
        )
        in pump_events
    ), f"expected the prefix-close hand-off outcome, got {pump_events!r}"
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
