"""Resolve ZIP64 local sizes for artefact archive members.

A member may encode its local sizes with the ZIP64 sentinel inside an
otherwise legacy archive. Extraction accepts that encoding within the existing
size limits and resolves both values through the local ZIP64 extra field.
Archive-level end-record and locator classification lives in
:mod:`benchmarks._archive_zip64_layout`.
"""

from __future__ import annotations

import dataclasses as dc
import zipfile

ZIP64_SENTINEL_32 = 0xFFFFFFFF
ZIP64_VALUE_BYTES = 8
_ZIP64_EXTRA_FIELD_ID = 0x0001
_EXTRA_FIELD_HEADER_BYTES = 4


@dc.dataclass(frozen=True, slots=True)
class LocalSizeFields:
    """A member's on-disk local size fields and extra-field range.

    Attributes
    ----------
    compressed : int
        Local compressed-size field, possibly the ZIP64 sentinel.
    uncompressed : int
        Local uncompressed-size field, possibly the ZIP64 sentinel.
    extra_start : int
        Offset where the member's local extra field begins.
    extra_end : int
        Offset immediately after the local extra field.
    """

    compressed: int
    uncompressed: int
    extra_start: int
    extra_end: int


def _read_value(field: bytes, cursor: int, member: zipfile.ZipInfo) -> int:
    """Return one eight-byte ZIP64 value or reject a truncated field."""
    if cursor + ZIP64_VALUE_BYTES > len(field):
        msg = f"archive member {member.filename!r} has a truncated ZIP64 extra field"
        raise zipfile.BadZipFile(msg)
    return int.from_bytes(field[cursor : cursor + ZIP64_VALUE_BYTES], "little")


def _parse_values(field: bytes, member: zipfile.ZipInfo) -> tuple[int, int]:
    """Parse the local ZIP64 original and compressed sizes in order."""
    uncompressed = _read_value(field, 0, member)
    compressed = _read_value(field, ZIP64_VALUE_BYTES, member)
    return uncompressed, compressed


def _field_end(extra: bytes, cursor: int) -> int:
    """Return the end offset of the extra field at *cursor*."""
    field_size = int.from_bytes(extra[cursor + 2 : cursor + 4], "little")
    return cursor + _EXTRA_FIELD_HEADER_BYTES + field_size


def _find_zip64_field(extra: bytes, member: zipfile.ZipInfo) -> bytes:
    """Return the local ZIP64 extra payload or reject its absence."""
    cursor = 0
    while cursor + _EXTRA_FIELD_HEADER_BYTES <= len(extra):
        field_id = int.from_bytes(extra[cursor : cursor + 2], "little")
        field_end = _field_end(extra, cursor)
        if field_end > len(extra):
            msg = (
                f"archive member {member.filename!r} has a truncated local extra field"
            )
            raise zipfile.BadZipFile(msg)
        if field_id == _ZIP64_EXTRA_FIELD_ID:
            return extra[cursor + _EXTRA_FIELD_HEADER_BYTES : field_end]
        cursor = field_end
    if cursor != len(extra):
        msg = f"archive member {member.filename!r} has a malformed local extra field"
        raise zipfile.BadZipFile(msg)
    msg = (
        f"archive member {member.filename!r} declares ZIP64 sizes without a "
        "ZIP64 extra field"
    )
    raise zipfile.BadZipFile(msg)


def resolve_local_sizes(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    fields: LocalSizeFields,
) -> tuple[int, int]:
    """Return the local compressed and uncompressed sizes.

    Parameters
    ----------
    archive_bytes : bytes
        Raw archive bytes holding the local extra field.
    member : zipfile.ZipInfo
        Central-directory record used in rejection messages.
    fields : LocalSizeFields
        Local size fields and extra-field range.

    Returns
    -------
    tuple[int, int]
        The compressed and uncompressed sizes.

    Raises
    ------
    zipfile.BadZipFile
        If a ZIP64 sentinel lacks a valid local ZIP64 extra field.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers propagate this error.
    needs_compressed = fields.compressed == ZIP64_SENTINEL_32
    needs_uncompressed = fields.uncompressed == ZIP64_SENTINEL_32
    if not (needs_compressed or needs_uncompressed):
        return fields.compressed, fields.uncompressed
    field = _find_zip64_field(
        archive_bytes[fields.extra_start : fields.extra_end],
        member,
    )
    uncompressed, compressed = _parse_values(field, member)
    return (
        compressed if needs_compressed else fields.compressed,
        uncompressed if needs_uncompressed else fields.uncompressed,
    )


def require_local_zip64_field(
    archive_bytes: bytes,
    member: zipfile.ZipInfo,
    fields: LocalSizeFields,
) -> None:
    """Require a well-formed local ZIP64 extra field for sentinel sizes.

    Parameters
    ----------
    archive_bytes : bytes
        Raw archive bytes holding the local extra field.
    member : zipfile.ZipInfo
        Central-directory record used in rejection messages.
    fields : LocalSizeFields
        Local size fields and extra-field range.

    Raises
    ------
    zipfile.BadZipFile
        If a sentinel is present without a well-formed ZIP64 extra field.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers propagate this error.
    if ZIP64_SENTINEL_32 not in {fields.compressed, fields.uncompressed}:
        return
    field = _find_zip64_field(
        archive_bytes[fields.extra_start : fields.extra_end],
        member,
    )
    _parse_values(field, member)
