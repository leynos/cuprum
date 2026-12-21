"""Rollback directory cleanup preserves failures and syncs completed removals."""

from __future__ import annotations

import typing as typ

import benchmarks._archive_directory_cleanup as directory_cleanup
import benchmarks._archive_rollback_cleanup as rollback_cleanup
import benchmarks._archive_sync as archive_sync
from benchmarks._archive_fs import identity
from benchmarks._archive_state import _PublishRecord, _RecoveryContext
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    import pytest

_REMOVAL_FAILURE = OSError("removal failed")
_PARENT_SYNC_FAILURE = OSError("parent sync failed")


def _cleanup_context(output_root: pth.Path, output_fd: int) -> _RecoveryContext:
    """Build the recovery context needed by the cleanup unit tests."""
    return _RecoveryContext(
        staging_dir=output_root,
        staging_fd=output_fd,
        output_root=output_root,
        output_root_fd=output_fd,
        output_root_identity=identity(output_fd),
        cause=OSError("publication failed"),
        token_factory=lambda _length: "rollback-token",
    )


def _path_identity(path: pth.Path) -> tuple[int, int]:
    """Return a path's device/inode pair for recorded directory metadata."""
    status = path.stat()
    return status.st_dev, status.st_ino


def _seed_nested_directories(
    output_root: pth.Path,
) -> tuple[_PublishRecord, pth.Path, pth.Path]:
    """Create the nested existing parents and their two created children."""
    failed_parent = output_root / "one"
    successful_parent = output_root / "two"
    failed_directory = failed_parent / "failed"
    removed_directory = successful_parent / "removed"
    failed_directory.mkdir(parents=True)
    removed_directory.mkdir(parents=True)
    (failed_parent / "keep-child-parent").touch()
    (successful_parent / "keep-parent").touch()
    record = _PublishRecord(
        created={
            failed_directory: _path_identity(failed_directory),
            removed_directory: _path_identity(removed_directory),
        },
        created_parents={
            failed_directory: _path_identity(failed_parent),
            removed_directory: _path_identity(successful_parent),
        },
    )
    return record, failed_directory, removed_directory


@ANCHORED_ONLY
def test_cleanup_attempts_later_parent_sync_after_removal_and_sync_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed removal and parent sync do not hide completed sibling work."""
    output_root = tmp_path / "output"
    record, failed_directory, removed_directory = _seed_nested_directories(output_root)

    real_rmdir = directory_cleanup._rmdir_owned_entry

    def fail_one_removal(parent_fd: int, name: str, expected: tuple[int, int]) -> bool:
        """Fail one directory removal and perform all other removals."""
        if name == "failed":
            raise _REMOVAL_FAILURE
        return real_rmdir(parent_fd, name, expected)

    monkeypatch.setattr(directory_cleanup, "_rmdir_owned_entry", fail_one_removal)
    sync_attempts: list[pth.Path] = []
    real_sync_directories = archive_sync._sync_verified_directories

    def fail_first_sync(
        root_fd: int,
        root: pth.Path,
        parents: cabc.Mapping[pth.Path, tuple[int, int]],
    ) -> None:
        """Fail one parent sync while recording subsequent attempts."""
        real_sync = archive_sync._sync_verified_directory
        first = True

        def observe_sync(
            descriptor: int,
            parts: cabc.Sequence[str],
            *,
            expected: tuple[int, int],
            directory: pth.Path,
        ) -> None:
            """Fail the first sync and record every later attempt."""
            nonlocal first
            sync_attempts.append(directory)
            if first:
                first = False
                raise _PARENT_SYNC_FAILURE
            real_sync(descriptor, parts, expected=expected, directory=directory)

        monkeypatch.setattr(archive_sync, "_sync_verified_directory", observe_sync)
        real_sync_directories(root_fd, root, parents)

    monkeypatch.setattr(archive_sync, "_sync_verified_directories", fail_first_sync)
    failures: list[BaseException] = []
    with parent_descriptor(output_root) as output_fd:
        context = _cleanup_context(output_root, output_fd)
        rollback_cleanup._clean_up_after_rollback(record, context, failures)

    assert not removed_directory.exists(), "the successful removal must take effect"
    assert failed_directory.exists(), "the failed removal must leave its directory"
    assert any("removal failed" in str(error) for error in failures), (
        "the removal failure must be returned"
    )
    sync_error = next(error for error in failures if isinstance(error, ExceptionGroup))
    assert any(
        "parent sync failed" in str(nested) for nested in sync_error.exceptions
    ), "the parent sync failure must be returned"
    assert len(sync_attempts) > 1, "later parent syncs must run after a sync failure"


@ANCHORED_ONLY
def test_cleanup_syncs_parent_after_rmdir_then_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A post-removal interruption is reported after syncing its parent."""
    output_root = tmp_path / "output"
    removed_directory = output_root / "created"
    removed_directory.mkdir(parents=True)
    real_rmdir = directory_cleanup._rmdir_owned_entry

    def remove_then_interrupt(
        parent_fd: int,
        name: str,
        expected: tuple[int, int],
    ) -> bool:
        """Remove the entry, then interrupt before returning its result."""
        real_rmdir(parent_fd, name, expected)
        raise KeyboardInterrupt

    monkeypatch.setattr(
        directory_cleanup,
        "_rmdir_owned_entry",
        remove_then_interrupt,
    )
    synced: list[pth.Path] = []

    def record_syncs(
        _root_fd: int,
        _root: pth.Path,
        parents: cabc.Mapping[pth.Path, tuple[int, int]],
    ) -> None:
        """Record the parents scheduled for sync after removal."""
        synced.extend(parents)

    monkeypatch.setattr(archive_sync, "_sync_verified_directories", record_syncs)
    record = _PublishRecord(
        created={removed_directory: _path_identity(removed_directory)},
        created_parents={removed_directory: _path_identity(output_root)},
    )

    failures: list[BaseException] = []
    with parent_descriptor(output_root) as output_fd:
        rollback_cleanup._clean_up_after_rollback(
            record,
            _cleanup_context(output_root, output_fd),
            failures,
        )

    assert not removed_directory.exists(), "the directory removal must have occurred"
    assert synced == [output_root], "the surviving parent must sync before reporting"
    assert len(failures) == 1, "only the interruption should be reported"
    assert isinstance(failures[0], KeyboardInterrupt), (
        "the interruption must be reported after the parent sync"
    )
