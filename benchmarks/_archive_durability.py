"""Decide when rollback cleanup is durable enough to discard backups."""

from __future__ import annotations

import typing as typ

import benchmarks._archive_disposal as _disposal
import benchmarks._archive_rollback_cleanup as _rollback_cleanup
from benchmarks._archive_disposal import discard_settled_backups
from benchmarks._archive_recovery import persist_incomplete_recovery
from benchmarks._archive_rollback_sync import _sync_rollback_directories

__all__ = ["discard_settled_backups", "finalize_recovery"]

if typ.TYPE_CHECKING:
    from benchmarks._archive_state import (
        _PublishRecord,
        _RecoveryContext,
        _RollbackState,
    )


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
        _disposal._discard_after_sync(record, state, context)
        _disposal._report_deferred_disposals(record, state)
        error = persist_incomplete_recovery(record, state, context)
        raise error from context.cause
    _disposal._discard_after_sync(record, state, context)
    if not state.failures:
        _rollback_cleanup._record_cleanup_failures(record, state, context)
    if state.failures:
        _disposal._report_deferred_disposals(record, state)
        error = persist_incomplete_recovery(record, state, context)
        raise error from context.cause
    state.deferred_disposals.clear()
