"""Commit phase of the benchmark artefact publication transaction.

:func:`benchmarks._archive_publication.Publisher` owns one rename at a time and
the containment that makes it safe. This module drives it as a transaction's
commit phase: every existing destination is backed up before the first rename,
each replacement records the ownership signature it publishes, and the
directories that changed are synced once every rename has landed.

A failure here is handed to :mod:`benchmarks._archive_rollback`, which restores
what this phase replaced.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from benchmarks._archive_cleanup import _sync_directories
from benchmarks._archive_fs import identity
from benchmarks._archive_manifests import (
    create_manifest_directory,
    write_backup_manifest,
)
from benchmarks._archive_preparation import (
    _prepare_backup,
    require_file_destination,
)
from benchmarks._archive_publication import (
    PublicationTarget,
    Publisher,
    StagedOutput,
)
from benchmarks._archive_rollback import discard_settled_backups, recover_publication
from benchmarks._archive_state import _file_signature, _FileSignature, _PublishRecord

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def _ignore(_name: str) -> None:
    """Discard a retirement notification from a caller that does not track it."""


def _record_and_back_up(
    outputs: cabc.Sequence[StagedOutput],
    record: _PublishRecord,
) -> None:
    """Record each destination's signature as it is backed up.

    The signature is recorded immediately before that destination's own
    backup, not for all destinations up front: a backup is a sibling entry, and
    a destination that legitimately names another member's backup would
    otherwise be recorded as absent before the backup created it. The leaf type
    is rechecked here for the same reason: a destination swapped for a FIFO
    after the preflight would otherwise be linked and read as a backup.
    """
    for output in outputs:
        require_file_destination(output.destination)
        record.expected[output.destination] = _file_signature(
            output.destination,
            follow_symlinks=False,
        )
        _prepare_backup(output.destination, record=record)
    _sync_directories({backup.parent for backup in record.backups.values()})


def _preserve_mode(destination: pth.Path, previous: _FileSignature | None) -> None:
    """Keep a replaced destination's original permission bits.

    The rename installs the staged file's mode. Restoring the recorded mode
    stops a refresh from widening a file the operator had restricted; a new
    destination is left as the staged file created it.
    """
    if previous is not None:
        destination.chmod(previous.mode)


def _publish_one(
    publisher: Publisher,
    output: StagedOutput,
    record: _PublishRecord,
) -> None:
    """Record the payload's ownership signature, then replace the destination."""
    previous = _file_signature(output.destination, follow_symlinks=False)
    if previous != record.expected.get(output.destination):
        msg = f"destination changed after preparation: {output.destination}"
        raise ValueError(msg)
    if previous is not None and output.destination not in record.backups:
        msg = f"backup missing for {output.destination}"
        raise ValueError(msg)
    record.previous[output.destination] = previous
    # A rename publishes the staged inode under the destination's name, so the
    # staged signature is the destination's ownership signature. It is recorded
    # before the rename, so an interrupted rename is still attributed to this
    # run rather than left ambiguous.
    record.published[output.destination] = record.staged[output.destination]
    publisher.replace(output)
    _preserve_mode(output.destination, previous)
    # Restoring the mode changes the signature recorded above, so the
    # destination's real signature replaces it for any later rollback.
    record.published[output.destination] = _file_signature(
        output.destination,
        follow_symlinks=False,
    )


def _publish_all(
    publisher: Publisher,
    outputs: cabc.Sequence[StagedOutput],
    record: _PublishRecord,
) -> None:
    """Replace every destination, syncing the directories that changed."""
    for output in outputs:
        _publish_one(publisher, output, record)
    _sync_directories({
        *(destination.parent for destination in record.published),
        *(directory.parent for directory in record.created),
    })


def _publisher(
    *,
    target: PublicationTarget,
    record: _PublishRecord,
    on_retired: cabc.Callable[[str], None] | None,
) -> Publisher:
    """Build the publisher that records created directories into *record*."""
    return Publisher(
        target=target,
        expected_root=identity(target.output_fd),
        on_retired=on_retired if on_retired is not None else _ignore,
        on_created=lambda parts: record.created.add(
            target.output_root.joinpath(*parts)
        ),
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
        Retained staging directory that receives the recovery manifests.
    on_retired : collections.abc.Callable[[str], None] or None
        Called with each payload basename after its rename succeeds.
    """

    target: PublicationTarget
    record: _PublishRecord
    staging_dir: pth.Path
    on_retired: cabc.Callable[[str], None] | None = None


def commit_outputs(
    outputs: cabc.Sequence[StagedOutput],
    *,
    publication: Publication,
) -> None:
    """Publish *outputs* atomically as a set, rolling back on any failure.

    Every existing destination is preflighted and backed up before the first
    rename. If any later step fails, each destination this run replaced is
    handed to :func:`benchmarks._archive_rollback.recover_publication`.

    Parameters
    ----------
    outputs : collections.abc.Sequence[StagedOutput]
        Staged payloads and their destinations in archive order.
    publication : Publication
        The pinned descriptors, progress record, and staging directory.

    Raises
    ------
    RollbackIncompleteError
        If rollback cannot restore a destination; staging, its manifests, and
        the backups that remain are retained for manual recovery.
    Exception
        The originating failure, re-raised once every replaced destination has
        been rolled back.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these.
    target = publication.target
    record = publication.record
    publisher = _publisher(
        target=target,
        record=record,
        on_retired=publication.on_retired,
    )
    try:
        publisher.preflight(outputs)
        _record_and_back_up(outputs, record)
        create_manifest_directory(publication.staging_dir)
        write_backup_manifest(
            record.backups,
            staging_dir=publication.staging_dir,
            output_root=target.output_root,
        )
        _publish_all(publisher, outputs, record)
    except BaseException as exc:
        recover_publication(
            record,
            staging_dir=publication.staging_dir,
            output_root=target.output_root,
            cause=exc,
        )
        raise
    # Every destination is published, so no backup is needed any more. A
    # backup that cannot be removed is reported by `discard_backups`.
    discard_settled_backups(record)
