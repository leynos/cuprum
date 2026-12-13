"""Archive builders for ZIP64 layout and locator classification tests.

These fixtures construct genuine ZIP64 layouts, prefixed layouts whose legacy
reading overlaps them, and central file comments that mimic a locator or a
ZIP64 end record.
"""

from __future__ import annotations

import io
import struct
import zipfile

from cuprum.unittests._artefact_archive_header_support import (
    _eocd,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

_ZIP64_END_SIGNATURE = 0x06064B50
_ZIP64_END_RECORD_BYTES = 56
_ZIP64_LOCATOR_SIGNATURE = 0x07064B50
_ZIP64_LOCATOR_BYTES = 20


def _zip64_end_record(
    directory_size: int,
    directory_offset: int,
    *,
    extensible: bytes = b"",
) -> bytes:
    """Build a ZIP64 end-of-central-directory record."""
    return (
        struct.pack(
            "<IQHHIIQQQQ",
            _ZIP64_END_SIGNATURE,
            44 + len(extensible),
            45,
            45,
            0,
            0,
            1,
            1,
            directory_size,
            directory_offset,
        )
        + extensible
    )


def _zip64_locator(record_offset: int) -> bytes:
    """Build a single-disk ZIP64 locator."""
    return struct.pack("<IIQI", _ZIP64_LOCATOR_SIGNATURE, 0, record_offset, 1)


def zip64_layout_archive() -> bytes:
    """Build a non-sentinel archive carrying a genuine ZIP64 end record.

    Returns
    -------
    bytes
        A complete ZIP archive whose end record is followed by a ZIP64 end
        record and a ZIP64 locator.
    """
    archive_bytes = bytearray(_zip_bytes({"baseline.json": b"{}"}))
    eocd = _eocd(archive_bytes)
    central_size = int.from_bytes(archive_bytes[eocd + 12 : eocd + 16], "little")
    central_offset = int.from_bytes(archive_bytes[eocd + 16 : eocd + 20], "little")
    record = _zip64_end_record(central_size, central_offset)
    locator = _zip64_locator(eocd)
    assert len(record) == _ZIP64_END_RECORD_BYTES, "fixture record should be 56 bytes"
    assert len(locator) == _ZIP64_LOCATOR_BYTES, "fixture locator should be 20 bytes"
    return bytes(archive_bytes[:eocd]) + record + locator + bytes(archive_bytes[eocd:])


def prepended_zip64_layout_archive() -> bytes:
    """Build a genuine ZIP64 layout behind prepended data.

    Returns
    -------
    bytes
        A complete ZIP archive with a valid ZIP64 end record and locator,
        shifted by a prepended data prefix.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("baseline.json", b"{}")
    archive_bytes = bytearray(buffer.getvalue())
    eocd = _eocd(archive_bytes)
    directory_size = int.from_bytes(archive_bytes[eocd + 12 : eocd + 16], "little")
    directory_offset = int.from_bytes(archive_bytes[eocd + 16 : eocd + 20], "little")
    record = _zip64_end_record(directory_size, directory_offset)
    locator = _zip64_locator(eocd)
    archive_bytes[eocd:eocd] = record + locator
    return b"prefix-data-" + bytes(archive_bytes)


def _forged_comment_decoy_payload(directory_size: int) -> bytes:
    """Return member bytes holding a decoy central record."""
    decoy_header = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        directory_size - 46,
        0,
        0,
        0,
        0,
    )
    return b"A" * 40 + decoy_header + b"B" * 30


def _prefixed_archive_bytes(
    payload: bytes,
    *,
    name: str,
    comment_length: int,
) -> bytes:
    """Return a one-member legacy archive with the supplied comment length."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        info = zipfile.ZipInfo(name)
        info.comment = bytes(comment_length)
        archive.writestr(info, payload)
    return buffer.getvalue()


def ambiguous_prefixed_locator_comment_archive() -> tuple[bytes, bytes]:
    """Build a prefixed legacy archive with a forged locator in its comment.

    The decoy central record starts in member data and ends where the real
    directory ends, so its shifted bounds satisfy the locator arithmetic while
    the forged end record and locator remain inside the final file comment.

    Returns
    -------
    tuple[bytes, bytes]
        The prefixed archive and the payload stored in its member.
    """
    name = b"baseline.json"
    comment_length = 76
    directory_size = 46 + len(name) + comment_length
    payload = _forged_comment_decoy_payload(directory_size)
    archive_bytes = bytearray(
        _prefixed_archive_bytes(
            payload,
            name=name.decode(),
            comment_length=comment_length,
        )
    )
    eocd = _eocd(archive_bytes)
    size = int.from_bytes(archive_bytes[eocd + 12 : eocd + 16], "little")
    offset = int.from_bytes(archive_bytes[eocd + 16 : eocd + 20], "little")
    assert size == directory_size, "fixture directory should hold one record"
    record = eocd - 76
    locator = eocd - 20
    archive_bytes[record:locator] = _zip64_end_record(size, offset)
    archive_bytes[locator:eocd] = _zip64_locator(eocd)
    return b"P" * 128 + bytes(archive_bytes), payload


def _zip64_prefixed_bytes(
    base: bytes,
    *,
    prefix: bytes,
    extensible: bytes = b"",
) -> bytearray:
    """Return a prefixed archive with a ZIP64 end record and locator."""
    eocd = _eocd(base)
    size = int.from_bytes(base[eocd + 12 : eocd + 16], "little")
    offset = int.from_bytes(base[eocd + 16 : eocd + 20], "little")
    extended = (
        base[:eocd]
        + _zip64_end_record(size, offset, extensible=extensible)
        + _zip64_locator(eocd)
        + base[eocd:]
    )
    return bytearray(prefix + extended)


def _write_overlapping_decoy(
    archive_bytes: bytearray,
    *,
    record_length: int,
) -> None:
    """Write a decoy directory over the legacy reading of the archive."""
    eocd = _eocd(archive_bytes)
    size = int.from_bytes(archive_bytes[eocd + 12 : eocd + 16], "little")
    walk_start = eocd - size
    decoy_name = b"decoy.json"
    comment_length = eocd - (walk_start + 46 + len(decoy_name))
    archive_bytes[walk_start : walk_start + 46] = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        len(decoy_name),
        0,
        comment_length,
        0,
        0,
        0,
        0,
    )
    name_start = walk_start + 46
    archive_bytes[name_start : name_start + len(decoy_name)] = decoy_name
    comment_start = name_start + len(decoy_name)
    record_start = eocd - _ZIP64_LOCATOR_BYTES - record_length
    archive_bytes[comment_start:record_start] = bytes(record_start - comment_start)


def overlapping_zip64_prefix_archive(
    *,
    extensible: bytes = b"",
    classic_offset_shift: int = 0,
) -> bytes:
    """Build a genuine ZIP64 layout whose legacy reading overlaps it.

    The classic end-record coordinates place the legacy walk 76 bytes into the
    genuine directory. A decoy record there parses to the end record, and its
    final comment covers the genuine locator, so only the genuine ZIP64
    interpretation distinguishes the archive from a legacy comment.

    Parameters
    ----------
    extensible : bytes
        Extensible data sector appended to the ZIP64 end record.
    classic_offset_shift : int
        Amount added to the classic end record's directory offset, leaving the
        ZIP64 record and locator coordinates unchanged.

    Returns
    -------
    bytes
        A prefixed archive that the standard reader opens as ZIP64.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("baseline.json")
        info.comment = bytes(200)
        archive.writestr(info, b"{}")
    archive_bytes = _zip64_prefixed_bytes(
        buffer.getvalue(),
        prefix=b"P" * 128,
        extensible=extensible,
    )
    _write_overlapping_decoy(
        archive_bytes,
        record_length=_ZIP64_END_RECORD_BYTES + len(extensible),
    )
    if classic_offset_shift:
        eocd = _eocd(archive_bytes)
        offset = int.from_bytes(archive_bytes[eocd + 16 : eocd + 20], "little")
        archive_bytes[eocd + 16 : eocd + 20] = (offset + classic_offset_shift).to_bytes(
            4, "little"
        )
    return bytes(archive_bytes)
