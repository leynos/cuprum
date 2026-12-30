"""Focused rollback directory-sync isolation tests."""

from __future__ import annotations

import errno
import os
import typing as typ
from contextlib import contextmanager

import pytest

import benchmarks._archive_rollback_sync as rollback_sync
from benchmarks._archive_state import _PublishRecord, _RecoveryContext, _RollbackState
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

pytestmark = ANCHORED_ONLY


@contextmanager
def _directory_identity(
    directory: pth.Path,
) -> cabc.Generator[tuple[int, int], None, None]:
    """Yield the identity of *directory* while its descriptor is open."""
    with parent_descriptor(directory) as descriptor:
        yield rollback_sync.identity(descriptor)


@contextmanager
def _sync_scenario(
    output_root: pth.Path,
) -> cabc.Generator[
    tuple[_PublishRecord, _RollbackState, _RecoveryContext, pth.Path, pth.Path],
    None,
    None,
]:
    """Yield a rollback state with one conflict and one unrelated parent."""
    conflicting_parent = output_root / "conflict"
    unrelated_parent = output_root / "unrelated"
    conflicting_parent.mkdir()
    unrelated_parent.mkdir()
    conflicting_destination = conflicting_parent / "a.json"
    unrelated_destination = unrelated_parent / "b.json"
    with (
        parent_descriptor(output_root) as output_fd,
        _directory_identity(conflicting_parent) as conflict_identity,
        _directory_identity(unrelated_parent) as unrelated_identity,
    ):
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
            token_factory=lambda _length: "rollback-token",
        )
        state = _RollbackState(changed={conflicting_destination, unrelated_destination})
        yield record, state, context, conflicting_destination, unrelated_destination


def test_identity_conflict_does_not_block_unrelated_parent_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A conflicting parent remains unsynced while its sibling is attempted."""
    with _sync_scenario(tmp_path) as (
        record,
        state,
        context,
        conflicting_destination,
        unrelated_destination,
    ):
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


class _ScenarioFailureError(RuntimeError):
    """Signal the forced failure used by the descriptor cleanup test."""


def _fail_inside_scenario(output_root: pth.Path, descriptors: list[int]) -> None:
    """Raise while the scenario owns its output-root descriptor."""
    with _sync_scenario(output_root) as (_, _, context, _, _):
        descriptors.append(context.output_root_fd)
        raise _ScenarioFailureError


def test_sync_scenario_closes_root_descriptor_after_failure(tmp_path: pth.Path) -> None:
    """The scenario scope closes its root descriptor when sync assertions fail."""
    descriptors: list[int] = []
    with pytest.raises(_ScenarioFailureError):
        _fail_inside_scenario(tmp_path, descriptors)

    assert len(descriptors) == 1, "the failure path must capture the open descriptor"
    with pytest.raises(OSError, match=r"[Bb]ad file descriptor") as caught:
        os.fstat(descriptors[0])
    assert caught.value.errno == errno.EBADF, (
        "the descriptor must be closed after failure"
    )
