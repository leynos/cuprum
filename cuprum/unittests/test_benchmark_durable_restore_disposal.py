"""Durable restore cleanup remains visible across incomplete recovery."""

from __future__ import annotations

import logging
import typing as typ

import pytest

import benchmarks._archive_cleanup as cleanup
import benchmarks._archive_disposal as disposal
import benchmarks._archive_durability as durability
from benchmarks._archive_fs import identity
from benchmarks._archive_recovery import RollbackIncompleteError
from benchmarks._archive_state import (
    _BackupOwner,
    _PublishRecord,
    _RecoveryContext,
    _RollbackState,
    _signature_of,
)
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
        token_factory=lambda _length: "durable-disposal-token",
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
    monkeypatch.setattr(cleanup, "discard_backup", lambda *_args, **_kwargs: False)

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
@pytest.mark.parametrize("raise_refusal", [False, True])
def test_clean_recovery_retries_transient_durable_disposal_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    caplog: pytest.LogCaptureFixture,
    *,
    raise_refusal: bool,
) -> None:
    """A transient refusal or legacy false result clears on cleanup retry."""
    output_root = tmp_path / "output"
    staging_dir = tmp_path / "staging"
    output_root.mkdir()
    staging_dir.mkdir()
    destination = output_root / "a.json"
    backup = output_root / "a.json.backup"
    backup.write_bytes(b"old")
    record, state = _restore_record(destination, backup)
    attempts = 0
    real_discard = cleanup.discard_backup
    refusal_error = cleanup._BackupRemovalRefusedError()
    refusal_error.add_note("transient refusal")

    def discard_once_then_succeed(
        backup_path: pth.Path,
        *,
        owner: _BackupOwner,
        output_fd: int,
        output_root: pth.Path,
    ) -> bool:
        """Refuse once, then let the real adapter remove the owned backup."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if raise_refusal:
                raise refusal_error
            return False
        return real_discard(
            backup_path,
            owner=owner,
            output_fd=output_fd,
            output_root=output_root,
        )

    monkeypatch.setattr(durability, "_sync_rollback_directories", lambda *_: None)
    monkeypatch.setattr(cleanup, "discard_backup", discard_once_then_succeed)

    with (
        parent_descriptor(output_root) as output_fd,
        parent_descriptor(staging_dir) as staging_fd,
        caplog.at_level(logging.WARNING),
    ):
        record.backup_signatures[destination] = _signature_of(backup.lstat())
        record.backup_parents[destination] = identity(output_fd)
        context = _context(staging_dir, staging_fd, output_root, output_fd)
        durability.finalize_recovery(record, state, context)

    assert attempts == 2, "clean recovery must retry a transient disposal failure"
    assert state.failures == [], "a successful retry must leave no stale failure"
    assert state.deferred_disposals == {}, (
        "a successful retry must clear deferred errors"
    )
    assert destination not in record.backups, (
        "successful cleanup must forget the backup"
    )
    assert not [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == disposal.__name__
    ], "a successful retry must not leave a disposal warning"


@ANCHORED_ONLY
@pytest.mark.parametrize("interrupt_last", [False, True])
def test_disposal_pass_keeps_earlier_failures_and_continues_after_os_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    interrupt_last: bool,
) -> None:
    """Completed disposal diagnostics survive both success and interruption."""
    output_root = tmp_path / "output"
    staging_dir = tmp_path / "staging"
    output_root.mkdir()
    staging_dir.mkdir()
    destinations = [output_root / f"{name}.json" for name in ("a", "b", "c")]
    backups = [output_root / f"{name}.backup" for name in ("a", "b", "c")]
    record = _PublishRecord(backups=dict(zip(destinations, backups, strict=True)))
    state = _RollbackState(
        failures=[] if interrupt_last else [OSError("another restore failed")],
        restored=set(destinations),
        synced={output_root},
    )
    attempts: list[pth.Path] = []
    backup_error = PermissionError("backup permission denied")
    backup_error.add_note("unlink refused")

    def dispose_in_order(
        backup: pth.Path,
        **_kwargs: object,
    ) -> bool:
        """Refuse the first, raise on the second, and remove the third backup."""
        attempts.append(backup)
        if backup == backups[0]:
            return False
        if backup == backups[1]:
            raise backup_error
        if interrupt_last:
            raise KeyboardInterrupt
        return True

    monkeypatch.setattr(durability, "_sync_rollback_directories", lambda *_: None)
    monkeypatch.setattr(cleanup, "discard_backup", dispose_in_order)

    with (
        parent_descriptor(output_root) as output_fd,
        parent_descriptor(staging_dir) as staging_fd,
    ):
        context = _context(staging_dir, staging_fd, output_root, output_fd)
        with pytest.raises(RollbackIncompleteError) as caught:
            durability.finalize_recovery(record, state, context)

    report = "\n".join(caught.value.failures)
    assert attempts == backups, "later backup disposal must run after an OS error"
    assert str(backups[0]) in report, "the earlier refused backup must be reported"
    assert str(backups[1]) in report, "the raised-error backup path must be reported"
    assert "backup permission denied" in report, "the original OS error must survive"
    assert "unlink refused" in report, "the original error notes must survive"
    if interrupt_last:
        assert "KeyboardInterrupt" in report, "the interruption must be reported"
        assert record.backups[destinations[2]] == backups[2], (
            "the interrupted backup disposal must retain its tracking"
        )
    else:
        assert destinations[2] not in record.backups, (
            "the later successful backup is cleared"
        )
    assert record.backups[destinations[0]] == backups[0], (
        "the refused backup stays tracked"
    )
    assert record.backups[destinations[1]] == backups[1], (
        "the failed backup stays tracked"
    )
