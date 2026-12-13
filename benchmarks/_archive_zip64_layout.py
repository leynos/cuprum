"""Classify archive-level ZIP64 end records and locators.

A legacy archive may carry a locator-shaped signature inside a central
directory file comment. This module distinguishes that comment content from a
genuine archive-level ZIP64 end record and locator, including records with an
extensible data sector and prepended-data shifts.
"""

from __future__ import annotations

import dataclasses as dc
import zipfile

CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
CENTRAL_DIRECTORY_RECORD_BYTES = 46

ZIP64_END_SIGNATURE = b"PK\x06\x06"
ZIP64_LOCATOR_SIGNATURE = b"PK\x06\x07"
ZIP64_LOCATOR_BYTES = 20
ZIP64_END_RECORD_BYTES = 56
_MAX_ZIP64_RECORD_CANDIDATES = 1024


class _RecordWalkBudgetError(Exception):
    """Raised when the shared record-walk budget is exhausted."""


class _RecordWalkBudget:
    """Count record visits shared across candidate directory walks."""

    __slots__ = ("_remaining",)

    def __init__(self, remaining: int) -> None:
        self._remaining = remaining

    def charge(self) -> None:
        """Consume one record visit or raise when the budget is exhausted."""
        if self._remaining <= 0:
            raise _RecordWalkBudgetError
        self._remaining -= 1


@dc.dataclass(frozen=True, slots=True)
class _RecordContext:
    """Locator, record offset, and shared walk budget for classification."""

    locator_offset: int
    record_offset: int
    budget: _RecordWalkBudget


def central_record_comment_range(
    archive_bytes: bytes,
    cursor: int,
) -> tuple[int, int]:
    """Return the comment start and end of the central record at *cursor*."""
    name_length = int.from_bytes(archive_bytes[cursor + 28 : cursor + 30], "little")
    extra_length = int.from_bytes(archive_bytes[cursor + 30 : cursor + 32], "little")
    comment_length = int.from_bytes(archive_bytes[cursor + 32 : cursor + 34], "little")
    start = cursor + CENTRAL_DIRECTORY_RECORD_BYTES + name_length + extra_length
    return start, start + comment_length


def _next_record_end(
    archive_bytes: bytes,
    cursor: int,
    end: int,
) -> int | None:
    """Return the next central record's end when it fits, or ``None``."""
    if archive_bytes[cursor : cursor + 4] != CENTRAL_DIRECTORY_SIGNATURE:
        return None
    if cursor + CENTRAL_DIRECTORY_RECORD_BYTES > end:
        return None
    _, record_end = central_record_comment_range(archive_bytes, cursor)
    return record_end if record_end <= end else None


def _directory_region_is_valid(
    archive_bytes: bytes,
    start: int,
    size: int,
    *,
    budget: _RecordWalkBudget,
) -> bool:
    """Return whether the declared directory holds complete records."""
    if start < 0 or size < 0:
        return False
    end = start + size
    if end > len(archive_bytes):
        return False
    cursor = start
    while cursor < end:
        budget.charge()
        next_end = _next_record_end(archive_bytes, cursor, end)
        if next_end is None:
            return False
        cursor = next_end
    return cursor == end


def _zip64_record_bounds(
    archive_bytes: bytes,
    offset: int,
    *,
    locator_offset: int,
) -> tuple[int, int] | None:
    """Return a ZIP64 record's directory size and offset when it fits."""
    if offset + ZIP64_END_RECORD_BYTES > locator_offset:
        return None
    fixed = archive_bytes[offset : offset + ZIP64_END_RECORD_BYTES]
    if fixed[:4] != ZIP64_END_SIGNATURE:
        return None
    record_size = int.from_bytes(fixed[4:12], "little")
    if offset + 12 + record_size != locator_offset:
        return None
    directory_size = int.from_bytes(fixed[40:48], "little")
    directory_offset = int.from_bytes(fixed[48:56], "little")
    return directory_size, directory_offset


def _zip64_record_matches(
    archive_bytes: bytes,
    offset: int,
    *,
    context: _RecordContext,
) -> bool:
    """Return whether *offset* holds a genuine ZIP64 end record."""
    bounds = _zip64_record_bounds(
        archive_bytes,
        offset,
        locator_offset=context.locator_offset,
    )
    if bounds is None:
        return False
    directory_size, directory_offset = bounds
    # The locator's record offset must equal the directory end declared by the
    # record, mirroring the standard reader's ZIP64 consistency check. The
    # classic end record's coordinates are advisory and may disagree.
    if directory_offset + directory_size != context.record_offset:
        return False
    # Prepended data shifts the record and its directory by a non-negative
    # prefix. A negative shift means the record sits inside the declared
    # directory, which is only possible for comment content.
    shift = offset - context.record_offset
    if shift < 0:
        return False
    return _directory_region_is_valid(
        archive_bytes,
        directory_offset + shift,
        directory_size,
        budget=context.budget,
    )


def _find_zip64_record(
    archive_bytes: bytes,
    *,
    locator_offset: int,
    record_offset: int,
    max_record_visits: int,
) -> bool:
    """Return whether the locator refers to a valid ZIP64 end record.

    A prefixed record may carry an extensible data sector, so it does not
    start at a fixed distance before the locator. Candidate signatures are
    checked against the locator's accumulated record length, sharing one
    record-visit budget; an archive with too many candidates to classify is
    treated as ZIP64 so the caller fails closed.

    Returns
    -------
    bool
        Whether a structurally valid ZIP64 end record was found.
    """
    context = _RecordContext(
        locator_offset=locator_offset,
        record_offset=record_offset,
        budget=_RecordWalkBudget(max_record_visits),
    )
    if _zip64_record_matches(archive_bytes, record_offset, context=context):
        return True
    search_end = locator_offset
    for _ in range(_MAX_ZIP64_RECORD_CANDIDATES):
        start = archive_bytes.rfind(ZIP64_END_SIGNATURE, 0, search_end)
        if start < 0:
            return False
        search_end = start
        if _zip64_record_matches(archive_bytes, start, context=context):
            return True
    return True


def has_locator(
    archive_bytes: bytes,
    eocd_offset: int,
    *,
    max_record_visits: int,
) -> bool:
    """Return whether a genuine ZIP64 locator precedes the end record.

    An exhausted record-visit budget is treated as ZIP64 so the caller fails
    closed rather than sanitizing an unclassified locator.

    Returns
    -------
    bool
        Whether the locator refers to a structurally valid ZIP64 end record.
    """
    locator_offset = eocd_offset - ZIP64_LOCATOR_BYTES
    if locator_offset < 0:
        return False
    if archive_bytes[locator_offset : locator_offset + 4] != ZIP64_LOCATOR_SIGNATURE:
        return False
    record_offset = int.from_bytes(
        archive_bytes[locator_offset + 8 : locator_offset + 16],
        "little",
    )
    # Prepended data shifts the record's position while its internal directory
    # coordinates still use the declared offset. The record may be longer than
    # its fixed part, so search for a record whose declared length ends
    # exactly at the locator.
    try:
        return _find_zip64_record(
            archive_bytes,
            locator_offset=locator_offset,
            record_offset=record_offset,
            max_record_visits=max_record_visits,
        )
    except _RecordWalkBudgetError:
        return True


def locator_comment_offset(
    archive_bytes: bytes,
    eocd_offset: int,
    comment_range: tuple[int, int],
) -> int | None:
    """Return a locator-shaped signature offset that lies inside a comment."""
    locator_offset = eocd_offset - ZIP64_LOCATOR_BYTES
    if locator_offset < 0:
        return None
    if archive_bytes[locator_offset : locator_offset + 4] != ZIP64_LOCATOR_SIGNATURE:
        return None
    comment_start, comment_end = comment_range
    if (
        locator_offset >= comment_start
        and locator_offset + ZIP64_LOCATOR_BYTES <= comment_end
    ):
        return locator_offset
    return None


def require_locator_classified(
    archive_bytes: bytes,
    eocd_offset: int,
    parser_comment_offset: int | None,
) -> None:
    """Reject a locator signature that lies outside the final file comment."""
    locator_offset = eocd_offset - ZIP64_LOCATOR_BYTES
    if locator_offset < 0:
        return
    if archive_bytes[locator_offset : locator_offset + 4] != ZIP64_LOCATOR_SIGNATURE:
        return
    if parser_comment_offset is None:
        msg = "archive ZIP64 locator lies outside the final file comment"
        raise zipfile.BadZipFile(msg)
