"""Delivery and closure contracts for the concurrent live-byte drain.

These tests drive the public ``RunningBytesCommand.drain`` against a real child,
because the behaviour under test is the interaction between two readers and the
child's own progress. They assert bytes, closures, and ownership, never read
sizes or timing. The refusal, failure, and cancellation contracts live beside
them in ``test_byte_stream_drain_failures.py``.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum import StdinStream, StreamClosure, StreamClosures
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    PAYLOAD as _PAYLOAD,
)
from cuprum.unittests._byte_stream_drain_support import (
    SMALL_BOUND as _SMALL_BOUND,
)
from cuprum.unittests._byte_stream_drain_support import (
    STDERR_FIRST as _STDERR_FIRST,
)
from cuprum.unittests._byte_stream_drain_support import (
    STDOUT_FIRST as _STDOUT_FIRST,
)
from cuprum.unittests._byte_stream_drain_support import collect as _collect
from cuprum.unittests._byte_stream_drain_support import start as _start
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk


@pytest.mark.parametrize("consumers", ["both", "stdout", "stderr", "neither"])
def test_drain_supports_each_consumer_combination(consumers: str) -> None:
    """Each of the four call shapes drains both streams to a clean end."""
    out = bytearray()
    err = bytearray()

    async def scenario() -> StreamClosures:
        """Drain the stderr-first child under the requested consumers."""
        async with await _start(_STDERR_FIRST) as handle:
            closures = await asyncio.wait_for(
                handle.drain(
                    stdout=(_collect(out) if consumers in {"stdout", "both"} else None),
                    stderr=(_collect(err) if consumers in {"stderr", "both"} else None),
                ),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        return closures

    closures = asyncio.run(scenario())
    assert closures.stdout is StreamClosure.EOF, (
        f"stdout must reach a clean end, got {closures.stdout!r}"
    )
    assert closures.stderr is StreamClosure.EOF, (
        f"stderr must reach a clean end, got {closures.stderr!r}"
    )
    assert closures.both_ended_cleanly(), "both streams must report a clean end"
    if consumers in {"stdout", "both"}:
        assert bytes(out) == b"done", f"stdout consumer received {bytes(out)!r}"
    else:
        assert not out, "an omitted stdout consumer must receive nothing"
    if consumers in {"stderr", "both"}:
        assert len(err) == _PAYLOAD, f"stderr consumer received {len(err)} bytes"
        assert set(err) == {ord("e")}, "stderr bytes must be untouched"
    else:
        assert not err, "an omitted stderr consumer must receive nothing"


def _matches_payload(actual: bytes, expected: bytes | int) -> bool:
    """Compare exact bytes, or only the length for a large repeated payload."""
    if isinstance(expected, bytes):
        return actual == expected
    return len(actual) == expected


@pytest.mark.parametrize(
    ("code", "expected_out", "expected_err"),
    [
        pytest.param(_STDERR_FIRST, b"done", _PAYLOAD, id="stderr-first"),
        pytest.param(_STDOUT_FIRST, _PAYLOAD, b"done", id="stdout-first"),
    ],
)
def test_drain_completes_where_a_sequential_reader_would_block(
    code: str,
    expected_out: bytes | int,
    expected_err: bytes | int,
) -> None:
    """A child that fills either stream first completes under ``drain``.

    This is the downstream hang reported against beta3 in miniature. Reading a
    stream to its end before the other cannot complete a child that filled the
    unread stream first, so the assertion is that the concurrently-drained run
    ends within the await bound.
    """

    async def scenario() -> tuple[StreamClosures, bytes, bytes, bool]:
        """Drain both streams from the child that fills one stream first."""
        out = bytearray()
        err = bytearray()
        async with await _start(code) as handle:
            closures = await asyncio.wait_for(
                handle.drain(stdout=_collect(out), stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        return closures, bytes(out), bytes(err), result.ok

    closures, out, err, ok = asyncio.run(scenario())
    assert closures.both_ended_cleanly(), (
        f"both streams must end cleanly, got {closures!r}"
    )
    assert ok, "the child must exit successfully"
    assert _matches_payload(out, expected_out), (
        f"stdout payload was {len(out)} bytes, expected {expected_out!r}"
    )
    assert _matches_payload(err, expected_err), (
        f"stderr payload was {len(err)} bytes, expected {expected_err!r}"
    )


def test_drain_does_not_settle_the_run() -> None:
    """A drain leaves the child running and the result unset.

    The child writes one byte to stdout and then blocks on stdin, so its
    streams do not end on their own. The stdout consumer releases stdin from
    inside the drain, which is the only way this child can finish; the stderr
    consumer only records. A drain that returned with both streams at ``EOF``
    and ``result`` still ``None`` therefore proves the helper did not settle,
    rather than merely winning a race with a child about to exit.
    """

    async def scenario() -> tuple[bytes, bool]:
        """Drain a stdin-gated child, releasing it from the callback."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'go')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stdin.buffer.read()\n"
            "sys.stderr.buffer.write(b'late')\n"
            "sys.stderr.buffer.flush()\n"
        )
        released = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Hold the child's stdin open until a consumer releases it."""
            await released.wait()
            for _ in ():
                yield b""

        async def release_then_record(chunk: ByteChunk) -> None:
            """Release the child once its only stdout byte has arrived."""
            await asyncio.sleep(0)
            released.set()
            seen_stdout.append(chunk.data)

        seen_stdout: list[bytes] = []
        err = bytearray()
        handle = await _PYTHON("-c", code).start_bytes(
            stdin=StdinStream(produce()),
            max_buffered_bytes=_SMALL_BOUND,
        )
        try:
            closures = await asyncio.wait_for(
                handle.drain(stdout=release_then_record, stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            unsettled = handle.result is None
            assert closures.both_ended_cleanly(), (
                f"both streams must end cleanly, got {closures!r}"
            )
            assert handle.pid is not None, "the child must still be owned"
            result = await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        finally:
            released.set()
            await handle.terminate()
        assert result.ok, f"the child exited {result.exit_code}"
        assert b"".join(seen_stdout) == b"go", f"stdout consumer saw {seen_stdout!r}"
        assert bytes(err) == b"late", f"stderr consumer received {bytes(err)!r}"
        return b"".join(seen_stdout), unsettled

    _out, unsettled = asyncio.run(scenario())
    assert unsettled, "a drain must not settle a run whose child is still live"


def test_drain_returns_when_both_streams_end_before_the_child() -> None:
    """Both EOFs reach the caller while the child is still running.

    The child closes descriptors 1 and 2 itself and then blocks on stdin, so
    its streams end long before it exits. A drain that waited for process exit
    would never return here.
    """

    async def scenario() -> tuple[bool, bool]:
        """Drain a child whose streams end before it does."""
        code = (
            "import os, sys\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
            "null = os.open(os.devnull, os.O_WRONLY)\n"
            "os.dup2(null, 1)\n"
            "os.dup2(null, 2)\n"
            "sys.stdin.buffer.read()\n"
        )
        released = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Hold the child's stdin open until the drain has returned."""
            await released.wait()
            for _ in ():
                yield b""

        handle = await _PYTHON("-c", code).start_bytes(
            stdin=StdinStream(produce()),
            max_buffered_bytes=_SMALL_BOUND,
        )
        try:
            closures = await asyncio.wait_for(handle.drain(), _AWAIT_TIMEOUT_S)
            unsettled = handle.result is None
            released.set()
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        finally:
            released.set()
            await handle.terminate()
        assert closures.stdout is StreamClosure.EOF, (
            f"stdout ended as {closures.stdout!r}"
        )
        assert closures.stderr is StreamClosure.EOF, (
            f"stderr ended as {closures.stderr!r}"
        )
        return closures.both_ended_cleanly(), unsettled

    clean, unsettled = asyncio.run(scenario())
    assert clean, "both streams must reach a clean end"
    assert unsettled, "the drain must return before the child exits"


def test_drain_reports_the_closures_a_reader_already_reached() -> None:
    """A reader closed before the drain reports ``READER_CLOSED``, not ``EOF``."""

    async def scenario() -> StreamClosures:
        """Close stdout before releasing the child, then drain both readers."""
        released = asyncio.Event()

        async def produce() -> cabc.AsyncIterator[bytes]:
            """Hold the child open until stdout has been closed."""
            await released.wait()
            for _ in ():
                yield b""

        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'out')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
            "sys.stdin.buffer.read()\n"
        )
        handle = await _PYTHON("-c", code).start_bytes(
            stdin=StdinStream(produce()),
            max_buffered_bytes=_SMALL_BOUND,
        )
        err = bytearray()
        async with handle:
            try:
                await handle.stdout.aclose()
                released.set()
                closures = await asyncio.wait_for(
                    handle.drain(stderr=_collect(err)),
                    _AWAIT_TIMEOUT_S,
                )
                result = await handle.wait()
            finally:
                released.set()
        assert result.ok, f"the child exited {result.exit_code}"
        assert bytes(err) == b"err", f"stderr received {bytes(err)!r}"
        return closures

    closures = asyncio.run(scenario())
    assert closures.stdout is StreamClosure.READER_CLOSED, (
        f"a closed reader must keep its closure, got {closures.stdout!r}"
    )
    assert closures.stderr is StreamClosure.EOF, (
        f"stderr must reach a clean end, got {closures.stderr!r}"
    )
    assert not closures.both_ended_cleanly(), (
        "a closed stream must not be reported as a clean end"
    )


def test_drain_continues_a_partly_consumed_reader() -> None:
    """A reader read by hand first is drained for the remainder only."""

    async def scenario() -> tuple[bytes, bytes]:
        """Read one chunk by hand, then drain the rest."""
        code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'head-tail')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'err')\n"
            "sys.stderr.buffer.flush()\n"
        )
        # A bound below the payload forces a split, so the first manual read
        # leaves a real remainder for the drain rather than taking everything.
        async with await _start(code, bound=4) as handle:
            head = bytearray()
            async for chunk in handle.stdout:
                head.extend(chunk.data)
                break
            rest = bytearray()
            err = bytearray()
            await asyncio.wait_for(
                handle.drain(stdout=_collect(rest), stderr=_collect(err)),
                _AWAIT_TIMEOUT_S,
            )
            result = await handle.wait()
        assert result.ok, f"the child exited {result.exit_code}"
        assert head, "the manual read must deliver something"
        assert rest, "the drain must deliver a non-empty remainder"
        return bytes(head) + bytes(rest), bytes(err)

    out, err = asyncio.run(scenario())
    assert out == b"head-tail", f"the concatenated stdout was {out!r}"
    assert err == b"err", f"stderr received {err!r}"
