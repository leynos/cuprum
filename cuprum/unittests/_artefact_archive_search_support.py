"""Archive builders for ZIP64 candidate-search and walk-budget tests.

These fixtures construct archives whose locator candidates, candidate-search
limits, or shared record-walk budgets exercise fail-closed classification.
"""

from __future__ import annotations

import dataclasses as dc
import io
import struct
import zipfile

from cuprum.unittests._artefact_archive_header_support import (
    _central_record,
    _eocd,
)
from cuprum.unittests._artefact_archive_zip64_support import (
    _zip64_end_record,
    _zip64_locator,
)

_ZIP64_END_SIGNATURE = 0x06064B50
_ZIP64_END_RECORD_BYTES = 56
_ZIP64_LOCATOR_BYTES = 20


def _empty_central_record() -> bytes:
    """Return a zero-length central-directory record."""
    return struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    )


def _archive_with_comment(name: bytes, comment_length: int) -> bytearray:
    """Return a one-member archive with a zero-filled final comment."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo(name.decode())
        info.comment = bytes(comment_length)
        archive.writestr(info, b"{}")
    return bytearray(buffer.getvalue())


def _write_long_candidate(
    archive_bytes: bytearray,
    *,
    name: bytes,
    chain_records: int,
) -> None:
    """Write the record chain, forged candidate, and locator into a comment."""
    eocd = _eocd(archive_bytes)
    central = _central_record(archive_bytes)
    comment_start = central + 46 + len(name)
    chain_length = 46 * chain_records
    candidate_start = comment_start + chain_length + 1
    assert candidate_start + _ZIP64_END_RECORD_BYTES == eocd - _ZIP64_LOCATOR_BYTES, (
        "fixture candidate should end at the locator"
    )
    archive_bytes[comment_start : comment_start + chain_length] = (
        _empty_central_record() * chain_records
    )
    archive_bytes[candidate_start:eocd] = _zip64_end_record(
        chain_length + 1,
        comment_start,
    ) + _zip64_locator(candidate_start)


def long_candidate_prefix_archive(*, chain_records: int = 100) -> bytes:
    """Build an archive whose candidate walk sees a long shared directory.

    Parameters
    ----------
    chain_records : int
        Number of record-shaped entries before the forged candidate.

    Returns
    -------
    bytes
        A legacy archive whose final comment holds a long central-record
        chain, a forged ZIP64 candidate, and a locator. The candidate's
        declared region covers the chain plus one trailing byte, so a full
        walk would visit every chain record before failing.
    """
    name = b"baseline.json"
    chain_length = 46 * chain_records
    comment_length = chain_length + 1 + _ZIP64_END_RECORD_BYTES + _ZIP64_LOCATOR_BYTES
    archive_bytes = _archive_with_comment(name, comment_length)
    _write_long_candidate(
        archive_bytes,
        name=name,
        chain_records=chain_records,
    )
    return bytes(archive_bytes)


def _candidate_record(
    directory_size: int,
    directory_offset: int,
    record_size: int,
) -> bytes:
    """Return a fixed ZIP64 end record with an explicit record size."""
    return struct.pack(
        "<IQHHIIQQQQ",
        _ZIP64_END_SIGNATURE,
        record_size,
        45,
        45,
        0,
        0,
        1,
        1,
        directory_size,
        directory_offset,
    )


@dc.dataclass(frozen=True, slots=True)
class _SharedBudgetLayout:
    """Layout of the multi-candidate shared-budget fixture."""

    candidates: int
    records_per_candidate: int
    region_length: int
    segment_length: int
    comment_length: int


def _shared_budget_layout(
    candidates: int,
    records_per_candidate: int,
) -> _SharedBudgetLayout:
    """Return the layout of the multi-candidate shared-budget fixture."""
    chain_length = 46 * records_per_candidate
    region_length = chain_length + 1
    segment_length = region_length + _ZIP64_END_RECORD_BYTES
    return _SharedBudgetLayout(
        candidates=candidates,
        records_per_candidate=records_per_candidate,
        region_length=region_length,
        segment_length=segment_length,
        comment_length=candidates * segment_length + 20,
    )


def _write_shared_segments(
    archive_bytes: bytearray,
    *,
    comment_start: int,
    layout: _SharedBudgetLayout,
) -> None:
    """Write the candidate segments and the final locator."""
    eocd = _eocd(archive_bytes)
    locator_offset = eocd - _ZIP64_LOCATOR_BYTES
    chain_length = layout.region_length - 1
    for index in range(layout.candidates):
        chain_start = comment_start + index * layout.segment_length
        candidate_start = chain_start + layout.region_length
        archive_bytes[chain_start : chain_start + chain_length] = (
            _empty_central_record() * layout.records_per_candidate
        )
        record_size = locator_offset - candidate_start - 12
        archive_bytes[candidate_start : candidate_start + _ZIP64_END_RECORD_BYTES] = (
            _candidate_record(layout.region_length, 0, record_size)
        )
    archive_bytes[locator_offset:eocd] = _zip64_locator(layout.region_length)


def shared_budget_archive(
    *,
    candidates: int = 3,
    records_per_candidate: int = 4,
) -> bytes:
    """Build an archive with several invalid long candidate walks.

    Each candidate's declared region holds its own record chain plus one
    invalid trailing byte, so every walk visits all chain records and fails.
    The walks are designed to fit an individual budget but exceed a shared one.

    Parameters
    ----------
    candidates : int
        Number of forged candidate records.
    records_per_candidate : int
        Number of record-shaped entries in each candidate's region.

    Returns
    -------
    bytes
        A legacy archive whose final comment holds the candidate segments and
        a locator.
    """
    layout = _shared_budget_layout(candidates, records_per_candidate)
    name = b"baseline.json"
    archive_bytes = _archive_with_comment(name, layout.comment_length)
    central = _central_record(archive_bytes)
    comment_start = central + 46 + len(name)
    _write_shared_segments(
        archive_bytes,
        comment_start=comment_start,
        layout=layout,
    )
    return bytes(archive_bytes)


def many_zip64_signatures_archive(signature_count: int) -> bytes:
    """Build a legacy archive whose comment holds many ZIP64 signatures.

    Parameters
    ----------
    signature_count : int
        Number of ZIP64 end-record signatures in the final file comment.

    Returns
    -------
    bytes
        A valid legacy archive whose final comment ends with a locator.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("baseline.json")
        info.comment = b"PK\x06\x06" * signature_count + _zip64_locator(0)
        archive.writestr(info, b"{}")
    archive_bytes = buffer.getvalue()
    assert archive_bytes.count(b"PK\x06\x06") == signature_count, (
        "fixture should hold exactly the requested candidate count"
    )
    return archive_bytes
