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
from benchmarks._archive_ownership import (
    _classify_ownership,
    _still_owned,
)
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

# Callers catch this around `publish_staged_outputs`; the import is the re-export.
__all__ = ["RollbackIncompleteError", "publish_staged_outputs"]

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from benchmarks._archive_state import _FileSignature


def _replace_path(source: pth.Path, destination: pth.Path) -> None:
    """Replace *destination* with *source* atomically."""
    pth.Path.replace(source, destination)


def _collect_unlink_failure(
    destination: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> None:
    """Unlink *destination* when ownership still holds, recording failures."""
    try:
        if not _still_owned(destination, signature, state):
            return
        destination.unlink(missing_ok=True)
    except OSError as exc:
        state.failures.append(exc)
        state.removals.add(destination)
        state.failed.add(destination)


def _restore_backup(
    destination: pth.Path,
    backup: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> None:
    """Copy *backup* over *destination* without consuming the backup."""
    temporary = _sibling_path(destination, ".restore")
    # Only clean up a temporary this call created. `_sibling_path` accepts a
    # dangling symlink (its `exists()` is False), which `_open_exclusive` then
    # refuses; unlinking that name would delete a file this run never made.
    created = False
    try:
        # Ownership of the temporary is recorded the moment `_open_exclusive`
        # returns, before the backup is opened: a failure opening the backup
        # must still leave the created temporary tracked for cleanup.
        sink = _open_exclusive(temporary)
        created = True
        with sink, backup.open("rb") as source:
            shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
            sink.flush()
            source_stat = os.fstat(source.fileno())
            _apply_metadata(temporary, sink.fileno(), source_stat)
            os.fsync(sink.fileno())
        if not _still_owned(destination, signature, state):
            return
        _replace_path(temporary, destination)
        state.restored.add(destination)
    except OSError as exc:
        state.failures.append(exc)
        state.failed.add(destination)
    finally:
        if created:
            _discard_restore_temporary(temporary, state)


def _discard_restore_temporary(
    temporary: pth.Path,
    state: _RollbackState,
) -> None:
    """Remove a restore temporary this run created, recording a failure.

    On Windows the temporary can inherit the backup's read-only flag, so the
    first unlink fails; clearing the write bit on this path alone lets the
    removal retry. A failure that survives the retry is recorded, not hidden.
    """
    try:
        temporary.unlink(missing_ok=True)
    except OSError:
        try:
            temporary.chmod(0o600)
            temporary.unlink(missing_ok=True)
        except OSError as exc:
            state.failures.append(exc)


def _undo_owned_output(
    destination: pth.Path,
    backup: pth.Path | None,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> None:
    """Restore the backup or remove a published file this run still owns."""
    if backup is None:
        _collect_unlink_failure(destination, signature, state)
    else:
        _restore_backup(destination, backup, signature, state)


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
                    _undo_owned_output(
                        destination,
                        backups.get(destination),
                        signature,
                        state,
                    )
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
        return
    # The sync has returned, so this directory's restores are durable. An
    # interrupt during the backup cleanup must not revoke that, which is why
    # the cleanup runs outside the sync's own failure handling.
    state.synced.add(directory)
    _discard_durable_restores(progress, state, directory)


def _sync_rollback_directories(
    progress: _PublishProgress,
    state: _RollbackState,
) -> None:
    """Sync every directory changed by rollback, recording sync failures."""
    try:
        directories = {destination.parent for destination in state.changed}
        directories.update(directory.parent for directory in progress.created)
        ordered = sorted(
            directories,
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in ordered:
            _sync_one_rollback_directory(progress, state, directory)
    except BaseException as exc:
        # An interrupt is not an ordinary failure: every restored destination
        # whose directory has not completed its sync must be reported. This
        # handler spans the whole pass, so an interrupt raised while the
        # directory set is being built is covered too. Directories that did
        # complete are recorded in `state.synced` and stay resolved.
        state.failures.append(exc)
        unsynced = {
            destination
            for destination in state.changed
            if destination.parent not in state.synced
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
    except BaseException as rollback_error:  # ruff: ignore[blind-except] - must retain staging.
        state.failures.append(rollback_error)
        try:
            _sync_rollback_directories(progress, state)
        except BaseException as sync_error:  # ruff: ignore[blind-except] - must retain staging.
            state.failures.append(sync_error)
        raise_incomplete(progress, state, context)
    try:
        _sync_rollback_directories(progress, state)
    except BaseException:  # ruff: ignore[blind-except] - interruptions must retain staging.
        raise_incomplete(progress, state, context)
    if state.failures:
        raise_incomplete(progress, state, context)
    # Publication succeeded; a leftover temporary is a diagnostic, not a
    # failure of the published outputs, but it must not disappear entirely.
    try:
        remove_prepared_temps(progress.prepared)
    except OSError as exc:
        cause.add_note(f"prepared temporary cleanup failed: {exc}")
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
    # Record ownership only from a payload that actually exists: a missing
    # temporary would otherwise publish `None` as this run's signature, which
    # a later rollback reads as "owned" and restores a backup over a file
    # this run never replaced.
    payload_signature = _file_signature(temporary)
    if payload_signature is None:
        msg = f"prepared payload is missing: {temporary}"
        raise ValueError(msg)
    progress.previous[destination] = expected
    progress.published[destination] = payload_signature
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
