"""Regression tests for malformed benchmark artefact archives.

These cases pin the bounded reader's rejection of understated, truncated,
corrupted, encrypted, and boundary-crossing members, and the translation of
zlib failures into the documented ZIP error type.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ
import zipfile
import zlib

import pytest

from cuprum.unittests._artefact_archive_support import (
    _local_header_offset,
    _member_data_start,
    assert_extraction_rejected,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def _patch_declared_size(
    archive_bytes: bytes,
    *,
    filename: bytes,
    declared_size: int,
    declared_crc: int,
) -> bytes:
    """Rewrite one member's declared size and CRC in both ZIP headers."""
    patched = bytearray(archive_bytes)
    central = patched.find(b"PK\x01\x02")
    assert central >= 0, "fixture should contain a central directory record"
    name_start = central + 46
    assert bytes(patched[name_start : name_start + len(filename)]) == filename, (
        "central record should name the member"
    )
    patched[central + 16 : central + 20] = declared_crc.to_bytes(4, "little")
    patched[central + 24 : central + 28] = declared_size.to_bytes(4, "little")
    local = int.from_bytes(patched[central + 42 : central + 46], "little")
    assert bytes(patched[local : local + 4]) == b"PK\x03\x04", (
        "local header should carry the signature"
    )
    patched[local + 14 : local + 18] = declared_crc.to_bytes(4, "little")
    patched[local + 22 : local + 26] = declared_size.to_bytes(4, "little")
    return bytes(patched)


def test_extract_rejects_an_understated_real_member(
    tmp_path: pth.Path,
) -> None:
    """A member that expands past its declaration is rejected."""
    content = b"a" * (64 * 1024)
    archive_bytes = _zip_bytes({"understated.json": content})
    assert len(archive_bytes) < 4096, "fixture should be a small archive"
    declared_size = 1024
    archive_bytes = _patch_declared_size(
        archive_bytes,
        filename=b"understated.json",
        declared_size=declared_size,
        declared_crc=zlib.crc32(content[:declared_size]),
    )

    assert_extraction_rejected(
        tmp_path,
        archive_bytes,
        limits=_limits(max_member_bytes=4096, max_total_bytes=8192),
        match="expands beyond",
        error=zipfile.BadZipFile,
    )


def _central_record(archive_bytes: bytearray) -> int:
    """Return the first central-directory record's offset."""
    central = archive_bytes.find(b"PK\x01\x02")
    assert central >= 0, "fixture should contain a central directory record"
    return central


def _truncate_deflate(archive_bytes: bytearray) -> None:
    """Shorten the declared compressed size to truncate the stream."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[central + 20 : central + 24] = (4).to_bytes(4, "little")
    archive_bytes[local + 18 : local + 22] = (4).to_bytes(4, "little")


def _corrupt_crc(archive_bytes: bytearray) -> None:
    """Replace the member CRC with a mismatching value."""
    central = _central_record(archive_bytes)
    archive_bytes[central + 16 : central + 20] = (0).to_bytes(4, "little")
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[local + 14 : local + 18] = (0).to_bytes(4, "little")


def _mismatch_stored_sizes(archive_bytes: bytearray) -> None:
    """Declare a STORED member smaller than its data."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[central + 24 : central + 28] = (1024).to_bytes(4, "little")
    archive_bytes[local + 22 : local + 26] = (1024).to_bytes(4, "little")


def _mark_encrypted(archive_bytes: bytearray) -> None:
    """Set the encryption flag in both headers."""
    central = _central_record(archive_bytes)
    archive_bytes[central + 8 : central + 10] = (1).to_bytes(2, "little")
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[local + 6 : local + 8] = (1).to_bytes(2, "little")


def _corrupt_stored_payload(archive_bytes: bytearray) -> None:
    """Flip a STORED payload byte without changing the declared sizes."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    data_start = _member_data_start(archive_bytes, local)
    archive_bytes[data_start] ^= 0xFF


def _mismatch_local_name(archive_bytes: bytearray) -> None:
    """Change the local filename without touching the central directory."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[local + 30] = ord("b")


def _clear_local_utf8_flag(archive_bytes: bytearray) -> None:
    """Clear the UTF-8 filename flag in the local header only."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[local + 6 : local + 8] = (0).to_bytes(2, "little")


def _set_compressed_patch_flag(archive_bytes: bytearray) -> None:
    """Set the compressed-patched-data flag in both headers."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    for offset in (central + 8, local + 6):
        flags = int.from_bytes(archive_bytes[offset : offset + 2], "little")
        archive_bytes[offset : offset + 2] = (flags | 0x20).to_bytes(2, "little")


def _mismatch_local_method(archive_bytes: bytearray) -> None:
    """Declare a different compression method in the local header."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[local + 8 : local + 10] = (0).to_bytes(2, "little")


def _set_local_patch_flag(archive_bytes: bytearray) -> None:
    """Set the compressed-patched-data flag in the local header only."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    flags = int.from_bytes(archive_bytes[local + 6 : local + 8], "little")
    archive_bytes[local + 6 : local + 8] = (flags | 0x20).to_bytes(2, "little")


def _corrupt_central_name_encoding(archive_bytes: bytearray) -> None:
    """Mark the central name as UTF-8 and make it undecodable."""
    central = _central_record(archive_bytes)
    flags = int.from_bytes(archive_bytes[central + 8 : central + 10], "little")
    archive_bytes[central + 8 : central + 10] = (flags | 0x800).to_bytes(2, "little")
    archive_bytes[central + 46] = 0xFF


@dc.dataclass(frozen=True, slots=True)
class _MalformedMember:
    """Describe one malformed-member fixture and its expected rejection."""

    compression: int
    mutate: cabc.Callable[[bytearray], None]
    match: str
    error: type[Exception]
    name: str = "member.json"


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_truncate_deflate,
                match="truncated",
                error=zipfile.BadZipFile,
            ),
            id="truncated-deflate",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_corrupt_crc,
                match="bad CRC",
                error=zipfile.BadZipFile,
            ),
            id="bad-crc",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_STORED,
                mutate=_mismatch_stored_sizes,
                match="inconsistent STORED",
                error=zipfile.BadZipFile,
            ),
            id="stored-size-mismatch",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_STORED,
                mutate=_corrupt_stored_payload,
                match="bad CRC",
                error=zipfile.BadZipFile,
            ),
            id="stored-corrupt-payload",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_mismatch_local_name,
                match="mismatched local name",
                error=zipfile.BadZipFile,
            ),
            id="local-name-mismatch",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_clear_local_utf8_flag,
                match="mismatched local name",
                error=zipfile.BadZipFile,
                name="café.json",
            ),
            id="local-name-encoding-mismatch",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_mismatch_local_method,
                match="mismatched compression methods",
                error=zipfile.BadZipFile,
            ),
            id="local-method-mismatch",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_set_compressed_patch_flag,
                match="encrypted or uses",
                error=ValueError,
            ),
            id="compressed-patch-flag",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_set_local_patch_flag,
                match="local header",
                error=ValueError,
            ),
            id="local-patch-flag",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_corrupt_central_name_encoding,
                match="undecodable name",
                error=zipfile.BadZipFile,
            ),
            id="undecodable-central-name",
        ),
        pytest.param(
            _MalformedMember(
                compression=zipfile.ZIP_DEFLATED,
                mutate=_mark_encrypted,
                match="encrypted",
                error=ValueError,
            ),
            id="encrypted",
        ),
    ],
)
def test_extract_rejects_malformed_members(
    tmp_path: pth.Path,
    case: _MalformedMember,
) -> None:
    """A structurally invalid member is rejected before publication."""
    archive_bytes = bytearray(
        _zip_bytes({case.name: b"a" * 4096}, compression=case.compression)
    )
    case.mutate(archive_bytes)

    assert_extraction_rejected(
        tmp_path,
        bytes(archive_bytes),
        limits=_limits(max_member_bytes=8192, max_total_bytes=8192),
        match=case.match,
        error=case.error,
    )


def test_extract_rejects_member_data_extending_into_the_directory(
    tmp_path: pth.Path,
) -> None:
    """A member range that crosses into the central directory is rejected."""
    archive_bytes = bytearray(_zip_bytes({"a.json": b"{}"}))
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    archive_bytes[central + 20 : central + 24] = central.to_bytes(4, "little")
    archive_bytes[local + 18 : local + 22] = central.to_bytes(4, "little")

    assert_extraction_rejected(
        tmp_path,
        bytes(archive_bytes),
        limits=_limits(),
        match="member region",
        error=zipfile.BadZipFile,
    )


def test_extract_rejects_member_data_overlapping_the_next_member(
    tmp_path: pth.Path,
) -> None:
    """A member range that crosses the next local header is rejected."""
    archive_bytes = bytearray(_zip_bytes({"a.json": b"aaaa", "b.json": b"bbbb"}))
    first_central = _central_record(archive_bytes)
    first_local = int.from_bytes(
        archive_bytes[first_central + 42 : first_central + 46],
        "little",
    )
    second_local = archive_bytes.find(b"PK\x03\x04", first_local + 4)
    assert second_local > first_local, "fixture should hold two local headers"
    data_start = _member_data_start(archive_bytes, first_local)
    overlap = second_local - data_start + 1
    archive_bytes[first_central + 20 : first_central + 24] = overlap.to_bytes(
        4,
        "little",
    )
    archive_bytes[first_local + 18 : first_local + 22] = overlap.to_bytes(
        4,
        "little",
    )

    assert_extraction_rejected(
        tmp_path,
        bytes(archive_bytes),
        limits=_limits(),
        match="member region",
        error=zipfile.BadZipFile,
    )
