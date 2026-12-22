"""Direct rollback unit tests for benchmark artefact publication.

These cases exercise :mod:`benchmarks._archive_rollback` directly, which keeps
each restoration and recheck decision observable without staging a whole
extraction. They cover ownership loss before restore or unlink, backup-open
failures, unremovable or replaced restore temporaries, and racing writers.
Extraction-level guards live in
``test_fetch_main_benchmark_publication_rollback_races``.
"""

from __future__ import annotations

import os
import stat
import typing as typ

import pytest

import benchmarks._archive_ownership as ownership
import benchmarks._archive_temporary_cleanup as temporary_cleanup
from benchmarks._archive_fs import identity
from benchmarks._archive_rollback import (
    _collect_unlink_failure,
    _copy_with_metadata,
    _restore_backup,
    _rollback_outputs,
    _RollbackPass,
    _UndoTarget,
)
from benchmarks._archive_snapshot import _SnapshotEvidence
from benchmarks._archive_state import (
    _file_signature,
    _FileSignature,
    _RollbackState,
)
from cuprum.unittests._benchmark_publication_test_support import (
    ANCHORED_ONLY as _ANCHORED_ONLY,
)
from cuprum.unittests._benchmark_publication_test_support import (
    parent_descriptor as _parent_descriptor,
)
from cuprum.unittests._benchmark_publication_test_support import (
    write_a_and_signature as _write_a_and_signature,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_restore import _BackupRead


def _snapshot_evidence(backup: pth.Path) -> _SnapshotEvidence:
    """Build snapshot evidence for the fixture backup's current bytes."""
    import hashlib

    content = backup.read_bytes()
    status = backup.stat()
    return _SnapshotEvidence(
        length=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        mode=stat.S_IMODE(status.st_mode),
        atime_ns=status.st_atime_ns,
        mtime_ns=status.st_mtime_ns,
    )


def _restore_pass(
    state: _RollbackState,
    parent_fd: int,
    *,
    destination: pth.Path,
    backup_signatures: dict[pth.Path, _FileSignature] | None = None,
    snapshot_evidence: dict[pth.Path, _SnapshotEvidence] | None = None,
) -> _RollbackPass:
    """Build a rollback pass for a direct restore test."""
    return _RollbackPass(
        published={},
        previous={},
        backups={},
        state=state,
        output_root=destination.parent,
        output_fd=parent_fd,
        token_factory=lambda _length: "rollback-token",
        backup_signatures=backup_signatures or {},
        snapshot_evidence=snapshot_evidence or {},
        published_parents={destination.parent: identity(parent_fd)},
        backup_parents={destination: identity(parent_fd)},
    )


@_ANCHORED_ONLY
def test_restore_abandons_when_final_revalidation_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A restore that loses ownership before the rename installs nothing."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    backup_signature = _file_signature(backup, follow_symlinks=False)
    assert backup_signature is not None, "the backup fixture must be inspectable"
    state = _RollbackState()
    real_copy = _copy_with_metadata

    def copy_then_race(
        source: _BackupRead,
        sink: typ.IO[bytes],
        *,
        temporary: pth.Path,
    ) -> None:
        """Let another writer take the destination after the copy finishes."""
        real_copy(source, sink, temporary=temporary)
        destination.write_text("foreign", encoding="utf-8")

    monkeypatch.setattr(
        "benchmarks._archive_rollback._copy_with_metadata",
        copy_then_race,
    )
    replaced: list[pth.Path] = []
    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_entry",
        lambda _parent_fd, _source_name, target: replaced.append(target),
    )

    with _parent_descriptor(tmp_path) as parent_fd:
        _restore_backup(
            _UndoTarget(destination, backup, published, parent_fd),
            _restore_pass(
                state,
                parent_fd,
                destination=destination,
                backup_signatures={destination: backup_signature},
                snapshot_evidence={destination: _snapshot_evidence(backup)},
            ),
        )

    assert not replaced, "the rename must not run once ownership is lost"
    assert destination.read_text(encoding="utf-8") == "foreign", (
        "the foreign file must be left as it was"
    )
    assert backup.exists(), "the backup must be retained for the operator"
    assert destination not in state.restored, (
        "an abandoned restore must not be recorded as restored"
    )
    assert destination in state.failed, "the lost ownership must be recorded"
    assert state.failures, "the ownership loss must be reported"


@_ANCHORED_ONLY
def test_unlink_abandons_when_final_revalidation_fails(
    tmp_path: pth.Path,
) -> None:
    """A removal that loses ownership before the unlink removes nothing."""
    destination, published = _write_a_and_signature(tmp_path)
    destination.write_text("foreign", encoding="utf-8")
    state = _RollbackState()

    with _parent_descriptor(tmp_path) as parent_fd:
        _collect_unlink_failure(
            destination,
            published,
            state,
            parent_fd=parent_fd,
        )

    assert destination.exists(), (
        "the destination must be preserved when the recheck fails"
    )
    assert destination.read_text(encoding="utf-8") == "foreign", (
        "its contents must be untouched"
    )
    assert destination in state.failed, "the lost ownership must be recorded"
    assert state.failures, "the recheck failure must be reported"


@_ANCHORED_ONLY
def test_unlink_treats_confirmed_absence_as_settled(
    tmp_path: pth.Path,
) -> None:
    """An output already removed during rollback needs no second removal."""
    destination, published = _write_a_and_signature(tmp_path)
    destination.unlink()
    state = _RollbackState()

    with _parent_descriptor(tmp_path) as parent_fd:
        _collect_unlink_failure(
            destination,
            published,
            state,
            parent_fd=parent_fd,
        )

    assert not destination.exists(), "the confirmed-absent output stays absent"
    assert destination not in state.failed, "absence is a settled removal outcome"
    assert not state.failures, "confirmed absence adds no rollback failure"


@_ANCHORED_ONLY
def test_unlink_settles_absence_at_final_recheck(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An output removed between the probe and final check is settled."""
    destination, published = _write_a_and_signature(tmp_path)
    state = _RollbackState()
    real_leaf_signature = ownership.leaf_signature
    rechecks = 0

    def remove_before_final_check(
        parent_fd: int,
        name: str,
    ) -> _FileSignature | None:
        """Remove the file on the second observation and report absence."""
        nonlocal rechecks
        rechecks += 1
        destination.unlink()
        return real_leaf_signature(parent_fd, name)

    monkeypatch.setattr(ownership, "leaf_signature", remove_before_final_check)
    with _parent_descriptor(tmp_path) as parent_fd:
        _collect_unlink_failure(
            destination,
            published,
            state,
            parent_fd=parent_fd,
        )

    assert rechecks == 1, "the race must occur during the final recheck"
    assert not destination.exists(), "the absent destination remains absent"
    assert destination not in state.failed, "absence settles only the removal path"
    assert not state.failures, "confirmed absence adds no rollback failure"


@_ANCHORED_ONLY
def test_backup_open_failure_still_cleans_up_its_temporary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup that cannot be opened still leaves no restore temporary."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    backup_signature = _file_signature(backup, follow_symlinks=False)
    assert backup_signature is not None, "the backup fixture must be inspectable"
    state = _RollbackState()
    real_open = os.open

    def refuse_backup_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        """Refuse opening the backup, after the temporary already exists."""
        if dir_fd is not None and path == backup.name:
            msg = "backup unreadable"
            raise OSError(msg)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", refuse_backup_open)

    with _parent_descriptor(tmp_path) as parent_fd:
        _restore_backup(
            _UndoTarget(destination, backup, published, parent_fd),
            _restore_pass(
                state,
                parent_fd,
                destination=destination,
                backup_signatures={destination: backup_signature},
                snapshot_evidence={destination: _snapshot_evidence(backup)},
            ),
        )

    assert state.failures, "the backup-open failure must be recorded"
    assert not list(tmp_path.glob(".cuprum-*.restore")), (
        "the temporary created before the backup open must be removed"
    )
    assert destination.read_text(encoding="utf-8") == "published", (
        "the destination must be untouched"
    )


def _run_rollback_with_racing_writer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    with_backup: bool,
) -> tuple[pth.Path, _RollbackState]:
    """Run `_rollback_outputs` while a writer takes the path mid-restore."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    backup_signature = _file_signature(backup, follow_symlinks=False)
    assert backup_signature is not None, "the backup fixture must be inspectable"
    state = _RollbackState()
    real_signature = ownership.leaf_signature

    def writer_races(parent_fd: int, name: str) -> _FileSignature | None:
        """Take the path, then report the signature the recheck observes."""
        if name == destination.name:
            destination.write_text("foreign", encoding="utf-8")
        return real_signature(parent_fd, name)

    # Only the ownership recheck reads through this seam; the initial
    # classification uses `_archive_rollback`'s own signature lookup.
    monkeypatch.setattr(ownership, "leaf_signature", writer_races)

    with _parent_descriptor(tmp_path) as output_fd:
        _rollback_outputs(
            _RollbackPass(
                published={destination: published},
                previous={},
                backups={destination: backup} if with_backup else {},
                state=state,
                output_root=tmp_path,
                output_fd=output_fd,
                token_factory=lambda _length: "rollback-token",
                backup_signatures=(
                    {destination: backup_signature} if with_backup else {}
                ),
                snapshot_evidence=(
                    {destination: _snapshot_evidence(backup)} if with_backup else {}
                ),
                published_parents={tmp_path: identity(output_fd)},
                backup_parents=(
                    {destination: identity(output_fd)} if with_backup else {}
                ),
            )
        )
    return destination, state


@_ANCHORED_ONLY
@pytest.mark.parametrize("with_backup", [True, False], ids=["restore", "unlink"])
def test_rollback_reports_a_destination_a_writer_took_mid_operation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    with_backup: bool,
) -> None:
    """A writer that takes the path after classification keeps its file."""
    destination, state = _run_rollback_with_racing_writer(
        monkeypatch,
        tmp_path,
        with_backup=with_backup,
    )

    assert destination.read_text(encoding="utf-8") == "foreign", (
        "the foreign writer's file must survive rollback"
    )
    assert destination in state.failed, (
        "the destination must be reported unresolved, not silently settled"
    )
    assert destination not in state.restored, (
        "nothing was restored over the foreign file"
    )
    assert state.failures, "the lost ownership must be recorded as a failure"


@_ANCHORED_ONLY
def test_unremovable_restore_temporary_is_named_in_the_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A restore temporary that survives cleanup is named, not just counted."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    backup_signature = _file_signature(backup, follow_symlinks=False)
    assert backup_signature is not None, "the backup fixture must be inspectable"
    state = _RollbackState()
    real_unlink = temporary_cleanup._unlink_restore_entry

    def refuse_restore_temp(parent_fd: int, name: str) -> None:
        """Refuse to remove any restore temporary, and chmod cannot help."""
        if ".restore" in name:
            msg = "temporary is busy"
            raise OSError(msg)
        real_unlink(parent_fd, name)

    def fail_rename(
        _parent_fd: int,
        _source_name: str,
        _destination: pth.Path,
    ) -> None:
        """Fail the final restore rename so the temporary survives."""
        msg = "rename failed"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_temporary_cleanup._unlink_restore_entry",
        refuse_restore_temp,
    )
    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_entry",
        fail_rename,
    )

    with _parent_descriptor(tmp_path) as parent_fd:
        _restore_backup(
            _UndoTarget(destination, backup, published, parent_fd),
            _restore_pass(
                state,
                parent_fd,
                destination=destination,
                backup_signatures={destination: backup_signature},
                snapshot_evidence={destination: _snapshot_evidence(backup)},
            ),
        )

    messages = [str(failure) for failure in state.failures]
    assert any(".restore" in message for message in messages), (
        "the leftover restore temporary's path must appear in the report; "
        f"found {messages!r}"
    )


@_ANCHORED_ONLY
def test_replaced_restore_temporary_is_not_renamed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A temporary replaced after copying is left untouched and reported."""
    destination, published = _write_a_and_signature(tmp_path)
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    backup_signature = _file_signature(backup, follow_symlinks=False)
    assert backup_signature is not None, "the backup fixture must be inspectable"
    state = _RollbackState()
    real_copy = _copy_with_metadata

    def replace_after_copy(
        source: _BackupRead,
        sink: typ.IO[bytes],
        *,
        temporary: pth.Path,
    ) -> None:
        """Replace the restore temporary with a foreign inode after copying."""
        real_copy(source, sink, temporary=temporary)
        temporary.unlink()
        temporary.write_text("foreign", encoding="utf-8")

    monkeypatch.setattr(
        "benchmarks._archive_rollback._copy_with_metadata",
        replace_after_copy,
    )

    with _parent_descriptor(tmp_path) as parent_fd:
        _restore_backup(
            _UndoTarget(destination, backup, published, parent_fd),
            _restore_pass(
                state,
                parent_fd,
                destination=destination,
                backup_signatures={destination: backup_signature},
                snapshot_evidence={destination: _snapshot_evidence(backup)},
            ),
        )

    assert destination.read_text(encoding="utf-8") == "published", (
        "the destination must be untouched when the temporary was replaced"
    )
    assert backup.read_text(encoding="utf-8") == "original", (
        "the backup must be retained for a later restore"
    )
    assert destination not in state.restored, "the restore must not be reported done"
    assert destination in state.failed, "the restore failure must be recorded"
    assert any(
        "restore temporary changed before rename" in str(failure)
        for failure in state.failures
    ), "the failure must identify the changed temporary"
    leftovers = list(tmp_path.glob(".cuprum-*.restore"))
    assert len(leftovers) == 1, "the foreign replacement must be left in place"
    assert leftovers[0].read_text(encoding="utf-8") == "foreign", (
        "the foreign replacement must be left untouched"
    )
