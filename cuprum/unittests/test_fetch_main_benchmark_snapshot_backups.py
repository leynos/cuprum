"""Regression tests for independent snapshot backups in artefact publication.

These cases cover the issue #855 guarantee: a pre-existing destination is
snapshotted into an independent inode, a write through a descriptor opened
before publication cannot change the saved bytes, and rollback refuses to
install a snapshot whose bytes cannot be verified.
"""

from __future__ import annotations

import json
import os
import pathlib as pth
import stat
import sys

import pytest

from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)
from cuprum.unittests._benchmark_publication_hooks import (
    InstallRequest,
    patch_install,
    real_install,
)
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

pytestmark = ANCHORED_ONLY


def _backup_path(output_dir: pth.Path) -> pth.Path:
    """Return the single sibling backup file in *output_dir*."""
    (backup,) = output_dir.glob(".cuprum-*.backup")
    return backup


def _overwrite_preserving_metadata(path: pth.Path, content: bytes) -> None:
    """Replace *path*'s bytes while keeping size, mode, and mtime unchanged."""
    original = path.stat()
    path.write_bytes(content)
    path.chmod(stat.S_IMODE(original.st_mode))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX descriptor mutation targets a replaced inode",
)
def test_write_through_prepublication_descriptor_cannot_corrupt_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A writer holding the old destination fd cannot change the restored bytes."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "a.json"
    original = b"original-bytes"
    destination.write_bytes(original)
    before = destination.stat()
    old_descriptor = os.open(destination, os.O_WRONLY)

    def mutate_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Mutate the old inode after a.json was published, then fail b.json."""
        if request.destination.name == "b.json":
            os.lseek(old_descriptor, 0, os.SEEK_SET)
            os.write(old_descriptor, b"mutated-bytes!")
            os.utime(
                old_descriptor,
                ns=(before.st_atime_ns, before.st_mtime_ns),
            )
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, mutate_then_fail)
    try:
        with pytest.raises(OSError, match="publication failed"):
            extract_artefact_archive(
                archive_bytes=_zip_bytes({
                    "a.json": b'{"new": true}',
                    "b.json": b'{"second": true}',
                }),
                output_dir=output_dir,
                limits=_limits(),
            )
    finally:
        os.close(old_descriptor)

    assert destination.read_bytes() == original, (
        "rollback must restore the original bytes captured before publication"
    )
    assert published_names(output_dir) == ["a.json"], (
        "completed rollback must remove staging, backup, and restore temporaries"
    )


def test_corrupted_snapshot_leaves_destination_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A snapshot with altered bytes is never installed during rollback."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_bytes(b"original")
    observed: dict[str, pth.Path] = {}

    def corrupt_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Corrupt the snapshot while preserving its signature, then fail."""
        if request.destination.name == "b.json":
            backup = _backup_path(output_dir)
            _overwrite_preserving_metadata(backup, b"tampered")
            observed["backup"] = backup
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, corrupt_then_fail)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "rollback must leave the destination untouched when the snapshot fails "
        "verification"
    )
    assert existing in caught.value.unresolved, (
        "the destination must be reported unresolved"
    )
    assert any(
        "backup bytes changed before restore" in failure
        for failure in caught.value.failures
    ), "the digest failure must be reported"
    backup = observed["backup"]
    assert backup.read_bytes() == b"tampered", "the retained backup must survive"
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "incomplete rollback must retain staging"
    unresolved = json.loads(
        (staging_dirs[0] / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert str(existing) in unresolved["unknown"], (
        "the unverifiable destination must be listed under unknown"
    )
    assert not list(output_dir.glob(".cuprum-*.restore")), (
        "the restore temporary must be cleaned up"
    )


def test_missing_snapshot_leaves_destination_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A deleted snapshot makes rollback report the destination unresolved."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_bytes(b"original")

    def remove_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Delete the snapshot just before failing the second publication."""
        if request.destination.name == "b.json":
            _backup_path(output_dir).unlink()
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, remove_then_fail)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "the destination must be left untouched when its snapshot is missing"
    )
    assert existing in caught.value.unresolved, "the destination must be unresolved"


def test_snapshot_file_limit_rejects_oversized_destination(
    tmp_path: pth.Path,
) -> None:
    """A destination larger than the per-file limit aborts before replacement."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_bytes(b"0123456789")

    with pytest.raises(ValueError, match="exceeding the snapshot limit"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(max_member_bytes=8, max_total_bytes=100),
        )

    assert existing.read_bytes() == b"0123456789", (
        "the oversized destination must be preserved"
    )
    assert published_names(output_dir) == ["a.json"], (
        "no snapshot or staging directory may remain"
    )


def test_snapshot_aggregate_limit_rejects_second_destination(
    tmp_path: pth.Path,
) -> None:
    """Snapshots across destinations share the aggregate byte budget."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first = output_dir / "a.json"
    second = output_dir / "b.json"
    first.write_bytes(b"12345")
    second.write_bytes(b"67890")

    with pytest.raises(ValueError, match="snapshot bytes exceed the limit"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b"{}", "b.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(max_member_bytes=8, max_total_bytes=9),
        )

    assert first.read_bytes() == b"12345", "the first destination must be preserved"
    assert second.read_bytes() == b"67890", "the second destination must be preserved"
    assert published_names(output_dir) == ["a.json", "b.json"], (
        "partial snapshots must be cleaned up after an aggregate limit failure"
    )


def test_snapshot_exact_limit_succeeds(tmp_path: pth.Path) -> None:
    """Snapshot bytes equal to the limits are accepted."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_bytes(b"12345")

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b"{}"}),
        output_dir=output_dir,
        limits=_limits(max_member_bytes=5, max_total_bytes=5),
    )

    assert existing.read_bytes() == b"{}", "the destination should be replaced"
    assert published_names(output_dir) == ["a.json"], "the snapshot must be removed"


def test_rollback_continues_after_unverifiable_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An unverifiable backup records one failure and still rolls back another."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    first = output_dir / "a.json"
    second = output_dir / "b.json"
    first.write_bytes(b"old-a")
    second.write_bytes(b"old-b")

    def corrupt_a_then_fail_c(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Corrupt a's snapshot and fail c's publication."""
        if request.destination.name == "c.json":
            (staging,) = output_dir.glob(".artefact-*")
            manifest = json.loads(
                (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
            )
            for backup_name, destination_name in manifest.items():
                if destination_name == "a.json":
                    _overwrite_preserving_metadata(
                        pth.Path(backup_name),
                        b"BAD-A",
                    )
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, corrupt_a_then_fail_c)

    with pytest.raises(RollbackIncompleteError) as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b"new-a",
                "b.json": b"new-b",
                "c.json": b"new-c",
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert first.read_bytes() == b"new-a", "the unverifiable destination is untouched"
    assert second.read_bytes() == b"old-b", (
        "the independently verified destination must still be restored"
    )
    assert first in caught.value.unresolved, "only the unverifiable one is unresolved"
    assert second not in caught.value.unresolved, (
        "the restored destination must not be reported unresolved"
    )
