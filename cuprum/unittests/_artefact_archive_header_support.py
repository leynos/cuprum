"""Header and descriptor mutators for bounded archive extraction tests.

Each helper patches one field in a valid archive so a rejection test can name
the invariant it violates. Archive builders live in
:mod:`cuprum.unittests._artefact_archive_zip64_support`.
"""

from __future__ import annotations

import typing as typ

from cuprum.unittests._artefact_archive_support import (
    _local_header_offset,
    _member_data_start,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

_CENTRAL_SIGNATURE = b"PK\x01\x02"
_EOCD_SIGNATURE = b"PK\x05\x06"
_LOCAL_SIGNATURE = b"PK\x03\x04"
_DESCRIPTOR_SIGNATURE = b"PK\x07\x08"
_DESCRIPTOR_FLAG = 0x8
_EXTRA_FIELD_HEADER_BYTES = 4
_ZIP64_VALUE_BYTES = 8


def _central_record(archive_bytes: bytes | bytearray) -> int:
    """Return the first central-directory record's offset."""
    central = archive_bytes.find(_CENTRAL_SIGNATURE)
    assert central >= 0, "fixture should contain a central directory record"
    return central


def _eocd(archive_bytes: bytes | bytearray) -> int:
    """Return the end-of-central-directory record's offset."""
    eocd = archive_bytes.rfind(_EOCD_SIGNATURE)
    assert eocd >= 0, "fixture should contain an end record"
    return eocd


def _local_extra(archive_bytes: bytes | bytearray) -> tuple[int, bytes]:
    """Return the local header's extra-field offset and contents."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    name_length = int.from_bytes(archive_bytes[local + 26 : local + 28], "little")
    extra_length = int.from_bytes(archive_bytes[local + 28 : local + 30], "little")
    start = local + 30 + name_length
    return start, bytes(archive_bytes[start : start + extra_length])


def _local_offset(archive_bytes: bytes | bytearray) -> int:
    """Return the local header's offset."""
    central = _central_record(archive_bytes)
    return _local_header_offset(archive_bytes, central)


def _descriptor_start(archive_bytes: bytes | bytearray) -> int:
    """Return the offset where the member's data descriptor begins."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    compressed_size = int.from_bytes(
        archive_bytes[central + 20 : central + 24], "little"
    )
    return _member_data_start(archive_bytes, local) + compressed_size


def _remove_range(archive_bytes: bytes, *, start: int, end: int) -> bytes:
    """Remove *start* to *end* and shift the central-directory offset back."""
    removed = end - start
    patched = archive_bytes[:start] + archive_bytes[end:]
    eocd = _eocd(patched)
    central_offset = int.from_bytes(patched[eocd + 16 : eocd + 20], "little")
    return (
        patched[: eocd + 16]
        + (central_offset - removed).to_bytes(4, "little")
        + patched[eocd + 20 :]
    )


def _patch(
    archive_bytes: bytes,
    *,
    offset: int,
    value: int,
    width: int,
) -> bytes:
    """Return archive bytes with one little-endian field replaced."""
    patched = bytearray(archive_bytes)
    patched[offset : offset + width] = value.to_bytes(width, "little")
    return bytes(patched)


def _patch_local(
    archive_bytes: bytes,
    *,
    field_offset: int,
    value: int,
    width: int,
) -> bytes:
    """Patch one field at *field_offset* inside the local header."""
    local = _local_offset(archive_bytes)
    return _patch(
        archive_bytes,
        offset=local + field_offset,
        value=value,
        width=width,
    )


def _patch_local_flag(archive_bytes: bytes, flag: int) -> bytes:
    """Set *flag* in the local general-purpose flag word."""
    local = _local_offset(archive_bytes)
    flags = int.from_bytes(archive_bytes[local + 6 : local + 8], "little")
    return _patch(archive_bytes, offset=local + 6, value=flags | flag, width=2)


def _patch_central_flag(archive_bytes: bytes, flag: int) -> bytes:
    """Set *flag* in the central general-purpose flag word."""
    central = _central_record(archive_bytes)
    flags = int.from_bytes(archive_bytes[central + 8 : central + 10], "little")
    return _patch(archive_bytes, offset=central + 8, value=flags | flag, width=2)


def _patch_central_descriptor_flag(archive_bytes: bytes) -> bytes:
    """Set the descriptor flag in the central record only."""
    return _patch_central_flag(archive_bytes, _DESCRIPTOR_FLAG)


def _patch_local_descriptor_flag(archive_bytes: bytes) -> bytes:
    """Set the descriptor flag in the local header only."""
    return _patch_local_flag(archive_bytes, _DESCRIPTOR_FLAG)


def _patch_local_crc(archive_bytes: bytes, value: int) -> bytes:
    """Replace the local header's CRC with *value*."""
    return _patch_local(archive_bytes, field_offset=14, value=value, width=4)


def _patch_local_size(
    archive_bytes: bytes,
    *,
    compressed: int | None = None,
    uncompressed: int | None = None,
) -> bytes:
    """Replace one or both local size fields."""
    if compressed is not None:
        archive_bytes = _patch_local(
            archive_bytes,
            field_offset=18,
            value=compressed,
            width=4,
        )
    if uncompressed is not None:
        archive_bytes = _patch_local(
            archive_bytes,
            field_offset=22,
            value=uncompressed,
            width=4,
        )
    return archive_bytes


def _patch_local_name_length(archive_bytes: bytes, value: int) -> bytes:
    """Replace the local header's file-name length."""
    return _patch_local(archive_bytes, field_offset=26, value=value, width=2)


def _patch_zip64_local_extra(
    archive_bytes: bytes,
    *,
    compressed: int | None = None,
    uncompressed: int | None = None,
) -> bytes:
    """Replace one or both values in the local ZIP64 extra field."""
    extra_start, extra = _local_extra(archive_bytes)
    assert extra[:4] == b"\x01\x00\x10\x00", (
        "fixture should carry a 16-byte ZIP64 extra field"
    )
    if uncompressed is not None:
        archive_bytes = _patch(
            archive_bytes,
            offset=extra_start + _EXTRA_FIELD_HEADER_BYTES,
            value=uncompressed,
            width=_ZIP64_VALUE_BYTES,
        )
    if compressed is not None:
        archive_bytes = _patch(
            archive_bytes,
            offset=extra_start + _EXTRA_FIELD_HEADER_BYTES + _ZIP64_VALUE_BYTES,
            value=compressed,
            width=_ZIP64_VALUE_BYTES,
        )
    return archive_bytes


def _central_compressed_size(archive_bytes: bytes) -> int:
    """Return the first central record's compressed size."""
    central = _central_record(archive_bytes)
    return int.from_bytes(archive_bytes[central + 20 : central + 24], "little")


def _extend_compressed_size_past_region(archive_bytes: bytes) -> bytes:
    """Declare a compressed size that runs past the central directory."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    data_start = _member_data_start(archive_bytes, local)
    return _patch(
        archive_bytes,
        offset=central + 20,
        value=central - data_start + 1,
        width=4,
    )


def _record_length(archive_bytes: bytes | bytearray, cursor: int) -> int:
    """Return the on-disk length of the central record at *cursor*."""
    name_length = int.from_bytes(archive_bytes[cursor + 28 : cursor + 30], "little")
    extra_length = int.from_bytes(archive_bytes[cursor + 30 : cursor + 32], "little")
    comment_length = int.from_bytes(archive_bytes[cursor + 32 : cursor + 34], "little")
    return 46 + name_length + extra_length + comment_length


def _patch_second_local_crc(archive_bytes: bytes) -> bytes:
    """Replace the second member's local CRC with zero."""
    first_central = _central_record(archive_bytes)
    second_central = first_central + _record_length(archive_bytes, first_central)
    local = int.from_bytes(
        archive_bytes[second_central + 42 : second_central + 46],
        "little",
    )
    return _patch(archive_bytes, offset=local + 14, value=0, width=4)


def _patch_zip64_extra_size(archive_bytes: bytes, size: int) -> bytes:
    """Replace the local ZIP64 extra field's data size."""
    extra_start, extra = _local_extra(archive_bytes)
    assert extra[:2] == b"\x01\x00", "fixture should carry a ZIP64 extra field"
    return _patch(archive_bytes, offset=extra_start + 2, value=size, width=2)


def _truncate_first_header_to_next_member(archive_bytes: bytes) -> bytes:
    """Place the first local header ten bytes before the second one."""
    patched = bytearray(archive_bytes)
    first_central = _central_record(patched)
    second_local = patched.find(_LOCAL_SIGNATURE, 4)
    assert second_local > 0, "fixture should hold two local headers"
    header = second_local - 10
    patched[header : header + 4] = _LOCAL_SIGNATURE
    patched[first_central + 42 : first_central + 46] = header.to_bytes(4, "little")
    return bytes(patched)


def _patch_zip64_extra_id(archive_bytes: bytes, value: int) -> bytes:
    """Replace the local ZIP64 extra field's identifier."""
    extra_start, extra = _local_extra(archive_bytes)
    assert extra[:2] == b"\x01\x00", "fixture should carry a ZIP64 extra field"
    return _patch(archive_bytes, offset=extra_start, value=value, width=2)


def _patch_descriptor_field(
    archive_bytes: bytes,
    *,
    field: typ.Literal["crc", "compressed", "uncompressed"],
    value: int,
    zip64: bool,
) -> bytes:
    """Replace one field in a signed data descriptor."""
    start = _descriptor_start(archive_bytes)
    assert archive_bytes[start : start + 4] == _DESCRIPTOR_SIGNATURE, (
        "fixture descriptor should carry the optional signature"
    )
    size_width = _ZIP64_VALUE_BYTES if zip64 else 4
    field_width = 4 if field == "crc" else size_width
    offsets = {"crc": 4, "compressed": 8, "uncompressed": 8 + size_width}
    return _patch(
        archive_bytes,
        offset=start + offsets[field],
        value=value,
        width=field_width,
    )


def _remove_descriptor(archive_bytes: bytes) -> bytes:
    """Remove the member's complete data descriptor."""
    start = _descriptor_start(archive_bytes)
    return _remove_range(archive_bytes, start=start, end=_central_record(archive_bytes))


def _truncate_descriptor(archive_bytes: bytes, *, keep: int) -> bytes:
    """Keep only *keep* bytes of the member's data descriptor."""
    start = _descriptor_start(archive_bytes)
    return _remove_range(
        archive_bytes,
        start=start + keep,
        end=_central_record(archive_bytes),
    )


def _truncated_local_header_archive() -> bytes:
    """Build an archive whose last member has only ten header bytes."""
    archive_bytes = bytearray(_zip_bytes({"baseline.json": b"{}"}))
    central = _central_record(archive_bytes)
    header = central - 10
    archive_bytes[header : header + 4] = _LOCAL_SIGNATURE
    archive_bytes[central + 42 : central + 46] = header.to_bytes(4, "little")
    return bytes(archive_bytes)
