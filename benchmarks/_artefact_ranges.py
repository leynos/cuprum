"""Byte-range and parser-input helpers for artefact extraction.

Both helpers are pure: they operate on the archive bytes and the parsed
central-directory layout, never on the filesystem. Keeping them here holds the
extraction module within its line budget without mixing concerns.
"""

from __future__ import annotations

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import zipfile

    from benchmarks._archive_preflight import ArchiveLayout


def _member_data_end(
    members: cabc.Sequence[zipfile.ZipInfo],
    member: zipfile.ZipInfo,
    *,
    directory_start: int,
) -> int:
    """Return the earliest offset where *member*'s data must stop."""
    later_offsets = [
        other.header_offset
        for other in members
        if other.header_offset > member.header_offset
    ]
    return min((directory_start, *later_offsets))


def _parser_archive_bytes(
    archive_bytes: bytes,
    layout: ArchiveLayout,
) -> bytes:
    """Return bytes that ``ZipFile`` cannot mistake for a ZIP64 locator."""
    offset = layout.parser_comment_offset
    if offset is None:
        return archive_bytes
    patched = bytearray(archive_bytes)
    patched[offset : offset + 4] = b"\x00\x00\x00\x00"
    return bytes(patched)
