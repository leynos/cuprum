"""Publication and rollback for staged benchmark artefact outputs.

Destination-local payloads and backups are prepared by the preparation
module; this module replaces each destination atomically and restores the
backups when a replacement fails. If rollback cannot establish ownership,
staging retains a manifest and records unresolved outputs for the operator.
"""

from __future__ import annotations

import os
import pathlib as pth
import shutil
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import (
    _sync_directories,
    _sync_directory,
    discard_backup,
    discard_backups,
    remove_created_directories,
    remove_prepared_temps,
)
from benchmarks._archive_manifests import write_backup_manifest
from benchmarks._archive_preparation import (
    _COPY_CHUNK_BYTES,
    _apply_metadata,
    _open_exclusive,
    _prepare_outputs,
    _sibling_path,
)
from benchmarks._archive_recovery import (
    RollbackIncompleteError,
    raise_incomplete,
)
from benchmarks._archive_state import (
    _file_signature,
    _PublishProgress,
    _RecoveryContext,
    _RollbackState,
)

# The recovery error is part of this module's contract: callers catch it
# around `publish_staged_outputs`, so the import above is the re-export.
__all__ = ["RollbackIncompleteError", "publish_staged_outputs"]

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_state import _FileSignature


def _collect_unlink_failure(destination: pth.Path, state: _RollbackState) -> None:
    """Unlink *destination*, recording a failure and the pending removal."""
    try:
        destination.unlink(missing_ok=True)
    except OSError as exc:
        state.failures.append(exc)
        state.removals.add(destination)
        state.failed.add(destination)


def _replace_path(source: pth.Path, destination: pth.Path) -> None:
    """Replace *destination* with *source* atomically."""
    pth.Path.replace(source, destination)


def _restore_backup(
    destination: pth.Path,
    backup: pth.Path,
    state: _RollbackState,
) -> None:
    """Copy *backup* over *destination* without consuming the backup."""
    temporary = _sibling_path(destination, ".restore")
    try:
        with _open_exclusive(temporary) as sink, backup.open("rb") as source:
            shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
            sink.flush()
            source_stat = os.fstat(source.fileno())
            _apply_metadata(temporary, sink.fileno(), source_stat)
            os.fsync(sink.fileno())
        _replace_path(temporary, destination)
        state.restored.add(destination)
    except OSError as exc:
        state.failures.append(exc)
        state.failed.add(destination)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def _undo_owned_output(
    destination: pth.Path,
    backups: cabc.Mapping[pth.Path, pth.Path],
    state: _RollbackState,
) -> None:
    """Restore the backup or remove a published file this run still owns."""
    backup = backups.get(destination)
    if backup is None:
        _collect_unlink_failure(destination, state)
    else:
        _restore_backup(destination, backup, state)


type _OwnershipOutcome = typ.Literal["owned", "unchanged", "foreign", "absent"]


def _classify_ownership(
    current: _FileSignature | None,
    published: _FileSignature | None,
    previous: _FileSignature | None,
    *,
    has_backup: bool,
) -> _OwnershipOutcome:
    """Classify whether rollback still owns the destination at *current*.

    Returns
    -------
    _OwnershipOutcome
        ``"owned"`` when the published file is still in place,
        ``"unchanged"`` when the replacement never took effect,
        ``"foreign"`` when another writer owns a path with a backup, and
        ``"absent"`` when another writer owns a path with no backup.
    """
    if current == published:
        return "owned"
    if current == previous:
        return "unchanged"
    return "foreign" if has_backup else "absent"


def _rollback_outputs(
    published: cabc.Mapping[pth.Path, _FileSignature | None],
    previous: cabc.Mapping[pth.Path, _FileSignature | None],
    backups: cabc.Mapping[pth.Path, pth.Path],
    state: _RollbackState,
) -> None:
    """Restore or remove this run's files, recording any failures."""
    for destination, signature in reversed(list(published.items())):
        try:
            current_signature = _file_signature(destination, follow_symlinks=False)
        except OSError as exc:
            state.failures.append(exc)
            state.unknown.add(destination)
        else:
            match _classify_ownership(
                current_signature,
                signature,
                previous.get(destination),
                has_backup=destination in backups,
            ):
                case "owned":
                    _undo_owned_output(destination, backups, state)
                    state.changed.add(destination)
                case "foreign":
                    # Another writer owns the path; keep the backup and report it.
                    msg = (
                        f"cannot establish ownership of {destination}; backup retained"
                    )
                    state.failures.append(OSError(msg))
                    state.failed.add(destination)
                case "unchanged" | "absent":
                    pass
        if destination not in state.failed:
            state.resolved.add(destination)


def _discard_durable_restores(
    progress: _PublishProgress,
    state: _RollbackState,
    directory: pth.Path,
) -> None:
    """Discard backups whose restores are now durable in *directory*."""
    for destination in [d for d in state.restored if d.parent == directory]:
        backup = progress.backups.get(destination)
        if backup is None:
            state.restored.discard(destination)
        elif discard_backup(backup):
            del progress.backups[destination]
            state.restored.discard(destination)


def _mark_unresolved(state: _RollbackState, affected: cabc.Set[pth.Path]) -> None:
    """Record *affected* destinations as neither failed nor resolved."""
    state.failed.update(affected)
    state.resolved.difference_update(affected)


def _sync_one_rollback_directory(
    progress: _PublishProgress,
    state: _RollbackState,
    directory: pth.Path,
) -> None:
    """Sync one rollback directory, recording whether its restores are durable."""
    if not directory.is_dir():
        return
    # An ordinary failure leaves the destinations in *directory* unresolved.
    affected = {
        destination for destination in state.changed if destination.parent == directory
    }
    try:
        _sync_directory(directory)
    except OSError as exc:
        state.failures.append(exc)
        _mark_unresolved(state, affected)
    else:
        _discard_durable_restores(progress, state, directory)


def _sync_rollback_directories(
    progress: _PublishProgress,
    state: _RollbackState,
) -> None:
    """Sync every directory changed by rollback, recording sync failures."""
    directories = {destination.parent for destination in state.changed}
    directories.update(directory.parent for directory in progress.created)
    ordered = sorted(
        directories,
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for index, directory in enumerate(ordered):
        try:
            _sync_one_rollback_directory(progress, state, directory)
        except BaseException:
            # An interrupt is not an ordinary failure: no destination in this
            # or any directory the loop has not yet reached can be claimed
            # durable. Mark them all unresolved before the interruption
            # propagates, so the report does not understate pending work.
            remaining = set(ordered[index:])
            unsynced = {
                destination
                for destination in state.changed
                if destination.parent in remaining
            }
            _mark_unresolved(state, unsynced)
            state.restored.difference_update(unsynced)
            raise


def _recover_publication(
    progress: _PublishProgress,
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
    cause: BaseException,
) -> None:
    """Roll back publication, retaining staging when recovery is incomplete."""
    state = _RollbackState()
    context = _RecoveryContext(staging_dir, output_root, cause)
    try:
        _rollback_outputs(
            progress.published,
            progress.previous,
            progress.backups,
            state,
        )
    except BaseException:  # ruff: ignore[blind-except] - interruptions must retain staging.
        with suppress(BaseException):
            _sync_rollback_directories(progress, state)
        raise_incomplete(progress, state, context)
    try:
        _sync_rollback_directories(progress, state)
    except BaseException:  # ruff: ignore[blind-except] - interruptions must retain staging.
        raise_incomplete(progress, state, context)
    if state.failures:
        raise_incomplete(progress, state, context)
    # Publication succeeded; a leftover temporary is a diagnostic, not a
    # failure of the published outputs.
    with suppress(OSError):
        remove_prepared_temps(progress.prepared)
    _discard_unpublished_backups(progress)
    removed = remove_created_directories(progress.created)
    with suppress(OSError):
        _sync_directories({directory.parent for directory in removed})


def _replace_prepared_output(
    destination: pth.Path,
    *,
    progress: _PublishProgress,
) -> None:
    """Atomically replace one destination with its prepared payload."""
    expected = progress.expected.get(destination)
    if expected is not None and destination not in progress.backups:
        msg = f"backup missing for {destination}"
        raise ValueError(msg)
    if _file_signature(destination, follow_symlinks=False) != expected:
        msg = f"destination changed after preparation: {destination}"
        raise ValueError(msg)
    temporary = progress.prepared[destination]
    progress.previous[destination] = expected
    progress.published[destination] = _file_signature(temporary)
    _replace_path(temporary, destination)


def _replace_prepared_outputs(progress: _PublishProgress) -> None:
    """Replace every destination with its prepared payload."""
    for destination in progress.prepared:
        _replace_prepared_output(destination, progress=progress)


def _sync_replaced_directories(progress: _PublishProgress) -> None:
    """Sync destination directories and the parents of created directories."""
    directories = {destination.parent for destination in progress.published}
    directories.update(directory.parent for directory in progress.created)
    _sync_directories(directories)


def _discard_unpublished_backups(progress: _PublishProgress) -> None:
    """Discard backups that are not also destinations this run published."""
    discard_backups({
        destination: backup
        for destination, backup in progress.backups.items()
        if backup not in progress.published
    })


def publish_staged_outputs(
    outputs: cabc.Mapping[pth.Path, pth.Path],
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
) -> None:
    """Replace each destination, rolling back if publication fails.

    Parameters
    ----------
    outputs : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Staged payload paths keyed by their final destinations.
    staging_dir : pathlib.Path
        Staging directory containing the payload and recovery manifest.
    output_root : pathlib.Path
        Resolved output directory receiving the published files.

    Raises
    ------
    BaseException
        Re-raised after every published destination is rolled back.
    RollbackIncompleteError
        If rollback cannot restore a destination; staging, its manifest, and
        the backups remain for manual recovery.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise these for the public contract.
    progress = _PublishProgress()
    try:
        _prepare_outputs(
            outputs,
            output_root=output_root,
            progress=progress,
        )
        write_backup_manifest(
            progress.backups,
            staging_dir=staging_dir,
            output_root=output_root,
        )
        _replace_prepared_outputs(progress)
        _sync_replaced_directories(progress)
    except BaseException as exc:
        _recover_publication(
            progress,
            staging_dir=staging_dir,
            output_root=output_root,
            cause=exc,
        )
        raise
    _discard_unpublished_backups(progress)
