"""Archive builders with locator-shaped or forged central file comments.

These fixtures construct legacy archives whose final comments contain a
locator signature, a forged ZIP64 end record, or a decoy directory.
"""

from __future__ import annotations

import io
import zipfile

from cuprum.unittests._artefact_archive_header_support import (
    _central_record,
    _eocd,
)
from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes
from cuprum.unittests._artefact_archive_zip64_support import (
    _zip64_end_record,
    _zip64_locator,
)

_ZIP64_LOCATOR_BYTES = 20


def fake_zip64_record_comment_archive() -> bytes:
    """Build a comment containing a fake ZIP64 end record and locator.

    Returns
    -------
    bytes
        A complete non-ZIP64 archive whose final file comment contains a
        self-consistent but forged ZIP64 end record and locator.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        info = zipfile.ZipInfo("fake-record.json")
        info.comment = b"\x00" * 76
        archive.writestr(info, b"A")
    archive_bytes = bytearray(buffer.getvalue())
    eocd = _eocd(archive_bytes)
    central = _central_record(archive_bytes)
    comment_start = central + 46 + len(b"fake-record.json")
    locator = eocd - 20
    archive_bytes[comment_start:locator] = _zip64_end_record(
        comment_start - central,
        central,
    )
    archive_bytes[locator:eocd] = _zip64_locator(comment_start)
    return bytes(archive_bytes)


def _decoy_directory() -> bytes:
    """Return a complete decoy central directory."""
    decoy = io.BytesIO()
    with zipfile.ZipFile(decoy, "w") as archive:
        archive.writestr("decoy.json", b"decoy")
    decoy_bytes = decoy.getvalue()
    decoy_eocd = _eocd(decoy_bytes)
    decoy_central = int.from_bytes(
        decoy_bytes[decoy_eocd + 16 : decoy_eocd + 20],
        "little",
    )
    return decoy_bytes[decoy_central:decoy_eocd]


def fake_complete_directory_comment_archive() -> bytes:
    """Build a comment holding a complete fake directory, record, and locator.

    Returns
    -------
    bytes
        A complete non-ZIP64 archive whose final file comment carries a
        well-formed decoy central directory followed by a forged ZIP64 end
        record and locator.
    """
    fake_directory = _decoy_directory()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("baseline.json")
        info.comment = bytes(len(fake_directory) + 76)
        archive.writestr(info, b"{}")
    archive_bytes = bytearray(buffer.getvalue())
    eocd = _eocd(archive_bytes)
    central = _central_record(archive_bytes)
    comment_start = central + 46 + len(b"baseline.json")
    record = comment_start + len(fake_directory)
    locator = eocd - 20
    assert record + 56 == locator, "fake directory and ZIP64 record should fit"
    archive_bytes[comment_start:record] = fake_directory
    archive_bytes[record:locator] = _zip64_end_record(
        len(fake_directory),
        comment_start,
    )
    archive_bytes[locator:eocd] = _zip64_locator(record)
    return bytes(archive_bytes)


def fake_decoy_start_comment_archive() -> bytes:
    """Build a comment whose forged record declares a decoy directory start.

    Returns
    -------
    bytes
        A valid legacy archive whose final comment holds a decoy directory, a
        forged ZIP64 record at ``eocd - 76``, and a forged locator whose record
        offset equals the end-record offset. The forged directory start differs
        from the classic directory start, so the start check rejects it.
    """
    fake_directory = _decoy_directory()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("baseline.json")
        info.comment = bytes(len(fake_directory) + 76)
        archive.writestr(info, b"{}")
    archive_bytes = bytearray(buffer.getvalue())
    eocd = _eocd(archive_bytes)
    central = _central_record(archive_bytes)
    comment_start = central + 46 + len(b"baseline.json")
    record = eocd - 76
    locator = eocd - 20
    assert comment_start + len(fake_directory) == record, (
        "decoy directory should fill the comment before the forged record"
    )
    archive_bytes[comment_start:record] = fake_directory
    archive_bytes[record:locator] = _zip64_end_record(
        len(fake_directory),
        eocd - len(fake_directory),
    )
    archive_bytes[locator:eocd] = _zip64_locator(eocd)
    return bytes(archive_bytes)


def locator_outside_comment_archive() -> bytes:
    """Build an archive with a locator signature outside any file comment.

    Returns
    -------
    bytes
        A complete legacy archive whose final record has no comment, with a
        locator signature planted in the bytes before the end record.
    """
    archive_bytes = bytearray(_zip_bytes({"baseline.json": b"{}"}))
    eocd = _eocd(archive_bytes)
    archive_bytes[eocd - _ZIP64_LOCATOR_BYTES : eocd - 16] = b"PK\x06\x07"
    return bytes(archive_bytes)


def locator_like_comment_archive() -> bytes:
    """Build an archive whose central file comment ends with a locator.

    Returns
    -------
    bytes
        A complete non-ZIP64 archive whose 20 bytes before the end record are
        a locator signature followed by a zero disk number, a zero record
        offset, and a single-disk count.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo("baseline.json")
        info.comment = _zip64_locator(0)
        archive.writestr(info, b"{}")
    archive_bytes = buffer.getvalue()
    eocd = _eocd(archive_bytes)
    assert archive_bytes[eocd - _ZIP64_LOCATOR_BYTES : eocd - 16] == b"PK\x06\x07", (
        "fixture comment should end with the locator signature"
    )
    return archive_bytes
