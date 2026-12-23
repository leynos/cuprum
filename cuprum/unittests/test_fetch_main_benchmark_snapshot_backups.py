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
import typing as typ

import pytest

import benchmarks._archive_backup_copy as backup_copy_module
import benchmarks._archive_restore as restore_module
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
    InstallHook,
    InstallRequest,
    fail_on,
    patch_install,
    real_install,
)
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

pytestmark = ANCHORED_ONLY


def _output_dir(tmp_path: pth.Path) -> pth.Path:
    """Create and return the publication output directory."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    return output_dir


def _existing_destination(
    output_dir: pth.Path,
    content: bytes,
    *,
    name: str = "a.json",
) -> pth.Path:
    """Create a pre-existing destination holding *content*."""
    destination = output_dir / name
    destination.write_bytes(content)
    return destination


def _backup_path(output_dir: pth.Path) -> pth.Path:
    """Return the single sibling backup file in *output_dir*."""
    (backup,) = output_dir.glob(".cuprum-*.backup")
    return backup


def _corrupt_access_time_hook(output_dir: pth.Path) -> InstallHook:
    """Return a hook that changes the snapshot atime then fails publication."""

    def corrupt_access_time(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Change the snapshot's atime while preserving its bytes and mtime."""
        if request.destination.name == "b.json":
            backup = _backup_path(output_dir)
            snapshot = backup.stat()
            os.utime(
                backup,
                ns=(snapshot.st_atime_ns + 5_000_000_000, snapshot.st_mtime_ns),
            )
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    return corrupt_access_time


def _overwrite_preserving_metadata(path: pth.Path, content: bytes) -> None:
    """Replace *path*'s bytes while keeping size, mode, and mtime unchanged."""
    original = path.stat()
    path.write_bytes(content)
    path.chmod(stat.S_IMODE(original.st_mode))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))


def _refuse_named_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    refused_names: set[str],
) -> None:
    """Patch snapshot opening to refuse names recorded during publication."""
    real_open = restore_module.open_regular_at

    def refuse_snapshot(
        parent_fd: int,
        name: str,
        *,
        destination: pth.Path,
    ) -> tuple[int, os.stat_result]:
        """Refuse to open a snapshot named in *refused_names*."""
        if name in refused_names:
            msg = "snapshot unreadable"
            raise OSError(msg)
        return real_open(parent_fd, name, destination=destination)

    monkeypatch.setattr(restore_module, "open_regular_at", refuse_snapshot)


def _record_b_snapshot_then_fail_c(
    output_dir: pth.Path,
    refused_names: set[str],
) -> InstallHook:
    """Return a hook that records b.json's snapshot and fails c.json."""

    def record_then_fail(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Record b.json's snapshot name and fail c.json's publication."""
        if request.destination.name == "c.json":
            (staging,) = output_dir.glob(".artefact-*")
            manifest = json.loads(
                (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
            )
            for backup_name, destination_name in manifest.items():
                if destination_name == "b.json":
                    refused_names.add(pth.Path(backup_name).name)
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    return record_then_fail


def _unresolved_manifest(staging: pth.Path) -> dict[str, list[str]]:
    """Return the parsed unresolved manifest retained in *staging*."""
    return json.loads(
        (staging / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX descriptor mutation targets a replaced inode",
)
def test_write_through_prepublication_descriptor_cannot_corrupt_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A writer holding the old destination fd cannot change the restored bytes."""
    output_dir = _output_dir(tmp_path)
    destination = _existing_destination(output_dir, b"original-bytes")
    original = b"original-bytes"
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
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"original")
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
    unresolved = _unresolved_manifest(staging_dirs[0])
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
    """A deleted snapshot leaves its destination unresolved and rollback continues."""
    output_dir = _output_dir(tmp_path)
    first = _existing_destination(output_dir, b"old-a")
    second = _existing_destination(output_dir, b"old-b", name="b.json")

    def remove_b_then_fail_c(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Delete b's snapshot and fail c's publication."""
        if request.destination.name == "c.json":
            (staging,) = output_dir.glob(".artefact-*")
            manifest = json.loads(
                (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
            )
            for backup_name, destination_name in manifest.items():
                if destination_name == "b.json":
                    pth.Path(backup_name).unlink()
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, remove_b_then_fail_c)

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b"new-a",
                "b.json": b"new-b",
                "c.json": b"new-c",
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert second.read_text(encoding="utf-8") == "new-b", (
        "the destination must be left untouched when its snapshot is missing"
    )
    assert first.read_bytes() == b"old-a", (
        "rollback must continue to the destination with a verified snapshot"
    )
    assert second in caught.value.unresolved, "the destination must be unresolved"
    assert first not in caught.value.unresolved, (
        "the restored destination must not be reported unresolved"
    )
    unresolved = _unresolved_manifest(caught.value.staging_dir)
    assert str(second) in unresolved["unknown"], (
        "the missing snapshot must be listed under unknown"
    )
    assert str(first) not in unresolved["unknown"], (
        "the restored destination must not be listed under unknown"
    )
    assert not list(output_dir.glob(".cuprum-*.restore")), (
        "the restore temporary must be cleaned up"
    )


def test_snapshot_file_limit_rejects_oversized_destination(
    tmp_path: pth.Path,
) -> None:
    """A destination larger than the per-file limit aborts before replacement."""
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"0123456789")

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
    output_dir = _output_dir(tmp_path)
    first = _existing_destination(output_dir, b"12345")
    second = _existing_destination(output_dir, b"67890", name="b.json")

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
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"12345")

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
    output_dir = _output_dir(tmp_path)
    first = _existing_destination(output_dir, b"old-a")
    second = _existing_destination(output_dir, b"old-b", name="b.json")

    def corrupt_b_then_fail_c(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Corrupt b's snapshot and fail c's publication."""
        if request.destination.name == "c.json":
            (staging,) = output_dir.glob(".artefact-*")
            manifest = json.loads(
                (staging / "backup" / "manifest.json").read_text(encoding="utf-8")
            )
            for backup_name, destination_name in manifest.items():
                if destination_name == "b.json":
                    _overwrite_preserving_metadata(
                        pth.Path(backup_name),
                        b"BAD-B",
                    )
            msg = "publication failed"
            raise OSError(msg)
        real_install(request, source_fd, destination_fd)

    patch_install(monkeypatch, corrupt_b_then_fail_c)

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

    assert second.read_bytes() == b"new-b", "the unverifiable destination is untouched"
    assert first.read_bytes() == b"old-a", (
        "the independently verified destination must still be restored"
    )
    assert second in caught.value.unresolved, "only the unverifiable one is unresolved"
    assert first not in caught.value.unresolved, (
        "the restored destination must not be reported unresolved"
    )


def test_snapshot_restore_applies_recorded_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Restore applies the snapshot's recorded mode and timestamps."""
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"original")
    existing.chmod(0o640)
    original = existing.stat()
    os.utime(
        existing,
        ns=(original.st_atime_ns - 1_000_000_000, original.st_mtime_ns - 2_000_000_000),
    )
    recorded = existing.stat()

    patch_install(monkeypatch, _corrupt_access_time_hook(output_dir))

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    restored = existing.stat()
    assert restored.st_atime_ns == recorded.st_atime_ns, (
        "restore must apply the recorded access time, not the snapshot's later read"
    )
    assert restored.st_mtime_ns == recorded.st_mtime_ns, (
        "restore must preserve the recorded modification time"
    )
    assert stat.S_IMODE(restored.st_mode) == stat.S_IMODE(recorded.st_mode), (
        "restore must preserve the recorded mode"
    )
    assert existing.read_bytes() == b"original", "the snapshot bytes must be restored"


def test_snapshot_read_failure_is_recorded_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A snapshot read error marks the destination failed and unknown."""
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"original")
    real_open_descriptor = restore_module.open_file_descriptor

    class _FailingRead:
        """Raise an OSError when restore reads the opened snapshot."""

        def __init__(self, stream: typ.IO[bytes]) -> None:
            """Retain the wrapped stream."""
            self._stream = stream

        def read(self, size: int = -1) -> bytes:
            """Raise a read failure for any requested size."""
            del size
            msg = "snapshot read failed"
            raise OSError(msg)

        def close(self) -> None:
            """Close the wrapped stream."""
            self._stream.close()

        def __enter__(self) -> typ.Self:
            """Return this stream as its own context manager."""
            return self

        def __exit__(self, *_exc: object) -> None:
            """Close the wrapped stream on context exit."""
            self.close()

    def fail_read(descriptor: int, *, mode: str) -> typ.IO[bytes]:
        """Wrap the opened snapshot stream with a failing read."""
        return typ.cast(
            "typ.IO[bytes]", _FailingRead(real_open_descriptor(descriptor, mode=mode))
        )

    monkeypatch.setattr(restore_module, "open_file_descriptor", fail_read)
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(RollbackIncompleteError) as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_bytes() == b'{"new": true}', (
        "a snapshot read failure must leave the destination untouched"
    )
    assert existing in caught.value.unresolved, (
        "the destination must be reported unresolved"
    )
    staging = caught.value.staging_dir
    unresolved = _unresolved_manifest(staging)
    assert str(existing) in unresolved["unknown"], (
        "the unreadable snapshot must be recorded as unknown in the manifest"
    )


def test_snapshot_source_growth_is_rejected_and_cleaned(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A source that grows during snapshot capture aborts and leaves no backup."""
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"original")
    real_copy = backup_copy_module._copy_exact_bytes

    def grow_source(
        source: typ.IO[bytes],
        sink: typ.IO[bytes],
        *,
        length: int,
        subject: str,
    ) -> str:
        """Append to the destination before the snapshot copy finishes."""
        with existing.open("ab") as writer:
            writer.write(b"extra")
        return real_copy(source, sink, length=length, subject=subject)

    monkeypatch.setattr(
        "benchmarks._archive_backup_copy._copy_exact_bytes",
        grow_source,
    )

    with pytest.raises(ValueError, match="unexpected trailing bytes"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(max_total_bytes=100),
        )

    assert existing.read_bytes() == b"originalextra", (
        "the grown destination must not be replaced or truncated"
    )
    assert not list(output_dir.glob(".cuprum-*.backup")), (
        "the partial snapshot must be removed after source growth"
    )
    assert not list(output_dir.glob(".artefact-*")), (
        "no staging directory may remain after the rejected snapshot"
    )


def test_interrupted_snapshot_copy_cleans_up_partial_backup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interruption after a partial copy removes the snapshot and staging."""
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"original")

    def interrupt_copy(
        source: typ.IO[bytes],
        sink: typ.IO[bytes],
        *,
        length: int,
        subject: str,
    ) -> str:
        """Write part of the snapshot and interrupt the copy."""
        del source, length, subject
        sink.write(b"part")
        raise KeyboardInterrupt

    monkeypatch.setattr(
        "benchmarks._archive_backup_copy._copy_exact_bytes",
        interrupt_copy,
    )

    with pytest.raises(KeyboardInterrupt):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_bytes() == b"original", (
        "an interrupted snapshot must not change the destination"
    )
    assert not list(output_dir.glob(".cuprum-*.backup")), (
        "the partial snapshot must be removed after the interrupt"
    )
    assert not list(output_dir.glob(".artefact-*")), (
        "the staging directory must be removed after the interrupt"
    )


def test_snapshot_stream_construction_failure_is_recorded_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A snapshot whose stream cannot be opened is recorded as unknown."""
    output_dir = _output_dir(tmp_path)
    existing = _existing_destination(output_dir, b"original")

    def refuse_stream(descriptor: int, *, mode: str) -> typ.IO[bytes]:
        """Fail construction of the snapshot's buffered stream."""
        del descriptor, mode
        msg = "stream construction failed"
        raise OSError(msg)

    monkeypatch.setattr(restore_module, "open_file_descriptor", refuse_stream)
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(RollbackIncompleteError) as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a.json": b'{"new": true}',
                "b.json": b'{"second": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_bytes() == b'{"new": true}', (
        "a stream construction failure must leave the destination untouched"
    )
    assert existing in caught.value.unresolved, (
        "the destination must be reported unresolved"
    )
    unresolved = _unresolved_manifest(caught.value.staging_dir)
    assert str(existing) in unresolved["unknown"], (
        "the unopenable snapshot must be recorded as unknown in the manifest"
    )
    assert not list(output_dir.glob(".cuprum-*.restore")), (
        "the restore temporary must be cleaned up"
    )


def test_unreadable_snapshot_leaves_destination_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An opened snapshot that cannot be read is never installed."""
    output_dir = _output_dir(tmp_path)
    first = _existing_destination(output_dir, b"old-a")
    second = _existing_destination(output_dir, b"old-b", name="b.json")
    refused_names: set[str] = set()
    _refuse_named_snapshots(monkeypatch, refused_names)
    patch_install(
        monkeypatch, _record_b_snapshot_then_fail_c(output_dir, refused_names)
    )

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

    assert second.read_bytes() == b"new-b", (
        "the unreadable snapshot must leave the destination untouched"
    )
    assert first.read_bytes() == b"old-a", (
        "rollback must continue to the destination with a readable snapshot"
    )
    assert second in caught.value.unresolved, "the destination must be unresolved"
    assert first not in caught.value.unresolved, (
        "the restored destination must not be reported unresolved"
    )
    unresolved = _unresolved_manifest(caught.value.staging_dir)
    assert str(second) in unresolved["unknown"], (
        "the unreadable snapshot must be recorded as unknown in the manifest"
    )
    assert str(first) not in unresolved["unknown"], (
        "the restored destination must not be listed under unknown"
    )
    assert not list(output_dir.glob(".cuprum-*.restore")), (
        "the restore temporary must be cleaned up"
    )
