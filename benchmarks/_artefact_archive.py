"""Bounded extraction of GitHub Actions artefact archives.

The HTTP layer caps the compressed download, so this module owns the matching
expanded-size policy: only STORED and DEFLATED members are accepted, a bounded
preflight counts central-directory records before ``ZipFile`` allocates them,
and per-member, whole-archive, and member-count ceilings bound the rest.
Members are streamed into staging with bounded zlib chunks, and published only
after every member validates, so a rejected archive leaves outputs untouched.
Central-directory parsing lives in :mod:`benchmarks._archive_preflight`, and
member-path containment and lock-path reservation in
:mod:`benchmarks._archive_paths`; this module is the single orchestration point
that composes them with staging and publication. An exclusive output-directory
lock serializes cooperating extractors across destination resolution, staging,
publication, and cleanup.
"""

from __future__ import annotations

import dataclasses as dc
import io
import pathlib as pth
import shutil
import tempfile
import typing as typ
import zipfile
from contextlib import contextmanager

from benchmarks._archive_cleanup import create_output_root
from benchmarks._archive_limits import ArchiveLimits, ExpansionBudget
from benchmarks._archive_members import member_data, require_supported_compression
from benchmarks._archive_paths import (
    OutputTarget,
    artefact_member_path,
    require_directory_contained,
)
from benchmarks._archive_preflight import ArchiveLayout, preflight_archive
from benchmarks._archive_publication import (
    RollbackIncompleteError,
    publish_staged_outputs,
)
from benchmarks._archive_stream import stream_member_to_disk
from benchmarks._artefact_lock import output_directory_lock

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _open_zip(source: typ.IO[bytes]) -> zipfile.ZipFile:
    """Open an archive through the extractor's own construction seam."""
    return zipfile.ZipFile(source)


_DEFAULT_ARCHIVE_LIMITS = ArchiveLimits()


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


def _make_staging_directory(output_root: pth.Path) -> pth.Path:
    """Create the staging directory through the extractor's filesystem seam."""
    return pth.Path(tempfile.mkdtemp(dir=output_root, prefix=".artefact-"))


def _remove_staging_directory(staging_dir: pth.Path) -> None:
    """Remove the staging directory through the extractor's filesystem seam."""
    shutil.rmtree(staging_dir)


@contextmanager
def _staging_directory(output_root: pth.Path) -> cabc.Iterator[pth.Path]:
    """Create a staging directory and remove it unless recovery retains it.

    A removal failure is always reported. When extraction already failed, the
    extraction error is preserved as the cleanup failure's cause so both
    problems remain diagnosable. An incomplete publication rollback retains
    the staging directory and its recovery manifests.

    Yields
    ------
    pathlib.Path
        The staging directory, removed when the context exits unless an
        incomplete rollback retains it.

    Raises
    ------
    OSError
        If removing the staging directory fails.
    RollbackIncompleteError
        Re-raised so an incomplete rollback retains the staging directory.
    """
    staging_dir = _make_staging_directory(output_root)
    try:
        yield staging_dir
    except RollbackIncompleteError:
        raise
    except BaseException as extraction_error:
        try:
            _remove_staging_directory(staging_dir)
        except OSError as cleanup_error:
            cleanup_error.add_note(
                f"staging directory {staging_dir} could not be removed after "
                "extraction failed"
            )
            raise cleanup_error from extraction_error
        raise
    _remove_staging_directory(staging_dir)


@dc.dataclass(frozen=True, slots=True)
class _ExtractionContext:
    """Validated inputs for staging one archive's members."""

    layout: ArchiveLayout
    staging_dir: pth.Path
    target: OutputTarget
    limits: ArchiveLimits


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


def _create_staging_member_path(
    payload_dir: pth.Path,
    *,
    relative: pth.Path,
) -> pth.Path:
    """Create a member's staging parent directory and return its path.

    TODO(#787): reject duplicate, case-colliding, and file-versus-directory
    prefix collisions before writing.

    Returns
    -------
    pathlib.Path
        The staging path for the member.
    """
    staged = payload_dir / relative
    staged.parent.mkdir(parents=True, exist_ok=True)
    return staged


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


def _stage_artefact_members(
    archive_bytes: bytes,
    context: _ExtractionContext,
) -> dict[pth.Path, pth.Path]:
    """Extract every member into the staging directory, keyed by destination."""
    payload_dir = context.staging_dir / "payload"
    payload_dir.mkdir()
    outputs: dict[pth.Path, pth.Path] = {}
    try:
        archive = _open_zip(
            io.BytesIO(_parser_archive_bytes(archive_bytes, context.layout))
        )
    except UnicodeDecodeError as exc:
        msg = "archive central directory contains an undecodable name"
        raise zipfile.BadZipFile(msg) from exc
    with archive:
        members = archive.infolist()
        _require_archive_member_count(members, limits=context.limits)
        _require_declared_expanded_size(members, limits=context.limits)
        budget = ExpansionBudget(limits=context.limits)
        for member in members:
            # Validate every local header, including directory records, before
            # deciding whether the member has a payload to stream.
            compressed = member_data(
                archive_bytes,
                member,
                data_end=_member_data_end(
                    members,
                    member,
                    directory_start=context.layout.directory_start,
                ),
            )
            if member.is_dir():
                require_directory_contained(
                    target=context.target,
                    archive_name=member.filename,
                )
                continue
            destination = artefact_member_path(
                target=context.target,
                archive_name=member.filename,
            )
            staged = _create_staging_member_path(
                payload_dir,
                relative=destination.relative_to(context.target.root),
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
        If a member path escapes *output_dir*, claims the reserved lock entry,
        or the archive exceeds a member-count or expanded-byte ceiling.
        Nothing is published until every member has been extracted and
        validated.
    zipfile.BadZipFile
        If *archive_bytes* is not a valid ZIP archive. Nothing is published.
    OSError
        If the output-directory lock cannot be acquired. Nothing is staged.
    RollbackIncompleteError
        If rollback cannot restore an original destination, remove a newly
        published file, establish ownership because another writer intervened,
        or finish after an interruption or a failed directory sync. The
        staging directory and its recovery manifests are retained, with the
        backups that remain.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these for the public contract.
    layout = preflight_archive(archive_bytes, max_members=limits.max_members)
    output_root = create_output_root(output_dir)
    # Hold the lock across destination resolution, staging, every publication
    # move, and staging cleanup so cooperating extractors cannot interleave.
    with (
        output_directory_lock(output_root) as reservation,
        _staging_directory(output_root) as staging_dir,
    ):
        target = OutputTarget(root=output_root, reservation=reservation)
        outputs = _stage_artefact_members(
            archive_bytes,
            _ExtractionContext(
                layout=layout,
                staging_dir=staging_dir,
                target=target,
                limits=limits,
            ),
        )
        publish_staged_outputs(
            outputs,
            staging_dir=staging_dir,
            output_root=output_root,
        )
    return tuple(outputs)
