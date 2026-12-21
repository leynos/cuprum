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

import errno
import typing as typ

from benchmarks._archive_durability import discard_settled_backups
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
)
from benchmarks._archive_leaf import (
    leaf_mode,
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
from benchmarks._archive_publication_context import (
    Publication,
    _recovery_context,
)
from benchmarks._archive_rollback import recover_publication
from benchmarks._archive_stage_apply import _apply_staged_mode
from benchmarks._archive_state import (
    _file_signature,
    _file_signature_at,
    _PublishRecord,
    _record_unique_identity,
)
from benchmarks._archive_sync import _sync_verified_directories
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

#: Source of generated backup and restore basenames; *n* is the hex length.
type TokenFactory = cabc.Callable[[int], str]


def _ignore(_name: str) -> None:
    """Discard a retirement notification from a caller that does not track it."""


def _planned_names(
    outputs: cabc.Sequence[StagedOutput],
) -> dict[pth.Path, frozenset[str]]:
    """Return every destination basename planned in each parent directory."""
    planned: dict[pth.Path, set[str]] = {}
    for output in outputs:
        planned.setdefault(output.destination.parent, set()).add(
            output.destination.name
        )
    return {parent: frozenset(names) for parent, names in planned.items()}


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
    reserved = _planned_names(outputs)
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
    directories: dict[pth.Path, tuple[int, int]] = {}
    for destination, backup in record.backups.items():
        expected = record.backup_parents.get(destination)
        if expected is None:
            continue
        _record_unique_identity(
            directories,
            backup.parent,
            expected,
            subject="backup directory",
        )
    _sync_verified_directories(
        target.output_fd,
        target.output_root,
        directories,
    )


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
    expected_identity = record.staged_identities.get(destination)
    if expected_identity is None:
        msg = f"staged payload identity unavailable: {destination}"
        raise ValueError(msg)
    signature = _apply_staged_mode(
        output,
        payload_fd=publisher.target.payload_fd,
        previous=previous,
        expected_identity=expected_identity,
    )
    record.staged[destination] = signature
    publisher.replace(output)


def _changed_directories(
    record: _PublishRecord,
) -> dict[pth.Path, tuple[int, int]]:
    """Collect verified identities for directories publication changed."""
    directories: dict[pth.Path, tuple[int, int]] = {}
    for directory, expected in record.published_parents.items():
        _record_unique_identity(
            directories,
            directory,
            expected,
            subject="destination directory",
        )
    for path, observed in record.created.items():
        if observed is None:
            msg = f"created directory identity unavailable: {path}"
            raise OSError(errno.ESTALE, msg, str(path))
        _record_unique_identity(
            directories,
            path,
            observed,
            subject="created directory",
        )
        parent_observed = record.created_parents.get(path)
        if parent_observed is not None:
            _record_unique_identity(
                directories,
                path.parent,
                parent_observed,
                subject="created directory parent",
            )
    return directories


def _publish_all(
    publisher: Publisher,
    outputs: cabc.Sequence[StagedOutput],
    record: _PublishRecord,
) -> None:
    """Replace every destination, syncing the directories that changed."""
    for output in outputs:
        _publish_one(publisher, output, record)
    target = publisher.target
    _sync_verified_directories(
        target.output_fd,
        target.output_root,
        _changed_directories(record),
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
        observed: tuple[int, int] | None,
        parent_observed: tuple[int, int],
    ) -> None:
        """Record a directory this publication created, its identity, and parent."""
        path = target.output_root.joinpath(*parts)
        previous = record.created.get(path)
        if observed is not None and previous not in {None, observed}:
            msg = f"created directory changed identity during publication: {path}"
            raise OSError(errno.ESTALE, msg, str(path))
        if observed is not None or path not in record.created:
            record.created[path] = observed
        _record_unique_identity(
            record.created_parents,
            path,
            parent_observed,
            subject="created directory parent",
        )

    def record_parent(
        destination: pth.Path,
        directory: pth.Path,
        observed: tuple[int, int],
    ) -> None:
        """Record the destination about to be installed and its parent identity."""
        _record_unique_identity(
            record.published_parents,
            directory,
            observed,
            subject="destination directory",
        )
        signature = record.staged.get(destination)
        if signature is not None:
            record.published[destination] = signature

    return Publisher(
        target=target,
        expected_root=identity(target.output_fd),
        on_retired=on_retired if on_retired is not None else _ignore,
        on_created=record_created,
        on_parent=record_parent,
        expected=record.expected,
    )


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
    then raises ``OSError`` while leaving the new outputs installed; it does
    not trigger rollback. Backup removal is best-effort, so a retained backup
    may still be on disk after a cleanup failure.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these.
    target = publication.target
    record = publication.record
    root_identity = identity(target.output_fd)
    manifest_target = ManifestTarget(
        output_root=target.output_root,
        output_fd=target.output_fd,
        output_identity=root_identity,
        token_factory=publication.token_factory,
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

    def claim(manifest_identity: tuple[int, int]) -> None:
        """Record the created manifest directory before its staging sync."""
        record.manifest_identity = manifest_identity
        if publication.on_manifest_created is not None:
            publication.on_manifest_created(manifest_identity)

    with closing_descriptor(
        create_manifest_directory(
            publication.staging_fd,
            on_created=claim,
        )
    ) as manifest_fd:
        write_backup_manifest(
            record.backups,
            manifest_fd=manifest_fd,
            staging_fd=publication.staging_fd,
            target=manifest_target,
        )
