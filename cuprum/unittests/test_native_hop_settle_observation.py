"""A successful native hop observes its post-close settle.

The Rust worker writes the hop's bytes, so the Python coordinator cannot report
a ``pipeline_transfer`` for a native hop: the transfer already happened, and
counting the settle as one would both understate it and double-count the
reader. The settle therefore runs as its own observed operation, and these
tests pin that the dispatcher actually drives it. They are the wiring half of
the contract whose outcome and release are pinned directly in
``test_native_pump_early_close_release.py``.
"""

from __future__ import annotations

import asyncio
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import _pipeline_stream_fds, _pipeline_streams
from cuprum._pipeline_dispatch_hooks import (
    _PumpStreamDispatchDependencies,
    make_pump_dispatch_plan,
)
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

__all__ = ["clear_backend_caches"]

pytestmark = pytest.mark.usefixtures("clear_backend_caches")


class _StallingAfterPrefix:
    """Reader that yields one chunk, then blocks: a still-writing producer."""

    def __init__(self, chunks: list[bytes]) -> None:
        """Queue ``chunks`` for successive reads."""
        self._chunks = list(chunks)

    async def read(self, size: int) -> bytes:
        """Return a queued chunk, then wait as a producer that keeps writing."""
        del size
        if self._chunks:
            return self._chunks.pop(0)
        await asyncio.Event().wait()
        return b""


class _FinishedReader:
    """Reader double whose only chunk is already delivered, then EOF."""

    def __init__(self, chunks: list[bytes]) -> None:
        """Queue ``chunks`` for successive reads."""
        self._chunks = chunks

    async def read(self, size: int) -> bytes:
        """Return the next queued chunk, then end of input."""
        del size
        return self._chunks.pop(0) if self._chunks else b""


def _settled_native_hop(
    monkeypatch: pytest.MonkeyPatch,
    reader: asyncio.StreamReader,
) -> tuple[bool, list[StreamOperationEvent]]:
    """Dispatch one native hop and return its result and observed events."""
    # The worker reports a downstream close, which is the only case that
    # warrants a post-close window: a clean transfer has nothing left to
    # settle and must not be reported as a close.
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


def test_a_prefix_close_settles_without_submitting_a_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close found while draining the buffered prefix never reaches Rust.

    Submitting a worker after the prefix has already seen the downstream close
    would leave it blocked on a read nothing can satisfy: the settle could not
    start until the worker settled, which is the hang this path exists to
    prevent. The hop must release the pair and settle from the coordinator.
    """
    backend, received = closing_rust_pump_backend()
    events: list[StreamOperationEvent] = []
    reader = typ.cast("asyncio.StreamReader", _StallingAfterPrefix([b"payload"]))

    async def closed_prefix(
        _reader: asyncio.StreamReader,
        _writer: asyncio.StreamWriter | None,
    ) -> bool:
        """Report that the buffered prefix found the downstream gone."""
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", closed_prefix)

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
        monkeypatch.setattr(
            _pipeline_streams,
            "_pause_reader_transport",
            lambda _reader: _pipeline_stream_fds._ReaderPause(resume=lambda: None),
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
    assert len(settles) == 1, (
        "a prefix close must still run exactly one bounded settle, got "
        f"{[event.outcome for event in settles]}"
    )
    assert not received, (
        "a prefix close must release the pair without submitting a native "
        f"worker, but the pump double received {received!r}"
    )
