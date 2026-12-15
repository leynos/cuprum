"""Shared fixtures and helpers for pump-stream dispatch selection tests.

Split from the oversized ``test_pipeline_stream_backend_selection`` module so
the non-blocking pipe context manager, pause-free transport stubs, backend
cache-clearing fixture, and Rust/Python pump doubles have a single, focused
home shared by the selection and FD-blocking test modules.
"""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import contextlib
import os
import typing as typ
from unittest import mock

import pytest

from cuprum import (
    _pipeline_native_pump_runtime,
    _pipeline_stream_fds,
    _pipeline_streams,
)
from cuprum._pipeline_dispatch_hooks import set_pipeline_pump_available_for_testing
from cuprum._testing import (
    reset_pump_stream_dispatch_for_testing,
    set_rust_availability_for_testing,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_WRITER_TOGGLE_FAILURE = "writer toggle failed"


class PumpCallCounts(typ.TypedDict, total=False):
    """Count Rust and Python pump dispatches in test doubles.

    Attributes
    ----------
    rust_pump : int
        Number of times the Rust pump was dispatched.
    python_pump : int
        Number of times the Python pump fallback was dispatched.
    """

    rust_pump: int
    python_pump: int


class _ClosingRustPumpDescriptors(typ.TypedDict, total=False):
    """Descriptors recorded by the closing Rust-pump double.

    Attributes
    ----------
    writer_fd : int
        Writer descriptor passed to the Rust-pump double.
    """

    writer_fd: int


def _make_writer_toggle_failure(
    reader_fd: int,
    error_class: type[OSError] | type[ValueError],
) -> cabc.Callable[[int, object], None]:
    """Return a blocking-mode double that rejects the writer descriptor."""
    original_set_blocking = os.set_blocking
    reader_inode = os.fstat(reader_fd).st_ino

    def fail_writer_toggle(fd: int, is_blocking: object) -> None:
        """Change the reader mode then reject the writer mode change."""
        is_reader = os.fstat(fd).st_ino == reader_inode
        if is_reader and is_blocking is True:
            original_set_blocking(fd, bool(is_blocking))
            return
        if not is_reader and is_blocking is True:
            raise error_class(_WRITER_TOGGLE_FAILURE)
        original_set_blocking(fd, bool(is_blocking))

    return fail_writer_toggle


@contextlib.contextmanager
def _nonblocking_pipe_pair() -> cabc.Iterator[tuple[int, int, int, int]]:
    """Yield two pipes with active ends configured for non-blocking I/O."""
    with contextlib.ExitStack() as stack:
        # Register each descriptor as soon as it exists: a failure part-way
        # through setup — the second ``os.pipe`` or either ``set_blocking`` —
        # must still close everything already acquired.
        read_fd, read_write_fd = os.pipe()
        stack.callback(os.close, read_fd)
        stack.callback(os.close, read_write_fd)
        write_read_fd, write_fd = os.pipe()
        stack.callback(os.close, write_read_fd)
        stack.callback(os.close, write_fd)
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        yield read_fd, read_write_fd, write_read_fd, write_fd


class _TransportWithoutPause:
    """Transport shim exposing fileno() and pipe info for tests."""

    def __init__(self, fd: int) -> None:
        """Store the file descriptor backing this stub transport."""
        self._fd = fd

    def get_extra_info(self, name: str) -> object | None:
        """Return stub transport info for the requested key."""
        if name != "pipe":
            return None
        return self

    def fileno(self) -> int:
        """Return the file descriptor exposed by this stub transport."""
        return self._fd


class _ReaderWithoutPause:
    """Test reader object holding a transport without pause support."""

    def __init__(self, fd: int) -> None:
        """Attach a pause-free transport built from the given descriptor."""
        self.transport = _TransportWithoutPause(fd)

    async def read(self, size: int) -> bytes:
        """Report end of input, so a post-pump settle finishes at once."""
        del size
        return b""


class _SettledReader:
    """A reader that already reached end of input.

    After a native hop settles, the dispatcher runs the shared bounded window
    over the transport's reader. A hop that delivered its whole payload leaves
    that reader at end of input, so the window returns immediately and releases
    nothing. Tests that drive the hand-off seams directly use this to stand in
    for a reader the pump finished with, without a real pipe.
    """

    async def read(self, size: int) -> bytes:
        """Report end of input, whatever size the caller asks for."""
        del size
        return b""


SETTLED_READER: asyncio.StreamReader = typ.cast(
    "asyncio.StreamReader", _SettledReader()
)
"""The one stateless reader double for a hop that finished cleanly.

Typed as the seam's parameter so a test can pass it wherever a real reader is
expected; it implements only the ``read`` the bounded window calls.
"""


class _WriterWithoutPause:
    """Test writer object holding a transport without pause support."""

    def __init__(self, fd: int) -> None:
        """Attach a pause-free transport built from the given descriptor."""
        self.transport = _TransportWithoutPause(fd)


class _FdTransport:
    """Transport double exposing a descriptor and pause/resume hooks."""

    def __init__(self, fd: int) -> None:
        """Store the descriptor and start with no pause or resume calls."""
        self._fd = fd
        self.pause_calls = 0
        self.resume_calls = 0

    def get_extra_info(self, name: str) -> object | None:
        """Return this transport as the pipe info for descriptor extraction."""
        return self if name == "pipe" else None

    def fileno(self) -> int:
        """Return the descriptor this transport exposes."""
        return self._fd

    def is_closing(self) -> bool:
        """Report that the transport is still open."""
        return False

    def pause_reading(self) -> None:
        """Record a reader pause."""
        self.pause_calls += 1

    def resume_reading(self) -> None:
        """Record a reader resume."""
        self.resume_calls += 1


class _RecordingWriter:
    """Writer double that records writes, EOF, and close."""

    def __init__(self, fd: int) -> None:
        """Attach a transport exposing ``fd`` and start with no output."""
        self.transport = _FdTransport(fd)
        self.written = bytearray()
        self.eof = False
        self.closed = False

    def write(self, data: bytes) -> None:
        """Record bytes written downstream."""
        self.written.extend(data)

    async def drain(self) -> None:
        """Yield once, modelling backpressure without blocking."""
        await asyncio.sleep(0)

    def write_eof(self) -> None:
        """Record that downstream EOF was signalled."""
        self.eof = True

    def close(self) -> None:
        """Record that the writer was closed."""
        self.closed = True

    async def wait_closed(self) -> None:
        """Complete immediately; the double owns no transport to wait for."""


@pytest.fixture
def clear_backend_caches() -> cabc.Iterator[None]:
    """Clear and restore backend-selection caches and test hooks.

    Resets the Rust availability override, the pump-dispatch test hooks, and
    the ``_check_rust_available``/``get_stream_backend`` LRU caches before the
    test runs, then restores the prior state afterwards so backend selection
    for other tests is unaffected.

    Yields
    ------
    None
        Control passes to the test while the caches and hooks are cleared.
    """
    from cuprum import _backend

    def reset() -> None:
        """Reset availability, dispatch, and both backend caches."""
        set_rust_availability_for_testing(is_available=None)
        reset_pump_stream_dispatch_for_testing()
        _backend._check_rust_available.cache_clear()
        _backend.get_stream_backend.cache_clear()

    reset()
    # These tests patch the native submission rather than building a wheel
    # with the pipeline entry point, so the real capability probe would
    # decline before the seam each one means to exercise. The dispatch path
    # itself is what is under test here; the probe has its own coverage.
    set_pipeline_pump_available_for_testing(available=True)
    try:
        yield
    finally:
        set_pipeline_pump_available_for_testing(available=None)
        reset()


def _make_blocking_fd_spy(
    calls: PumpCallCounts,
    expected_reader_fd: int,
    expected_writer_fd: int,
) -> cabc.Callable[[int, int], int]:
    """Return a fake ``rust_pump_stream`` that asserts FDs are blocking."""

    def _spy(reader_fd: int, writer_fd: int) -> int:
        """Assert both descriptors are blocking, then record the call."""
        assert os.get_blocking(reader_fd), (
            "expected reader FD to be switched to blocking mode"
        )
        assert os.get_blocking(writer_fd), (
            "expected writer FD to be switched to blocking mode"
        )
        assert reader_fd != expected_reader_fd, (
            "expected Rust path to receive a duplicate, not the transport FD"
        )
        assert os.fstat(reader_fd).st_ino == os.fstat(expected_reader_fd).st_ino, (
            "expected the duplicate to refer to the same pipe as the reader FD"
        )
        # The native pump consumes its writer descriptor, so it must be handed
        # a duplicate rather than the descriptor asyncio's transport owns.
        assert writer_fd != expected_writer_fd, (
            "expected Rust path to receive a duplicate, not the transport FD"
        )
        assert os.fstat(writer_fd).st_ino == os.fstat(expected_writer_fd).st_ino, (
            "expected the duplicate to refer to the same pipe as the writer FD"
        )
        calls["rust_pump"] += 1
        # Model Rust's ownership: the duplicate is closed by the native pump.
        os.close(writer_fd)
        return 0

    return _spy


async def _fake_python_fallback(
    reader: asyncio.StreamReader | None,
    writer: asyncio.StreamWriter | None,
    calls: PumpCallCounts,
) -> None:
    """Stand in for the Python pump fallback and record that it ran."""
    del reader, writer
    await asyncio.sleep(0)
    calls["python_pump"] += 1


async def _run_with_inline_executor_returning(
    awaitable: cabc.Awaitable[object],
) -> object:
    """Run mocked native work inline and return the awaited result.

    Submitted callables run immediately on the loop rather than in a thread,
    so a test double never spawns an unrelated thread pool.

    Parameters
    ----------
    awaitable : cabc.Awaitable[object]
        The coroutine to run with the executor patched.

    Returns
    -------
    object
        Whatever the awaited coroutine produced.
    """

    class _InlineExecutor:
        """Submit native work synchronously while retaining Future semantics."""

        def submit(
            self,
            function: cabc.Callable[..., object],
            *args: object,
        ) -> cf.Future[object]:
            """Run a submitted callable and settle its concurrent future."""
            future: cf.Future[object] = cf.Future()
            try:
                future.set_result(function(*args))
            except BaseException as error:  # ruff: ignore[blind-except] - the double publishes every worker failure through its Future
                future.set_exception(error)
            return future

    with mock.patch.object(
        _pipeline_native_pump_runtime._DEFAULT_NATIVE_PUMP_RUNTIME,
        "executor",
        _InlineExecutor(),
    ):
        return await awaitable


async def _run_with_inline_executor(awaitable: cabc.Awaitable[object]) -> None:
    """Run mocked native work without creating an unrelated thread pool.

    Parameters
    ----------
    awaitable : cabc.Awaitable[object]
        The coroutine to run with the executor patched.
    """
    await _run_with_inline_executor_returning(awaitable)


def install_closing_rust_pump(
    monkeypatch: pytest.MonkeyPatch,
    *,
    downstream_closed: bool = False,
) -> _ClosingRustPumpDescriptors:
    """Patch the native pump to consume the writer FD, as Rust does.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to replace the native pump entry points.
    downstream_closed : bool
        What the double reports as its terminal outcome. The default is a
        clean transfer, which is what most hop tests model; a post-close
        scenario passes ``True`` so the dispatcher runs the bounded settle.

    Returns
    -------
    _ClosingRustPumpDescriptors
        Populated with ``writer_fd``, the descriptor the pump received.
    """
    received: _ClosingRustPumpDescriptors = {}

    def closing_rust_pump(
        reader_fd: int,
        writer_fd: int,
        *,
        buffer_size: int | None = None,
    ) -> tuple[int, bool]:
        """Record the writer descriptor and close it, mirroring ``OwnedFd``."""
        del reader_fd, buffer_size
        received["writer_fd"] = writer_fd
        os.close(writer_fd)
        return 0, downstream_closed

    import cuprum._streams_rs as streams_rs

    # The pipeline hop submits the pipeline entry point, so the double must
    # stand in for that one; a probe declining it would silently route these
    # tests through the Python pump.
    monkeypatch.setattr(streams_rs, "rust_pump_stream", closing_rust_pump)
    monkeypatch.setattr(streams_rs, "rust_pump_pipeline_stream", closing_rust_pump)
    monkeypatch.setattr(streams_rs, "has_pipeline_pump", lambda: True)
    return received


def bypass_reader_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the pause/drain step so a test can isolate FD ownership.

    Parameters
    ----------
    monkeypatch : pytest.MonkeyPatch
        Fixture used to replace the pause and drain helpers.
    """
    monkeypatch.setattr(
        _pipeline_streams,
        "_pause_reader_transport",
        lambda _reader: _pipeline_stream_fds._ReaderPause(),
    )

    async def _no_drain(
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        """Stand in for the drain step without consuming anything."""
        del reader, writer
        await asyncio.sleep(0)

    monkeypatch.setattr(_pipeline_streams, "_drain_reader_buffer", _no_drain)
