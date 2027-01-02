"""Property coverage for the concurrent drain helper over arbitrary chunks.

The deterministic delivery tests pin particular payloads; this property draws
many chunk lists, including malformed byte strings and a chunk larger than the
queue bound on each stream, and compares the helper's per-stream delivery with
the exact posted bytes and contiguous sequence numbers.
"""

from __future__ import annotations

import asyncio
import typing as typ

from hypothesis import given, settings
from hypothesis import strategies as st

from cuprum import EchoStream
from cuprum._byte_stream.drain import drain_streams
from cuprum._byte_stream.wiring import build_byte_streams

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from cuprum import ByteChunk, StreamClosures
    from cuprum._byte_stream.byte_queue import _ByteQueue


@st.composite
def _drain_payloads(
    draw: st.DrawFn,
) -> tuple[int, list[bytes], list[bytes]]:
    """Draw a bound plus chunk lists with one oversized malformed chunk each."""
    capacity = draw(st.integers(min_value=1, max_value=32))
    stdout = draw(st.lists(st.binary(max_size=64), max_size=10))
    stderr = draw(st.lists(st.binary(max_size=64), max_size=10))
    # 0xff cannot occur in UTF-8, even across a chunk boundary.
    oversized = st.binary(min_size=capacity, max_size=capacity + 63)
    stdout_big = b"\xff" + draw(oversized)
    stderr_big = draw(oversized) + b"\xff"
    return capacity, [*stdout, stdout_big], [*stderr, stderr_big]


async def _feed(queue: _ByteQueue, chunks: list[bytes]) -> None:
    """Post every chunk, then publish a clean EOF on *queue*."""
    for chunk in chunks:
        await queue.put(chunk)
    queue.note_eof()
    queue.complete()


def _recording_consumer(
    seen: list[ByteChunk],
) -> cabc.Callable[[ByteChunk], cabc.Awaitable[None]]:
    """Build a consumer that records each delivered chunk."""

    async def record(chunk: ByteChunk) -> None:
        """Yield so the sibling progresses, then retain the chunk."""
        await asyncio.sleep(0)
        seen.append(chunk)

    return record


@settings(max_examples=40, deadline=None)
@given(payload=_drain_payloads())
def test_drain_delivers_any_chunk_list_exactly_in_order(
    payload: tuple[int, list[bytes], list[bytes]],
) -> None:
    """Every posted byte reaches its consumer in sequence, never reordered."""
    capacity, stdout_chunks, stderr_chunks = payload

    async def scenario() -> tuple[StreamClosures, list[ByteChunk], list[ByteChunk]]:
        """Run the helper against queues fed with the generated chunks."""
        streams = build_byte_streams(capacity)
        out_seen: list[ByteChunk] = []
        err_seen: list[ByteChunk] = []
        out_feed = asyncio.create_task(_feed(streams.stdout_queue, stdout_chunks))
        err_feed = asyncio.create_task(_feed(streams.stderr_queue, stderr_chunks))
        closures = await asyncio.wait_for(
            drain_streams(
                streams,
                stdout=_recording_consumer(out_seen),
                stderr=_recording_consumer(err_seen),
            ),
            timeout=5.0,
        )
        await asyncio.gather(out_feed, err_feed)
        return closures, out_seen, err_seen

    closures, out_seen, err_seen = asyncio.run(scenario())
    assert closures.both_ended_cleanly(), (
        f"both streams must end cleanly, got {closures!r}"
    )
    assert b"".join(chunk.data for chunk in out_seen) == b"".join(stdout_chunks), (
        "stdout bytes must equal the posted bytes in order"
    )
    assert b"".join(chunk.data for chunk in err_seen) == b"".join(stderr_chunks), (
        "stderr bytes must equal the posted bytes in order"
    )
    assert [chunk.sequence for chunk in out_seen] == list(range(len(out_seen))), (
        "stdout sequence numbers must be contiguous"
    )
    assert [chunk.sequence for chunk in err_seen] == list(range(len(err_seen))), (
        "stderr sequence numbers must be contiguous"
    )
    assert all(chunk.stream is EchoStream.STDOUT for chunk in out_seen), (
        "stdout chunks must identify stdout"
    )
    assert all(chunk.stream is EchoStream.STDERR for chunk in err_seen), (
        "stderr chunks must identify stderr"
    )
