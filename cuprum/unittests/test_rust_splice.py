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
    _pipe_pair,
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
        # Use _pipe_pair for resource management. The context manager creates:
        # - src_read_fd, src_write_fd: source pipe (writer thread -> pipeline pump)
        # - dst_read_fd, dst_write_fd: destination pipe (pipeline pump -> consumer)
        with _pipe_pair() as (src_read_fd, src_write_fd, dst_read_fd, dst_write_fd):
            stop_writer = threading.Event()

            # The writer never closes the source on its own. A former
            # drain-to-EOF pipeline pump would therefore block here forever:
            # the reader has no EOF until the writer exits. Keeping the source
            # open is what makes the pump's return below a real tripwire for
            # the stop-on-close contract rather than a finite-burst check.
            def writer() -> None:
                """Flood the source until the caller stops it or releases the reader."""
                with contextlib.ExitStack() as stack:
                    stack.callback(_safe_close, src_write_fd)
                    chunk = b"x" * 8192
                    try:
                        while not stop_writer.is_set():
                            os.write(src_write_fd, chunk)
                    except BrokenPipeError:
                        # The pump stopped and its caller released the reader,
                        # exactly as the contract requires.
                        return

            writer_thread = threading.Thread(target=writer)
            writer_thread.start()

            # Close the consumer's read end to trigger BrokenPipe on the writer.
            # _pipe_pair will attempt to close this again at exit, but _safe_close
            # handles double-close gracefully.
            _safe_close(dst_read_fd)

            # The pipeline pump must return promptly with a close verdict.
            # Bound the call so a drain that keeps reading fails instead of
            # hanging.
            outcome: dict[str, tuple[int, bool]] = {}

            def pump() -> None:
                """Run the pipeline pump, recording its result for the assertion."""
                outcome["result"] = rust_pump_pipeline_stream(
                    src_read_fd,
                    dst_write_fd,
                    buffer_size=64 * 1024,
                )

            pump_thread = threading.Thread(target=pump, daemon=True)
            try:
                pump_thread.start()
                pump_thread.join(timeout=5.0)
                assert not pump_thread.is_alive(), (
                    "the pump must return at a broken pipe, not drain the reader"
                )

                # Release the reader so the writer thread cannot outlive the
                # test blocked on a full pipe; the closes happen at _pipe_pair
                # exit.
                _safe_close(src_read_fd)
                writer_thread.join(timeout=5.0)
                assert not writer_thread.is_alive(), (
                    "releasing the reader must release the producer"
                )
            finally:
                # A regressed drain leaves the pump reading src_read_fd. Stop
                # the producer so it closes its write end, let the pump reach
                # end of input, and join both threads before _pipe_pair releases
                # any descriptor still in use.
                stop_writer.set()
                writer_thread.join(timeout=5.0)
                pump_thread.join(timeout=5.0)
                # A pump that neither returns nor drains can only be unblocked
                # by releasing the reader; do so only after both joins above
                # were given their chance to finish cleanly.
                _safe_close(src_read_fd)
                writer_thread.join(timeout=5.0)
                pump_thread.join(timeout=5.0)

            bytes_pumped, downstream_closed = outcome["result"]
            assert bytes_pumped == 0, (
                "a downstream that hung up before the first write accepts no "
                f"bytes, got {bytes_pumped}"
            )
            assert downstream_closed, (
                "the pipeline pump must report that it stopped at the close"
            )
