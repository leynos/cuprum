"""Remove archive backups after their protected destinations are settled.

This command module owns disposal attempts and backup-record updates. The
durability policy calls it after directory sync has established when each
backup is safe to remove.
"""

from __future__ import annotations

import logging
import typing as typ

import benchmarks._archive_disposal_diagnostics as _disposal_diagnostics
from benchmarks import _archive_cleanup
from benchmarks._archive_recovery import _failure_detail
from benchmarks._archive_state import _BackupOwner

__all__ = ["discard_settled_backups"]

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
            removed = _archive_cleanup.discard_backup(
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
    on_failure: cabc.Callable[[Exception], None] | None = None,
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
    on_failure : collections.abc.Callable[[Exception], None] or None
        Optional observer that receives each failure before the next disposal.
        Rollback supplies its own collector so an interruption preserves prior
        diagnostics. Commit cleanup leaves this unset and reports warnings.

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
    failed: dict[pth.Path, tuple[pth.Path, Exception | None]] = {}
    try:
        for destination, backup, error in _archive_cleanup.discard_backups(
            pending,
            owners=owners,
            output_fd=output_fd,
            output_root=output_root,
        ):
            if error is None:
                _forget_backup(record, destination)
                continue
            failed[destination] = (backup, error)
            if on_failure is not None:
                on_failure(
                    _disposal_diagnostics._durable_disposal_failure(
                        destination,
                        backup,
                        error,
                    )
                )
    finally:
        _log_discard_failures(failed)
    return {destination: backup for destination, (backup, _) in failed.items()}


def _log_discard_failures(
    failed: cabc.Mapping[pth.Path, tuple[pth.Path, Exception | None]],
) -> None:
    """Report batch removal failures at the cleanup orchestration boundary."""
    for destination, (backup, error) in failed.items():
        detail = f": {_failure_detail(error)}" if error is not None else ""
        _logger.warning(
            "cannot remove recovery backup %s for destination %s%s",
            backup,
            destination,
            detail,
        )


def _discard_after_sync(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Discard durable backups while retaining diagnostics across interruptions."""
    try:
        for destination, backup, error in _discard_durable_restores(
            record,
            state,
            output_fd=context.output_root_fd,
            output_root=context.output_root,
        ):
            state.deferred_disposals[destination] = (backup, error)
    except BaseException as exc:  # ruff: ignore[blind-except] - interruptions must retain staging.
        state.failures.append(exc)
    finally:
        _record_early_disposal_failures(record, state)


def _is_retryable_disposal(error: Exception | None) -> bool:
    """Identify a local refusal that a clean final cleanup may retry."""
    return error is None or isinstance(
        error, _archive_cleanup._BackupRemovalRefusedError
    )


def _record_early_disposal_failures(
    record: _PublishRecord,
    state: _RollbackState,
) -> None:
    """Include disposal diagnostics when recovery will report them now."""
    if not state.failures and all(
        _is_retryable_disposal(error) for _, error in state.deferred_disposals.values()
    ):
        return
    _report_deferred_disposals(record, state)


def _report_deferred_disposals(record: _PublishRecord, state: _RollbackState) -> None:
    """Report retained early refusals once, preserving distinct retry errors."""
    for destination, (backup, error) in state.deferred_disposals.items():
        if record.backups.get(destination) != backup:
            continue
        if any(error is failure for failure in state.failures):
            continue
        state.failures.append(
            _disposal_diagnostics._durable_disposal_failure(destination, backup, error)
        )
    state.deferred_disposals.clear()
