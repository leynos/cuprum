"""Durable restore cleanup remains visible across incomplete recovery."""

from __future__ import annotations

import typing as typ

import pytest

import benchmarks._archive_durability as durability
from benchmarks._archive_fs import identity
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._archive_state import _PublishRecord, _RecoveryContext, _RollbackState
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY,
    parent_descriptor,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def _context(
    staging_dir: pth.Path,
    staging_fd: int,
    output_root: pth.Path,
    output_fd: int,
) -> _RecoveryContext:
    """Build a recovery context using open, pinned test directories."""
    return _RecoveryContext(
        staging_dir=staging_dir,
        staging_fd=staging_fd,
        output_root=output_root,
        output_root_fd=output_fd,
        output_root_identity=identity(output_fd),
        cause=OSError("publication failed"),
    )


def _restore_record(
    destination: pth.Path,
    backup: pth.Path,
) -> tuple[_PublishRecord, _RollbackState]:
    """Build state for a restore whose destination directory was synced."""
    return (
        _PublishRecord(backups={destination: backup}),
        _RollbackState(restored={destination}, synced={destination.parent}),
    )


@ANCHORED_ONLY
def test_failed_durable_disposal_is_reported_with_other_restore_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An early incomplete report includes a settled backup disposal failure."""
    output_root = tmp_path / "output"
    staging_dir = tmp_path / "staging"
    output_root.mkdir()
    staging_dir.mkdir()
    destination = output_root / "a.json"
    backup = output_root / "a.json.backup"
    record, state = _restore_record(destination, backup)
    state.failures.append(OSError("another restore failed"))
    monkeypatch.setattr(durability, "_sync_rollback_directories", lambda *_: None)
    monkeypatch.setattr(durability, "discard_backup", lambda *_args, **_kwargs: False)

    with (
        parent_descriptor(output_root) as output_fd,
        parent_descriptor(staging_dir) as staging_fd,
    ):
        context = _context(staging_dir, staging_fd, output_root, output_fd)
        with pytest.raises(RollbackIncompleteError) as caught:
            durability.finalize_recovery(record, state, context)

    assert any("a.json.backup" in failure for failure in caught.value.failures), (
        "the retained durable backup must be named in the incomplete report"
    )
    assert record.backups[destination] == backup, (
        "a failed disposal must remain tracked"
    )


@ANCHORED_ONLY
def test_clean_recovery_retries_transient_durable_disposal_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A transient first failure is cleared by ordinary final cleanup retry."""
    output_root = tmp_path / "output"
    staging_dir = tmp_path / "staging"
    output_root.mkdir()
    staging_dir.mkdir()
    destination = output_root / "a.json"
    backup = output_root / "a.json.backup"
    backup.write_bytes(b"old")
    record, state = _restore_record(destination, backup)
    attempts = 0

    def discard_once_then_succeed(*_args: object, **_kwargs: object) -> bool:
        """Report one transient failure followed by a successful retry."""
        nonlocal attempts
        attempts += 1
        return attempts > 1

    import benchmarks._archive_cleanup as cleanup

    monkeypatch.setattr(durability, "_sync_rollback_directories", lambda *_: None)
    monkeypatch.setattr(durability, "discard_backup", discard_once_then_succeed)
    monkeypatch.setattr(cleanup, "discard_backup", discard_once_then_succeed)

    with (
        parent_descriptor(output_root) as output_fd,
        parent_descriptor(staging_dir) as staging_fd,
    ):
        context = _context(staging_dir, staging_fd, output_root, output_fd)
        durability.finalize_recovery(record, state, context)

    assert attempts == 2, "clean recovery must retry a transient disposal failure"
    assert state.failures == [], "a successful retry must leave no stale failure"
    assert destination not in record.backups, (
        "successful cleanup must forget the backup"
    )
