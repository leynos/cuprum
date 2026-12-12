"""Bounded central-directory preflight for artefact ZIP archives.

``ZipFile`` allocates one ``ZipInfo`` per central-directory record, so a small
archive can declare an unbounded member list. This module parses the end and
central-directory records itself, walking the directory byte by byte with the
declared count and size, and rejecting the archive before ``ZipFile`` runs.
ZIP64 layouts are rejected outright; their extended invariants are tracked in
issue #788.
"""

from __future__ import annotations

import zipfile

_EOCD_SIGNATURE = b"PK\x05\x06"
_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
_EOCD_MIN_BYTES = 22
_EOCD_MAX_COMMENT_BYTES = 0xFFFF
_CENTRAL_DIRECTORY_RECORD_BYTES = 46
_ZIP64_SENTINEL_32 = 0xFFFFFFFF
_ZIP64_LOCATOR_SIGNATURE = b"PK\x06\x07"
_ZIP64_LOCATOR_BYTES = 20


def _locate_eocd(archive_bytes: bytes) -> int:
    """Return the offset of the archive's end-of-central-directory record."""
    search_start = max(
        0,
        len(archive_bytes) - (_EOCD_MIN_BYTES + _EOCD_MAX_COMMENT_BYTES),
    )
    offset = archive_bytes.rfind(_EOCD_SIGNATURE, search_start)
    if offset < 0:
        msg = "archive has no end-of-central-directory record"
        raise zipfile.BadZipFile(msg)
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
    return offset


def _has_zip64_locator(archive_bytes: bytes, eocd_offset: int) -> bool:
    """Return whether a ZIP64 locator precedes the end record.

    CPython selects the ZIP64 directory on the signature alone.

    TODO(#788): distinguish a locator from a central-directory file comment.

    Returns
    -------
    bool
        Whether the locator signature is present.
    """
    locator_offset = eocd_offset - _ZIP64_LOCATOR_BYTES
    if locator_offset < 0:
        return False
    return (
        archive_bytes[locator_offset : locator_offset + 4] == _ZIP64_LOCATOR_SIGNATURE
    )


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
    if _ZIP64_SENTINEL_32 in {directory_size, directory_offset} or _has_zip64_locator(
        archive_bytes, eocd_offset
    ):
        msg = "ZIP64 archives are not supported"
        raise ValueError(msg)
    # ZipFile tolerates data prepended before an otherwise valid archive by
    # shifting the recorded directory offset; mirror that layout adjustment.
    concat = eocd_offset - directory_size - directory_offset
    if concat < 0:
        msg = "archive central directory extends past its end record"
        raise zipfile.BadZipFile(msg)
    return directory_size, directory_offset + concat


def _require_directory_record(archive_bytes: bytes, cursor: int, end: int) -> None:
    """Reject a truncated or malformed central-directory record."""
    if archive_bytes[cursor : cursor + 4] != _CENTRAL_DIRECTORY_SIGNATURE:
        msg = "archive central directory is malformed"
        raise zipfile.BadZipFile(msg)
    if cursor + _CENTRAL_DIRECTORY_RECORD_BYTES > end:
        msg = "archive central directory is truncated"
        raise zipfile.BadZipFile(msg)


def _directory_record_length(archive_bytes: bytes, cursor: int) -> int:
    """Return the on-disk length of the directory record at *cursor*."""
    name_length = int.from_bytes(archive_bytes[cursor + 28 : cursor + 30], "little")
    extra_length = int.from_bytes(archive_bytes[cursor + 30 : cursor + 32], "little")
    comment_length = int.from_bytes(archive_bytes[cursor + 32 : cursor + 34], "little")
    return _CENTRAL_DIRECTORY_RECORD_BYTES + name_length + extra_length + comment_length


def require_directory_entry_count(archive_bytes: bytes, *, max_members: int) -> None:
    """Reject an oversized central directory before ZipFile allocates it.

    Parameters
    ----------
    archive_bytes : bytes
        Raw bytes of the downloaded ZIP archive.
    max_members : int
        Maximum number of central-directory records accepted.

    Raises
    ------
    ValueError
        If the archive declares more than *max_members* records.
    zipfile.BadZipFile
        If the end record or central directory is missing, truncated, or
        malformed.
    """
    eocd_offset = _locate_eocd(archive_bytes)
    directory_size, cursor = _directory_bounds(archive_bytes, eocd_offset)
    end = cursor + directory_size
    count = 0
    while cursor < end:
        _require_directory_record(archive_bytes, cursor, end)
        count += 1
        if count > max_members:
            msg = (
                f"archive declares {count} members, exceeding "
                f"the limit of {max_members}"
            )
            raise ValueError(msg)
        cursor += _directory_record_length(archive_bytes, cursor)
    if cursor != end:
        msg = "archive central directory is malformed"
        raise zipfile.BadZipFile(msg)


def central_directory_start(archive_bytes: bytes) -> int:
    """Return the offset where the archive's central directory begins.

    Parameters
    ----------
    archive_bytes : bytes
        Raw bytes of the downloaded ZIP archive.

    Returns
    -------
    int
        Effective start offset, adjusted for data prepended to the archive.

    Raises
    ------
    zipfile.BadZipFile
        If the archive's end or central-directory records are malformed.
    ValueError
        If the archive uses an unsupported ZIP64 layout.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise for the public contract.
    eocd_offset = _locate_eocd(archive_bytes)
    _, start = _directory_bounds(archive_bytes, eocd_offset)
    return start
