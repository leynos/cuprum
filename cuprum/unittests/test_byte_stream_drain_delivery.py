"""Byte fidelity and capture-policy cases for the concurrent drain helper.

These real-child cases drive ``RunningBytesCommand.drain`` rather than a manual
reader: arbitrary (including malformed UTF-8) bytes must arrive in per-stream
order across splits, while bounded and spilled capture policies shorten or
move only the result, never the live delivery.
"""

from __future__ import annotations

import asyncio
import typing as typ
from pathlib import (
    Path,  # ruff: ignore[typing-only-standard-library-import] - pytest resolves fixture annotations at runtime
)

import pytest

from cuprum import EchoStream, RunOutputOptions, StreamClosure
from cuprum.capture_policy import BoundedCapture, FileBackedCapture
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk

_OUT_PAYLOAD = bytes((0xFF, 0xFE, 0x80, 0x00, 0xC3, 0x28, 0x0A, 0x7F))
_ERR_PAYLOAD = bytes((0x81, 0xFF, 0x80, 0xC0, 0xAF, 0xED, 0xA0, 0x80))


def _recorder(
    chunks: list[ByteChunk],
) -> cabc.Callable[[ByteChunk], cabc.Awaitable[None]]:
    """Build a consumer that records each chunk it receives."""

    async def record(chunk: ByteChunk) -> None:
        """Yield once, then append the chunk in delivery order."""
        await asyncio.sleep(0)
        chunks.append(chunk)

    return record


def test_drain_delivers_malformed_split_bytes_in_order() -> None:
    """Malformed bytes survive a small queue bound with per-stream sequences."""

    async def scenario() -> tuple[
        StreamClosure, StreamClosure, bytes, bytes, bytes, bytes
    ]:
        """Drain both malformed payloads through a bound of three bytes."""
        code = (
            "import sys\n"
            f"sys.stdout.buffer.write({_OUT_PAYLOAD!r})\n"
            "sys.stdout.buffer.flush()\n"
            f"sys.stderr.buffer.write({_ERR_PAYLOAD!r})\n"
            "sys.stderr.buffer.flush()\n"
        )
        out_chunks: list[ByteChunk] = []
        err_chunks: list[ByteChunk] = []
        async with await _PYTHON("-c", code).start_bytes(
            max_buffered_bytes=3
        ) as handle:
            closures = await asyncio.wait_for(
                handle.drain(
                    stdout=_recorder(out_chunks),
                    stderr=_recorder(err_chunks),
                ),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        assert len(out_chunks) > 1, "the bound must split stdout into chunks"
        assert all(len(chunk.data) <= 3 for chunk in out_chunks), (
            "no delivered chunk may exceed the bound"
        )
        assert all(chunk.stream is EchoStream.STDOUT for chunk in out_chunks), (
            "stdout chunks must carry the stdout stream"
        )
        assert all(chunk.stream is EchoStream.STDERR for chunk in err_chunks), (
            "stderr chunks must carry the stderr stream"
        )
        assert [chunk.sequence for chunk in out_chunks] == list(
            range(len(out_chunks))
        ), "stdout sequences must be contiguous and ordered"
        assert [chunk.sequence for chunk in err_chunks] == list(
            range(len(err_chunks))
        ), "stderr sequences must be contiguous and ordered"
        assert result.stdout == _OUT_PAYLOAD
        assert result.stderr == _ERR_PAYLOAD
        return (
            closures.stdout,
            closures.stderr,
            b"".join(chunk.data for chunk in out_chunks),
            b"".join(chunk.data for chunk in err_chunks),
            result.stdout or b"",
            result.stderr or b"",
        )

    out_closure, err_closure, out, err, captured_out, captured_err = asyncio.run(
        scenario()
    )
    assert out_closure is StreamClosure.EOF, f"stdout ended as {out_closure!r}"
    assert err_closure is StreamClosure.EOF, f"stderr ended as {err_closure!r}"
    assert out == _OUT_PAYLOAD, f"stdout consumer received {out!r}"
    assert err == _ERR_PAYLOAD, f"stderr consumer received {err!r}"
    assert captured_out == _OUT_PAYLOAD, "capture must preserve stdout exactly"
    assert captured_err == _ERR_PAYLOAD, "capture must preserve stderr exactly"


def test_drain_supports_a_bounded_capture_without_shortening_live_bytes() -> None:
    """A bounded capture reports truncation while the live drain sees everything."""

    async def scenario() -> None:
        """Drain the live stream and inspect its bounded capture record."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'abcdefghij')\n"
            "sys.stdout.buffer.flush()\n"
        )
        options = RunOutputOptions(
            capture_stdout=BoundedCapture(max_bytes=4),
            capture_stderr=False,
        )
        seen = bytearray()

        async def collect(chunk: ByteChunk) -> None:
            """Record the live bytes the bound does not shorten."""
            await asyncio.sleep(0)
            seen.extend(chunk.data)

        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            closures = await asyncio.wait_for(
                handle.drain(stdout=collect), _AWAIT_TIMEOUT_S
            )
            result = await handle.wait()
        assert closures.stdout is StreamClosure.EOF, (
            f"stdout ended as {closures.stdout!r}"
        )
        assert bytes(seen) == b"abcdefghij", f"live stdout was {bytes(seen)!r}"
        assert result.stdout == b"ghij", f"bounded capture kept {result.stdout!r}"
        record = result.captures[0]
        assert record.policy == "bounded", f"policy was {record.policy!r}"
        assert record.total_bytes == 10, f"total was {record.total_bytes}"
        assert record.dropped_bytes == 6, f"dropped was {record.dropped_bytes}"
        assert record.truncated is True, "a bounded capture must report truncation"
        assert record.storage == "memory", f"storage was {record.storage!r}"
        assert not record.storage_failed, (
            "an in-memory bounded capture must not report storage failure"
        )

    asyncio.run(scenario())


@pytest.mark.timeout(20)
def test_drain_supports_a_spilled_capture(tmp_path: Path) -> None:
    """A file-backed capture retains the payload beside the live drain."""

    async def scenario() -> None:
        """Drain with a spilled capture and verify the kept file's bytes."""
        payload = b"spill" * 200
        code = (
            "import sys\n"
            f"sys.stdout.buffer.write({payload!r})\n"
            "sys.stdout.buffer.flush()\n"
        )
        options = RunOutputOptions(
            capture_stdout=FileBackedCapture(
                spill_threshold_bytes=1,
                directory=tmp_path,
                keep_file=True,
            ),
            capture_stderr=False,
        )
        seen = bytearray()

        async def collect(chunk: ByteChunk) -> None:
            """Record the live bytes while capture spills its copy."""
            await asyncio.sleep(0)
            seen.extend(chunk.data)

        async with await _PYTHON("-c", code).start_bytes(output=options) as handle:
            closures = await asyncio.wait_for(
                handle.drain(stdout=collect), _AWAIT_TIMEOUT_S
            )
            result = await handle.wait()
        assert closures.stdout is StreamClosure.EOF, (
            f"stdout ended as {closures.stdout!r}"
        )
        assert bytes(seen) == payload, "live stdout must retain every byte"
        assert result.stdout == payload, "byte mode must read the spill back"
        record = result.captures[0]
        assert record.storage == "file", f"storage was {record.storage!r}"
        assert record.path is not None, "a spilled capture must name its file"
        assert not record.storage_failed, "a successful spill must not report failure"
        assert record.path.read_bytes() == payload, (
            "the kept spill file must hold the captured bytes"
        )

    asyncio.run(scenario())
