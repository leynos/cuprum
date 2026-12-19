"""Durability and settled-backup cleanup for benchmark artefact rollback.

Once rollback has restored or removed the destinations it owns, the changed
directories are synced and only then are the backups that protected them
discarded. This module owns that post-decision pass: a backup is held until
its restored destination's directory sync returns, and every cleanup failure
or interruption is recorded so recovery retains staging instead of escaping
to ordinary staging cleanup.
"""

from __future__ import annotations

import errno
import typing as typ

from benchmarks._archive_cleanup import (
    discard_backup,
    discard_backups,
    remove_created_directories,
)
from benchmarks._archive_recovery import raise_incomplete
from benchmarks._archive_state import _BackupOwner
from benchmarks._archive_sync import (
    _sync_directory,
    _sync_directory_descriptor,
    _sync_verified_directories,
)

__all__ = ["discard_settled_backups", "finalize_recovery"]

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import (
        _PublishRecord,
        _RecoveryContext,
        _RollbackState,
    )


def _affected_in(state: _RollbackState, directory: pth.Path) -> set[pth.Path]:
    """Return destinations whose parent is *directory*."""
    return {
        destination for destination in state.changed if destination.parent == directory
    }


def _mark_unresolved(state: _RollbackState, affected: cabc.Set[pth.Path]) -> None:
    """Record *affected* destinations as neither failed nor resolved."""
    state.failed.update(affected)
    state.resolved.difference_update(affected)


def _fail_directory_sync(
    state: _RollbackState,
    directory: pth.Path,
    failure: BaseException,
) -> None:
    """Record a directory's failed probe or sync and its affected restores."""
    state.failures.append(failure)
    _mark_unresolved(state, _affected_in(state, directory))


def _sync_one_rollback_directory(
    state: _RollbackState,
    directory: pth.Path,
    context: _RecoveryContext,
) -> None:
    """Sync one rollback directory, recording whether its restores are durable."""
    try:
        _sync_directory(directory)
    except FileNotFoundError:
        msg = f"rollback directory is no longer a directory: {directory}"
        _fail_directory_sync(state, directory, OSError(msg))
        return
    except OSError as exc:
        # The root pathname can be replaced by a symlink or another entry after
        # its descriptor is pinned; the pinned descriptor still names the root
        # whose entries changed, so sync it directly rather than failing the
        # rollback over the redirected name.
        if directory != context.output_root or exc.errno not in {
            errno.ENOTDIR,
            errno.ELOOP,
        }:
            _fail_directory_sync(state, directory, exc)
            return
        try:
            _sync_directory_descriptor(
                context.output_root_fd,
                directory=directory,
            )
        except OSError as descriptor_error:
            _fail_directory_sync(state, directory, descriptor_error)
            return
    # The sync has returned, so this directory's restores are durable. The
    # backups those restores no longer need are discarded by a separate step,
    # so this pass only records durability.
    state.synced.add(directory)


def _sync_rollback_directories(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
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
            _sync_one_rollback_directory(state, directory, context)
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


def _backup_owner(
    record: _PublishRecord,
    destination: pth.Path,
) -> _BackupOwner:
    """Return the recorded identity and parent for one backup."""
    return _BackupOwner(
        signature=record.backup_signatures.get(destination),
        parent=record.backup_parents.get(destination),
        linked=record.backup_linked.get(destination, False),
    )


def _forget_backup(record: _PublishRecord, destination: pth.Path) -> None:
    """Drop every record of a discarded backup."""
    del record.backups[destination]
    record.backup_signatures.pop(destination, None)
    record.backup_parents.pop(destination, None)
    record.backup_linked.pop(destination, None)


def _discard_durable_restores(
    record: _PublishRecord,
    state: _RollbackState,
    *,
    output_fd: int,
    output_root: pth.Path,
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
        elif discard_backup(
            backup,
            owner=_backup_owner(record, destination),
            output_fd=output_fd,
            output_root=output_root,
        ):
            _forget_backup(record, destination)
            state.restored.discard(destination)


def discard_settled_backups(
    record: _PublishRecord,
    *,
    output_fd: int,
    output_root: pth.Path,
) -> None:
    """Discard every backup that is not itself a published destination.

    Called once the transaction has finished either way: committed, or rolled
    back with every destination restored. A backup retained by an incomplete
    rollback never reaches this function, because that record is handed to the
    recovery report instead.

    A backup path can also be a member's destination, so a backup is skipped
    when this run published that path. Removing it would delete the member that
    was just published there. A backup that cannot be removed stays in
    *record* and is reported with its destination by
    :func:`benchmarks._archive_cleanup.discard_backups`.

    Parameters
    ----------
    record : _PublishRecord
        Publication record holding the remaining backups and their signatures
        and parent identities.
    output_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root the backups are relative to.
    """
    pending = {
        destination: backup
        for destination, backup in record.backups.items()
        if backup not in record.published
    }
    owners = {
        destination: _backup_owner(record, destination) for destination in pending
    }
    failed = discard_backups(
        pending,
        owners=owners,
        output_fd=output_fd,
        output_root=output_root,
    )
    for destination in pending:
        if destination not in failed:
            _forget_backup(record, destination)


def _removed_parent_identities(
    record: _PublishRecord,
    context: _RecoveryContext,
    removed: set[pth.Path],
) -> dict[pth.Path, tuple[int, int]]:
    """Return the surviving parents of *removed* directories with identities."""
    parents: dict[pth.Path, tuple[int, int]] = {}
    for directory in removed:
        parent = directory.parent
        if parent in removed:
            continue
        expected = record.created_parents.get(directory)
        if expected is None:
            expected = record.created.get(parent)
        if expected is None and parent == context.output_root:
            expected = context.output_root_identity
        if expected is not None:
            parents[parent] = expected
    return parents


def _discard_after_sync(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Discard durable backups, recording any interruption or failure."""
    try:
        _discard_durable_restores(
            record,
            state,
            output_fd=context.output_root_fd,
            output_root=context.output_root,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - interruptions must retain staging.
        state.failures.append(exc)


def _clean_up_after_rollback(
    record: _PublishRecord,
    context: _RecoveryContext,
) -> None:
    """Discard settled backups, remove created directories, and sync parents."""
    # A staged payload that never landed is still staging ownership, which
    # the staging cleanup removes; it is not a failure of the rolled-back
    # outputs.
    discard_settled_backups(
        record,
        output_fd=context.output_root_fd,
        output_root=context.output_root,
    )
    removed = remove_created_directories(
        record.created,
        root_fd=context.output_root_fd,
        output_root=context.output_root,
    )
    parents = _removed_parent_identities(record, context, removed)
    if parents:
        _sync_verified_directories(
            context.output_root_fd,
            context.output_root,
            parents,
        )


def finalize_recovery(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Sync a complete rollback, clean up, and retain staging on any failure.

    Every cleanup step is guarded so an interruption or failed parent sync is
    recorded and reported through :func:`raise_incomplete`, retaining staging
    with the backups that remain after whatever cleanup already completed.
    """
    try:
        _sync_rollback_directories(record, state, context)
    except BaseException:  # ruff: ignore[blind-except] - interruptions must retain staging.
        # The pass raised, so only the directories whose sync returned are
        # durable; their backups are safe to drop, and the rest stay because
        # the refreshed manifest must still name them.
        _discard_after_sync(record, state, context)
        raise_incomplete(record, state, context)
    _discard_after_sync(record, state, context)
    if state.failures:
        raise_incomplete(record, state, context)
    try:
        _clean_up_after_rollback(record, context)
    except BaseException as exc:  # ruff: ignore[blind-except] - interruptions must retain staging.
        state.failures.append(exc)
        raise_incomplete(record, state, context)
