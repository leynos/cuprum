"""Generated frame-stream properties for the supervisor protocol.

The decoder must split any byte stream into the same records regardless of
where the chunks fall, and it must refuse an oversized declared length before
it reads a payload. These properties exercise both over generated streams,
complementing the named examples in ``test_supervisor_protocol_frames``.
"""

from __future__ import annotations

import itertools
import struct
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cuprum._supervisor_protocol import (
    _MAX_FRAME_BYTES,
    _FrameDecoder,
    _ProtocolError,
    encode_frame,
)

# JSON scalars only: the decoder returns whatever object the payload carries,
# and the property is about partition invariance rather than record validation.
_JSON_SCALARS = st.one_of(
    st.integers(min_value=-(2**31), max_value=2**31 - 1),
    st.text(max_size=20),
    st.booleans(),
    st.none(),
)
_RECORDS = st.dictionaries(
    st.text(min_size=1, max_size=12),
    _JSON_SCALARS,
    max_size=5,
)


@st.composite
def _chunked_stream(
    draw: st.DrawFn,
) -> tuple[list[dict[str, object]], list[bytes]]:
    """Draw records and the chunks a reader receives them in."""
    records = typ.cast(
        "list[dict[str, object]]",
        draw(st.lists(_RECORDS, max_size=12)),
    )
    data = b"".join(encode_frame(record) for record in records)
    cuts = draw(
        st.lists(
            st.integers(min_value=0, max_value=len(data)),
            max_size=20,
        )
    )
    bounds = [0, *sorted(cuts), len(data)]
    chunks = [data[start:end] for start, end in itertools.pairwise(bounds)]
    return records, chunks


@given(stream=_chunked_stream())
def test_any_chunking_preserves_the_record_stream(
    stream: tuple[list[dict[str, object]], list[bytes]],
) -> None:
    """Every partition of an encoded stream decodes to the same records."""
    records, chunks = stream
    decoder = _FrameDecoder()
    decoded: list[dict[str, object]] = []
    for chunk in chunks:
        decoded.extend(decoder.feed(chunk))

    assert decoded == records, (
        f"the decoder must preserve every record and its order; got {decoded!r}"
    )


@given(length=st.integers(min_value=_MAX_FRAME_BYTES + 1, max_value=2**32 - 1))
def test_an_oversized_declared_length_is_refused_before_the_payload(
    length: int,
) -> None:
    """A declared length over the bound raises before any payload is read."""
    decoder = _FrameDecoder()

    with pytest.raises(_ProtocolError, match="exceeds the limit"):
        decoder.feed(struct.pack("!I", length))
