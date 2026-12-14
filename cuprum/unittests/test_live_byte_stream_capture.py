"""Capture policies, echo, descriptors, and backend parity for live bytes."""

from __future__ import annotations

import asyncio
import io
from pathlib import (
    Path,  # ruff: ignore[typing-only-standard-library-import] - pytest resolves fixture annotations at runtime
)

import pytest

from cuprum import (
    ExecutionContext,
    RunOutputOptions,
)
from cuprum.capture_policy import (
    BoundedCapture,
    FileBackedCapture,
    HeadBoundedCapture,
)
from cuprum.unittests._live_byte_stream_support import (
    _FD_DIRECTORY,
    _PYTHON,
    _open_fd_count,
    _read_all,
)


@pytest.mark.timeout(20)
def test_bounded_capture_coexists_with_live_delivery() -> None:
    """A bounded capture shortens the result without shortening the live bytes."""

    async def scenario() -> None:
        """Deliver a payload live while its capture keeps only the tail."""
        code = "import sys; sys.stdout.buffer.write(b'x' * 4096)"
        options = RunOutputOptions(capture_stdout=BoundedCapture(max_bytes=1024))
        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            received = await _read_all(handle.stdout)
            result = await handle.wait()
        assert received == b"x" * 4096, (
            f"the live reader must be lossless; got {len(received)} bytes"
        )
        captured = result.stdout
        assert captured is not None, "a bounded stdout capture must report bytes"
        assert captured == b"x" * 1024, (
            f"the bounded capture must keep the tail; got {len(captured)} bytes"
        )
        record = result.captures[0]
        assert record.total_bytes == 4096, (
            f"the record must count every byte; got {record.total_bytes}"
        )
        assert record.dropped_bytes == 3072, (
            f"the record must report the discarded bytes; got {record.dropped_bytes}"
        )
        assert record.truncated is True, "a bounded capture must report truncation"

    asyncio.run(scenario())


@pytest.mark.parametrize("stream_backend", ["python", "rust"], indirect=True)
@pytest.mark.timeout(20)
def test_head_bounded_capture_coexists_with_live_delivery(
    stream_backend: str,
) -> None:
    """A head-bounded capture shortens the result without shortening the live bytes.

    The bound governs the capture tap only, so the live reader still receives
    every byte under either stream backend; the result keeps the *front* of what
    the child wrote. Asserting both ends here is what tells this policy from the
    tail policy at the live boundary: a run that swapped the two would satisfy
    the live-reader half and fail the captured half.
    """
    # The head and tail are disjoint byte values, so an accumulator that kept
    # the wrong end could not pass the captured-half assertion by coincidence:
    # with a repeated pattern the first and last 1024 bytes would be identical.
    payload = "H" * 1024 + "T" * 3072  # 4096 bytes

    async def scenario() -> None:
        """Deliver a payload live while its capture keeps only the head."""
        code = f"import sys; sys.stdout.buffer.write({payload.encode()!r})"
        options = RunOutputOptions(capture_stdout=HeadBoundedCapture(max_bytes=1024))
        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            received = await _read_all(handle.stdout)
            result = await handle.wait()
        assert received == payload.encode(), (
            f"the live reader must be lossless; got {len(received)} bytes"
        )
        captured = result.stdout
        assert captured is not None, "a head-bounded stdout capture must report bytes"
        assert captured == payload.encode()[:1024], (
            f"the head-bounded capture must keep the front; got {len(captured)} bytes"
        )
        record = result.captures[0]
        assert record.policy == "head_bounded", (
            f"the record must report the head policy; got {record.policy!r}"
        )
        assert record.total_bytes == 4096, (
            f"the record must count every byte; got {record.total_bytes}"
        )
        assert record.dropped_bytes == 3072, (
            f"the record must report the discarded bytes; got {record.dropped_bytes}"
        )
        assert record.truncated is True, "a head-bounded capture must report truncation"

    assert stream_backend in {"python", "rust"}, (
        f"the backend fixture named an unexpected stream backend: {stream_backend!r}"
    )
    asyncio.run(scenario())


@pytest.mark.timeout(20)
def test_file_backed_capture_coexists_with_live_delivery(tmp_path: Path) -> None:
    """A spilled capture retains the whole payload beside the live bytes."""

    async def scenario() -> None:
        """Deliver a payload live while its capture spills to a file."""
        code = "import sys; sys.stdout.buffer.write(b'y' * 4096)"
        options = RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=1,
                directory=tmp_path,
                keep_file=True,
            ),
        )
        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            received = await _read_all(handle.stdout)
            result = await handle.wait()
        assert received == b"y" * 4096, (
            f"the live reader must be lossless; got {len(received)} bytes"
        )
        captured = result.stdout
        assert captured is not None, "a spilled capture must report bytes"
        assert captured == b"y" * 4096, (
            f"a spilled capture must still return the bytes; got {len(captured)}"
        )
        record = result.captures[0]
        assert record.storage == "file", f"the capture storage was {record.storage!r}"
        assert record.path is not None, "a spilled capture must name its file"
        spilled = await asyncio.to_thread(record.path.read_bytes)
        assert spilled == b"y" * 4096, (
            "the reported file must hold the stream the reader saw"
        )

    asyncio.run(scenario())


@pytest.mark.timeout(20)
def test_echo_coexists_with_live_delivery() -> None:
    """Echo writes the decoded stream while the reader receives its bytes."""

    async def scenario() -> None:
        """Deliver both streams live and echo them to the context's sinks."""
        stdout_sink = io.StringIO()
        stderr_sink = io.StringIO()
        code = "import sys; sys.stdout.write('out'); sys.stderr.write('err')"
        context = ExecutionContext(
            stdout_sink=stdout_sink,
            stderr_sink=stderr_sink,
        )
        handle = await _PYTHON("-c", code).start_bytes(
            output=RunOutputOptions(echo=True),
            context=context,
        )
        async with handle:
            received_out = await _read_all(handle.stdout)
            received_err = await _read_all(handle.stderr)
            result = await handle.wait()
        assert received_out == b"out", f"live stdout was {received_out!r}"
        assert received_err == b"err", f"live stderr was {received_err!r}"
        assert result.stdout == b"out", f"captured stdout was {result.stdout!r}"
        assert result.stderr == b"err", f"captured stderr was {result.stderr!r}"
        assert stdout_sink.getvalue() == "out", (
            f"the stdout echo wrote {stdout_sink.getvalue()!r}"
        )
        assert stderr_sink.getvalue() == "err", (
            f"the stderr echo wrote {stderr_sink.getvalue()!r}"
        )

    asyncio.run(scenario())


@pytest.mark.skipif(
    not _FD_DIRECTORY.is_dir(),
    reason="counting open descriptors requires procfs",
)
@pytest.mark.timeout(20)
def test_a_live_run_releases_its_descriptors() -> None:
    """A completed exchange leaves no descriptor behind."""

    async def scenario() -> None:
        """Run one exchange to settlement."""
        code = "import sys; sys.stdout.buffer.write(b'live')"
        async with await _PYTHON("-c", code).start_bytes() as handle:
            received = await _read_all(handle.stdout)
            result = await handle.wait()
        assert received == b"live", f"live bytes were {received!r}"
        assert result.ok, f"the child ended as {result.exit_code}"

    before = _open_fd_count()
    asyncio.run(scenario())
    after = _open_fd_count()
    assert after == before, f"descriptor count changed from {before} to {after}"


@pytest.mark.parametrize("stream_backend", ["python", "rust"], indirect=True)
@pytest.mark.timeout(20)
def test_live_fidelity_is_independent_of_the_stream_backend(
    stream_backend: str,
) -> None:
    """The live byte path delivers the same bytes under either backend."""

    async def scenario() -> bytes:
        """Run a short exchange and return its live bytes."""
        code = "import sys; sys.stdout.buffer.write(b'backend')"
        async with await _PYTHON("-c", code).start_bytes() as handle:
            received = await _read_all(handle.stdout)
            result = await handle.wait()
        assert result.stdout == received, "capture must equal the live bytes"
        assert handle.stdout.at_eof, "the stream must reach EOF"
        return received

    assert asyncio.run(scenario()) == b"backend", (
        f"the {stream_backend} backend changed the live bytes"
    )
