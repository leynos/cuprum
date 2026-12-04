"""Bounded extraction of GitHub Actions artefact archives.

The HTTP layer caps the compressed download, so this module owns the matching
expanded-size policy: only STORED and DEFLATED members are accepted, a bounded
preflight counts central-directory records before ``ZipFile`` allocates them,
and per-member, whole-archive, and member-count ceilings bound the rest.
Members are streamed into a staging directory with bounded zlib output chunks,
and the staged files are published only after every member has been validated,
so a rejected archive leaves existing outputs untouched.
"""

from __future__ import annotations

import io
import pathlib as pth
import shutil
import tempfile
import typing as typ
import zipfile
from contextlib import contextmanager

from benchmarks._archive_limits import ArchiveLimits, ExpansionBudget
from benchmarks._archive_locks import WINDOWS_LOCK_FILENAME, exclusive_output_lock
from benchmarks._archive_members import member_data, require_supported_compression
from benchmarks._archive_publication import (
    RollbackIncompleteError,
    publish_staged_outputs,
)
from benchmarks._archive_stream import stream_member_to_disk

if typ.TYPE_CHECKING:
    import collections.abc as cabc


_EOCD_SIGNATURE = b"PK\x05\x06"
_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
_EOCD_MIN_BYTES = 22
_EOCD_MAX_COMMENT_BYTES = 0xFFFF
_CENTRAL_DIRECTORY_RECORD_BYTES = 46
_ZIP64_SENTINEL_32 = 0xFFFFFFFF
_ZIP64_EOCD_SIGNATURE = b"PK\x06\x06"
_ZIP64_LOCATOR_SIGNATURE = b"PK\x06\x07"
_ZIP64_LOCATOR_BYTES = 20


def _open_zip(source: typ.IO[bytes]) -> zipfile.ZipFile:
    """Open an archive through the extractor's own construction seam."""
    return zipfile.ZipFile(source)


class _NullSink:
    """Discard member bytes while still validating them."""

    @staticmethod
    def write(chunk: bytes) -> int:
        """Discard *chunk* and report its length."""
        return len(chunk)


_DEFAULT_ARCHIVE_LIMITS = ArchiveLimits()


def _artefact_member_path(*, output_dir: pth.Path, archive_name: str) -> pth.Path:
    """Return the normalized extraction path for an archive member."""
    destination = (output_dir / archive_name).resolve()
    output_root = output_dir.resolve()
    if destination == output_root / WINDOWS_LOCK_FILENAME:
        msg = f"archive member path is reserved: {archive_name!r}"
        raise ValueError(msg)
    # A member must name a file strictly inside the output directory; a name
    # that resolves to the directory itself would open it for writing.
    if output_root not in destination.parents:
        msg = f"archive member path escapes output directory: {archive_name!r}"
        raise ValueError(msg)
    return destination


def _require_archive_member_count(
    members: cabc.Sequence[zipfile.ZipInfo],
    *,
    limits: ArchiveLimits,
) -> None:
    """Reject an archive that declares more members than the ceiling."""
    if len(members) > limits.max_members:
        msg = (
            f"archive declares {len(members)} members, exceeding "
            f"the limit of {limits.max_members}"
        )
        raise ValueError(msg)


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
    """Return whether a valid ZIP64 locator precedes the end record."""
    locator_offset = eocd_offset - _ZIP64_LOCATOR_BYTES
    if locator_offset < 0:
        return False
    signature = archive_bytes[locator_offset : locator_offset + 4]
    if signature != _ZIP64_LOCATOR_SIGNATURE:
        return False
    zip64_eocd_offset = int.from_bytes(
        archive_bytes[locator_offset + 8 : locator_offset + 16],
        "little",
    )
    if zip64_eocd_offset + 4 > locator_offset:
        return False
    record = archive_bytes[zip64_eocd_offset : zip64_eocd_offset + 4]
    return record == _ZIP64_EOCD_SIGNATURE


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


def _require_directory_entry_count(archive_bytes: bytes, *, max_members: int) -> None:
    """Reject an oversized central directory before ZipFile allocates it."""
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


def _require_declared_expanded_size(
    members: cabc.Sequence[zipfile.ZipInfo],
    *,
    limits: ArchiveLimits,
) -> None:
    """Reject members whose declared expanded sizes exceed the ceilings."""
    # The central directory is advisory: a crafted archive can understate these
    # sizes. This pass rejects cheaply when the declaration is already too
    # large, and ExpansionBudget rejects an understated expansion while
    # streaming.
    declared_total = 0
    for member in members:
        require_supported_compression(member)
        if member.file_size > limits.max_member_bytes:
            msg = (
                f"archive member {member.filename!r} declares "
                f"{member.file_size} expanded bytes, exceeding the limit of "
                f"{limits.max_member_bytes}"
            )
            raise ValueError(msg)
        declared_total += member.file_size
    if declared_total > limits.max_total_bytes:
        msg = (
            f"archive declares {declared_total} expanded bytes, exceeding "
            f"the limit of {limits.max_total_bytes}"
        )
        raise ValueError(msg)


@contextmanager
def _staging_directory(output_dir: pth.Path) -> cabc.Iterator[pth.Path]:
    """Create a staging directory, retaining it after an incomplete rollback."""
    staging_dir = pth.Path(tempfile.mkdtemp(dir=output_dir, prefix=".artefact-"))
    retained = False
    try:
        yield staging_dir
    except RollbackIncompleteError:
        retained = True
        raise
    finally:
        if not retained:
            shutil.rmtree(staging_dir, ignore_errors=True)


def _central_directory_start(archive_bytes: bytes) -> int:
    """Return the offset where the central directory begins."""
    eocd_offset = _locate_eocd(archive_bytes)
    _, start = _directory_bounds(archive_bytes, eocd_offset)
    return start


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


def _staging_member_path(
    payload_dir: pth.Path,
    *,
    relative: pth.Path,
    member: zipfile.ZipInfo,
) -> pth.Path:
    """Return an unused staging path for *member*, rejecting collisions."""
    staged = payload_dir / relative
    if staged.exists():
        msg = (
            f"archive member {member.filename!r} collides with an "
            f"earlier member at {relative!s}"
        )
        raise ValueError(msg)
    try:
        staged.parent.mkdir(parents=True, exist_ok=True)
    except (FileExistsError, NotADirectoryError) as exc:
        msg = (
            f"archive member {member.filename!r} collides with an "
            f"earlier member at {relative!s}"
        )
        raise ValueError(msg) from exc
    return staged


def _stage_artefact_members(
    archive_bytes: bytes,
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
    limits: ArchiveLimits,
) -> dict[pth.Path, pth.Path]:
    """Extract every member into *staging_dir*, keyed by final destination."""
    payload_dir = staging_dir / "payload"
    payload_dir.mkdir()
    directory_start = _central_directory_start(archive_bytes)
    outputs: dict[pth.Path, pth.Path] = {}
    try:
        archive = _open_zip(io.BytesIO(archive_bytes))
    except UnicodeDecodeError as exc:
        msg = "archive central directory contains an undecodable name"
        raise zipfile.BadZipFile(msg) from exc
    with archive:
        members = archive.infolist()
        _require_archive_member_count(members, limits=limits)
        _require_declared_expanded_size(members, limits=limits)
        budget = ExpansionBudget(limits=limits)
        for member in members:
            compressed = member_data(
                archive_bytes,
                member,
                data_end=_member_data_end(
                    members,
                    member,
                    directory_start=directory_start,
                ),
            )
            if member.is_dir():
                stream_member_to_disk(compressed, member, _NullSink(), budget)
                continue
            destination = _artefact_member_path(
                output_dir=output_root,
                archive_name=member.filename,
            )
            staged = _staging_member_path(
                payload_dir,
                relative=destination.relative_to(output_root),
                member=member,
            )
            with staged.open("wb") as sink:
                stream_member_to_disk(compressed, member, sink, budget)
            outputs[destination] = staged
    return outputs


def extract_artefact_archive(
    *,
    archive_bytes: bytes,
    output_dir: pth.Path,
    limits: ArchiveLimits = _DEFAULT_ARCHIVE_LIMITS,
) -> tuple[pth.Path, ...]:
    """Extract a downloaded artefact zip into *output_dir* safely.

    Parameters
    ----------
    archive_bytes : bytes
        Raw bytes of the downloaded artefact ZIP archive.
    output_dir : pathlib.Path
        Destination directory into which archive members are extracted.
    limits : ArchiveLimits
        Expanded-size and member-count ceilings enforced during extraction.

    Returns
    -------
    tuple[pathlib.Path, ...]
        The paths of the files written during extraction.

    Raises
    ------
    ValueError
        If a member path escapes *output_dir*, another extraction holds the
        output-directory lock, or the archive exceeds a member-count or
        expanded-byte ceiling. Nothing is published until every member has
        been extracted and validated.
    zipfile.BadZipFile
        If *archive_bytes* is not a valid ZIP archive. Nothing is published.
    RollbackIncompleteError
        If publication rollback cannot restore an existing destination. The
        staging directory retains recoverable backups.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these for the public contract.
    _require_directory_entry_count(archive_bytes, max_members=limits.max_members)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_root = output_dir.resolve()
    with (
        exclusive_output_lock(output_root),
        _staging_directory(output_dir) as staging_dir,
    ):
        outputs = _stage_artefact_members(
            archive_bytes,
            staging_dir=staging_dir,
            output_root=output_root,
            limits=limits,
        )
        publish_staged_outputs(
            outputs,
            staging_dir=staging_dir,
            output_root=output_root,
        )
    return tuple(outputs)
