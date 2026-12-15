"""What a head-bounded capture retains, and what it reports retaining.

``HeadBoundedCapture`` is the mirror of :class:`~cuprum.capture_policy.BoundedCapture`:
where the tail policy keeps the most recent bytes, this one keeps the first
bytes and drains the rest. Both bound the parent's retention; they differ only
in which end survives, so a caller that validates the head of a command's
output — a version banner, a first-error line — can bound memory without
retaining the whole stream.

The cases here drive the accumulator directly, because the question is
retention arithmetic: how many bytes were dropped, whether the retained prefix
still decodes, and whether a stream that fits the bound is left untouched. A
real child would make every one of those answers depend on how the pipe
happened to partition the stream.
"""

from __future__ import annotations

import asyncio
import typing as typ

import pytest

from cuprum._capture_accumulators import build_accumulator
from cuprum._capture_decode import _DecodeSettings
from cuprum.capture_events import CaptureEvent, CaptureEventCategory
from cuprum.capture_observation import observe_capture
from cuprum.capture_policy import CapturePolicyKind, HeadBoundedCapture
from cuprum.unittests._capture_sink_support import _absorb, _feed, _finalize

if typ.TYPE_CHECKING:
    from cuprum._capture_types import CaptureFinal, CaptureSink
    from cuprum.capture_policy import CaptureStreamName

_TEXT = _DecodeSettings(encoding="utf-8", errors="strict", capture_bytes=False)
# The same decode, but the child's own bytes are the payload. Both modes are
# exercised by the same cases, so a mode that quietly decoded — or a text mode
# that quietly returned bytes — cannot pass by running only its own arm.
_BYTES = _DecodeSettings(encoding="utf-8", errors="strict", capture_bytes=True)

# Corpora chosen for what a retention bug would have to do to pass them. The
# multibyte and split-code-point entries are the ones a length-based trim gets
# wrong; the empty entry catches a "both empty" degeneracy.
_CORPUS: tuple[bytes, ...] = (
    b"",
    b"a",
    b"plain ascii payload",
    "café 中文 \U0001f600".encode(),
    # One code point's bytes, so a bound landing mid-sequence lands inside the
    # only character there is.
    "\U0001f600".encode(),
    bytes(range(0x20, 0x7F)),
)


def _chunks(payload: bytes, size: int) -> list[bytes]:
    """Split *payload* into chunks of *size* bytes, in stream order."""
    return [payload[start : start + size] for start in range(0, len(payload), size)]


def _sink(
    policy: HeadBoundedCapture,
    *,
    stream: CaptureStreamName = "stdout",
    settings: _DecodeSettings = _TEXT,
) -> CaptureSink:
    """Build the accumulator for *policy*, through the drain's own entry point."""
    sink = build_accumulator(policy, stream=stream, settings=settings)
    assert sink is not None, "a named policy must build an accumulator"
    return sink


def test_a_head_bounded_capture_reports_the_prefix_and_the_drop_count() -> None:
    """The headline promise: the first bytes survive, the rest are counted.

    The payload is written whole, so the drop happens at finalization rather
    than depending on how a reader partitions it. The retained text is compared
    against the payload's own prefix, not against an arithmetic reconstruction,
    so a policy that kept the wrong end fails here.
    """
    payload = b"abcdefghij"
    sink = _sink(HeadBoundedCapture(max_bytes=4))

    _absorb(sink, [payload])
    final = _finalize(sink)

    assert final.payload == "abcd", (
        f"a head-bounded capture must retain the stream's prefix; got {final.payload!r}"
    )
    record = final.capture
    assert record.policy is CapturePolicyKind.HEAD_BOUNDED, (
        f"the record must name the head-bounded policy; got {record.policy!r}"
    )
    assert record.total_bytes == len(payload), (
        f"the record must count the whole stream; got {record.total_bytes}"
    )
    assert record.dropped_bytes == len(payload) - 4, (
        f"the record must count the discarded suffix; got {record.dropped_bytes}"
    )
    assert record.truncated is True, "a bound that dropped bytes is truncated"
    assert record.storage == "memory", "a head-bounded capture stays on the heap"
    assert final.handle is None, "a memory-backed bound owns no file"


@pytest.mark.parametrize("payload", _CORPUS)
@pytest.mark.parametrize("max_bytes", [1, 2, 3, 4, 5, 8, 64, 4096])
def test_a_head_bounded_capture_retains_a_prefix_within_its_bound(
    payload: bytes,
    max_bytes: int,
) -> None:
    """The retained head is a prefix of the stream, and never over the bound.

    Every bound from 1 to 4096 is exercised over a corpus whose multibyte
    entries are longer than several of those bounds, so the trailing trim has
    real work to do rather than passing on payloads that fit whole. The bound is
    checked on the bytes the payload encodes back to, not on the record's own
    counts.
    """
    sink = _sink(HeadBoundedCapture(max_bytes=max_bytes))

    _absorb(sink, _chunks(payload, 1))
    final = _finalize(sink)
    record = final.capture
    assert isinstance(final.payload, str), "text mode must decode to text"
    retained = final.payload.encode()

    assert record.total_bytes == len(payload), (
        "the record must count the whole stream, not just the retained head"
    )
    assert record.dropped_bytes + len(retained) == len(payload), (
        "the lemma dropped + retained == total must hold; "
        f"got dropped={record.dropped_bytes}, retained={len(retained)}, "
        f"total={record.total_bytes}"
    )
    assert len(retained) <= max_bytes, (
        f"retention must stay within the bound; got {len(retained)} bytes for "
        f"max_bytes={max_bytes}"
    )
    # The retained bytes are a prefix: keeping the first ``retained`` bytes of
    # the stream must equal what the payload decodes to. A trim that took bytes
    # off the wrong end fails here even while keeping its length.
    assert retained == payload[: len(retained)], (
        f"the retained head must be the stream's prefix; got {final.payload!r}"
    )


@pytest.mark.parametrize("max_bytes", [1, 2, 3, 5, 7])
def test_a_head_bounded_capture_never_splits_a_trailing_code_point(
    max_bytes: int,
) -> None:
    """A strict decoder reads the retained head without raising.

    The head is cut at an arbitrary byte offset, so it can *end* inside a
    multi-byte character. Decoding is where that would surface — as a
    ``UnicodeDecodeError`` under the run's strict policy, or as a trailing
    replacement character under a lenient one — and this asserts the first
    cannot happen for any bound. The payload is nothing but four-byte code
    points, so every bound below its length lands mid-character.
    """
    payload = "\U0001f600\U0001f601\U0001f602".encode()
    sink = _sink(HeadBoundedCapture(max_bytes=max_bytes))

    _absorb(sink, [payload])
    final = _finalize(sink)

    assert isinstance(final.payload, str), "text mode must decode to text"
    assert "�" not in final.payload, (
        "a trimmed head must not grow a replacement character at its trailing "
        f"edge; got {final.payload!r}"
    )
    assert payload.startswith(final.payload.encode()), (
        f"the decoded head must be the stream's prefix; got {final.payload!r}"
    )


@pytest.mark.parametrize("max_bytes", [1, 2, 3, 6])
def test_a_head_bounded_capture_in_bytes_mode_is_never_longer_than_the_bound(
    max_bytes: int,
) -> None:
    """Byte mode keeps the raw head untrimmed, and the bound still holds.

    Byte-exact capture asks for the child's own bytes, so the trim is skipped:
    a binary head ending in a continuation-shaped byte is data, not a broken
    character. The front-keep in ``absorb`` alone holds the bound.
    """
    payload = "\U0001f600\U0001f601\U0001f602".encode()
    sink = _sink(HeadBoundedCapture(max_bytes=max_bytes), settings=_BYTES)

    _absorb(sink, [payload])
    final = _finalize(sink)

    assert isinstance(final.payload, bytes), "byte mode must return bytes"
    assert len(final.payload) <= max_bytes, (
        f"byte mode must not exceed the bound; got {len(final.payload)} bytes"
    )
    assert payload.startswith(final.payload), (
        f"byte mode must retain a prefix; got {final.payload!r}"
    )


@pytest.mark.parametrize("chunk_size", [1, 2, 7, 4096])
def test_a_head_bounded_capture_keeps_the_front_not_the_back(
    chunk_size: int,
) -> None:
    """The retained bytes are the *earliest* ones, however they arrived.

    A bound of ``len(payload) - 1`` is the sharpest case: exactly one byte must
    be dropped, so an accumulator that dropped a whole chunk, or kept the tail
    instead of the head, is visible in the payload itself rather than in a
    count. This is the case that tells a head policy from a tail policy.
    """
    payload = b"abcdefghij"
    sink = _sink(HeadBoundedCapture(max_bytes=len(payload) - 1))

    _absorb(sink, _chunks(payload, chunk_size))
    final = _finalize(sink)

    assert final.payload == payload[:-1].decode(), (
        f"the head must be kept and the tail dropped; got {final.payload!r}"
    )
    assert final.capture.dropped_bytes == 1, (
        f"exactly one byte is over the bound; got {final.capture.dropped_bytes}"
    )


@pytest.mark.parametrize("max_bytes", [1, 2, 3])
def test_a_repeated_finalize_reports_the_same_drop_count(max_bytes: int) -> None:
    """Reading the capture twice may not count the trim twice.

    A bound that lands inside a multibyte code point makes ``finalize`` drop
    the torn trailing bytes, and a caller that reads the payload and the record
    from two calls would see the second call report a larger ``dropped_bytes``
    than the first — breaking ``dropped + retained == total`` for the record it
    actually holds.
    """
    sink = _sink(HeadBoundedCapture(max_bytes=max_bytes))

    _absorb(sink, ["\U0001f600\U0001f601".encode()])
    first = _finalize(sink)
    second = _finalize(sink)

    assert second.capture.dropped_bytes == first.capture.dropped_bytes, (
        "a repeated read must not accumulate the trim cost; "
        f"first reported {first.capture.dropped_bytes}, second "
        f"{second.capture.dropped_bytes}"
    )
    for final in (first, second):
        assert isinstance(final.payload, str), "text mode must decode to text"
        retained = len(final.payload.encode())
        assert final.capture.dropped_bytes + retained == final.capture.total_bytes, (
            "dropped + retained must equal the recorded total on every read; "
            f"got {final.capture.dropped_bytes} + {retained} != "
            f"{final.capture.total_bytes}"
        )


def test_a_stream_that_fits_the_bound_drops_nothing() -> None:
    """A stream no longer than the bound is returned whole and untruncated.

    The policy is still applied, so the record names ``head_bounded``; only the
    drop count and the truncation flag follow the actual bytes. This is what
    distinguishes a stream that happens to fit from one that never had a policy.
    """
    payload = b"exactly the bound"
    sink = _sink(HeadBoundedCapture(max_bytes=len(payload)))

    _absorb(sink, [payload])
    final = _finalize(sink)

    assert final.payload == payload.decode(), (
        f"a stream within the bound must be returned whole; got {final.payload!r}"
    )
    assert final.capture.dropped_bytes == 0, (
        f"a stream within the bound drops nothing; got {final.capture.dropped_bytes}"
    )
    assert final.capture.truncated is False, (
        "a capture that dropped nothing must not report truncation"
    )


def test_a_zero_length_stream_is_a_complete_empty_head_capture() -> None:
    """An idle stream bounds trivially, and reports no truncation.

    The boundary that separates "nothing was written" from "everything was
    dropped": with no bytes at all there is nothing to discard, so ``truncated``
    is ``False`` and the drop count is zero even under a head-bounded policy.
    The record still names the policy, because the stream *was* captured.
    """
    sink = _sink(HeadBoundedCapture(max_bytes=1))

    final = _finalize(sink)

    assert final.payload is not None, "an idle head-bounded capture reports text"
    assert not final.payload, (
        "an idle stream retains the empty string, not whatever was buffered"
    )
    assert final.capture.total_bytes == 0, (
        f"an idle stream wrote no bytes; got {final.capture.total_bytes}"
    )
    assert final.capture.dropped_bytes == 0, (
        f"an idle stream drops nothing; got {final.capture.dropped_bytes}"
    )
    assert final.capture.policy is CapturePolicyKind.HEAD_BOUNDED, (
        f"the record must still name the head policy; got {final.capture.policy!r}"
    )


def test_a_truncating_head_capture_publishes_one_truncation_event() -> None:
    """A head bound that drops bytes reports one TRUNCATED event on the channel.

    The record's ``dropped_bytes`` is what a caller reads; the event is what a
    metrics hook receives. Both must describe the same truncation, and the
    event must name the head policy's own counts rather than the tail's. The
    payload is written in one chunk over the bound, so the drain drops on the
    first read deterministically.
    """
    payload = b"0123456789"
    max_bytes = 4
    seen: list[CaptureEvent] = []

    async def scenario() -> CaptureFinal:
        """Absorb a payload past the bound, observing the emitted event."""
        sink = _sink(HeadBoundedCapture(max_bytes=max_bytes))
        with observe_capture(seen.append):
            await _feed(sink, [payload])
            return await sink.finalize()

    final = asyncio.run(scenario())

    assert len(seen) == 1, (
        f"one truncation must publish exactly one event; got {len(seen)}"
    )
    event = seen[0]
    assert event.stream == "stdout", f"the event must name stdout; got {event.stream!r}"
    assert event.category is CaptureEventCategory.TRUNCATED, (
        f"the event must be TRUNCATED; got {event.category!r}"
    )
    assert event.total_bytes == len(payload), (
        f"the event must count the whole stream; got {event.total_bytes}"
    )
    assert event.dropped_bytes == len(payload) - max_bytes, (
        f"the event must count the discarded bytes; got {event.dropped_bytes}"
    )
    assert final.capture.dropped_bytes == event.dropped_bytes, (
        "the record and the event must agree on the drop count; "
        f"record={final.capture.dropped_bytes}, event={event.dropped_bytes}"
    )


@pytest.mark.parametrize(
    ("encoding", "payload", "max_bytes", "expected"),
    [
        # UTF-7 buffers an open shift sequence; the first five bytes
        # ``b"+AKMg"`` hold ``b"+AKM"``, which already decodes to ``£``. A trim
        # that dropped every pending byte would return ""; the correct trim
        # keeps the longest finalizable prefix and counts one byte dropped.
        pytest.param("utf-7", b"+AKMgrA-", 5, "£", id="utf-7-open-shift-retains"),
        # A bound that leaves the whole shift ``b"+AKM"`` decodes to ``£`` with
        # no trailing partial to drop.
        pytest.param("utf-7", b"+AKM-x", 4, "£", id="utf-7-whole-shift"),
        # A UTF-7 tail cut inside a multi-byte shift keeps the complete leading
        # character and drops only the incomplete shift.
        pytest.param("utf-7", "aé".encode("utf-7"), 3, "a", id="utf-7-partial-shift"),
    ],
)
def test_a_head_bound_keeps_the_longest_finalizable_prefix(
    encoding: str,
    payload: bytes,
    max_bytes: int,
    expected: str,
) -> None:
    """The whole payload is absorbed; truncation runs, then the trim repairs it.

    The complete payload is fed so the bound actually discards bytes and the
    trailing-edge repair runs. A codec can hold trailing bytes *pending* that
    nonetheless decode to real text when finalized — UTF-7 buffers an open shift
    that already means a character, and *over-reports* it — so the trim takes the
    longest finalizable prefix rather than dropping every pending byte. The
    counts are asserted too, so a trim that kept the right text by dropping the
    wrong number of bytes fails here.
    """
    sink = _sink(
        HeadBoundedCapture(max_bytes=max_bytes),
        settings=_DecodeSettings(encoding, "strict", capture_bytes=False),
    )

    _absorb(sink, [payload])
    final = _finalize(sink)

    assert final.payload == expected, (
        f"a head under {encoding!r} must keep the longest finalizable prefix; "
        f"got {final.payload!r}, expected {expected!r}"
    )
    assert payload.decode(encoding).startswith(expected), (
        f"the retained text must prefix the stream's decode; {expected!r} does "
        f"not begin {payload.decode(encoding)!r}"
    )
    record = final.capture
    assert record.total_bytes == len(payload), (
        f"the record must count the whole stream; got {record.total_bytes}"
    )
    # The bound was smaller than the payload, so truncation must have run and
    # the drop count must account for every byte not retained.
    assert 0 < record.dropped_bytes < record.total_bytes, (
        "a payload longer than the bound must drop some but not all bytes; "
        f"got {record.dropped_bytes} of {record.total_bytes}"
    )
    assert record.truncated is True, "a truncating bound reports truncation"
