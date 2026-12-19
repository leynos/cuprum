"""Commit phase of the benchmark artefact publication transaction.

:func:`benchmarks._archive_publication.Publisher` owns one rename at a time and
the containment that makes it safe. This module drives it as a transaction's
commit phase: every existing destination is backed up through its verified
parent descriptor before the first rename, each replacement records the
ownership signature it publishes, and the directories that changed are synced
once every rename has landed.

A failure here is handed to :mod:`benchmarks._archive_rollback`, which restores
what this phase replaced.
"""

from __future__ import annotations

import dataclasses as dc
import os
import secrets
import typing as typ

from benchmarks._archive_durability import discard_settled_backups
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
)
from benchmarks._archive_leaf import (
    leaf_mode,
    open_regular_at,
    require_regular_leaf,
)
from benchmarks._archive_manifest_directory import create_manifest_directory
from benchmarks._archive_manifests import (
    ManifestTarget,
    write_backup_manifest,
)
from benchmarks._archive_preparation import _BackupRequest, _prepare_backup
from benchmarks._archive_publication import (
    PublicationTarget,
    Publisher,
    StagedOutput,
)
from benchmarks._archive_rollback import recover_publication
from benchmarks._archive_state import (
    _file_signature,
    _file_signature_at,
    _FileSignature,
    _PublishRecord,
    _RecoveryContext,
    _signature_of,
)
from benchmarks._archive_sync import _sync_verified_directories
from benchmarks._archive_walk import (
    _ChainRequest,
    open_directory_chain,
    open_existing_parent,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

#: Source of generated backup and restore basenames; *n* is the hex length.
type TokenFactory = cabc.Callable[[int], str]


def _ignore(_name: str) -> None:
    """Discard a retirement notification from a caller that does not track it."""


def _record_and_back_up(
    outputs: cabc.Sequence[StagedOutput],
    publication: Publication,
) -> None:
    """Record each destination's signature as it is backed up.

    Every lookup and backup operation runs relative to the parent descriptor
    opened below the pinned output root, so a directory component replaced
    after preflight cannot redirect a backup. A destination that legitimately
    names another member's backup is excluded from backup allocation, and each
    signature is recorded immediately before that destination's own backup so
    another member's backup cannot be mistaken for an existing destination.
    """
    target = publication.target
    record = publication.record
    output_root = target.output_root
    planned: dict[pth.Path, set[str]] = {}
    for output in outputs:
        planned.setdefault(output.destination.parent, set()).add(
            output.destination.name
        )
    reserved = {parent: frozenset(names) for parent, names in planned.items()}
    for output in outputs:
        relative = output.destination.relative_to(output_root)
        with open_existing_parent(
            target.output_fd,
            relative.parts[:-1],
            destination=output.destination,
        ) as parent_fd:
            if parent_fd is None:
                record.expected[output.destination] = None
                continue
            leaf = relative.parts[-1]
            require_regular_leaf(
                leaf_mode(parent_fd, leaf),
                destination=output.destination,
            )
            record.expected[output.destination] = _file_signature_at(parent_fd, leaf)
            _prepare_backup(
                _BackupRequest(
                    parent_fd=parent_fd,
                    destination=output.destination,
                    record=record,
                    reserved=reserved.get(output.destination.parent, frozenset()),
                    token_factory=publication.token_factory,
                )
            )
    _sync_backup_parents(target, record)


def _sync_backup_parents(
    target: PublicationTarget,
    record: _PublishRecord,
) -> None:
    """Sync the verified directories holding prepared backups."""
    directories = {
        record.backups[destination].parent: record.backup_parents[destination]
        for destination in record.backups
        if destination in record.backup_parents
    }
    _sync_verified_directories(
        target.output_fd,
        target.output_root,
        directories,
    )


def _apply_staged_mode(
    output: StagedOutput,
    *,
    payload_fd: int,
    previous: _FileSignature | None,
) -> _FileSignature:
    """Apply *previous*'s mode to the staged inode and return its identity.

    Applying the mode before the rename means the staged inode carries its
    final permissions when it lands, so the recorded signature stays accurate
    without a post-rename change.

    Returns
    -------
    _FileSignature
        Signature of the staged payload after its mode is applied.
    """
    with open_directory_chain(
        payload_fd,
        output.payload_parts[:-1],
        request=_ChainRequest(output.destination, create=False),
    ) as source_fd:
        descriptor, _ = open_regular_at(
            source_fd,
            output.payload_parts[-1],
            destination=output.destination,
        )
        with closing_descriptor(descriptor):
            if previous is not None:
                os.fchmod(descriptor, previous.mode)
            return _signature_of(os.fstat(descriptor))


def _publish_one(
    publisher: Publisher,
    output: StagedOutput,
    record: _PublishRecord,
) -> None:
    """Record the payload's ownership signature, then replace the destination."""
    destination = output.destination
    previous = _file_signature(destination, follow_symlinks=False)
    if previous != record.expected.get(destination):
        msg = f"destination changed after preparation: {destination}"
        raise ValueError(msg)
    if previous is not None and destination not in record.backups:
        msg = f"backup missing for {destination}"
        raise ValueError(msg)
    record.previous[destination] = previous
    # The rename publishes the staged inode under the destination's name, so
    # the signature observed after applying the previous mode is recorded
    # before the rename. An interrupted rename is therefore still attributed
    # to this run rather than left ambiguous.
    signature = _apply_staged_mode(
        output,
        payload_fd=publisher.target.payload_fd,
        previous=previous,
    )
    record.staged[destination] = signature
    record.published[destination] = signature
    publisher.replace(output)


def _publish_all(
    publisher: Publisher,
    outputs: cabc.Sequence[StagedOutput],
    record: _PublishRecord,
) -> None:
    """Replace every destination, syncing the directories that changed."""
    for output in outputs:
        _publish_one(publisher, output, record)
    target = publisher.target
    directories = {**record.published_parents}
    for path, observed in record.created.items():
        directories.setdefault(path, observed)
        parent_observed = record.created_parents.get(path)
        if parent_observed is not None:
            directories.setdefault(path.parent, parent_observed)
    _sync_verified_directories(
        target.output_fd,
        target.output_root,
        directories,
    )


def _publisher(
    *,
    target: PublicationTarget,
    record: _PublishRecord,
    on_retired: cabc.Callable[[str], None] | None,
) -> Publisher:
    """Build the publisher that records created directories into *record*."""

    def record_created(
        parts: tuple[str, ...],
        observed: tuple[int, int],
        parent_observed: tuple[int, int],
    ) -> None:
        """Record a directory this publication created, its identity, and parent."""
        path = target.output_root.joinpath(*parts)
        record.created[path] = observed
        record.created_parents[path] = parent_observed

    def record_parent(directory: pth.Path, observed: tuple[int, int]) -> None:
        """Record the verified identity of a directory that received a rename."""
        record.published_parents[directory] = observed

    return Publisher(
        target=target,
        expected_root=identity(target.output_fd),
        on_retired=on_retired if on_retired is not None else _ignore,
        on_created=record_created,
        on_parent=record_parent,
        expected=record.expected,
    )


@dc.dataclass(frozen=True, slots=True)
class Publication:
    """The context one publication transaction runs in.

    Attributes
    ----------
    target : PublicationTarget
        The pinned output root and private payload directory.
    record : _PublishRecord
        Publication record carrying the staged payload signatures, and
        receiving the backups, ownership signatures, and created directories.
    staging_dir : pathlib.Path
        Retained staging directory named in recovery reports.
    staging_fd : int
        Borrowed descriptor for the pinned staging directory; manifest
        operations run relative to it.
    token_factory : collections.abc.Callable[[int], str]
        Source of generated backup and restore sibling basenames.
    on_retired : collections.abc.Callable[[str], None] or None
        Called with each payload basename after its rename succeeds.
    on_manifest_created : collections.abc.Callable[[tuple[int, int]], None] or None
        Called with the recovery-manifest directory's identity once it is
        created, so staging cleanup can verify ownership before removal.
    """

    target: PublicationTarget
    record: _PublishRecord
    staging_dir: pth.Path
    staging_fd: int
    token_factory: TokenFactory = secrets.token_hex
    on_retired: cabc.Callable[[str], None] | None = None
    on_manifest_created: cabc.Callable[[tuple[int, int]], None] | None = None


def commit_outputs(
    outputs: cabc.Sequence[StagedOutput],
    *,
    publication: Publication,
) -> None:
    """Publish *outputs* one file at a time, rolling back on any failure.

    Each destination is replaced atomically by its own rename; the output set
    is not atomically visible as a whole. Every existing destination is
    preflighted and backed up before the first rename. If any later step of
    this function fails, each destination this run replaced is handed to
    :func:`benchmarks._archive_rollback.recover_publication`.

    Parameters
    ----------
    outputs : collections.abc.Sequence[StagedOutput]
        Staged payloads and their destinations in archive order.
    publication : Publication
        The pinned descriptors, progress record, and staging tree.

    Raises
    ------
    RollbackIncompleteError
        If rollback cannot restore a destination; staging, its manifests, and
        the backups that remain are retained for manual recovery.
    Exception
        The originating failure, re-raised once every replaced destination has
        been rolled back.

    Notes
    -----
    Staging cleanup happens after this function returns. A cleanup failure
    then raises ``OSError`` while leaving the new outputs installed and the
    original backups already discarded; it does not trigger rollback.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these.
    target = publication.target
    record = publication.record
    root_identity = identity(target.output_fd)
    manifest_target = ManifestTarget(
        output_root=target.output_root,
        output_fd=target.output_fd,
        output_identity=root_identity,
    )
    publisher = _publisher(
        target=target,
        record=record,
        on_retired=publication.on_retired,
    )
    try:
        publisher.preflight(outputs)
        _record_and_back_up(outputs, publication)
        _write_backup_manifest(publication, manifest_target)
        _publish_all(publisher, outputs, record)
    except BaseException as exc:
        recover_publication(
            record,
            context=_recovery_context(publication, root_identity, exc),
            token_factory=publication.token_factory,
        )
        raise
    # Every destination is published, so no backup is needed any more. A
    # backup that cannot be removed is reported by `discard_backups` and kept
    # in the record's remaining inventory.
    discard_settled_backups(
        record,
        output_fd=target.output_fd,
        output_root=target.output_root,
    )


def _write_backup_manifest(
    publication: Publication,
    manifest_target: ManifestTarget,
) -> None:
    """Create the manifest directory and write the backup manifest."""
    record = publication.record
    with closing_descriptor(
        create_manifest_directory(publication.staging_fd)
    ) as manifest_fd:
        manifest_identity = identity(manifest_fd)
        record.manifest_identity = manifest_identity
        if publication.on_manifest_created is not None:
            publication.on_manifest_created(manifest_identity)
        write_backup_manifest(
            record.backups,
            manifest_fd=manifest_fd,
            staging_fd=publication.staging_fd,
            target=manifest_target,
        )


def _recovery_context(
    publication: Publication,
    root_identity: tuple[int, int],
    cause: BaseException,
) -> _RecoveryContext:
    """Build the recovery context for a failed publication transaction."""
    target = publication.target
    return _RecoveryContext(
        staging_dir=publication.staging_dir,
        staging_fd=publication.staging_fd,
        output_root=target.output_root,
        output_root_fd=target.output_fd,
        output_root_identity=root_identity,
        cause=cause,
    )
