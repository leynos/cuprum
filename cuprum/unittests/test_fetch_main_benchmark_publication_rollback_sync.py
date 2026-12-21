"""Focused rollback directory-sync isolation tests."""

from __future__ import annotations

import os
import typing as typ

import benchmarks._archive_rollback_sync as rollback_sync
from benchmarks._archive_state import _PublishRecord, _RecoveryContext, _RollbackState

if typ.TYPE_CHECKING:
    import pathlib as pth

    import pytest


def _directory_identity(directory: pth.Path) -> tuple[int, int]:
    """Return a directory identity through a short-lived descriptor."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return rollback_sync.identity(descriptor)
    finally:
        os.close(descriptor)


def _sync_scenario(
    output_root: pth.Path,
) -> tuple[_PublishRecord, _RollbackState, _RecoveryContext, pth.Path, pth.Path]:
    """Build a rollback state with one conflict and one unrelated parent."""
    conflicting_parent = output_root / "conflict"
    unrelated_parent = output_root / "unrelated"
    conflicting_parent.mkdir()
    unrelated_parent.mkdir()
    conflicting_destination = conflicting_parent / "a.json"
    unrelated_destination = unrelated_parent / "b.json"
    output_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        conflict_identity = _directory_identity(conflicting_parent)
        unrelated_identity = _directory_identity(unrelated_parent)
        record = _PublishRecord(
            published_parents={
                conflicting_parent: conflict_identity,
                unrelated_parent: unrelated_identity,
            },
            backup_parents={
                conflicting_destination: (
                    conflict_identity[0],
                    conflict_identity[1] + 1,
                )
            },
        )
        context = _RecoveryContext(
            staging_dir=output_root / "stage",
            staging_fd=output_fd,
            output_root=output_root,
            output_root_fd=output_fd,
            output_root_identity=rollback_sync.identity(output_fd),
            cause=RuntimeError("publication failed"),
        )
        state = _RollbackState(changed={conflicting_destination, unrelated_destination})
    except BaseException:
        os.close(output_fd)
        raise
    # The fixture caller closes the borrowed descriptor after the sync call.
    context.staging_fd = output_fd
    return record, state, context, conflicting_destination, unrelated_destination


def test_identity_conflict_does_not_block_unrelated_parent_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A conflicting parent remains unsynced while its sibling is attempted."""
    record, state, context, conflicting_destination, unrelated_destination = (
        _sync_scenario(tmp_path)
    )
    synced: list[pth.Path] = []
    monkeypatch.setattr(
        rollback_sync,
        "_sync_verified_directory",
        lambda _state, directory, _context, _expected: synced.append(directory),
    )

    rollback_sync._sync_rollback_directories(record, state, context)

    assert unrelated_destination.parent in synced, (
        "an identity conflict for one parent must not prevent a sibling sync"
    )
    assert conflicting_destination.parent not in synced, (
        "a parent with conflicting recorded identities must remain unsynced"
    )
    assert conflicting_destination in state.failed, (
        "the destination under the conflicting parent must remain unresolved"
    )
    assert unrelated_destination not in state.failed, (
        "the unrelated destination must not inherit the identity conflict"
    )
    os.close(context.output_root_fd)
