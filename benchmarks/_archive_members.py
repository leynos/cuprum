"""Locate and validate one artefact archive member's data region.

The local header must agree with the central directory, the compressed data
must stay inside the member's region, and a member that sets the data
descriptor flag must carry a descriptor whose values match the central record.
"""

from __future__ import annotations

import struct
import zipfile

_LOCAL_HEADER_SIGNATURE = b"PK\x03\x04"
_LOCAL_HEADER_BYTES = 30
_ENCRYPTED_FLAG = 0x1
_COMPRESSED_PATCH_FLAG = 0x20
_STRONG_ENCRYPTION_FLAG = 0x40
_UNSUPPORTED_FLAGS = _ENCRYPTED_FLAG | _COMPRESSED_PATCH_FLAG | _STRONG_ENCRYPTION_FLAG
_UTF8_NAME_FLAG = 0x800
_DATA_DESCRIPTOR_FLAG = 0x8
_DATA_DESCRIPTOR_SIGNATURE = b"PK\x07\x08"
_DATA_DESCRIPTOR_BYTES = 12
_DATA_DESCRIPTOR_SIGNATURE_BYTES = 16
_SUPPORTED_COMPRESSION_METHODS = frozenset({
    zipfile.ZIP_STORED,
    zipfile.ZIP_DEFLATED,
})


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
    *,
    name_length: int,
) -> None:
    """Reject a local header whose name differs from the central directory."""
    name_start = member.header_offset + _LOCAL_HEADER_BYTES
    local_name = archive_bytes[name_start : name_start + name_length]
    local_flags = int.from_bytes(
        archive_bytes[member.header_offset + 6 : member.header_offset + 8],
        "little",
    )
    if _decode_local_name(local_name, local_flags) != member.orig_filename:
        msg = f"archive member {member.filename!r} has a mismatched local name"
        raise zipfile.BadZipFile(msg)


def _require_matching_local_method(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
) -> int:
    """Reject unsupported local flags or a mismatched method; return the flags."""
    local_flags = int.from_bytes(
        archive_bytes[member.header_offset + 6 : member.header_offset + 8],
        "little",
    )
    if local_flags & _UNSUPPORTED_FLAGS:
        msg = (
            f"archive member {member.filename!r} has an unsupported flag in its "
            "local header"
        )
        raise ValueError(msg)
    local_method = int.from_bytes(
        archive_bytes[member.header_offset + 8 : member.header_offset + 10],
        "little",
    )
    if local_method != member.compress_type:
        msg = f"archive member {member.filename!r} has mismatched compression methods"
        raise zipfile.BadZipFile(msg)
    return local_flags


def _require_matching_descriptor_flags(
    local_flags: int,
    member: zipfile.ZipInfo,
) -> None:
    """Reject a member whose local and central descriptor flags disagree."""
    if bool(local_flags & _DATA_DESCRIPTOR_FLAG) != bool(
        member.flag_bits & _DATA_DESCRIPTOR_FLAG
    ):
        msg = f"archive member {member.filename!r} has mismatched data-descriptor flags"
        raise zipfile.BadZipFile(msg)


def _require_matching_local_fields(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    local_flags: int,
) -> None:
    """Reject local CRC or sizes that disagree without a data descriptor."""
    if local_flags & _DATA_DESCRIPTOR_FLAG:
        return
    values = struct.unpack_from("<III", archive_bytes, member.header_offset + 14)
    expected = (member.CRC, member.compress_size, member.file_size)
    if values != expected:
        msg = f"archive member {member.filename!r} has mismatched local CRC or sizes"
        raise zipfile.BadZipFile(msg)


def _require_data_descriptor(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    *,
    descriptor_start: int,
    region_end: int,
) -> None:
    """Reject a member that sets the descriptor flag without a valid descriptor."""
    cursor = descriptor_start
    if (
        region_end - cursor >= _DATA_DESCRIPTOR_SIGNATURE_BYTES
        and archive_bytes[cursor : cursor + 4] == _DATA_DESCRIPTOR_SIGNATURE
    ):
        cursor += len(_DATA_DESCRIPTOR_SIGNATURE)
    if region_end - cursor < _DATA_DESCRIPTOR_BYTES:
        msg = f"archive member {member.filename!r} has no data descriptor"
        raise zipfile.BadZipFile(msg)
    values = struct.unpack_from("<III", archive_bytes, cursor)
    if values != (member.CRC, member.compress_size, member.file_size):
        msg = f"archive member {member.filename!r} has a mismatched data descriptor"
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
        If the local header, name, method, member range, or required data
        descriptor is inconsistent.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers preserve these errors.
    header = member.header_offset
    if archive_bytes[header : header + 4] != _LOCAL_HEADER_SIGNATURE:
        msg = f"archive member {member.filename!r} has a malformed local header"
        raise zipfile.BadZipFile(msg)
    if header + _LOCAL_HEADER_BYTES > data_end:
        msg = f"archive member {member.filename!r} has a truncated local header"
        raise zipfile.BadZipFile(msg)
    local_flags = _require_matching_local_method(archive_bytes, member)
    _require_matching_descriptor_flags(local_flags, member)
    _require_matching_local_fields(archive_bytes, member, local_flags)
    name_length = int.from_bytes(archive_bytes[header + 26 : header + 28], "little")
    extra_length = int.from_bytes(archive_bytes[header + 28 : header + 30], "little")
    _require_matching_local_name(archive_bytes, member, name_length=name_length)
    start = header + _LOCAL_HEADER_BYTES + name_length + extra_length
    end = start + member.compress_size
    if end > data_end:
        msg = f"archive member {member.filename!r} extends past its member region"
        raise zipfile.BadZipFile(msg)
    if member.flag_bits & _DATA_DESCRIPTOR_FLAG:
        _require_data_descriptor(
            archive_bytes,
            member,
            descriptor_start=end,
            region_end=data_end,
        )
    return memoryview(archive_bytes)[start:end]
