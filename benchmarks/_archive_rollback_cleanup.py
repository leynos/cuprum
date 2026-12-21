"""Remove rollback-created directories and sync surviving parents."""

from __future__ import annotations

import typing as typ

import benchmarks._archive_directory_cleanup as _directory_cleanup
import benchmarks._archive_disposal as _disposal
from benchmarks import _archive_sync

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import (
        _PublishRecord,
        _RecoveryContext,
        _RollbackState,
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
        _disposal.discard_settled_backups(
            record,
            output_fd=context.output_root_fd,
            output_root=context.output_root,
            on_failure=errors.append,
        )
    except BaseException as exc:  # ruff: ignore[blind-except] - report and continue.
        errors.append(exc)
    try:
        removal = _directory_cleanup.remove_created_directories(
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
            _archive_sync._sync_verified_directories(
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
