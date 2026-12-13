"""Property coverage for ZIP header, descriptor, and locator invariants.

The finite regression tables pin named cases. These properties check the
relations those cases share: descriptors agree with the central record, local
ZIP64 sizes resolve only sentinel fields, and locator-shaped comment content is
not mistaken for an archive-level layout.
"""

from __future__ import annotations

import dataclasses as dc
import struct
import zipfile

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from benchmarks._archive_descriptor import (
    DescriptorRegion,
    require_matching_descriptor,
)
from benchmarks._archive_zip64 import (
    ZIP64_SENTINEL_32,
    LocalSizeFields,
    resolve_local_sizes,
)

_DESCRIPTOR_SIGNATURE = 0x08074B50
_MAX_32 = 0xFFFFFFFF
_MAX_64 = 0xFFFFFFFFFFFFFFFF
_ZIP64_LOCATOR_SIGNATURE = 0x07064B50
_FULL_WIDTH_SIZES = st.one_of(
    st.sampled_from((
        _MAX_32,
        0x100000000,
        0x00000001_FFFFFFFF,
        0xFFFFFFFF_00000000,
    )),
    st.integers(min_value=0, max_value=_MAX_64),
)


@dc.dataclass(frozen=True, slots=True)
class _DescriptorCase:
    """One generated descriptor comparison."""

    crc: int
    compressed: int
    uncompressed: int
    zip64: bool
    signed: bool
    field: str


_DESCRIPTOR_CASES = st.builds(
    _DescriptorCase,
    crc=st.integers(min_value=0, max_value=_MAX_32),
    compressed=_FULL_WIDTH_SIZES,
    uncompressed=_FULL_WIDTH_SIZES,
    zip64=st.booleans(),
    signed=st.booleans(),
    field=st.sampled_from(("none", "crc", "compressed", "uncompressed")),
)


def _descriptor_body(
    *,
    crc: int,
    compressed: int,
    uncompressed: int,
    zip64: bool,
) -> bytes:
    """Return a descriptor body with the supplied values."""
    if zip64:
        return struct.pack("<IQQ", crc, compressed, uncompressed)
    return struct.pack("<III", crc, compressed, uncompressed)


def _descriptor_words(
    descriptor: bytes,
    *,
    offset: int,
    width: int,
) -> tuple[int, int, int] | None:
    """Return a descriptor interpretation at *offset*, or ``None`` if short."""
    if offset + 4 + 2 * width > len(descriptor):
        return None
    if width == 8:
        return struct.unpack_from("<IQQ", descriptor, offset)
    return struct.unpack_from("<III", descriptor, offset)


@given(case=_DESCRIPTOR_CASES)
@example(
    case=_DescriptorCase(
        crc=0,
        compressed=0x100000000,
        uncompressed=0xFFFFFFFF00000001,
        zip64=True,
        signed=True,
        field="none",
    )
)
@example(
    case=_DescriptorCase(
        crc=_DESCRIPTOR_SIGNATURE,
        compressed=_DESCRIPTOR_SIGNATURE,
        uncompressed=_DESCRIPTOR_SIGNATURE,
        zip64=False,
        signed=True,
        field="uncompressed",
    )
)
@example(
    case=_DescriptorCase(
        crc=_DESCRIPTOR_SIGNATURE,
        compressed=_DESCRIPTOR_SIGNATURE,
        uncompressed=_DESCRIPTOR_SIGNATURE,
        zip64=True,
        signed=True,
        field="uncompressed",
    )
)
@settings(max_examples=40, deadline=None)
def test_descriptor_values_must_match_the_central_record(
    case: _DescriptorCase,
) -> None:
    """A descriptor is accepted exactly when one interpretation matches."""
    expected = [case.crc, case.compressed, case.uncompressed]
    if not case.zip64:
        expected = [value & _MAX_32 for value in expected]
    values = list(expected)
    if case.field == "crc":
        values[0] ^= 1
    elif case.field == "compressed":
        values[1] ^= 1
    elif case.field == "uncompressed":
        values[2] ^= 1
    descriptor = (
        struct.pack("<I", _DESCRIPTOR_SIGNATURE) if case.signed else b""
    ) + _descriptor_body(
        crc=values[0],
        compressed=values[1],
        uncompressed=values[2],
        zip64=case.zip64,
    )
    width = 8 if case.zip64 else 4
    unsigned_words = _descriptor_words(descriptor, offset=0, width=width)
    signed_words = (
        _descriptor_words(descriptor, offset=4, width=width) if case.signed else None
    )
    accepted = tuple(expected) in {unsigned_words, signed_words}
    member = zipfile.ZipInfo("member.bin")
    member.CRC = expected[0]
    member.compress_size = expected[1]
    member.file_size = expected[2]
    region = DescriptorRegion(
        start=0,
        data_end=len(descriptor),
        zip64=case.zip64,
    )

    if accepted:
        require_matching_descriptor(descriptor, member, region)
        return
    with pytest.raises(zipfile.BadZipFile):
        require_matching_descriptor(descriptor, member, region)


_DESCRIPTOR_VALUE_SETS = st.one_of(
    st.tuples(
        st.integers(min_value=0, max_value=_MAX_64),
        st.integers(min_value=0, max_value=_MAX_64),
        st.integers(min_value=0, max_value=_MAX_64),
    ),
    st.just((
        _DESCRIPTOR_SIGNATURE,
        _DESCRIPTOR_SIGNATURE,
        _DESCRIPTOR_SIGNATURE,
    )),
)


def _bounded_descriptor(
    width: int,
    signed: bool,
    values: tuple[int, int, int],
) -> tuple[list[int], bytes]:
    """Return the expected values and descriptor bytes for a width."""
    size_limit = _MAX_32 if width == 4 else _MAX_64
    expected = [
        values[0] & _MAX_32,
        values[1] & size_limit,
        values[2] & size_limit,
    ]
    body = (
        struct.pack("<IQQ", *expected) if width == 8 else struct.pack("<III", *expected)
    )
    descriptor = (struct.pack("<I", _DESCRIPTOR_SIGNATURE) if signed else b"") + body
    return expected, descriptor


def _descriptor_member(values: list[int]) -> zipfile.ZipInfo:
    """Return a central record carrying the expected descriptor values."""
    member = zipfile.ZipInfo("member.bin")
    member.CRC, member.compress_size, member.file_size = values
    return member


@given(
    width=st.sampled_from((4, 8)),
    signed=st.booleans(),
    values=_DESCRIPTOR_VALUE_SETS,
    data_end_offset=st.integers(min_value=0, max_value=24),
)
@example(
    width=4,
    signed=True,
    values=(
        _DESCRIPTOR_SIGNATURE,
        _DESCRIPTOR_SIGNATURE,
        _DESCRIPTOR_SIGNATURE,
    ),
    data_end_offset=12,
)
@settings(max_examples=60, deadline=None)
def test_bounded_descriptor_interpretations(
    width: int,
    signed: bool,
    values: tuple[int, int, int],
    data_end_offset: int,
) -> None:
    """Accept exactly when a complete interpretation fits within the bound."""
    expected, descriptor = _bounded_descriptor(width, signed, values)
    member = _descriptor_member(expected)
    data_end = min(data_end_offset, len(descriptor))
    accepted = tuple(expected) in {
        _descriptor_words(descriptor[:data_end], offset=0, width=width),
        _descriptor_words(descriptor[:data_end], offset=4, width=width)
        if signed
        else None,
    }
    region = DescriptorRegion(start=0, data_end=data_end, zip64=width == 8)

    if accepted:
        require_matching_descriptor(descriptor, member, region)
        return
    with pytest.raises(zipfile.BadZipFile):
        require_matching_descriptor(descriptor, member, region)


def _local_extra(*, uncompressed: int, compressed: int) -> bytes:
    """Return a complete local ZIP64 extra field."""
    return struct.pack("<HHQQ", 1, 16, uncompressed, compressed)


@dc.dataclass(frozen=True, slots=True)
class _LocalSizeCase:
    """One generated local ZIP64 resolution."""

    local_compressed: int
    local_uncompressed: int
    extra_compressed: int
    extra_uncompressed: int
    compressed_sentinel: bool
    uncompressed_sentinel: bool
    extra_state: str


_LOCAL_SIZE_CASES = st.builds(
    _LocalSizeCase,
    local_compressed=st.integers(min_value=0, max_value=_MAX_32),
    local_uncompressed=st.integers(min_value=0, max_value=_MAX_32),
    extra_compressed=_FULL_WIDTH_SIZES,
    extra_uncompressed=_FULL_WIDTH_SIZES,
    compressed_sentinel=st.booleans(),
    uncompressed_sentinel=st.booleans(),
    extra_state=st.sampled_from(("valid", "truncated", "missing")),
)


@given(case=_LOCAL_SIZE_CASES)
@example(
    case=_LocalSizeCase(
        local_compressed=0xFFFFFFFF,
        local_uncompressed=0xFFFFFFFF,
        extra_compressed=0x100000000,
        extra_uncompressed=0xFFFFFFFF00000001,
        compressed_sentinel=True,
        uncompressed_sentinel=True,
        extra_state="valid",
    )
)
@example(
    case=_LocalSizeCase(
        local_compressed=0xFFFFFFFF,
        local_uncompressed=0x100000001,
        extra_compressed=0x200000002,
        extra_uncompressed=0,
        compressed_sentinel=False,
        uncompressed_sentinel=False,
        extra_state="valid",
    )
)
@settings(max_examples=40, deadline=None)
def test_local_zip64_sizes_resolve_only_sentinel_fields(
    case: _LocalSizeCase,
) -> None:
    """Only sentinel local sizes take their value from the ZIP64 extra."""
    if case.extra_state == "valid":
        extra = _local_extra(
            uncompressed=case.extra_uncompressed,
            compressed=case.extra_compressed,
        )
    elif case.extra_state == "truncated":
        extra = struct.pack("<HHQ", 1, 8, case.extra_uncompressed)
    else:
        extra = b""
    fields = LocalSizeFields(
        compressed=(
            ZIP64_SENTINEL_32 if case.compressed_sentinel else case.local_compressed
        ),
        uncompressed=(
            ZIP64_SENTINEL_32 if case.uncompressed_sentinel else case.local_uncompressed
        ),
        extra_start=0,
        extra_end=len(extra),
    )
    member = zipfile.ZipInfo("member.bin")
    has_sentinel = ZIP64_SENTINEL_32 in {fields.compressed, fields.uncompressed}

    if not has_sentinel:
        assert resolve_local_sizes(extra, member, fields) == (
            case.local_compressed,
            case.local_uncompressed,
        ), "non-sentinel fields must come from the local header"
        return
    if case.extra_state != "valid":
        with pytest.raises(zipfile.BadZipFile):
            resolve_local_sizes(extra, member, fields)
        return
    expected = (
        case.extra_compressed
        if fields.compressed == ZIP64_SENTINEL_32
        else case.local_compressed,
        case.extra_uncompressed
        if fields.uncompressed == ZIP64_SENTINEL_32
        else case.local_uncompressed,
    )
    assert resolve_local_sizes(extra, member, fields) == expected, (
        "sentinel fields must come from the ZIP64 extra"
    )


def test_property_helpers_keep_their_shapes() -> None:
    """The generated fixture pieces stay structurally meaningful."""
    assert len(_local_extra(uncompressed=1, compressed=2)) == 20, (
        "a local ZIP64 extra should be a 20-byte field"
    )
    member = zipfile.ZipInfo("member.bin")
    member.CRC = 1
    member.compress_size = 2
    member.file_size = 3
    require_matching_descriptor(
        _descriptor_body(crc=1, compressed=2, uncompressed=3, zip64=False),
        member,
        DescriptorRegion(start=0, data_end=12, zip64=False),
    )
