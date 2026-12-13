"""Archive builders for streamed-member and descriptor extraction tests.

These fixtures construct complete archives whose members are streamed or carry
data descriptors, including member-level ZIP64 local sizes.
"""

from __future__ import annotations

import dataclasses as dc
import io
import struct
import zipfile
import zlib

from cuprum.unittests._artefact_archive_header_support import (
    _central_record,
    _descriptor_start,
    _local_extra,
)
from cuprum.unittests._artefact_archive_support import (
    _local_header_offset,
    _UnseekableSink,
)

_DESCRIPTOR_SIGNATURE = b"PK\x07\x08"
_DESCRIPTOR_FLAG = 0x8
_ZIP64_SENTINEL = 0xFFFFFFFF
_EXTRA_FIELD_HEADER_BYTES = 4
_ZIP64_VALUE_BYTES = 8


def _assert_local_sizes(
    archive_bytes: bytes, *, compressed: int, uncompressed: int
) -> None:
    """Assert the local size fields carry the supplied values."""
    central = _central_record(archive_bytes)
    local = _local_header_offset(archive_bytes, central)
    assert (
        int.from_bytes(archive_bytes[local + 18 : local + 22], "little") == compressed
    ), "fixture local compressed size should match the expected sentinel"
    assert (
        int.from_bytes(archive_bytes[local + 22 : local + 26], "little") == uncompressed
    ), "fixture local uncompressed size should match the expected sentinel"


def _assert_signed_descriptor(archive_bytes: bytes, *, width: int) -> None:
    """Assert the member carries one signed descriptor of *width* bytes."""
    start = _descriptor_start(archive_bytes)
    assert archive_bytes[start : start + 4] == _DESCRIPTOR_SIGNATURE, (
        "fixture descriptor should carry the optional signature"
    )
    assert _central_record(archive_bytes) - start == 4 + 4 + 2 * width, (
        "fixture descriptor should fill the gap before the central directory"
    )


def zip64_descriptor_archive(
    *,
    name: str = "streamed-zip64.json",
    data: bytes = b'{"zip64": true}',
) -> bytes:
    """Build a streamed archive whose member uses ZIP64 descriptor sizes.

    Parameters
    ----------
    name : str
        Member name recorded in the archive.
    data : bytes
        Uncompressed member contents.

    Returns
    -------
    bytes
        A complete ZIP archive whose local sizes are ``0xFFFFFFFF`` and whose
        data descriptor uses eight-byte sizes.
    """
    sink = _UnseekableSink()
    with (
        zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED) as archive,
        archive.open(name, "w", force_zip64=True) as member,
    ):
        member.write(data)
    archive_bytes = sink.getvalue()
    _assert_local_sizes(
        archive_bytes,
        compressed=_ZIP64_SENTINEL,
        uncompressed=_ZIP64_SENTINEL,
    )
    _assert_signed_descriptor(archive_bytes, width=_ZIP64_VALUE_BYTES)
    return archive_bytes


def zip64_local_header_archive(
    *,
    name: str = "local-zip64.json",
    data: bytes = b'{"local": true}',
) -> bytes:
    """Build a seekable archive whose local sizes use the ZIP64 extra field.

    Parameters
    ----------
    name : str
        Member name recorded in the archive.
    data : bytes
        Uncompressed member contents.

    Returns
    -------
    bytes
        A complete ZIP archive with ``0xFFFFFFFF`` local size fields and a
        local ZIP64 extra field holding the real sizes.
    """
    buffer = io.BytesIO()
    with (
        zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive,
        archive.open(name, "w", force_zip64=True) as member,
    ):
        member.write(data)
    archive_bytes = buffer.getvalue()
    _assert_local_sizes(
        archive_bytes,
        compressed=_ZIP64_SENTINEL,
        uncompressed=_ZIP64_SENTINEL,
    )
    central = _central_record(archive_bytes)
    flags = int.from_bytes(archive_bytes[central + 8 : central + 10], "little")
    assert not flags & _DESCRIPTOR_FLAG, (
        "the seekable fixture should carry no data descriptor"
    )
    _, extra = _local_extra(archive_bytes)
    assert extra[:_EXTRA_FIELD_HEADER_BYTES] == b"\x01\x00\x10\x00", (
        "fixture should carry a 16-byte ZIP64 extra field"
    )
    return archive_bytes


def _streamed_local_header(name: bytes, flags: int) -> bytes:
    """Build a local header and name for a streamed member."""
    return (
        struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            20,
            flags,
            zipfile.ZIP_DEFLATED,
            0,
            0,
            0,
            0,
            0,
            len(name),
            0,
        )
        + name
    )


@dc.dataclass(frozen=True, slots=True)
class _StreamedCentral:
    """Fields of a hand-built central record for a streamed member."""

    name: bytes
    flags: int
    checksum: int
    compressed_size: int
    content_size: int


def _streamed_central_record(record: _StreamedCentral) -> bytes:
    """Build a central record for a streamed member."""
    return (
        struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            20,
            20,
            record.flags,
            zipfile.ZIP_DEFLATED,
            0,
            0,
            record.checksum,
            record.compressed_size,
            record.content_size,
            len(record.name),
            0,
            0,
            0,
            0,
            0,
            0,
        )
        + record.name
    )


def _single_member_eocd(central_size: int, central_offset: int) -> bytes:
    """Build an end record for a single-member archive."""
    return struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        central_size,
        central_offset,
        0,
    )


def unsigned_descriptor_archive(
    *,
    name: bytes = b"unsigned.json",
    content: bytes = b'{"unsigned": true}',
) -> bytes:
    """Build a streamed member whose data descriptor omits the signature.

    Parameters
    ----------
    name : bytes
        Encoded member name.
    content : bytes
        Uncompressed member contents.

    Returns
    -------
    bytes
        A complete ZIP archive with a four-byte, unsigned descriptor.
    """
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = compressor.compress(content) + compressor.flush()
    checksum = zlib.crc32(content)
    flags = _DESCRIPTOR_FLAG
    local = _streamed_local_header(name, flags)
    descriptor = struct.pack("<III", checksum, len(compressed), len(content))
    central = _streamed_central_record(
        _StreamedCentral(
            name=name,
            flags=flags,
            checksum=checksum,
            compressed_size=len(compressed),
            content_size=len(content),
        )
    )
    eocd = _single_member_eocd(
        len(central),
        len(local) + len(compressed) + len(descriptor),
    )
    return local + compressed + descriptor + central + eocd


def streamed_stored_archive(
    *,
    name: str = "stored.json",
    data: bytes = b'{"stored": true}',
) -> bytes:
    """Build a STORED member written with a data descriptor.

    Parameters
    ----------
    name : str
        Member name recorded in the archive.
    data : bytes
        Uncompressed member contents.

    Returns
    -------
    bytes
        A complete ZIP archive whose STORED member carries a four-byte
        descriptor.
    """
    sink = _UnseekableSink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(name, data)
    return sink.getvalue()


def streamed_directory_archive() -> bytes:
    """Build a streamed directory entry with a data descriptor.

    Returns
    -------
    bytes
        A complete ZIP archive containing one directory entry.
    """
    sink = _UnseekableSink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("dir/", b"")
    return sink.getvalue()


_SIGNATURE_CRC_CONTENT = b"\xac\x0a\x7a\xd5"


def signature_crc_descriptor_archive() -> bytes:
    """Build an unsigned descriptor whose CRC equals the signature value.

    Returns
    -------
    bytes
        A complete ZIP archive whose unsigned descriptor's first four bytes
        are both the CRC-32 and the optional signature value ``0x08074B50``.
    """
    assert zlib.crc32(_SIGNATURE_CRC_CONTENT) == 0x08074B50, (
        "fixture content must carry the descriptor signature as its CRC"
    )
    return unsigned_descriptor_archive(
        name=b"collision.bin",
        content=_SIGNATURE_CRC_CONTENT,
    )
