"""Directory cleanup leaves an original child beneath a replaced ancestor."""

from __future__ import annotations

import typing as typ

from benchmarks._archive_directory_cleanup import remove_created_directories
from benchmarks._archive_fs import identity
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

pytestmark = ANCHORED_ONLY


def test_cleanup_does_not_follow_replaced_ancestor_symlink(
    tmp_path: pth.Path,
) -> None:
    """An ancestor symlink cannot redirect child removal outside its entry."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    ancestor = output_root / "ancestor"
    child = ancestor / "created-child"
    child.mkdir(parents=True)
    with parent_descriptor(child) as child_fd:
        recorded_identity = identity(child_fd)

    moved_ancestor = output_root / "moved-ancestor"
    ancestor.rename(moved_ancestor)
    ancestor.symlink_to(moved_ancestor, target_is_directory=True)

    with parent_descriptor(output_root) as root_fd:
        result = remove_created_directories(
            {child: recorded_identity},
            root_fd=root_fd,
            output_root=output_root,
        )

    assert ancestor.is_symlink(), "the substituted ancestor must remain a symlink"
    assert (moved_ancestor / child.name).is_dir(), (
        "cleanup must leave the original child behind the moved ancestor"
    )
    assert child not in result.removed, (
        "the redirected child must not be reported removed"
    )
    assert len(result.failures) == 1, "the refused traversal must be reported"
    failure_path, failure = result.failures[0]
    assert failure_path == child, "the failure must identify the recorded child"
    assert failure.errno is not None, "the failure must preserve its filesystem cause"
