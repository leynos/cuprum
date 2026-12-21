"""Descriptor-anchored recovery-backup inspection tests."""

from __future__ import annotations

import os
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_manifests import ManifestTarget, existing_backups
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import pathlib as pth

pytestmark = ANCHORED_ONLY


def _target(root: pth.Path, root_fd: int) -> ManifestTarget:
    """Build the pinned manifest target for *root_fd*."""
    return ManifestTarget(
        root, root_fd, identity(root_fd), lambda _length: "manifest-token"
    )


def test_backup_inspection_rejects_replaced_ancestor(
    tmp_path: pth.Path,
) -> None:
    """A symlink replacement of a recorded backup parent stays unknown."""
    root = tmp_path / "output"
    root.mkdir()
    parent = root / "nested"
    parent.mkdir()
    backup = parent / "a.backup"
    backup.write_bytes(b"old")
    destination = root / "nested" / "a.json"
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    expected_parent = identity(parent_fd)
    os.close(parent_fd)
    moved = root / "moved"
    parent.rename(moved)
    parent.symlink_to(moved, target_is_directory=True)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        present, uninspectable = existing_backups(
            {destination: backup},
            target=_target(root, root_fd),
            parent_identities={destination: expected_parent},
        )
    finally:
        os.close(root_fd)
    assert not present, "a backup under a substituted parent is never trusted"
    assert uninspectable == (destination,), "the moved backup remains unresolved"


def test_backup_inspection_distinguishes_missing_parent_from_basename(
    tmp_path: pth.Path,
) -> None:
    """Only a missing basename below a verified parent counts as absent."""
    root = tmp_path / "output"
    root.mkdir()
    valid_parent = root / "valid"
    valid_parent.mkdir()
    missing_parent = root / "missing"
    missing_basename = valid_parent / "gone.backup"
    missing_ancestor_backup = missing_parent / "gone.backup"
    parent_fd = os.open(valid_parent, os.O_RDONLY | os.O_DIRECTORY)
    valid_identity = identity(parent_fd)
    os.close(parent_fd)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        present, uninspectable = existing_backups(
            {
                root / "valid" / "present.json": missing_basename,
                root / "missing" / "missing.json": missing_ancestor_backup,
            },
            target=_target(root, root_fd),
            parent_identities={
                root / "valid" / "present.json": valid_identity,
                root / "missing" / "missing.json": (
                    valid_identity[0],
                    valid_identity[1] + 1,
                ),
            },
        )
    finally:
        os.close(root_fd)
    assert not present, "neither missing backup is reported as present"
    assert uninspectable == (root / "missing" / "missing.json",), (
        "a missing parent is unresolved while a verified missing basename is settled"
    )
