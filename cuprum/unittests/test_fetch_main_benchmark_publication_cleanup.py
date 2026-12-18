"""Cleanup and manifest-atomicity tests for artefact publication.

These cases pin the cleanup performed when preparation or bookkeeping fails,
the clearing of a read-only backup copy before removal, and the atomic
replacement of a recovery manifest.
"""

from __future__ import annotations

import os
import pathlib as pth
import stat

import pytest

from benchmarks._archive_exclusive import _open_exclusive
from benchmarks._archive_manifests import (
    open_manifest_directory,
    write_backup_manifest,
)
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
from cuprum.unittests._benchmark_publication_hooks import fail_on, patch_install

_REAL_UNLINK = pth.Path.unlink
_REAL_CHMOD = pth.Path.chmod


def _assert_staging_and_temporaries_removed(output_dir: pth.Path) -> None:
    """Assert no staging directory or destination-local temporary remains."""
    assert not list(output_dir.glob(".artefact-*")), (
        "the staging directory must be removed"
    )
    assert not list(output_dir.rglob(".cuprum-*")), (
        "prepared payloads and backups must be removed"
    )


def test_backup_manifest_write_failure_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failure while recording backups leaves every destination untouched."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def fail_manifest(*_args: object, **_kwargs: object) -> None:
        """Fail the backup-manifest write."""
        msg = "manifest unavailable"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_commit.write_backup_manifest",
        fail_manifest,
    )

    with pytest.raises(OSError, match="manifest unavailable"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "nothing may be published before the backup manifest is written"
    )
    assert published_names(output_dir) == ["a.json"], (
        "only the original destination should remain"
    )
    _assert_staging_and_temporaries_removed(output_dir)


def test_backup_copy_failure_cleans_up_prepared_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed backup copy removes its temporary and any created directory."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "nested" / "a.json"
    existing.parent.mkdir()
    existing.write_text("keep", encoding="utf-8")

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Force the copy fallback for the backup."""
        msg = "hard links unsupported"
        raise OSError(msg)

    def fail_copy(*_args: object, **_kwargs: object) -> None:
        """Fail the backup copy."""
        msg = "copy failed"
        raise OSError(msg)

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)
    monkeypatch.setattr(
        "benchmarks._archive_preparation.shutil.copyfileobj",
        fail_copy,
    )

    with pytest.raises(ValueError, match="cannot preserve existing destination"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the existing destination must be preserved"
    )
    _assert_staging_and_temporaries_removed(output_dir)


def test_read_only_backup_copy_is_cleared_before_removal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A read-only copied backup is cleared before its removal.

    Windows refuses to delete a read-only file until its attribute is cleared;
    the cleanup path is exercised here with the same refusal on any platform.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    cleared = {"backup": False}
    requested: list[int] = []

    def windows_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
        """Refuse to remove a backup until its read-only bit is cleared."""
        if ".backup" in self.name and not cleared["backup"]:
            msg = "read-only"
            raise PermissionError(msg)
        _REAL_UNLINK(self, missing_ok=missing_ok)

    def record_chmod(self: pth.Path, mode: int, **_kwargs: object) -> None:
        """Record that the backup's read-only bit was cleared."""
        if ".backup" in self.name:
            requested.append(mode)
            if mode & stat.S_IWUSR:
                cleared["backup"] = True
        _REAL_CHMOD(self, mode)

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Force the copied-backup fallback."""
        msg = "hard links unsupported"
        raise OSError(msg)

    monkeypatch.setattr(pth.Path, "unlink", windows_unlink)
    monkeypatch.setattr(pth.Path, "chmod", record_chmod)
    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert requested == [0o600], "the backup must be writable with owner-only mode"
    assert cleared["backup"], "the copied backup must have its mode cleared"
    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "publication should succeed after clearing the backup"
    )
    _assert_staging_and_temporaries_removed(output_dir)


def test_manifest_write_is_atomic_and_removes_its_temporary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed manifest replacement keeps the previous manifest intact."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "backup").mkdir(parents=True)
    manifest = staging_dir / "backup" / "manifest.json"
    manifest.write_text('{"previous": true}', encoding="utf-8")
    staging_fd = os.open(staging_dir, os.O_RDONLY | os.O_DIRECTORY)
    manifest_fd = open_manifest_directory(staging_fd)

    def fail_replace(
        _source: str,
        _destination: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        """Fail the atomic replacement of the manifest."""
        del src_dir_fd, dst_dir_fd
        msg = "replace failed"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_manifests.os.replace",
        fail_replace,
    )
    try:
        with pytest.raises(OSError, match="replace failed"):
            write_backup_manifest(
                {},
                manifest_fd=manifest_fd,
                staging_fd=staging_fd,
                output_root=tmp_path,
            )
    finally:
        os.close(manifest_fd)
        os.close(staging_fd)

    assert manifest.read_text(encoding="utf-8") == '{"previous": true}', (
        "a failed replacement must preserve the previous manifest"
    )
    assert list((staging_dir / "backup").iterdir()) == [manifest], (
        "the manifest's sibling temporary must be removed"
    )


def test_manifest_write_syncs_the_parent_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A manifest rename is followed by syncing its reachability chain."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "backup").mkdir(parents=True)
    staging_fd = os.open(staging_dir, os.O_RDONLY | os.O_DIRECTORY)
    manifest_fd = open_manifest_directory(staging_fd)
    events: list[str] = []

    def record_descriptor_sync(descriptor: int) -> None:
        """Record the manifest or staging descriptor that would be synced."""
        if descriptor == manifest_fd:
            events.append("sync:manifest")
        elif descriptor == staging_fd:
            events.append("sync:staging")

    def record_output_sync(directory: pth.Path) -> None:
        """Record the output root that would be synced."""
        events.append(f"sync:output:{directory}")

    monkeypatch.setattr(
        "benchmarks._archive_manifests.os.replace",
        lambda *_args, **_kwargs: events.append("replace"),
    )
    monkeypatch.setattr(
        "benchmarks._archive_manifests._sync_manifest_descriptor",
        record_descriptor_sync,
    )
    monkeypatch.setattr(
        "benchmarks._archive_manifests._sync_directory",
        record_output_sync,
    )
    try:
        write_backup_manifest(
            {},
            manifest_fd=manifest_fd,
            staging_fd=staging_fd,
            output_root=tmp_path,
        )
    finally:
        os.close(manifest_fd)
        os.close(staging_fd)

    assert events[0] == "replace", "the manifest must be replaced first"
    assert "sync:staging" in events, "the staging directory must be synced"
    assert f"sync:output:{tmp_path}" in events, "the output root must be synced"
    assert events.index("replace") < events.index("sync:staging"), (
        "the manifest replacement must precede the directory syncs"
    )


def test_publication_syncs_parents_of_created_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A nested-only archive syncs every directory in its new chain."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    synced: list[pth.Path] = []

    def record_sync(directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        synced.append(directory.resolve())

    monkeypatch.setattr(
        "benchmarks._archive_cleanup._sync_directory",
        record_sync,
    )

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"one/two/a.json": b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert set(synced) == {
        output_dir.resolve(),
        (output_dir / "one").resolve(),
        (output_dir / "one" / "two").resolve(),
    }, "the new directory chain and its root must all be synced"


def test_open_exclusive_closes_the_descriptor_when_the_sink_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed binary sink closes its descriptor and removes its file."""
    path = tmp_path / "payload"
    closed: list[int] = []
    real_close = os.close

    def record_close(descriptor: int) -> None:
        """Record the descriptor before closing it."""
        closed.append(descriptor)
        real_close(descriptor)

    def fail_fdopen(*_args: object, **_kwargs: object) -> None:
        """Fail after the file has been created."""
        msg = "fdopen failed"
        raise OSError(msg)

    monkeypatch.setattr("benchmarks._archive_preparation.os.fdopen", fail_fdopen)
    monkeypatch.setattr("benchmarks._archive_preparation.os.close", record_close)

    with pytest.raises(OSError, match="fdopen failed"):
        _open_exclusive(path, on_created=lambda: None)

    assert closed, "the descriptor must be closed when the sink cannot open"
    assert not path.exists(), "the partially created file must be removed"


def test_backup_copy_is_created_exclusively_with_owner_only_permissions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The copied-backup fallback creates its file exclusively as 0o600."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "a.json").write_text("keep", encoding="utf-8")
    calls: list[tuple[str, int, int]] = []
    real_open = os.open

    def record_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        """Record each creation and delegate to the real open."""
        calls.append((str(path), flags, mode))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Force the copied-backup fallback."""
        msg = "hard links unsupported"
        raise OSError(msg)

    monkeypatch.setattr("benchmarks._archive_preparation.os.open", record_open)
    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
        output_dir=output_dir,
        limits=_limits(),
    )

    backup_calls = [
        call for call in calls if ".backup" in call[0] and call[1] & os.O_CREAT
    ]
    assert len(backup_calls) == 1, "the copied backup should be created exactly once"
    _, flags, mode = backup_calls[0]
    assert flags & os.O_EXCL, "the backup must not truncate an existing path"
    assert mode == 0o600, "the backup must be owner-only while it is copied"


def test_occupied_backup_candidate_is_not_claimed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A path that became occupied is never registered for cleanup."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "a.json").write_text("keep", encoding="utf-8")
    occupied = output_dir / ".cuprum-occupied.backup"
    occupied.write_text("foreign", encoding="utf-8")

    def occupied_candidate(request: object) -> str:
        """Select the path a racing writer occupies before creation."""
        del request
        return occupied.name

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Force the exclusive-copy fallback."""
        msg = "hard links unsupported"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_preparation._vacant_sibling_name",
        occupied_candidate,
    )
    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)

    with pytest.raises(ValueError, match="cannot preserve existing destination"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert occupied.read_text(encoding="utf-8") == "foreign", (
        "a foreign file that occupied the candidate must survive cleanup"
    )
    assert not list(output_dir.glob(".artefact-*")), (
        "the staging directory must be removed"
    )


def test_foreign_created_directory_is_not_claimed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A directory another writer created first survives a failed run.

    Directory creation records only the components this run actually created,
    so a directory that already existed is never removed by cleanup.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    nested = output_dir / "nested"
    nested.mkdir()
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "nested/a.json": b"{}",
                "b.json": b"{}",
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert nested.is_dir(), "the foreign directory must be preserved"
    assert not any(nested.iterdir()), (
        "the rolled-back member must be removed from the foreign directory"
    )


def test_publication_failure_removes_created_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failed publication removes the directory this run created."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/a.json": b"{}", "b.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert not (output_dir / "nested").exists(), (
        "the directory created for the published member must be removed"
    )
    assert not list(output_dir.rglob(".cuprum-*")), "no prepared temporary may remain"
