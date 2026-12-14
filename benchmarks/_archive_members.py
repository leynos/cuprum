"""Locate one artefact archive member's bounded data region.

The local header must agree with the central directory on the name,
compression method, descriptor flag, CRC, and sizes. When general-purpose
bit 3 is set, a data descriptor after the compressed data must repeat the
central CRC and sizes. Otherwise the local CRC and size fields must repeat
them. Local ZIP64 size fields are resolved through the local ZIP64 extra
field.
"""

from __future__ import annotations

import dataclasses as dc
import zipfile

from benchmarks._archive_descriptor import (
    DescriptorRegion,
    require_matching_descriptor,
)
from benchmarks._archive_zip64 import (
    ZIP64_SENTINEL_32,
    LocalSizeFields,
    require_local_zip64_field,
    resolve_local_sizes,
)

_LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"
_LOCAL_HEADER_BYTES = 30
_DATA_DESCRIPTOR_FLAG = 0x8
_ENCRYPTED_FLAG = 0x1
_COMPRESSED_PATCH_FLAG = 0x20
_STRONG_ENCRYPTION_FLAG = 0x40
_UNSUPPORTED_FLAGS = _ENCRYPTED_FLAG | _COMPRESSED_PATCH_FLAG | _STRONG_ENCRYPTION_FLAG
_UTF8_NAME_FLAG = 0x800
_SUPPORTED_COMPRESSION_METHODS = frozenset({
    zipfile.ZIP_STORED,
    zipfile.ZIP_DEFLATED,
})


@dc.dataclass(frozen=True, slots=True)
class _LocalHeader:
    """Fixed local-header fields plus the member data start offset."""

    flags: int
    method: int
    crc: int
    compressed_size: int
    uncompressed_size: int
    name_length: int
    extra_length: int
    data_start: int


def _require_supported_flags(member: zipfile.ZipInfo) -> None:
    """Reject encrypted or patched members."""
    if member.flag_bits & _UNSUPPORTED_FLAGS:
        msg = (
            f"archive member {member.filename!r} is encrypted or uses an "
            "unsupported patched-data flag"
        )
        raise ValueError(msg)


def _require_supported_method(member: zipfile.ZipInfo) -> None:
    """Reject compression methods without a bounded reader."""
    if member.compress_type not in _SUPPORTED_COMPRESSION_METHODS:
        msg = (
            f"archive member {member.filename!r} uses unsupported compression "
            f"method {member.compress_type}"
        )
        raise ValueError(msg)


def require_supported_compression(member: zipfile.ZipInfo) -> None:
    """Reject encrypted or patched members and methods without a bounded reader.

    Parameters
    ----------
    member : zipfile.ZipInfo
        Central-directory record to validate.

    Raises
    ------
    ValueError
        If the member is encrypted, uses a patched-data flag, or declares a
        compression method without a bounded reader.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise for the public contract.
    _require_supported_flags(member)
    _require_supported_method(member)


def _read_local_header(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    *,
    data_end: int,
) -> _LocalHeader:
    """Parse the fixed local header after bounding it inside the member region."""
    header = member.header_offset
    if header + _LOCAL_HEADER_BYTES > min(data_end, len(archive_bytes)):
        msg = f"archive member {member.filename!r} has a truncated local header"
        raise zipfile.BadZipFile(msg)
    if archive_bytes[header : header + 4] != _LOCAL_HEADER_SIGNATURE:
        msg = f"archive member {member.filename!r} has a malformed local header"
        raise zipfile.BadZipFile(msg)
    flags = int.from_bytes(archive_bytes[header + 6 : header + 8], "little")
    method = int.from_bytes(archive_bytes[header + 8 : header + 10], "little")
    crc = int.from_bytes(archive_bytes[header + 14 : header + 18], "little")
    compressed_size = int.from_bytes(archive_bytes[header + 18 : header + 22], "little")
    uncompressed_size = int.from_bytes(
        archive_bytes[header + 22 : header + 26],
        "little",
    )
    name_length = int.from_bytes(archive_bytes[header + 26 : header + 28], "little")
    extra_length = int.from_bytes(archive_bytes[header + 28 : header + 30], "little")
    data_start = header + _LOCAL_HEADER_BYTES + name_length + extra_length
    # Name and extra fields are read only after this bound: a length that
    # runs past the member region describes a truncated header, not data.
    if data_start > data_end:
        msg = f"archive member {member.filename!r} has a truncated local header"
        raise zipfile.BadZipFile(msg)
    return _LocalHeader(
        flags=flags,
        method=method,
        crc=crc,
        compressed_size=compressed_size,
        uncompressed_size=uncompressed_size,
        name_length=name_length,
        extra_length=extra_length,
        data_start=data_start,
    )


def _decode_local_name(data: bytes, flags: int) -> str:
    """Decode a local-header name with the ZIP general-purpose rules."""
    encoding = "utf-8" if flags & _UTF8_NAME_FLAG else "cp437"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        msg = "archive member has an undecodable local name"
        raise zipfile.BadZipFile(msg) from exc


def _require_matching_local_name(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    header: _LocalHeader,
) -> None:
    """Reject a local header whose name differs from the central directory."""
    name_start = member.header_offset + _LOCAL_HEADER_BYTES
    local_name = archive_bytes[name_start : name_start + header.name_length]
    if _decode_local_name(local_name, header.flags) != member.orig_filename:
        msg = f"archive member {member.filename!r} has a mismatched local name"
        raise zipfile.BadZipFile(msg)


def _require_matching_local_method(
    member: zipfile.ZipInfo,
    header: _LocalHeader,
) -> None:
    """Reject unsupported local flags or a mismatched compression method."""
    if header.flags & _UNSUPPORTED_FLAGS:
        msg = (
            f"archive member {member.filename!r} has an unsupported flag in its "
            "local header"
        )
        raise ValueError(msg)
    if header.method != member.compress_type:
        msg = f"archive member {member.filename!r} has mismatched compression methods"
        raise zipfile.BadZipFile(msg)


def _require_matching_descriptor_flag(
    member: zipfile.ZipInfo,
    header: _LocalHeader,
) -> None:
    """Reject local and central descriptor flags that disagree."""
    if (header.flags ^ member.flag_bits) & _DATA_DESCRIPTOR_FLAG:
        msg = f"archive member {member.filename!r} has mismatched descriptor flags"
        raise zipfile.BadZipFile(msg)


def _require_matching_local_metadata(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    header: _LocalHeader,
    fields: LocalSizeFields,
) -> None:
    """Reject local CRC or sizes that differ from the central record."""
    if header.crc != member.CRC:
        msg = f"archive member {member.filename!r} has a mismatched local CRC"
        raise zipfile.BadZipFile(msg)
    compressed, uncompressed = resolve_local_sizes(archive_bytes, member, fields)
    if (compressed, uncompressed) != (member.compress_size, member.file_size):
        uses_zip64 = ZIP64_SENTINEL_32 in {
            header.compressed_size,
            header.uncompressed_size,
        }
        kind = "ZIP64 local sizes" if uses_zip64 else "local sizes"
        msg = f"archive member {member.filename!r} has mismatched {kind}"
        raise zipfile.BadZipFile(msg)


def member_data(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    *,
    data_end: int,
) -> memoryview:
    """Return a bounded view of *member*'s compressed data.

    Parameters
    ----------
    archive_bytes : bytes
        Raw archive bytes holding the local header and member data.
    member : zipfile.ZipInfo
        Central-directory entry whose local header must agree.
    data_end : int
        Exclusive upper bound for the member's compressed data; it is the
        next local header or the central directory, whichever comes first.

    Returns
    -------
    memoryview
        A read-only view of the member's compressed bytes.

    Raises
    ------
    ValueError
        If the local header carries an unsupported flag.
    zipfile.BadZipFile
        If the local header, descriptor flag, metadata, data descriptor, name,
        method, or member range is inconsistent.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers preserve these errors.
    header = _read_local_header(archive_bytes, member, data_end=data_end)
    _require_matching_descriptor_flag(member, header)
    _require_matching_local_method(member, header)
    _require_matching_local_name(archive_bytes, member, header)
    end = header.data_start + member.compress_size
    if end > data_end:
        msg = f"archive member {member.filename!r} extends past its member region"
        raise zipfile.BadZipFile(msg)
    fields = LocalSizeFields(
        compressed=header.compressed_size,
        uncompressed=header.uncompressed_size,
        extra_start=header.data_start - header.extra_length,
        extra_end=header.data_start,
    )
    if header.flags & _DATA_DESCRIPTOR_FLAG:
        require_local_zip64_field(archive_bytes, member, fields)
        require_matching_descriptor(
            archive_bytes,
            member,
            DescriptorRegion(
                start=end,
                data_end=data_end,
                zip64=ZIP64_SENTINEL_32
                in {header.compressed_size, header.uncompressed_size},
            ),
        )
    else:
        _require_matching_local_metadata(archive_bytes, member, header, fields)
    return memoryview(archive_bytes)[header.data_start : end]
