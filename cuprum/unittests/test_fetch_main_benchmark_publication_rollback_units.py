"""Rollback tests for benchmark artefact publication.

Most cases exercise :mod:`benchmarks._archive_rollback` directly, which keeps
each ownership decision observable without staging a whole extraction. The
recheck guard case drives the whole extractor, because it is the regression
guard for both destructive paths at the level a caller can actually observe.

These cases exercise ownership rechecks before each destructive step, the
atomic restore that installs the backup's inode, the reporting of an
unremovable restore temporary, and the signature a published destination
carries. Extraction-level behaviour is also covered in
``test_fetch_main_benchmark_publication_ownership``.
"""

from __future__ import annotations

import json
import os
import typing as typ
from contextlib import contextmanager

import pytest

import benchmarks._archive_fs as archive_fs
import benchmarks._archive_ownership as ownership
from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_ownership import _still_owned
from benchmarks._archive_rollback import (
    RollbackIncompleteError,
    _collect_unlink_failure,
    _copy_with_metadata,
    _restore_backup,
    _rollback_outputs,
    _RollbackPass,
    _UndoTarget,
)
from benchmarks._archive_state import (
    _file_signature,
    _FileSignature,
    _PublishRecord,
    _RollbackState,
)
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import (
    InstallRequest,
    patch_install,
    real_install,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_restore import _BackupRead

_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)


@contextmanager
def _parent_descriptor(directory: pth.Path) -> cabc.Iterator[int]:
    """Yield a readable descriptor for *directory* and close it on exit."""
    descriptor = os.open(
        directory,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
    )
    with closing_descriptor(descriptor):
        yield descriptor


@_ANCHORED_ONLY
def test_revalidation_reports_a_writer_that_moved_the_destination(
    tmp_path: pth.Path,
) -> None:
    """A destination changed after the ownership check is not claimed."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    published = _file_signature(destination, follow_symlinks=False)
    assert published is not None, "the fixture must be inspectable"

    with _parent_descriptor(tmp_path) as parent_fd:
        owned = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
        assert owned.is_owned, "an unchanged destination must still be owned"
        assert owned.state == "owned", "matching signature must classify as owned"
        assert owned.error is None, "an owned recheck carries no failure"

        destination.write_text("foreign", encoding="utf-8")
        changed = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
    assert not changed.is_owned, (
        "a destination another writer changed must not be owned"
    )
    assert changed.state == "changed", "a moved destination must be reported changed"
    assert changed.error is not None, "the ownership loss must carry a failure"
    assert str(destination) in str(changed.error), (
        "the carried failure must name the destination"
    )
    assert destination.read_text(encoding="utf-8") == "foreign", (
        "the foreign content must be preserved"
    )


@_ANCHORED_ONLY
def test_revalidation_reports_unknown_when_inspection_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An inspection failure returns the unknown outcome carrying its error."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    published = _file_signature(destination, follow_symlinks=False)
    failure = PermissionError("cannot inspect")

    def fail_signature(_parent_fd: int, _name: str) -> _FileSignature | None:
        """Fail the ownership signature read."""
        raise failure

    monkeypatch.setattr(ownership, "leaf_signature", fail_signature)

    with _parent_descriptor(tmp_path) as parent_fd:
        outcome = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )

    assert outcome.state == "unknown", "a failed read must classify as unknown"
    assert not outcome.is_owned, "an uninspectable destination is not owned"
    assert outcome.error is failure, "the inspection error must be carried"


@_ANCHORED_ONLY
def test_still_owned_is_a_query_that_leaves_the_filesystem_unchanged(
    tmp_path: pth.Path,
) -> None:
    """The ownership predicate performs no writes and mutates no state."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    before = destination.stat()
    content = destination.read_bytes()
    entries = sorted(tmp_path.iterdir())
    published = _file_signature(destination, follow_symlinks=False)

    with _parent_descriptor(tmp_path) as parent_fd:
        owned = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
        changed = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=_FileSignature(-1, -1, -1, 0o600),
        )

    after = destination.stat()
    assert owned.is_owned, "the matching signature must classify as owned"
    assert changed.state == "changed", (
        "the mismatched signature must classify as changed"
    )
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    ), "the destination inode and metadata must not change"
    assert destination.read_bytes() == content, "the content must not change"
    assert sorted(tmp_path.iterdir()) == entries, "no file may be created or removed"


@_ANCHORED_ONLY
def test_revalidation_rejects_an_unremovable_foreign_symlink(
    tmp_path: pth.Path,
) -> None:
    """A symlink swapped in after the check is not treated as owned."""
    destination = tmp_path / "a.json"
    destination.write_text("published", encoding="utf-8")
    published = _file_signature(destination, follow_symlinks=False)
    target = tmp_path / "target.json"
    target.write_text("foreign", encoding="utf-8")
    try:
        destination.unlink()
        destination.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")

    with _parent_descriptor(tmp_path) as parent_fd:
        outcome = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=published,
        )
    assert not outcome.is_owned, "a symlink must never match a regular-file signature"
    assert outcome.state == "changed", "a symlink substitution is a changed path"
    assert destination.is_symlink(), "the symlink must be preserved"


def _restore_pass(
    state: _RollbackState,
    parent_fd: int,
    *,
    destination: pth.Path,
    backup_signatures: dict[pth.Path, _FileSignature] | None = None,
) -> _RollbackPass:
    """Build a rollback pass for a direct restore test."""
    return _RollbackPass(
        published={},
        previous={},
        backups={},
        state=state,
        output_root=destination.parent,
        output_fd=parent_fd,
        backup_signatures=backup_signatures or {},
        published_parents={destination.parent: identity(parent_fd)},
        backup_parents={destination: identity(parent_fd)},
    )


def _write_a_and_signature(
    directory: pth.Path,
) -> tuple[pth.Path, _FileSignature]:
    """Create a destination, returning it with its published signature."""
    destination = directory / "a.json"
    destination.write_text("published", encoding="utf-8")
    signature = _file_signature(destination, follow_symlinks=False)
    assert signature is not None, "the fixture destination must be inspectable"
    return destination, signature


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
                backup_signatures=(
                    {destination: backup_signature} if with_backup else {}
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
    real_unlink = ownership._unlink_restore_entry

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
        "benchmarks._archive_ownership._unlink_restore_entry",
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
            ),
        )

    messages = [str(failure) for failure in state.failures]
    assert any(".restore" in message for message in messages), (
        "the leftover restore temporary's path must appear in the report; "
        f"found {messages!r}"
    )


def test_published_destination_is_owned_by_its_staged_signature(
    tmp_path: pth.Path,
) -> None:
    """A published destination carries the staged payload's signature.

    Ownership is inferred from that signature, so the record must describe the
    file the rename actually installed rather than the file it replaced.
    """
    staged = tmp_path / "staged"
    staged.write_text("payload", encoding="utf-8")
    destination = tmp_path / "a.json"
    destination.write_text("old", encoding="utf-8")
    staged_signature = _file_signature(staged)
    assert staged_signature is not None, "the staged fixture must be inspectable"
    record = _PublishRecord()
    record.staged[destination] = staged_signature
    record.expected[destination] = _file_signature(destination)

    # The publication rename moves the staged inode under the destination name.
    staged.replace(destination)

    assert _file_signature(destination) == record.staged[destination], (
        "the destination must carry exactly the recorded staged signature"
    )
    assert _file_signature(destination) != record.expected[destination], (
        "the signature recorded before publication must no longer match"
    )


def _install_recheck_race(
    monkeypatch: pytest.MonkeyPatch,
    existing: pth.Path,
) -> None:
    """Install a publication failure and a writer racing a.json's recheck."""
    race = {"armed": False, "raced": False}
    real_signature = ownership.leaf_signature

    def publish_a_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Install a.json, then fail b.json with rollback armed."""
        if request.destination.name == "b.json":
            race["armed"] = True
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    def racing_signature(parent_fd: int, name: str) -> _FileSignature | None:
        """Let a writer take a.json just before its ownership recheck."""
        if not race["armed"]:
            return real_signature(parent_fd, name)
        if race["raced"] or name != existing.name:
            return real_signature(parent_fd, name)
        existing.write_text("foreign", encoding="utf-8")
        race["raced"] = True
        return real_signature(parent_fd, name)

    patch_install(monkeypatch, publish_a_then_fail)
    monkeypatch.setattr(ownership, "leaf_signature", racing_signature)


def _assert_retained_race_report(
    output_dir: pth.Path,
    existing: pth.Path,
    caught: pytest.ExceptionInfo[RollbackIncompleteError],
) -> None:
    """Assert the racing writer's file and reporting survive rollback."""
    assert existing.read_text(encoding="utf-8") == "foreign", (
        "rollback must leave the writer's file in place"
    )
    assert existing in caught.value.unresolved, (
        "the destination must be reported unresolved, not silently settled"
    )
    assert str(existing) in str(caught.value), (
        "the error report must name the unresolved destination"
    )
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "incomplete recovery must retain staging"
    unresolved = json.loads(
        (staging_dirs[0] / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert str(existing) in unresolved["pending"], (
        "the retained manifest must name the destination the writer took"
    )


@_ANCHORED_ONLY
@pytest.mark.parametrize("with_backup", [True, False], ids=["restore", "unlink"])
def test_rollback_recheck_guards_both_destructive_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    with_backup: bool,
) -> None:
    """A writer that takes a destination mid-rollback keeps its file.

    This is the extraction-level guard for both destructive paths: a restore
    and an unlink each recheck ownership immediately before acting. Removing
    either recheck makes this test fail, because rollback would then overwrite
    or remove the writer's file and report the destination settled.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    if with_backup:
        existing.write_text("keep", encoding="utf-8")
    _install_recheck_race(monkeypatch, existing)

    with pytest.raises(
        RollbackIncompleteError,
        match="rollback incomplete",
    ) as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    _assert_retained_race_report(output_dir, existing, caught)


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
