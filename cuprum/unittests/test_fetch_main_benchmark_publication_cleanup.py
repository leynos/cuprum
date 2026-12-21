"""Cleanup and manifest-atomicity tests for artefact publication.

These cases pin the cleanup performed when preparation or bookkeeping fails,
the clearing of a read-only backup copy before removal, and the atomic
replacement of a recovery manifest.
"""

from __future__ import annotations

import os
import stat
import typing as typ

import pytest

import benchmarks._archive_cleanup as cleanup_module
import benchmarks._archive_fs as archive_fs
import benchmarks._archive_manifest_directory as manifest_directory_module
import benchmarks._archive_walk as archive_walk
from benchmarks._archive_exclusive import _open_exclusive
from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_manifest_directory import open_manifest_directory
from benchmarks._archive_manifests import ManifestTarget, write_backup_manifest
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

if typ.TYPE_CHECKING:
    import pathlib as pth

_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)


def _assert_staging_and_temporaries_removed(output_dir: pth.Path) -> None:
    """Assert no staging directory or destination-local temporary remains."""
    assert not list(output_dir.glob(".artefact-*")), (
        "the staging directory must be removed"
    )
    assert not list(output_dir.rglob(".cuprum-*")), (
        "prepared payloads and backups must be removed"
    )


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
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
        "benchmarks._archive_backup_copy.shutil.copyfileobj",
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


@_ANCHORED_ONLY
def test_read_only_backup_copy_is_cleared_before_removal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A read-only copied backup is cleared before its removal.

    Windows refuses to delete a read-only file until its attribute is cleared;
    the cleanup path is exercised here with the same refusal on any platform.
    The unlink stub checks the backup's actual mode, so a chmod that pre-authorizes
    removal without changing the mode would fail this test.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    existing.chmod(0o400)
    observed_modes: list[int] = []
    real_unlink = cleanup_module._unlink_backup_entry

    def backup_mode(parent_fd: int, name: str) -> int:
        """Return the copied backup's current permission bits."""
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return stat.S_IMODE(status.st_mode)

    def windows_unlink(parent_fd: int, name: str) -> None:
        """Refuse to remove a backup until its mode is exactly 0o600."""
        if ".backup" in name:
            mode = backup_mode(parent_fd, name)
            observed_modes.append(mode)
            if mode != 0o600:
                msg = "read-only"
                raise PermissionError(msg)
        real_unlink(parent_fd, name)

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Force the copied-backup fallback."""
        msg = "hard links unsupported"
        raise OSError(msg)

    monkeypatch.setattr(cleanup_module, "_unlink_backup_entry", windows_unlink)
    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert 0o400 in observed_modes, "the first unlink must see the read-only mode"
    assert observed_modes[-1] == 0o600, (
        "the retry after clearing must see the backup's owner-only writable mode"
    )
    assert existing.read_text(encoding="utf-8") == '{"new": true}', (
        "publication should succeed after clearing the backup"
    )
    _assert_staging_and_temporaries_removed(output_dir)


@_ANCHORED_ONLY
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
    with closing_descriptor(staging_fd):
        manifest_fd = open_manifest_directory(staging_fd)
        with closing_descriptor(manifest_fd):
            output_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
            with closing_descriptor(output_fd):
                target = ManifestTarget(
                    output_root=tmp_path,
                    output_fd=output_fd,
                    output_identity=identity(output_fd),
                    token_factory=lambda _length: "manifest-token",
                )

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
                with pytest.raises(OSError, match="replace failed"):
                    write_backup_manifest(
                        {},
                        manifest_fd=manifest_fd,
                        staging_fd=staging_fd,
                        target=target,
                    )

    assert manifest.read_text(encoding="utf-8") == '{"previous": true}', (
        "a failed replacement must preserve the previous manifest"
    )
    assert list((staging_dir / "backup").iterdir()) == [manifest], (
        "the manifest's sibling temporary must be removed"
    )


@_ANCHORED_ONLY
def test_manifest_write_syncs_the_parent_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A manifest rename is followed by syncing its reachability chain."""
    staging_dir = tmp_path / "staging"
    (staging_dir / "backup").mkdir(parents=True)
    staging_fd = os.open(staging_dir, os.O_RDONLY | os.O_DIRECTORY)
    with closing_descriptor(staging_fd):
        manifest_fd = open_manifest_directory(staging_fd)
        with closing_descriptor(manifest_fd):
            output_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
            with closing_descriptor(output_fd):
                target = ManifestTarget(
                    output_root=tmp_path,
                    output_fd=output_fd,
                    output_identity=identity(output_fd),
                    token_factory=lambda _length: "manifest-token",
                )
                events: list[str] = []

                def record_descriptor_sync(descriptor: int) -> None:
                    """Record the manifest or staging descriptor synced."""
                    if descriptor == manifest_fd:
                        events.append("sync:manifest")
                    elif descriptor == staging_fd:
                        events.append("sync:staging")

                def record_output_sync(descriptor: int, *, directory: pth.Path) -> None:
                    """Record the output root synced through its descriptor."""
                    del descriptor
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
                    "benchmarks._archive_manifests._sync_directory_descriptor",
                    record_output_sync,
                )
                write_backup_manifest(
                    {},
                    manifest_fd=manifest_fd,
                    staging_fd=staging_fd,
                    target=target,
                )

    assert events[0] == "replace", "the manifest must be replaced first"
    replace_index = events.index("replace")
    manifest_sync = events.index("sync:manifest")
    staging_sync = events.index("sync:staging")
    output_sync = events.index(f"sync:output:{tmp_path}")
    assert replace_index < manifest_sync < staging_sync < output_sync, (
        "the manifest write must sync the manifest, staging tree, then root"
    )


@_ANCHORED_ONLY
def test_publication_syncs_parents_of_created_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A nested-only archive syncs every directory in its new chain."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    synced: list[pth.Path] = []

    def record_sync(_descriptor: int, *, directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        synced.append(directory.resolve())

    monkeypatch.setattr(
        "benchmarks._archive_sync._sync_directory_descriptor",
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


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
def test_foreign_created_directory_is_not_claimed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A directory another writer creates first survives a failed run.

    The foreign directory appears after the walk saw it missing but before the
    create call, so only the components this run actually created are claimed.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    nested = output_dir / "nested"
    real_create = archive_walk.create_directory_entry
    raced = {"done": False}

    def create_foreign(parent_fd: int, name: str) -> bool:
        """Create the directory as another writer before delegating."""
        if name == "nested" and not raced["done"]:
            os.mkdir(name, dir_fd=parent_fd)
            raced["done"] = True
        return real_create(parent_fd, name)

    monkeypatch.setattr(
        "benchmarks._archive_walk.create_directory_entry",
        create_foreign,
    )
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

    assert raced["done"], "the foreign creation must race the create call"
    assert nested.is_dir(), "the foreign directory must be preserved"
    assert not any(nested.iterdir()), (
        "the rolled-back member must be removed from the foreign directory"
    )


@_ANCHORED_ONLY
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


@_ANCHORED_ONLY
def test_manifest_directory_identity_is_claimed_before_sync_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A staging sync failure still leaves the created directory claimed."""
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    captured: list[tuple[int, int]] = []

    def fail_sync(_descriptor: int) -> None:
        """Fail the staging-directory sync after creation."""
        msg = "sync failed"
        raise OSError(msg)

    monkeypatch.setattr(
        manifest_directory_module,
        "_sync_manifest_descriptor",
        fail_sync,
    )
    with (
        closing_descriptor(
            os.open(staging_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        ) as staging_fd,
        pytest.raises(OSError, match="sync failed"),
    ):
        manifest_directory_module.create_manifest_directory(
            staging_fd,
            on_created=captured.append,
        )

    assert len(captured) == 1, "the created manifest directory must be claimed"
    status = (staging_dir / "backup").stat()
    assert captured[0] == (status.st_dev, status.st_ino), (
        "the claimed identity must be the created manifest directory's"
    )
