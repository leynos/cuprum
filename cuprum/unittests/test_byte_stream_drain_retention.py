"""Check the drain worker releases delivered chunks and bounds memory use."""

from __future__ import annotations

import asyncio
import tracemalloc
import typing as typ
import weakref

from cuprum import ByteChunk, EchoStream, RunOutputOptions
from cuprum._byte_stream.drain import _consume
from cuprum.unittests._byte_stream_drain_support import (
    AWAIT_TIMEOUT_S as _AWAIT_TIMEOUT_S,
)
from cuprum.unittests._byte_stream_drain_support import (
    PAYLOAD as _PAYLOAD,
)
from cuprum.unittests._live_byte_stream_support import _PYTHON

if typ.TYPE_CHECKING:
    from cuprum import ByteStreamReader


def test_drain_retains_nothing_between_callbacks() -> None:
    """The helper accumulates no payload; its traced peak stays far below it."""

    async def scenario() -> tuple[list[int], int]:
        """Record queue depth at each callback and the peak traced growth."""
        code = (
            "import sys\n"
            f"sys.stdout.buffer.write(b'a' * {_PAYLOAD})\n"
            "sys.stdout.buffer.flush()\n"
        )
        observed: list[int] = []
        handle = await _PYTHON("-c", code).start_bytes(
            max_buffered_bytes=512,
            output=RunOutputOptions(capture=False),
        )
        async with handle:

            async def inspect(_chunk: ByteChunk) -> None:
                """Record the queue depth after a chunk was handed over."""
                await asyncio.sleep(0)
                observed.append(handle.stdout.buffered_bytes)

            was_tracing = tracemalloc.is_tracing()
            if not was_tracing:
                tracemalloc.start()
            try:
                baseline, _peak = tracemalloc.get_traced_memory()
                tracemalloc.reset_peak()
                await asyncio.wait_for(
                    handle.drain(stdout=inspect),
                    _AWAIT_TIMEOUT_S,
                )
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                if not was_tracing:
                    tracemalloc.stop()
            await asyncio.wait_for(handle.wait(), _AWAIT_TIMEOUT_S)
        return observed, peak - baseline

    observed, peak = asyncio.run(scenario())
    assert observed, "the consumer must have been invoked"
    assert max(observed) <= 512, (
        f"the queue must never exceed its bound, saw {max(observed)}"
    )
    assert peak < _PAYLOAD // 2, (
        f"the helper must not retain the payload: traced peak growth was {peak} "
        f"bytes for {_PAYLOAD} bytes of stdout"
    )


class _TrackedChunk(ByteChunk):
    """A chunk a test can observe through a weak reference."""

    __slots__ = ("__weakref__",)


class _ReleaseCheckingReader:
    """A reader that checks the previous chunk is gone at each next read."""

    def __init__(self) -> None:
        """Start with no delivered chunk."""
        self.stream = EchoStream.STDOUT
        self._reads = 0
        self._previous: weakref.ref[ByteChunk] | None = None
        self.released_at_next_read: list[bool] = []

    async def _read_chunk(self) -> ByteChunk:
        """Verify the prior chunk is collectable, then yield the next one."""
        if self._previous is not None:
            self.released_at_next_read.append(self._previous() is None)
        self._reads += 1
        if self._reads > 3:
            raise StopAsyncIteration
        sequence = self._reads - 1
        chunk = _TrackedChunk(EchoStream.STDOUT, bytes([sequence]), sequence)
        self._previous = weakref.ref(chunk)
        return chunk


def test_consume_releases_the_delivered_chunk_before_the_next_read() -> None:
    """The worker drops the chunk local before awaiting the next read."""
    reader = _ReleaseCheckingReader()
    seen: list[bytes] = []

    async def consume(chunk: ByteChunk) -> None:
        """Record only the payload, retaining no chunk reference."""
        await asyncio.sleep(0)
        seen.append(chunk.data)

    asyncio.run(_consume(typ.cast("ByteStreamReader", reader), consume))
    assert seen == [b"\x00", b"\x01", b"\x02"], (
        f"the consumer must receive every chunk, saw {seen!r}"
    )
    assert reader.released_at_next_read == [True, True, True], (
        "the previous chunk must be collectable at each next read, observed "
        f"{reader.released_at_next_read!r}"
    )
