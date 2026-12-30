"""Bounded extraction of GitHub Actions artefact archives.

The HTTP layer caps the compressed download, so this module owns the matching
expanded-size policy: only STORED and DEFLATED members are accepted, and a
bounded preflight counts records before ``ZipFile`` allocates them.

Central-directory parsing lives in :mod:`benchmarks._archive_preflight`, and
raw-name policy in :mod:`benchmarks._archive_layout`. An exclusive lock pins the
output root, and every staging and destination operation is descriptor-relative.

Staging, publication, and rollback form one transaction for failures during
publication: every member is staged under the pinned descriptors first, every
replaced destination is backed up before the first rename, and a failure while
publishing restores what this run replaced. A failure while removing the
staging tree after publication succeeds raises ``OSError`` with the new outputs
installed and does not roll back publication; backup removal is best-effort,
so a retained backup may remain on disk. Recovery manifests are best-effort:
either may be absent or stale when writing it fails.
:mod:`benchmarks._archive_rollback` owns that recovery and
:mod:`benchmarks._archive_publication` owns the containment each rename needs.
"""

from __future__ import annotations

import io
import secrets
import sys
import typing as typ
import zipfile
from contextlib import contextmanager

from benchmarks._archive_commit import Publication, commit_outputs
from benchmarks._archive_destination import require_directory_records_resolvable
from benchmarks._archive_fs import identity, require_operations
from benchmarks._archive_layout import (
    OutputTarget,
    plan_member_paths,
    require_lexical_reservation_clear,
    require_reserved_paths_clear,
)
from benchmarks._archive_limits import ArchiveLimits
from benchmarks._archive_members import require_supported_compression
from benchmarks._archive_preflight import preflight_archive
from benchmarks._archive_publication import PublicationTarget, StagedOutput
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._archive_root import create_output_root
from benchmarks._archive_state import _PublishRecord
from benchmarks._archive_verify import verify_path_chain
from benchmarks._artefact_lock import LOCK_FILENAME, LockReservation
from benchmarks._artefact_lock_handle import LockedOutput, output_directory_lock_handle
from benchmarks._artefact_member_staging import (
    StagingContents,
    StagingContext,
    record_staged_signatures,
    stage_contents,
)
from benchmarks._artefact_ranges import _parser_archive_bytes
from benchmarks._artefact_staging import (
    require_staging_namespace_clear,
    staging_area,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_naming import TokenFactory


__all__ = ["RollbackIncompleteError", "extract_artefact_archive"]

_DEFAULT_ARCHIVE_LIMITS = ArchiveLimits()


def _open_zip(source: typ.IO[bytes]) -> zipfile.ZipFile:
    """Open an archive through the extractor's own construction seam."""
    return zipfile.ZipFile(source)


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


def _resolve_output_directory(output_dir: pth.Path) -> pth.Path:
    """Resolve a caller-supplied destination to the directory it names."""
    # A symlink at the destination is the caller's own choice, not a concurrent
    # swap, so it is followed once here; everything after this point is
    # descriptor-relative and refuses a link.
    try:
        return output_dir.resolve()
    except RuntimeError as exc:
        # Python 3.12 raises RuntimeError for a symlink loop rather than
        # OSError; report the invalid destination rather than the interpreter
        # detail.
        msg = f"output directory is a symlink loop: {output_dir}"
        raise ValueError(msg) from exc


def _resolved_output_root(output_dir: pth.Path) -> pth.Path:
    """Validate and resolve the caller's destination exactly once."""
    if ".." in output_dir.parts:
        msg = f"output directory path must not contain parent traversal: {output_dir}"
        raise ValueError(msg)
    return _resolve_output_directory(output_dir)


@contextmanager
def _prepared_output_root(
    output_root: pth.Path,
) -> cabc.Generator[int, None, None]:
    """Create the already-resolved output root, yielding its descriptor."""
    # The created root stays open until the lock context takes over, so no
    # path lookup can substitute a different directory in between.
    with create_output_root(output_root) as prepared:
        yield prepared


def _extract_locked(
    contents: StagingContents,
    *,
    output_root: pth.Path,
    token_factory: TokenFactory,
) -> tuple[pth.Path, ...]:
    """Lock the output directory and publish validated *contents*."""
    # The prepared root descriptor is held across the lock acquisition, so no
    # path lookup can substitute a different directory in between. The lock
    # then spans the reservation checks, staging, every publication move, and
    # staging cleanup so cooperating extractors cannot interleave.
    prepared_root = _prepared_output_root(output_root)
    with prepared_root as prepared:
        lock_handle = output_directory_lock_handle(output_root, prepared=prepared)
        with lock_handle as locked:
            outputs = _publish_archive(
                contents,
                output_root=output_root,
                locked=locked,
                token_factory=token_factory,
            )
    return tuple(output.destination for output in outputs)


def _publish_archive(
    contents: StagingContents,
    *,
    output_root: pth.Path,
    locked: LockedOutput,
    token_factory: TokenFactory,
) -> tuple[StagedOutput, ...]:
    """Stage and publish validated archive contents under the held lock."""
    verify_path_chain(output_root, identity(locked.descriptor))
    target = OutputTarget(
        root=output_root,
        reservation=locked.reservation,
    )
    require_reserved_paths_clear(target=target, members=contents.planned)
    record = _PublishRecord()
    with staging_area(
        locked.descriptor,
        token_factory=token_factory,
    ) as staging:
        outputs = stage_contents(
            contents,
            context=StagingContext(
                payload_fd=staging.payload_fd,
                target=target,
                staging=staging,
                tokens=token_factory,
            ),
        )
        record_staged_signatures(
            outputs,
            payload_fd=staging.payload_fd,
            record=record,
        )
        commit_outputs(
            outputs,
            publication=Publication(
                target=PublicationTarget(
                    output_root=output_root,
                    output_fd=locked.descriptor,
                    payload_fd=staging.payload_fd,
                ),
                record=record,
                staging_dir=output_root / staging.name,
                staging_fd=staging.staging_fd,
                token_factory=token_factory,
                on_retired=staging.retire,
                on_manifest_created=staging.claim_manifest,
                limits=contents.limits,
            ),
        )
    return outputs


@contextmanager
def _validated_contents(
    archive_bytes: bytes, limits: ArchiveLimits
) -> cabc.Generator[StagingContents, None, None]:
    """Yield validated contents after every archive-side check."""
    layout = preflight_archive(archive_bytes, max_members=limits.max_members)
    try:
        archive = _open_zip(io.BytesIO(_parser_archive_bytes(archive_bytes, layout)))
    except UnicodeDecodeError as exc:
        msg = "archive central directory contains an undecodable name"
        raise zipfile.BadZipFile(msg) from exc
    with archive:
        members = archive.infolist()
        _require_archive_member_count(members, limits=limits)
        _require_declared_expanded_size(members, limits=limits)
        yield StagingContents(
            archive_bytes=archive_bytes,
            members=members,
            planned=plan_member_paths(member.orig_filename for member in members),
            layout=layout,
            limits=limits,
        )


def _require_contents_containable(
    contents: StagingContents,
    *,
    output_root: pth.Path,
) -> None:
    """Run the lexical checks that need no created output root."""
    # The reservation check is purely lexical, so it runs before the output
    # directory is created. The resolved-alias check still runs under the lock,
    # once destinations exist.
    require_lexical_reservation_clear(
        reservation=LockReservation(
            names=(LOCK_FILENAME,),
            windows=sys.platform == "win32",
        ),
        members=contents.planned,
    )
    require_directory_records_resolvable(
        output_dir=output_root,
        members=contents.planned,
    )
    require_staging_namespace_clear(contents.planned)


def extract_artefact_archive(
    *,
    archive_bytes: bytes,
    output_dir: pth.Path,
    limits: ArchiveLimits = _DEFAULT_ARCHIVE_LIMITS,
    token_factory: TokenFactory = secrets.token_hex,
) -> tuple[pth.Path, ...]:
    """Extract a downloaded artefact zip into *output_dir* safely.

    Extraction is POSIX-only: it anchors every directory operation to a
    descriptor with ``dir_fd``, ``O_DIRECTORY``, and ``O_NOFOLLOW``, refusing a
    platform that lacks them before any output exists.

    Parameters
    ----------
    archive_bytes : bytes
        Raw bytes of the downloaded artefact ZIP archive.
    output_dir : pathlib.Path
        Destination directory into which archive members are extracted. It must
        not contain a ``..`` component; a destination symlink is resolved once.
    limits : ArchiveLimits
        Expanded-size and member-count ceilings enforced during extraction.
    token_factory : collections.abc.Callable[[int], str]
        Shared source for generated staging, payload, backup, restore, and
        manifest basenames. The default at the composition root is
        ``secrets.token_hex``; inject a deterministic source in tests instead
        of reading randomness a second way.

    Returns
    -------
    tuple[pathlib.Path, ...]
        The paths of the files written during extraction, in archive order.

    Raises
    ------
    RuntimeError
        If the platform lacks anchored directory operations. Nothing is
        created.
    ValueError
        If *output_dir* contains a ``..`` component, an injected basename is
        not a single component, or a member name escapes *output_dir*,
        contains a NUL or backslash,
        uses a non-portable or ambiguous spelling, claims the reserved lock
        entry, or the archive exceeds a member-count or expanded-byte ceiling.
        Lexical, member-count, and declared-size checks run before the output
        directory exists; header and CRC checks run while staging.
    zipfile.BadZipFile
        If *archive_bytes* is not a valid ZIP archive. Nothing is published.
    OSError
        If the output-directory lock cannot be acquired, publication fails, or
        removing the staging tree fails after publication succeeds. A
        publication failure rolls back every destination this run replaced; a
        staging-cleanup failure leaves the new outputs installed and does not
        roll back publication. Backup removal is best-effort, so a retained
        backup may remain on disk.
    RollbackIncompleteError
        If rollback cannot restore an original destination, remove a newly
        published file, establish ownership because another writer intervened,
        or finish after an interruption or a failed directory sync. The
        staging directory and its recovery manifests are retained; a manifest
        may be absent or stale when recovery cannot write it, and lists only
        the backups that remain.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these for the public contract.
    require_operations()
    # Lexical, count, and declared-size checks run before the output directory
    # exists; header and CRC checks run while staging, still before publication.
    with _validated_contents(archive_bytes, limits) as contents:
        # Resolve once, so the record check and publication agree on the root.
        output_root = _resolved_output_root(output_dir)
        _require_contents_containable(contents, output_root=output_root)
        return _extract_locked(
            contents,
            output_root=output_root,
            token_factory=token_factory,
        )
