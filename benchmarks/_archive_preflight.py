"""Bounded central-directory preflight for artefact ZIP archives.

``ZipFile`` allocates one ``ZipInfo`` per central-directory record, so a small
archive can declare an unbounded member list. This module parses the end and
central-directory records itself, walking the directory byte by byte with the
declared count and size, and rejecting the archive before ``ZipFile`` runs.

The validated :class:`ArchiveLayout` is the single source of truth for both
parser construction and the bound of every member region. Archive-level ZIP64
layouts are rejected; a member may still encode its local sizes with the ZIP64
sentinel and a local extra field.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ
import zipfile

from benchmarks._archive_zip64 import ZIP64_SENTINEL_32
from benchmarks._archive_zip64_layout import (
    CENTRAL_DIRECTORY_RECORD_BYTES,
    CENTRAL_DIRECTORY_SIGNATURE,
    central_record_comment_range,
    has_locator,
    locator_comment_offset,
    require_locator_classified,
)

_EOCD_SIGNATURE = b"PK\x05\x06"
_EOCD_MIN_BYTES = 22
_EOCD_MAX_COMMENT_BYTES = 0xFFFF


@dc.dataclass(frozen=True, slots=True)
class ArchiveLayout:
    """Bounds of the archive's validated central directory.

    Attributes
    ----------
    directory_start : int
        Offset where the central directory begins.
    directory_size : int
        Length of the central directory in bytes.
    parser_comment_offset : int or None, optional
        Offset of a locator-shaped signature inside the final file comment, or
        ``None`` when the parser needs no sanitization.
    """

    directory_start: int
    directory_size: int
    parser_comment_offset: int | None = None


def _find_eocd_signature(archive_bytes: bytes) -> int:
    """Return the final end-of-central-directory signature offset."""
    search_start = max(
        0,
        len(archive_bytes) - (_EOCD_MIN_BYTES + _EOCD_MAX_COMMENT_BYTES),
    )
    offset = archive_bytes.rfind(_EOCD_SIGNATURE, search_start)
    if offset < 0:
        msg = "archive has no end-of-central-directory record"
        raise zipfile.BadZipFile(msg)
    return offset


def _require_eocd_complete(archive_bytes: bytes, offset: int) -> None:
    """Reject a truncated or ambiguous end record."""
    if offset + _EOCD_MIN_BYTES > len(archive_bytes):
        msg = "archive end-of-central-directory record is truncated"
        raise zipfile.BadZipFile(msg)
    comment_length = int.from_bytes(
        archive_bytes[offset + 20 : offset + 22],
        "little",
    )
    if offset + _EOCD_MIN_BYTES + comment_length != len(archive_bytes):
        # ZipFile follows the final signature, so falling back to an earlier
        # record would count a directory the reader never uses.
        msg = "archive end-of-central-directory records are ambiguous"
        raise zipfile.BadZipFile(msg)


def _locate_eocd(archive_bytes: bytes) -> int:
    """Return the offset of the archive's end-of-central-directory record."""
    offset = _find_eocd_signature(archive_bytes)
    _require_eocd_complete(archive_bytes, offset)
    return offset


def _reject_archive_level_zip64() -> typ.NoReturn:
    """Raise the unsupported archive-level ZIP64 error."""
    msg = "ZIP64 archives are not supported"
    raise ValueError(msg)


def _require_no_zip64_sentinels(directory_size: int, directory_offset: int) -> None:
    """Reject end-record directory fields that use the ZIP64 sentinel."""
    if ZIP64_SENTINEL_32 in {directory_size, directory_offset}:
        _reject_archive_level_zip64()


def _directory_bounds(archive_bytes: bytes, eocd_offset: int) -> tuple[int, int]:
    """Return the central directory's size and effective start offset."""
    directory_size = int.from_bytes(
        archive_bytes[eocd_offset + 12 : eocd_offset + 16],
        "little",
    )
    directory_offset = int.from_bytes(
        archive_bytes[eocd_offset + 16 : eocd_offset + 20],
        "little",
    )
    _require_no_zip64_sentinels(directory_size, directory_offset)
    # ZipFile tolerates data prepended before an otherwise valid archive by
    # shifting the recorded directory offset; mirror that layout adjustment.
    concat = eocd_offset - directory_size - directory_offset
    if concat < 0:
        msg = "archive central directory extends past its end record"
        raise zipfile.BadZipFile(msg)
    return directory_size, directory_offset + concat


def _require_directory_record(archive_bytes: bytes, cursor: int, end: int) -> None:
    """Reject a truncated or malformed central-directory record."""
    if archive_bytes[cursor : cursor + 4] != CENTRAL_DIRECTORY_SIGNATURE:
        msg = "archive central directory is malformed"
        raise zipfile.BadZipFile(msg)
    if cursor + CENTRAL_DIRECTORY_RECORD_BYTES > end:
        msg = "archive central directory is truncated"
        raise zipfile.BadZipFile(msg)


def _require_member_count(count: int, *, max_members: int) -> None:
    """Reject a directory whose member count exceeds the ceiling."""
    if count > max_members:
        msg = f"archive declares {count} members, exceeding the limit of {max_members}"
        raise ValueError(msg)


def _require_directory_entry_count(
    archive_bytes: bytes,
    layout: ArchiveLayout,
    *,
    max_members: int,
) -> tuple[int, int]:
    """Reject an oversized directory and return its final comment range."""
    end = layout.directory_start + layout.directory_size
    cursor = layout.directory_start
    comment_start = cursor
    comment_end = cursor
    count = 0
    while cursor < end:
        _require_directory_record(archive_bytes, cursor, end)
        count += 1
        _require_member_count(count, max_members=max_members)
        comment_start, comment_end = central_record_comment_range(
            archive_bytes,
            cursor,
        )
        cursor = comment_end
    if cursor != end:
        msg = "archive central directory is malformed"
        raise zipfile.BadZipFile(msg)
    return comment_start, comment_end


def preflight_archive(archive_bytes: bytes, *, max_members: int) -> ArchiveLayout:
    """Return the central-directory bounds after ZIP64 and count checks.

    Parameters
    ----------
    archive_bytes : bytes
        Raw bytes of the downloaded ZIP archive.
    max_members : int
        Maximum number of central-directory records accepted.

    Returns
    -------
    ArchiveLayout
        The validated central-directory start and size.

    Raises
    ------
    ValueError
        If the archive uses an unsupported ZIP64 layout or declares more than
        *max_members* records.
    zipfile.BadZipFile
        If the end record or central directory is missing, truncated, or
        malformed.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers propagate these errors.
    eocd_offset = _locate_eocd(archive_bytes)
    directory_size, directory_start = _directory_bounds(archive_bytes, eocd_offset)
    layout = ArchiveLayout(
        directory_start=directory_start,
        directory_size=directory_size,
    )
    try:
        comment_range = _require_directory_entry_count(
            archive_bytes,
            layout,
            max_members=max_members,
        )
    except zipfile.BadZipFile:
        # Genuine archive-level ZIP64 bytes do not form the legacy directory
        # this preflight walks. Classify that layout before reporting the
        # directory as malformed; comment content never reaches this branch.
        if has_locator(
            archive_bytes,
            eocd_offset,
            max_record_visits=max_members,
        ):
            _reject_archive_level_zip64()
        raise
    # A locator that is also a valid ZIP64 end-record reference makes the
    # archive ambiguous: the same bytes read as archive-level ZIP64 and as a
    # legacy comment. Prefer rejection so extraction cannot publish the
    # legacy interpretation of a file the standard reader opens as ZIP64.
    if has_locator(
        archive_bytes,
        eocd_offset,
        max_record_visits=max_members,
    ):
        _reject_archive_level_zip64()
    parser_comment_offset = locator_comment_offset(
        archive_bytes,
        eocd_offset,
        comment_range,
    )
    require_locator_classified(archive_bytes, eocd_offset, parser_comment_offset)
    return dc.replace(layout, parser_comment_offset=parser_comment_offset)
