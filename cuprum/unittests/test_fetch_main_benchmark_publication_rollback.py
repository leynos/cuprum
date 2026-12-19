"""Regression tests for benchmark artefact rollback.

These cases pin backup retention when a restore fails, foreign-writer
preservation, and created-directory cleanup.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
from benchmarks._archive_ownership import _classify_ownership
from benchmarks._archive_restore import _replace_entry as _real_replace_entry
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._archive_state import _FileSignature
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    _retained_backup,
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import (
    InstallRequest,
    fail_on,
    patch_install,
    real_install,
)

if typ.TYPE_CHECKING:
    import pathlib as pth

_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)


def _real_leaf_signature(parent_fd: int, name: str) -> _FileSignature | None:
    """Return *name*'s signature below *parent_fd* without following links."""
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return _FileSignature(
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        status.st_mode & 0o7777,
    )


@dc.dataclass(frozen=True, slots=True)
class _OwnershipCase:
    """Describe one rollback ownership classification case."""

    current: _FileSignature | None
    published: _FileSignature | None
    previous: _FileSignature | None
    has_backup: bool = dc.field(kw_only=True)
    expected: str = dc.field(kw_only=True)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _OwnershipCase(
                _FileSignature(1, 1, 1, 0o644),
                _FileSignature(1, 1, 1, 0o644),
                None,
                has_backup=False,
                expected="owned",
            ),
            id="owned",
        ),
        pytest.param(
            _OwnershipCase(
                _FileSignature(2, 2, 2, 0o644),
                _FileSignature(1, 1, 1, 0o644),
                _FileSignature(2, 2, 2, 0o644),
                has_backup=False,
                expected="unchanged",
            ),
            id="replacement-never-landed",
        ),
        pytest.param(
            _OwnershipCase(
                _FileSignature(3, 3, 3, 0o640),
                _FileSignature(1, 1, 1, 0o644),
                _FileSignature(2, 2, 2, 0o644),
                has_backup=True,
                expected="foreign",
            ),
            id="foreign-with-backup",
        ),
        pytest.param(
            _OwnershipCase(
                _FileSignature(3, 3, 3, 0o640),
                _FileSignature(1, 1, 1, 0o644),
                _FileSignature(2, 2, 2, 0o644),
                has_backup=False,
                expected="absent",
            ),
            id="foreign-without-backup",
        ),
    ],
)
def test_ownership_classification(case: _OwnershipCase) -> None:
    """Every rollback ownership outcome is classified distinctly."""
    outcome = _classify_ownership(
        case.current,
        case.published,
        case.previous,
        has_backup=case.has_backup,
    )

    assert outcome == case.expected, (
        f"{case!r} should classify as {case.expected!r}, got {outcome!r}"
    )


@_ANCHORED_ONLY
def test_rollback_failure_retains_recovery_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed restore leaves the backup recoverable beside its destination."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def fail_restore(
        parent_fd: int,
        source_name: str,
        destination: pth.Path,
    ) -> None:
        """Fail the restore of the backup."""
        if ".restore" in source_name:
            msg = "restore failed"
            raise OSError(msg)
        _real_replace_entry(parent_fd, source_name, destination)

    patch_install(monkeypatch, fail_on("b.json"))
    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_entry",
        fail_restore,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    backup, destination = _retained_backup(staging_dirs[0])
    assert backup.read_text(encoding="utf-8") == "keep", (
        "the backup must remain recoverable after a failed restore"
    )
    assert destination == "a.json", (
        "the retained manifest must map the backup to its destination"
    )


@_ANCHORED_ONLY
def test_rollback_preserves_a_destination_changed_by_another_writer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Rollback must not overwrite a file another writer changed."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def publish_a_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Let another writer replace a.json, then fail b.json."""
        if request.destination.name == "b.json":
            existing.write_text("newer", encoding="utf-8")
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, publish_a_then_fail)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "newer", (
        "rollback must preserve a destination changed by another writer"
    )
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    backup, destination = _retained_backup(staging_dirs[0])
    assert destination == "a.json", "the manifest must name the affected output"
    assert backup.read_text(encoding="utf-8") == "keep", (
        "the backup must be retained when ownership cannot be established"
    )


@_ANCHORED_ONLY
def test_publication_failure_removes_created_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed publication removes directories it created."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    archive_bytes = _zip_bytes({
        "nested/child.json": b'{"child": true}',
        "b.json": b'{"second": true}',
    })

    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert not (output_dir / "nested").exists(), (
        "the directory created during publication must be removed"
    )
    assert not published_names(output_dir), "no output should remain"


@_ANCHORED_ONLY
def test_rollback_signature_failure_retains_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A rollback inspection failure keeps the backups."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    state = {"rollback": False}

    def flaky_signature(
        parent_fd: int,
        name: str,
    ) -> _FileSignature | None:
        """Fail when inspecting the published destination during rollback."""
        if name == existing.name and state["rollback"]:
            msg = "signature unavailable"
            raise OSError(msg)
        return _real_leaf_signature(parent_fd, name)

    def fail_second(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Fail the second publication, marking rollback as started."""
        if request.destination.name == "b.json":
            state["rollback"] = True
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    monkeypatch.setattr(
        "benchmarks._archive_rollback.leaf_signature",
        flaky_signature,
    )
    monkeypatch.setattr(
        "benchmarks._archive_ownership.leaf_signature",
        flaky_signature,
    )
    patch_install(monkeypatch, fail_second)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b"{}",
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    backup, _ = _retained_backup(staging_dirs[0])
    assert backup.read_text(encoding="utf-8") == "keep", (
        "the backup must remain recoverable after an inspection failure"
    )


def _record_restore_rename(
    monkeypatch: pytest.MonkeyPatch,
    published_inodes: list[int],
    renamed: list[tuple[str, str, int]],
) -> None:
    """Record each restore temporary rename and the inode it installs."""
    real_replace = _real_replace_entry

    def record_restore(
        parent_fd: int,
        source_name: str,
        destination: pth.Path,
    ) -> None:
        """Check the published inode survives until the atomic restore rename."""
        if ".restore" in source_name:
            assert published_inodes, "the published output must have been installed"
            assert destination.exists(), (
                "the published output must still exist immediately before the "
                "restore rename"
            )
            assert destination.stat().st_ino == published_inodes[0], (
                "the published inode must still be in place immediately before "
                "the restore rename"
            )
            source_stat = os.stat(
                source_name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
            renamed.append((source_name, destination.name, source_stat.st_ino))
        real_replace(parent_fd, source_name, destination)

    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_entry",
        record_restore,
    )


@_ANCHORED_ONLY
def test_rollback_restores_the_published_inode_not_the_backup_link(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Rollback restores a backup by an atomic rename, never in place.

    Restoring must publish the backup's content under a new directory entry.
    Unlinking the destination first and copying the backup into the vacated
    name would leave a window in which the destination is absent, and would
    mutate the destination's inode rather than replacing it.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    original_inode = existing.stat().st_ino
    published_inodes: list[int] = []
    renamed: list[tuple[str, str, int]] = []

    def publish_a_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Install a.json, recording its published inode, then fail b.json."""
        if request.destination.name == "b.json":
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)
        published_inodes.append(request.destination.stat().st_ino)

    patch_install(monkeypatch, publish_a_then_fail)
    _record_restore_rename(monkeypatch, published_inodes, renamed)

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert len(renamed) == 1, "the restore must rename exactly one temporary"
    source_name, destination_name, installed_inode = renamed[0]
    assert destination_name == "a.json", (
        "the restore must rename a restore temporary onto the destination"
    )
    assert ".restore" in source_name, (
        "the source of the restore must be the restore temporary"
    )
    assert existing.read_text(encoding="utf-8") == "keep", (
        "the destination must hold the backed-up content again"
    )
    assert existing.stat().st_ino == installed_inode, (
        "the destination must hold the inode the restore temporary installed"
    )
    assert existing.stat().st_ino != original_inode, (
        "an atomic restore installs the restored inode, not the original one"
    )
