"""Rollback phase of the benchmark artefact publication transaction.

:mod:`benchmarks._archive_commit` backs up every destination it is about to
replace and records the ownership signature each rename publishes. When a step
fails, this module restores or removes every destination this run replaced:
a backed-up destination is restored from its backup, and a destination that did
not exist before is removed.

Rollback refuses to touch a path another writer has taken. One that cannot
finish retains the staging directory with a recovery manifest, records the
unresolved outputs, and raises :class:`RollbackIncompleteError` chained to the
original failure.

Ownership is inferred from signatures, so a destination whose own inode was
replaced by the staged payload is restored atomically: the backup is copied to
a sibling and renamed into place, never held open while the path is unlinked.

The ownership recheck and the destructive step it guards are separate system
calls, so a writer that acts between them can still lose its file; that
interval is outside the guarantee. A hard-linked backup also shares its inode
with the destination at the moment it is taken, so a writer that rewrites the
destination in place can alter the backup too; see
[#855](https://github.com/leynos/cuprum/issues/855).
"""

from __future__ import annotations

import os
import shutil
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import (
    _sync_directories,
    _sync_directory,
    discard_backup,
    discard_backups,
    remove_created_directories,
)
from benchmarks._archive_ownership import (
    _classify_ownership,
    _discard_restore_temporary,
    _replace_path,
    _still_owned,
)
from benchmarks._archive_preparation import (
    _COPY_CHUNK_BYTES,
    _open_exclusive,
    _random_sibling,
    apply_source_metadata,
)
from benchmarks._archive_recovery import (
    RollbackIncompleteError,
    raise_incomplete,
)
from benchmarks._archive_state import (
    _file_signature,
    _PublishRecord,
    _RecoveryContext,
    _RollbackState,
)

__all__ = [
    "RollbackIncompleteError",
    "discard_settled_backups",
    "recover_publication",
]

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature

#: Suffix of the sibling an atomic restore renames onto its destination.
_RESTORE_SUFFIX = ".restore"
#: Attempts at a vacant restore sibling before the restore is abandoned.
_RESTORE_ATTEMPTS = 8


def _restore_temporary(destination: pth.Path) -> pth.Path | None:
    """Return a free sibling that an atomic restore can rename into place."""
    for _ in range(_RESTORE_ATTEMPTS):
        candidate = _random_sibling(destination, _RESTORE_SUFFIX)
        if not candidate.exists():
            return candidate
    return None


def _copy_with_metadata(
    source: pth.Path,
    sink: typ.IO[bytes],
    *,
    path: pth.Path,
) -> None:
    """Copy *source* into *sink*, then apply and flush the source's metadata."""
    with source.open("rb") as stream:
        shutil.copyfileobj(stream, sink, length=_COPY_CHUNK_BYTES)
        sink.flush()
        source_stat = os.fstat(stream.fileno())
        apply_source_metadata(path, sink.fileno(), source_stat)
        os.fsync(sink.fileno())


def _restore_backup(
    destination: pth.Path,
    backup: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> None:
    """Restore *backup* over *destination* without consuming the backup."""
    temporary = _restore_temporary(destination)
    if temporary is None:
        msg = f"cannot find a free restore temporary for {destination}"
        state.failures.append(OSError(msg))
        state.failed.add(destination)
        return
    # Record ownership as soon as the exclusive open returns, before the
    # backup opens, so a backup-open failure still leaves it tracked.
    created = False
    try:
        sink = _open_exclusive(temporary)
        created = True
        with sink:
            _copy_with_metadata(backup, sink, path=temporary)
        if _still_owned(destination, signature, state):
            _replace_path(temporary, destination)
            state.restored.add(destination)
    except OSError as exc:
        state.failures.append(exc)
        state.failed.add(destination)
    finally:
        if created:
            _discard_restore_temporary(temporary, state)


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
    record: _PublishRecord,
    state: _RollbackState,
) -> None:
    """Discard the backups of restores whose directory sync has returned.

    This runs as its own step after the sync pass, so the sync records only
    durability. A backup is held until the sync of the directory holding its
    restored destination has returned, because until then the backup is the
    only durable copy; an interrupted sync pass therefore keeps every backup
    whose durability was never established.
    """
    for destination in [d for d in state.restored if d.parent in state.synced]:
        backup = record.backups.get(destination)
        if backup is None:
            state.restored.discard(destination)
        elif discard_backup(backup):
            del record.backups[destination]
            state.restored.discard(destination)


def _mark_unresolved(state: _RollbackState, affected: cabc.Set[pth.Path]) -> None:
    """Record *affected* destinations as neither failed nor resolved."""
    state.failed.update(affected)
    state.resolved.difference_update(affected)


def _sync_one_rollback_directory(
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
    # The sync has returned, so this directory's restores are durable. The
    # backups those restores no longer need are discarded by a separate step,
    # so this pass only records durability.
    state.synced.add(directory)


def _sync_rollback_directories(
    record: _PublishRecord,
    state: _RollbackState,
) -> None:
    """Sync every directory changed by rollback, recording sync failures.

    The pass records which directories are durable in ``state.synced``; it
    performs no cleanup, so an interruption leaves every backup in place.
    """
    try:
        directories = {destination.parent for destination in state.changed}
        directories.update(directory.parent for directory in record.created)
        ordered = sorted(
            directories,
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in ordered:
            _sync_one_rollback_directory(state, directory)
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


def discard_settled_backups(record: _PublishRecord) -> None:
    """Discard every backup that is not itself a published destination.

    Called once the transaction has finished either way: committed, or rolled
    back with every destination restored. A backup retained by an incomplete
    rollback never reaches this function, because that record is handed to the
    recovery report instead.

    A backup path can also be a member's destination, so a backup is skipped
    when this run published that path. Removing it would delete the member that
    was just published there.
    """
    discard_backups({
        destination: backup
        for destination, backup in record.backups.items()
        if backup not in record.published
    })
    record.backups.clear()


def _finish_recovery(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Sync a complete rollback, clean up, and retain staging on any failure."""
    try:
        _sync_rollback_directories(record, state)
    except BaseException:  # ruff: ignore[blind-except] - interruptions must retain staging.
        # The pass raised, so only the directories whose sync returned are
        # durable; their backups are safe to drop, and the rest stay because
        # the refreshed manifest must still name them.
        _discard_durable_restores(record, state)
        raise_incomplete(record, state, context)
    # Every restored destination's directory is durable now, so the backups
    # that protected them are no longer the only copy. Dropping them before
    # the report is what makes a refreshed manifest list only the backups that
    # remain.
    _discard_durable_restores(record, state)
    if state.failures:
        raise_incomplete(record, state, context)
    # A staged payload that never landed is still staging ownership, which the
    # staging cleanup removes; it is not a failure of the rolled-back outputs.
    discard_settled_backups(record)
    removed = remove_created_directories(record.created)
    with suppress(OSError):
        _sync_directories({directory.parent for directory in removed})


def recover_publication(
    record: _PublishRecord,
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
    cause: BaseException,
) -> None:
    """Roll back publication, retaining staging when recovery is incomplete.

    Parameters
    ----------
    record : _PublishRecord
        Publication record carrying the backups, ownership signatures, and
        created directories observed before the failure.
    staging_dir : pathlib.Path
        Retained staging directory that receives the recovery manifests.
    output_root : pathlib.Path
        Resolved output directory the destinations are relative to.
    cause : BaseException
        The failure that aborted publication; the incomplete-rollback error is
        chained to it.

    Raises
    ------
    RollbackIncompleteError
        If any destination could not be settled, or an interruption stopped
        recovery. Staging and the manifests that describe it are retained.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by raise_incomplete.
    state = _RollbackState()
    context = _RecoveryContext(staging_dir, output_root, cause)
    try:
        _rollback_outputs(
            record.published,
            record.previous,
            record.backups,
            state,
        )
    except BaseException as rollback_error:  # ruff: ignore[blind-except] - must retain staging.
        state.failures.append(rollback_error)
        try:
            _sync_rollback_directories(record, state)
        except BaseException as sync_error:  # ruff: ignore[blind-except] - must retain staging.
            state.failures.append(sync_error)
        raise_incomplete(record, state, context)
    _finish_recovery(record, state, context)
