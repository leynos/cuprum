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

from cuprum.unittests._rust_splice_probe import (
    _DRAINING,
    _PIPELINE,
    _PROBE_TIMEOUT_S,
    _STUCK,
    _run_probe_child,
)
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
        writing to and hang here. The probe runs in a child process so a stuck
        pump is terminated and reaped rather than holding descriptors and
        threads in the test runner. The standalone `rust_pump_stream` keeps
        its established drain-to-EOF contract and is not the subject of this
        test.
        """
        # The fixture skips this test when the native extension is absent.
        del rust_streams
        threads_before = _test_runner_thread_ids()
        outcome = _run_probe_child(_PIPELINE, timeout_s=10.0)

        assert outcome.ready, (
            "the probe child must reach the pump boundary before timing out; "
            f"stdout={outcome.stdout!r}, stderr={outcome.stderr!r}"
        )
        assert not outcome.timed_out, (
            "the pipeline pump must return at a broken pipe without waiting "
            f"for the source to close; stderr={outcome.stderr!r}"
        )
        assert outcome.returncode == 0, (
            "the probe child must exit cleanly after reporting its result; "
            f"stdout={outcome.stdout!r}, stderr={outcome.stderr!r}"
        )
        assert outcome.reaped, "the probe child must be reaped before returning"
        assert outcome.payload is not None, (
            "the probe child must report its structured outcome; "
            f"stdout={outcome.stdout!r}, stderr={outcome.stderr!r}"
        )
        assert outcome.payload.get("status") == "ok", (
            "the probe child must complete the pipeline pump; "
            f"payload={outcome.payload!r}, stderr={outcome.stderr!r}"
        )
        assert outcome.payload["bytes_pumped"] == 0, (
            "a downstream that hung up before the first write accepts no "
            f"bytes, got {outcome.payload['bytes_pumped']}"
        )
        assert outcome.payload["downstream_closed"] is True, (
            "the pipeline pump must report that it stopped at the close"
        )
        assert outcome.payload["reader_was_open"] is True, (
            "the pipeline pump must return before the reader is released"
        )
        assert _test_runner_thread_ids() == threads_before, (
            "the probe must not leave worker threads in the test runner"
        )

    @staticmethod
    @pytest.mark.parametrize(
        "mode",
        [
            pytest.param(_DRAINING, id="draining-pump"),
            pytest.param(_STUCK, id="stuck-pump"),
        ],
    )
    def test_probe_timeout_reaps_child_and_leaves_no_worker_threads(
        rust_streams: ModuleType,
        mode: str,
    ) -> None:
        """Verify timeout cleanup reaps both a draining and a stuck pump."""
        del rust_streams
        threads_before = _test_runner_thread_ids()
        outcome = _run_probe_child(mode, timeout_s=_PROBE_TIMEOUT_S)

        assert outcome.ready, (
            "the probe child must reach the pump boundary before the timeout; "
            f"stdout={outcome.stdout!r}, stderr={outcome.stderr!r}"
        )
        assert outcome.timed_out, (
            f"the {mode} pump must remain blocked past the probe deadline; "
            f"stdout={outcome.stdout!r}, stderr={outcome.stderr!r}"
        )
        assert outcome.reaped, "the timeout path must terminate and reap the child"
        assert outcome.returncode is not None, (
            "the reaped child must carry the termination exit status"
        )
        assert outcome.returncode != 0, (
            "a timed-out probe child must not report a clean exit; "
            f"returncode={outcome.returncode}"
        )
        assert _test_runner_thread_ids() == threads_before, (
            "the timeout path must not leave worker threads in the test runner"
        )


def _test_runner_thread_ids() -> set[int]:
    """Return the identities of threads active in the test runner."""
    return {
        thread.ident for thread in threading.enumerate() if thread.ident is not None
    }
