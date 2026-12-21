"""Descriptor-anchored recovery-backup inspection tests."""

from __future__ import annotations

import os
import typing as typ

import pytest

from benchmarks._archive_backup_inspection import existing_backups
from benchmarks._archive_fs import identity
from benchmarks._archive_manifests import ManifestTarget
from benchmarks._archive_state import _signature_of
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    collect_backup_inspections,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

pytestmark = ANCHORED_ONLY


@pytest.fixture
def backup_root(tmp_path: pth.Path) -> pth.Path:
    """Create the output root used by descriptor-anchored inspections."""
    root = tmp_path / "output"
    root.mkdir()
    return root


def _target(root: pth.Path, root_fd: int) -> ManifestTarget:
    """Build the pinned manifest target for *root_fd*."""
    return ManifestTarget(
        root, root_fd, identity(root_fd), lambda _length: "manifest-token"
    )


def test_backup_inspection_rejects_replaced_ancestor(
    backup_root: pth.Path,
) -> None:
    """A symlink replacement of a recorded backup parent stays unknown."""
    parent = backup_root / "nested"
    parent.mkdir()
    backup = parent / "a.backup"
    backup.write_bytes(b"old")
    destination = backup_root / "nested" / "a.json"
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    expected_parent = identity(parent_fd)
    os.close(parent_fd)
    moved = backup_root / "moved"
    parent.rename(moved)
    parent.symlink_to(moved, target_is_directory=True)
    root_fd = os.open(backup_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        outcomes = collect_backup_inspections(
            existing_backups(
                {destination: backup},
                signatures={destination: _signature_of(backup.lstat())},
                target=_target(backup_root, root_fd),
                parent_identities={destination: expected_parent},
            )
        )
    finally:
        os.close(root_fd)
    outcome = outcomes[destination]
    assert outcome.status == "error", "a substituted parent is never trusted"
    assert isinstance(outcome.failure, (OSError, ValueError)), (
        "the parent replacement's inspection failure is retained"
    )


def test_backup_inspection_distinguishes_missing_parent_from_basename(
    backup_root: pth.Path,
) -> None:
    """Only a missing basename below a verified parent counts as absent."""
    valid_parent = backup_root / "valid"
    valid_parent.mkdir()
    missing_parent = backup_root / "missing"
    missing_basename = valid_parent / "gone.backup"
    missing_ancestor_backup = missing_parent / "gone.backup"
    parent_fd = os.open(valid_parent, os.O_RDONLY | os.O_DIRECTORY)
    valid_identity = identity(parent_fd)
    os.close(parent_fd)
    root_fd = os.open(backup_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        outcomes = collect_backup_inspections(
            existing_backups(
                {
                    backup_root / "valid" / "present.json": missing_basename,
                    backup_root / "missing" / "missing.json": missing_ancestor_backup,
                },
                signatures={},
                target=_target(backup_root, root_fd),
                parent_identities={
                    backup_root / "valid" / "present.json": valid_identity,
                    backup_root / "missing" / "missing.json": (
                        valid_identity[0],
                        valid_identity[1] + 1,
                    ),
                },
            )
        )
    finally:
        os.close(root_fd)
    missing_destination = backup_root / "valid" / "present.json"
    unknown_destination = backup_root / "missing" / "missing.json"
    assert outcomes[missing_destination].status == "missing", (
        "a missing basename under its recorded parent is confirmed absent"
    )
    assert outcomes[unknown_destination].status == "error", (
        "a missing parent is unresolved while a verified missing basename is settled"
    )
    assert isinstance(outcomes[unknown_destination].failure, OSError), (
        "the changed parent is reported as an OS error"
    )
