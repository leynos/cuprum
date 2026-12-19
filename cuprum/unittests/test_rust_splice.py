"""Unit tests for Linux splice() optimization in the Rust stream pump.

These tests verify that the splice code path works correctly on Linux and
that fallback to read/write works for unsupported file descriptor types.

Example
-------
pytest cuprum/unittests/test_rust_splice.py
"""

from __future__ import annotations

import contextlib
import os
import threading
import typing as typ

import pytest

from cuprum._pipeline_pump_entry import rust_pump_pipeline_stream
from cuprum.unittests._rust_stream_test_support import _safe_close
from tests.helpers.stream_pipes import (
    _pump_rust_stream_payload,
    _read_all,
)

if typ.TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType


pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="raw Windows handles cannot establish the synchronous native-I/O capability",
)


class _BrokenPipeRig:
    """Own the pipes and threads for one stop-on-close pump exercise."""

    _JOIN_TIMEOUT_S = 5.0
    _CHUNK_BYTES = 8192

    def __init__(self) -> None:
        """Open both pipe pairs and record test-owned descriptors."""
        self._src_read_fd, self._src_write_fd = os.pipe()
        self._dst_read_fd, self._dst_write_fd = os.pipe()
        self._test_fds = {self._src_read_fd, self._dst_read_fd}
        self._stop_writer = threading.Event()
        self._writer_thread: threading.Thread | None = None
        self._pump_thread: threading.Thread | None = None
        self._outcome: tuple[int, bool] | None = None
        self._pump_error: BaseException | None = None

    def __enter__(self) -> _BrokenPipeRig:
        """Start the producer and close the consumer's read end."""
        try:
            self._writer_thread = threading.Thread(target=self._flood)
            self._writer_thread.start()
            self._close_test_fd(self._dst_read_fd)
        except BaseException:
            for fd in (
                self._src_read_fd,
                self._src_write_fd,
                self._dst_read_fd,
                self._dst_write_fd,
            ):
                _safe_close(fd)
            raise
        return self

    def _flood(self) -> None:
        """Write until the reader is released, then close the write end."""
        chunk = b"x" * self._CHUNK_BYTES
        try:
            while not self._stop_writer.is_set():
                os.write(self._src_write_fd, chunk)
        except BrokenPipeError:
            pass
        finally:
            _safe_close(self._src_write_fd)

    def _close_test_fd(self, fd: int) -> None:
        """Close a test-owned descriptor at most once."""
        if fd in self._test_fds:
            self._test_fds.discard(fd)
            _safe_close(fd)

    @staticmethod
    def _join_within_timeout(thread: threading.Thread) -> bool:
        """Join *thread* and report whether it finished in time."""
        thread.join(timeout=_BrokenPipeRig._JOIN_TIMEOUT_S)
        return not thread.is_alive()

    def run_pump(self) -> tuple[int, bool]:
        """Run the pipeline pump to completion and release the producer."""
        self._start_pump_thread()
        return self._collect_pump_outcome()

    def _start_pump_thread(self) -> None:
        """Start the pump thread, releasing the rig if it cannot start."""
        self._pump_thread = threading.Thread(target=self._pump, daemon=True)
        try:
            self._pump_thread.start()
        except BaseException:
            self._abort_started_rig()
            raise

    def _abort_started_rig(self) -> None:
        """Release descriptors and join the producer after a failed start."""
        _safe_close(self._src_read_fd)
        _safe_close(self._dst_write_fd)
        self._stop_writer.set()
        if self._writer_thread is not None:
            self._writer_thread.join(self._JOIN_TIMEOUT_S)

    def _require_pump_thread(self) -> threading.Thread:
        """Return the started pump thread or explain its absence."""
        pump_thread = self._pump_thread
        if pump_thread is None:
            msg = "the pump thread was not started"
            raise RuntimeError(msg)
        return pump_thread

    def _require_writer_thread(self) -> threading.Thread:
        """Return the started producer thread or explain its absence."""
        writer_thread = self._writer_thread
        if writer_thread is None:
            msg = "the producer thread was not started"
            raise RuntimeError(msg)
        return writer_thread

    def _collect_pump_outcome(self) -> tuple[int, bool]:
        """Join both threads, release producer ownership, and return the result."""
        # Rust adopts the writer descriptor on every native entry path.
        self._test_fds.discard(self._dst_write_fd)
        assert self._join_within_timeout(self._require_pump_thread()), (
            "the pump must return at a broken pipe, not drain the reader"
        )
        self._close_test_fd(self._src_read_fd)
        assert self._join_within_timeout(self._require_writer_thread()), (
            "releasing the reader must release the producer"
        )
        if self._pump_error is not None:
            raise self._pump_error
        if self._outcome is None:
            msg = "the pump returned without a result"
            raise AssertionError(msg)
        return self._outcome

    def _pump(self) -> None:
        """Run the pipeline pump and record its result or failure."""
        try:
            self._outcome = rust_pump_pipeline_stream(
                self._src_read_fd,
                self._dst_write_fd,
                buffer_size=64 * 1024,
            )
        except BaseException as error:  # ruff: ignore[blind-except] - reported after joins
            self._pump_error = error

    def __exit__(self, *_exc: object) -> None:
        """Stop the producer, join both threads, and release test descriptors."""
        self._stop_writer.set()
        if self._pump_thread is not None:
            if self._pump_thread.is_alive():
                self._close_test_fd(self._src_read_fd)
            self._pump_thread.join(self._JOIN_TIMEOUT_S)
        self._close_test_fd(self._src_read_fd)
        if self._writer_thread is not None:
            self._writer_thread.join(self._JOIN_TIMEOUT_S)


class TestSpliceOptimization:
    """Tests for Linux splice() optimization and fallback behaviour."""

    @staticmethod
    def test_large_pipe_transfer(
        rust_streams: ModuleType,
    ) -> None:
        """Verify large pipe-to-pipe transfers complete correctly."""
        # 1 MB payload to exercise splice with multiple chunks
        payload = bytes(range(256)) * (1024 * 1024 // 256)

        output, transferred = _pump_rust_stream_payload(rust_streams, payload)

        assert output == payload, "expected large payload to round-trip"
        assert transferred == len(payload), "expected all bytes transferred"

    @staticmethod
    def test_file_to_pipe_fallback(
        rust_streams: ModuleType,
        tmp_path: Path,
    ) -> None:
        """Verify file-to-pipe transfers work using fallback."""
        payload = b"file-to-pipe-fallback-test-payload"
        test_file = tmp_path / "test_input.bin"
        test_file.write_bytes(payload)

        with contextlib.ExitStack() as stack:
            out_read, out_write = os.pipe()
            stack.callback(_safe_close, out_read)

            with test_file.open("rb") as f:
                transferred = rust_streams.rust_pump_stream(f.fileno(), out_write)
            _safe_close(out_write)
            output = _read_all(out_read)

        assert output == payload, "expected file content to transfer to pipe"
        assert transferred == len(payload), "expected all bytes transferred"

    @staticmethod
    def test_large_transfer_with_small_buffer(
        rust_streams: ModuleType,
    ) -> None:
        """Verify large transfers work with small buffer sizes."""
        # 256 KB payload with 4 KB buffer
        payload = bytes(range(256)) * 1024

        output, transferred = _pump_rust_stream_payload(
            rust_streams,
            payload,
            buffer_size=4096,
        )

        assert output == payload, "expected payload to round-trip with small buffer"
        assert transferred == len(payload), "expected all bytes transferred"

    @staticmethod
    def test_broken_pipe_stops_and_returns_promptly(
        rust_streams: ModuleType,
    ) -> None:
        """Verify BrokenPipe stops the pipeline pump without draining.

        The pipeline entry must not keep reading after the downstream hangs
        up: holding the upstream read end open is what keeps a producer alive,
        so the caller releases it instead. The regression is that the pump
        *returns*; a drain-to-EOF would keep it reading a source nobody is
        writing to and hang here. The standalone `rust_pump_stream` keeps its
        established drain-to-EOF contract and is not the subject of this test.
        """
        # The fixture skips this test when the native extension is absent.
        del rust_streams
        # Keeping the source open is what makes the pump's prompt return a real
        # tripwire for the stop-on-close contract rather than a finite-burst
        # check: a drain-to-EOF pump would block until the writer stops.
        with _BrokenPipeRig() as rig:
            bytes_pumped, downstream_closed = rig.run_pump()

        assert bytes_pumped == 0, (
            "a downstream that hung up before the first write accepts no "
            f"bytes, got {bytes_pumped}"
        )
        assert downstream_closed, (
            "the pipeline pump must report that it stopped at the close"
        )
