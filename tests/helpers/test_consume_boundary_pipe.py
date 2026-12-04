"""Differential pipe tests for arbitrary native read boundaries.

The file-backed oracle can only request a fixed read size, so its CPython
schedule is an expected schedule rather than an observed read trace. These
tests write one chunk at a time to a pipe and wait for the native consumer to
drain it before writing the next. The test requests those boundaries and
compares the resulting output; it does not record the native read lengths or
assert the native read trace. A split read would only make the comparison
finer, so the parity assertion remains valid.
"""

from __future__ import annotations

import os
import random
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed interpreter and script argv.
import sys
import time

import pytest

from cuprum import _rust_backend
from tests.helpers.consume_boundary_incremental import (
    _INCREMENTAL_NAMED_CASES,
    incremental_decode_chunks,
)

if sys.platform != "win32":
    import fcntl
    import struct
    import termios

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="pipe read-boundary control is POSIX-only",
)

_DRAIN_TIMEOUT_SECONDS = 5.0
_JOIN_TIMEOUT_SECONDS = 10.0

# The consumer runs in its own process so a stalled decoder can be terminated
# and reaped without closing a descriptor another thread may still be reading.
_CHILD_SCRIPT = """
import sys

from cuprum import _streams_rs

text = _streams_rs.rust_consume_stream(
    int(sys.argv[1]),
    buffer_size=int(sys.argv[2]),
)
sys.stdout.buffer.write(text.encode("utf-8"))
"""


@pytest.fixture(autouse=True)
def _require_native_extension() -> None:
    """Skip the module unless the Rust extension is installed."""
    if not _rust_backend.is_available():
        pytest.skip("Rust extension is not installed")


def _fionread(fd: int) -> int:
    """Return how many unread bytes the pipe currently holds."""
    request = struct.pack("i", 0)
    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, request))[0]


def _wait_for_drain(fd: int) -> None:
    """Wait until the consumer has removed the last written chunk from the pipe."""
    deadline = time.monotonic() + _DRAIN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _fionread(fd) == 0:
            return
        time.sleep(0.001)
    pytest.fail("native consumer did not drain the pipe")


def _write_all(fd: int, chunk: bytes) -> None:
    """Write one chunk, coping with a partial pipe write."""
    view = memoryview(chunk)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            pytest.fail("pipe write made no progress")
        view = view[written:]


def _write_chunks(
    write_fd: int,
    read_fd: int,
    payload: bytes,
    boundaries: list[int],
) -> None:
    """Write one chunk, wait for the native read, then write the next."""
    start = 0
    for boundary in [*boundaries, len(payload)]:
        stop = min(max(boundary, start), len(payload))
        if stop > start:
            _write_all(write_fd, payload[start:stop])
            _wait_for_drain(read_fd)
            start = stop


def _consume_via_pipe(payload: bytes, boundaries: list[int]) -> str:
    """Offer each chunk separately, then return the native consumer's text."""
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed interpreter and script argv.
            [
                sys.executable,
                "-c",
                _CHILD_SCRIPT,
                str(read_fd),
                str(max(len(payload), 1)),
            ],
            pass_fds=(read_fd,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise

    try:
        with process:
            try:
                _write_chunks(write_fd, read_fd, payload, boundaries)
            except BaseException:
                process.kill()
                process.communicate()
                raise
            finally:
                os.close(write_fd)
            try:
                stdout, stderr = process.communicate(timeout=_JOIN_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                pytest.fail("native consumer did not finish")
    finally:
        os.close(read_fd)

    if process.returncode != 0:
        pytest.fail(
            f"native consumer failed: {stderr.decode('utf-8', errors='replace')}"
        )
    return stdout.decode("utf-8")


@pytest.mark.parametrize(("label", "payload"), _INCREMENTAL_NAMED_CASES)
def test_native_pipe_matches_cpython_incremental_for_named_witnesses(
    label: str,
    payload: bytes,
) -> None:
    """Named replacement witnesses must agree on independently chosen boundaries."""
    boundaries = [1, 2, 3, max(1, len(payload) - 1), len(payload)]
    expected = incremental_decode_chunks(payload, boundaries)
    actual = _consume_via_pipe(payload, boundaries)
    assert actual == expected, f"{label}: pipe chunking diverged"


def test_native_pipe_matches_cpython_incremental_for_seeded_boundaries() -> None:
    """A generated payload and boundary sequence must agree on both decoders."""
    # Deterministic test data; cryptographic randomness is irrelevant here.
    rng = random.Random(0x758)  # ruff: ignore[suspicious-non-cryptographic-random-usage]
    payload = bytes(rng.randrange(0, 256) for _ in range(64))
    boundaries = sorted(rng.randrange(0, len(payload) + 1) for _ in range(8))
    expected = incremental_decode_chunks(payload, boundaries)
    actual = _consume_via_pipe(payload, boundaries)
    assert actual == expected, (
        f"pipe chunking diverged for {payload!r} at {boundaries!r}"
    )
