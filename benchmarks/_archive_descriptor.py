"""Validate the data descriptor that follows a streamed archive member.

When general-purpose bit 3 is set, the local header omits the CRC and sizes.
The descriptor after the compressed data must repeat the central record's
values, using four-byte sizes unless the local header marks a ZIP64 member.
The optional leading signature is accepted but not required.
"""

from __future__ import annotations

import dataclasses as dc
import zipfile

from benchmarks._archive_zip64 import ZIP64_VALUE_BYTES

_DATA_DESCRIPTOR_SIGNATURE = b"PK\x07\x08"


@dc.dataclass(frozen=True, slots=True)
class DescriptorRegion:
    """Bounds and size width of the data descriptor to validate.

    Attributes
    ----------
    start : int
        Offset immediately after the member's compressed data.
    data_end : int
        Exclusive upper bound of the member region.
    zip64 : bool
        Whether the descriptor sizes are eight bytes wide.
    """

    start: int
    data_end: int
    zip64: bool


def _parse(
    archive_bytes: bytes,
    start: int,
    *,
    width: int,
) -> tuple[int, int, int]:
    """Parse an unsigned CRC and size pair from *start*."""
    crc = int.from_bytes(archive_bytes[start : start + 4], "little")
    compressed = int.from_bytes(
        archive_bytes[start + 4 : start + 4 + width],
        "little",
    )
    uncompressed = int.from_bytes(
        archive_bytes[start + 4 + width : start + 4 + 2 * width],
        "little",
    )
    return crc, compressed, uncompressed


def _matches(
    archive_bytes: bytes,
    start: int,
    *,
    width: int,
    expected: tuple[int, int, int],
) -> bool:
    """Return whether the descriptor at *start* carries the expected values."""
    return _parse(archive_bytes, start, width=width) == expected


def _require_span(
    start: int,
    length: int,
    *,
    data_end: int,
    member: zipfile.ZipInfo,
) -> None:
    """Reject a descriptor field range that crosses the member bound."""
    if start + length > data_end:
        msg = f"archive member {member.filename!r} has a truncated data descriptor"
        raise zipfile.BadZipFile(msg)


def _expected(member: zipfile.ZipInfo) -> tuple[int, int, int]:
    """Return the central CRC and sizes a descriptor must repeat."""
    return member.CRC, member.compress_size, member.file_size


def _require_expected(
    archive_bytes: bytes,
    start: int,
    *,
    width: int,
    member: zipfile.ZipInfo,
) -> None:
    """Reject a descriptor whose values differ from the central record."""
    if not _matches(
        archive_bytes,
        start,
        width=width,
        expected=_expected(member),
    ):
        msg = (
            f"archive member {member.filename!r} has a data descriptor that "
            "disagrees with its central record"
        )
        raise zipfile.BadZipFile(msg)


def require_matching_descriptor(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    region: DescriptorRegion,
) -> None:
    """Reject a missing, truncated, or inconsistent data descriptor.

    Parameters
    ----------
    archive_bytes : bytes
        Raw archive bytes holding the member region.
    member : zipfile.ZipInfo
        Central-directory record that declares the expected values.
    region : DescriptorRegion
        Descriptor offset, member bound, and size width.

    Raises
    ------
    zipfile.BadZipFile
        If the descriptor is missing, truncated, or disagrees with the central
        record.
    """
    start = region.start
    if start + 4 > region.data_end:
        msg = f"archive member {member.filename!r} is missing its data descriptor"
        raise zipfile.BadZipFile(msg)
    width = ZIP64_VALUE_BYTES if region.zip64 else 4
    field_bytes = 4 + 2 * width
    expected = _expected(member)
    # Check the unsigned reading first. An unsigned descriptor whose CRC equals
    # the optional signature value has no extra four bytes and may end exactly
    # on the member boundary.
    if start + field_bytes <= region.data_end and _matches(
        archive_bytes,
        start,
        width=width,
        expected=expected,
    ):
        return
    if archive_bytes[start : start + 4] != _DATA_DESCRIPTOR_SIGNATURE:
        _require_span(start, field_bytes, data_end=region.data_end, member=member)
        msg = (
            f"archive member {member.filename!r} has a data descriptor that "
            "disagrees with its central record"
        )
        raise zipfile.BadZipFile(msg)
    _require_span(start + 4, field_bytes, data_end=region.data_end, member=member)
    _require_expected(archive_bytes, start + 4, width=width, member=member)
