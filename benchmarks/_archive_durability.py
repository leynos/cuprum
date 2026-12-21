"""Durability and settled-backup cleanup for benchmark artefact rollback.

Once rollback has restored or removed the destinations it owns, the changed
directories are synced through identity-verified descriptors and only then are
the backups that protected them discarded. This module owns that post-decision
pass: a backup is held until its restored destination's directory sync returns,
and every cleanup failure, including a backup that cannot be removed, or
interruption is recorded so recovery retains staging instead of escaping to
ordinary staging cleanup.
"""

from __future__ import annotations

import logging
import typing as typ

from benchmarks._archive_cleanup import (
    discard_backup,
    discard_backups,
)
from benchmarks._archive_directory_cleanup import remove_created_directories
from benchmarks._archive_recovery import persist_incomplete_recovery
from benchmarks._archive_rollback_sync import _sync_rollback_directories
from benchmarks._archive_state import _BackupOwner
from benchmarks._archive_sync import _sync_verified_directories

__all__ = ["discard_settled_backups", "finalize_recovery"]

_logger = logging.getLogger(__name__)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import (
        _PublishRecord,
        _RecoveryContext,
        _RollbackState,
    )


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
) -> cabc.Iterator[tuple[pth.Path, pth.Path, Exception | None]]:
    """Discard the backups of restores whose directory sync has returned.

    This runs as its own step after the sync pass, so the sync records only
    durability. A backup is held until the sync of the directory holding its
    restored destination has returned, because until then the backup is the
    only durable copy; an interrupted sync pass therefore keeps every backup
    whose durability was never established.

    Yields
    ------
    tuple[pathlib.Path, pathlib.Path, Exception or None]
        Failed destination, retained backup, and any ordinary disposal error.
        Each failure is yielded before attempting the next backup, so a later
        interruption cannot discard a completed disposal diagnostic.
    """
    for destination in sorted(d for d in state.restored if d.parent in state.synced):
        backup = record.backups.get(destination)
        if backup is None:
            state.restored.discard(destination)
            continue
        try:
            removed = discard_backup(
                backup,
                owner=_backup_owner(record, destination),
                output_fd=output_fd,
                output_root=output_root,
            )
        except (OSError, ValueError) as error:
            yield destination, backup, error
            continue
        if removed:
            _forget_backup(record, destination)
            state.restored.discard(destination)
        else:
            yield destination, backup, None


def discard_settled_backups(
    record: _PublishRecord,
    *,
    output_fd: int,
    output_root: pth.Path,
) -> dict[pth.Path, pth.Path]:
    """Discard every backup that is not itself a published destination.

    Called once the transaction has finished either way: committed, or rolled
    back with every destination restored. A backup retained by an incomplete
    rollback never reaches this function, because that record is handed to the
    recovery report instead.

    A backup path can also be a member's destination, so a backup is skipped
    when this run published that path. Removing it would delete the member that
    was just published there. A backup that cannot be removed stays in
    *record*. This orchestration boundary reports each retained backup
    and its destination after the removal adapter returns its failure detail.

    Parameters
    ----------
    record : _PublishRecord
        Publication record holding the remaining backups and their signatures
        and parent identities.
    output_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root the backups are relative to.

    Returns
    -------
    dict[pathlib.Path, pathlib.Path]
        Destinations whose settled backup could not be removed, mapped to that
        backup. Successful commit cleanup treats this as a warning; rollback
        reports any remaining entry as incomplete cleanup.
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
    _log_discard_failures(failed)
    for destination in pending:
        if destination not in failed:
            _forget_backup(record, destination)
    return {destination: backup for destination, (backup, _) in failed.items()}


def _log_discard_failures(
    failed: cabc.Mapping[pth.Path, tuple[pth.Path, Exception | None]],
) -> None:
    """Report batch removal failures at the cleanup orchestration boundary."""
    for destination, (backup, error) in failed.items():
        detail = f": {error}" if error is not None else ""
        _logger.warning(
            "cannot remove recovery backup %s for destination %s%s",
            backup,
            destination,
            detail,
        )


def _created_parent_identity(
    record: _PublishRecord,
    parent: pth.Path,
) -> tuple[int, int] | None:
    """Return the unambiguous creation-time identity of a surviving parent."""
    observations = {
        observed
        for directory, observed in record.created_parents.items()
        if directory.parent == parent
    }
    return next(iter(observations)) if len(observations) == 1 else None


def _removed_parent_identities(
    record: _PublishRecord,
    context: _RecoveryContext,
    parents_to_sync: set[pth.Path],
) -> dict[pth.Path, tuple[int, int]]:
    """Return surviving parents of attempted removals with recorded identities."""
    parents: dict[pth.Path, tuple[int, int]] = {}
    for parent in parents_to_sync:
        expected = record.created.get(parent)
        if expected is None:
            expected = _created_parent_identity(record, parent)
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
    """Discard durable backups while retaining diagnostics across interruptions."""
    failed: dict[pth.Path, tuple[pth.Path, Exception | None]] = {}
    try:
        for destination, backup, error in _discard_durable_restores(
            record,
            state,
            output_fd=context.output_root_fd,
            output_root=context.output_root,
        ):
            failed[destination] = (backup, error)
    except BaseException as exc:  # ruff: ignore[blind-except] - interruptions must retain staging.
        state.failures.append(exc)
    finally:
        _record_early_disposal_failures(state, failed)


def _backup_cleanup_failure(
    failed: cabc.Mapping[pth.Path, pth.Path],
) -> OSError | None:
    """Describe retained settled backups as a failure, if any remain."""
    if not failed:
        return None
    retained = ", ".join(
        f"{backup} for {destination}"
        for destination, backup in sorted(
            failed.items(),
            key=lambda item: str(item[0]),
        )
    )
    return OSError(f"cannot remove settled recovery backups: {retained}")


def _record_early_disposal_failures(
    state: _RollbackState,
    failed: cabc.Mapping[pth.Path, tuple[pth.Path, Exception | None]],
) -> None:
    """Include disposal diagnostics when recovery will report them now."""
    if not state.failures and not any(error for _, error in failed.values()):
        return
    for destination, (backup, error) in failed.items():
        state.failures.append(_durable_disposal_failure(destination, backup, error))


def _durable_disposal_failure(
    destination: pth.Path,
    backup: pth.Path,
    error: Exception | None,
) -> Exception:
    """Describe a failed durable-backup removal with its destination context."""
    if error is not None:
        error.add_note(
            f"while removing settled backup {backup} for destination {destination}"
        )
        return error
    detail = f"cannot remove settled recovery backup {backup} for {destination}"
    return OSError(detail)


def _clean_up_after_rollback(
    record: _PublishRecord,
    context: _RecoveryContext,
) -> list[BaseException]:
    """Discard settled backups, remove created directories, and sync parents.

    Every step is attempted even when an earlier one reports a failure, and
    each failure is returned so ``finalize_recovery`` can report all of them.

    Returns
    -------
    list[BaseException]
        Failures raised by the cleanup steps, in the order attempted.
    """
    errors: list[BaseException] = []
    try:
        failed = discard_settled_backups(
            record,
            output_fd=context.output_root_fd,
            output_root=context.output_root,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - report and continue.
        errors.append(exc)
    else:
        backup_failure = _backup_cleanup_failure(failed)
        if backup_failure is not None:
            errors.append(backup_failure)
    try:
        removal = remove_created_directories(
            record.created,
            root_fd=context.output_root_fd,
            output_root=context.output_root,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - report and continue.
        errors.append(exc)
        return errors
    errors.extend(error for _, error in removal.failures)
    parents = _removed_parent_identities(
        record,
        context,
        removal.parents - removal.removed,
    )
    if parents:
        try:
            _sync_verified_directories(
                context.output_root_fd,
                context.output_root,
                parents,
            )
        except BaseException as exc:  # ruff: ignore[blind-except] - report all.
            errors.append(exc)
    if removal.interruption is not None:
        errors.append(removal.interruption)
    return errors


def _record_cleanup_failures(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Append cleanup errors or interruptions to rollback state."""
    try:
        state.failures.extend(_clean_up_after_rollback(record, context))
    except BaseException as exc:  # ruff: ignore[blind-except] - interruptions must retain staging.
        state.failures.append(exc)


def finalize_recovery(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Sync a complete rollback, clean up, and retain staging on any failure.

    Every cleanup step is guarded so an interruption, a failed parent sync, or
    a backup that cannot be discarded is recorded. Incomplete recovery persists
    its manifests before the ``RollbackIncompleteError`` is raised, retaining
    staging with the backups that remain after completed cleanup.
    """
    try:
        _sync_rollback_directories(record, state, context)
    except BaseException:  # ruff: ignore[blind-except] - interruptions must retain staging.
        # The pass raised, so only the directories whose sync returned are
        # durable; their backups are safe to drop, and the rest stay because
        # the refreshed manifest must still name them.
        _discard_after_sync(record, state, context)
        error = persist_incomplete_recovery(record, state, context)
        raise error from context.cause
    _discard_after_sync(record, state, context)
    if not state.failures:
        _record_cleanup_failures(record, state, context)
    if state.failures:
        error = persist_incomplete_recovery(record, state, context)
        raise error from context.cause
