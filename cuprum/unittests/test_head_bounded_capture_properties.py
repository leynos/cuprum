"""The head-bounded capture's retention invariants, over generated input.

``test_head_bounded_capture.py`` pins the retention arithmetic on chosen
corpora; this module holds the same claims over generated input, because a page
of handwritten examples is where a bound bug survives — every case a person
writes is a case they already had in mind. The two properties below are the
exact mirror of ``test_bounded_capture_properties.py``'s tail properties, which
is the point: a head policy that quietly retained the tail would satisfy the
tail module and fail here, and the pair together pin the asymmetry.

Each property publishes its retention class through ``hypothesis.event``, so a
run's statistics show whether a stream longer than its bound, a stream shorter,
an exactly-fitting stream, and a head that ends inside a code point were
actually exercised. Statistics alone do not fail a run that misses a class, so
the deterministic corpus tests in ``test_head_bounded_capture.py`` pin that each
class is reachable through the same accumulator seam.
"""

from __future__ import annotations

import itertools

from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from cuprum.capture_policy import HeadBoundedCapture
from cuprum.unittests._bounded_capture_support import _byte_sink, _Retained, _sink
from cuprum.unittests._capture_sink_support import _drain_sink

_PROPERTY_MAX_EXAMPLES = 150
# Long enough that a bound of 1 spends most of the stream dropping, short enough
# that a hundred and fifty examples stay cheap. It bounds the generated
# *characters*, which is what the text strategy measures; the binary strategy
# bounds its payloads in bytes instead.
_PAYLOAD_MAX_CHARS = 48
# Chosen for what a byte-oriented bound gets wrong. The CJK and emoji entries
# are three and four bytes wide, so a bound expressed as a character count
# would retain the wrong number of bytes, and an ASCII-only alphabet would let
# that pass. The empty string is in every generated stream's reach, so the zero
# case is covered without a separate alphabet.
_TEXT_ALPHABET = st.sampled_from([
    "a",
    "z",
    " ",
    "\n",
    "é",
    "ß",
    "中",
    "文",
    "\U0001f600",
    "\U0001f4a9",
])
_PAYLOADS = st.text(alphabet=_TEXT_ALPHABET, max_size=_PAYLOAD_MAX_CHARS)
# Bounded by the largest possible encoded size, so a bound can fall beyond the
# stream as well as inside it.
_BOUNDS = st.integers(min_value=1, max_value=4 * _PAYLOAD_MAX_CHARS + 8)
# Arbitrary bytes, deliberately hostile to a decoder: a stream can end inside a
# multi-byte character, contain lone continuation bytes, or hold a NUL. A
# byte-exact capture must survive all of them because it never decodes.
_BINARY_PAYLOADS = st.binary(max_size=_PAYLOAD_MAX_CHARS)
# Cut positions inside the payload, so a stream arrives as an arbitrary number
# of chunks rather than as one read.
_BINARY_CUTS = st.lists(
    st.integers(min_value=0, max_value=_PAYLOAD_MAX_CHARS),
    max_size=8,
)


def _partition(payload: bytes, cuts: list[int]) -> list[bytes]:
    """Split *payload* at *cuts*, as an arbitrary sequence of reads.

    Returns
    -------
    list[bytes]
        The payload's chunks, in stream order. An empty payload yields no
        chunks; a cut past the end is ignored, so every chunk is non-empty and
        the concatenation is always *payload*.
    """
    boundaries = sorted({0, len(payload), *(c for c in cuts if c < len(payload))})
    return [
        payload[start:end]
        for start, end in itertools.pairwise(boundaries)
        if end > start
    ]


@given(payload=_PAYLOADS, max_bytes=_BOUNDS)
@settings(
    max_examples=_PROPERTY_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
def test_a_head_bounded_capture_retains_exactly_a_prefix_within_its_bound(
    payload: str,
    max_bytes: int,
) -> None:
    """Retention is a prefix of the stream, within the bound, fully accounted for.

    Three claims, each false for a different plausible bug. The retained head
    must be a *prefix* of what the child wrote, so a drop from the wrong end
    fails. It must fit the bound, so an accumulator that ignored ``max_bytes``
    fails. And the retained length must be the stream's length less the reported
    drop count, so counts that drifted from the bytes actually held fail.

    The prefix is compared against the source bytes rather than against the
    record's own arithmetic, because a trim that moved the cut back over a code
    point *updates the counts to match*: reading the retained length back off
    the record would agree with a payload taken from either end.
    """
    raw = payload.encode("utf-8")
    sink = _sink(HeadBoundedCapture(max_bytes=max_bytes))
    final = _drain_sink(sink, [raw])
    retained = _Retained(payload=final.payload, record=final.capture)
    record = retained.record

    event("over-budget" if len(raw) > max_bytes else "within-budget")
    event("multibyte" if any(byte >= 0x80 for byte in raw) else "ascii")

    assert record.total_bytes == len(raw), (
        "the record must count the whole stream, not just the head"
    )
    kept = retained.retained_bytes()
    assert len(kept) <= max_bytes, (
        f"retention must fit the bound; got {len(kept)} bytes for max_bytes={max_bytes}"
    )
    assert raw.startswith(kept), (
        f"the retained bytes must be the stream's own head; got {kept!r} from {raw!r}"
    )
    assert record.dropped_bytes + len(kept) == record.total_bytes, (
        "the lemma dropped + retained == total must hold; "
        f"got {record.dropped_bytes} dropped of {record.total_bytes}"
    )
    # The retained text must be the *longest* complete prefix that fits the
    # bound, not merely *a* prefix. The generated text is valid UTF-8, so
    # dropping an incomplete trailing code point under ``errors="ignore"`` is
    # exactly what the trim does; an implementation that discarded multibyte
    # text wholesale would return a shorter prefix (down to "") and still
    # satisfy the bounds and accounting assertions above.
    expected = raw[:max_bytes].decode("utf-8", errors="ignore")
    assert retained.text() == expected, (
        "the retained text must be the longest UTF-8 prefix within the bound; "
        f"got {retained.text()!r}, expected {expected!r} for max_bytes={max_bytes}"
    )


@given(payload=_BINARY_PAYLOADS, max_bytes=_BOUNDS, cuts=_BINARY_CUTS)
@settings(
    max_examples=_PROPERTY_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
def test_a_head_bounded_byte_exact_capture_retains_the_exact_byte_head(
    payload: bytes,
    max_bytes: int,
    cuts: list[int],
) -> None:
    """Byte mode returns exactly the stream's first ``max_bytes`` bytes.

    Stated over generated binary rather than over encoded text, because the two
    differ in what they can see. A text property can never produce a payload
    whose UTF-8 is invalid, so it can never witness that byte mode leaves
    arbitrary bytes untouched; and it reaches the accumulator with one chunk, so
    it cannot witness that the counts are measured against the concatenated
    stream. The exact head — not merely a prefix — is what the bound promises,
    and any stream shorter than the bound is returned whole.
    """
    chunks = _partition(payload, cuts)
    sink = _byte_sink(HeadBoundedCapture(max_bytes=max_bytes))
    final = _drain_sink(sink, chunks)
    record = final.capture

    event("over-budget" if len(payload) > max_bytes else "within-budget")
    event("binary" if any(byte >= 0x80 for byte in payload) else "ascii")
    event("chunked" if len(chunks) > 1 else "single-read")

    assert isinstance(final.payload, bytes), (
        f"byte mode must return bytes, not {type(final.payload).__name__}"
    )
    expected = payload[:max_bytes]
    assert final.payload == expected, (
        "byte mode must return the stream's exact byte head; "
        f"got {final.payload!r}, expected {expected!r} for max_bytes={max_bytes}"
    )
    assert record.total_bytes == len(payload), (
        "the record must count the whole stream, not just the head; "
        f"got {record.total_bytes} for {len(payload)} bytes"
    )
