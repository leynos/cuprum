"""Durability tests for benchmark artefact publication.

These cases pin the directory syncs that make replacements, rollback, and the
recovery manifest durable, including the retention of staging when a rollback
sync fails.
"""

from __future__ import annotations

import json
import os
import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
from benchmarks._archive_manifests import (
    ManifestTarget,
)
from benchmarks._archive_manifests import (
    write_backup_manifest as _real_write_backup_manifest,
)
from benchmarks._archive_restore import _replace_entry as _real_replace_entry
from benchmarks._archive_rollback import (
    RollbackIncompleteError,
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
    fail_on,
    patch_install,
    real_install,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)


def _two_member_archive() -> bytes:
    """Return an archive with two baseline members."""
    return _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })


@_ANCHORED_ONLY
def test_rollback_syncs_each_changed_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A completed rollback syncs the directory it restored."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    synced: list[pth.Path] = []

    def record_sync(descriptor: int, *, directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        del descriptor
        synced.append(directory.resolve())

    monkeypatch.setattr(
        "benchmarks._archive_rollback_sync._sync_directory_descriptor",
        record_sync,
    )
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the rollback must restore the original destination"
    )
    assert output_dir.resolve() in synced, (
        "rollback must sync the directory whose entries it changed"
    )


@_ANCHORED_ONLY
def test_rollback_sync_failure_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A rollback sync failure retains staging and reports the output."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def fail_sync(_descriptor: int, *, directory: pth.Path) -> None:
        """Fail the rollback directory sync."""
        del directory
        msg = "sync failed"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_rollback_sync._sync_directory_descriptor",
        fail_sync,
    )
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    unresolved = json.loads(
        (staging_dirs[0] / "backup" / "unresolved.json").read_text(encoding="utf-8")
    )
    assert unresolved["pending"] == [str(output_dir / "a.json")], (
        "the output whose rollback sync failed must be reported as pending"
    )
    assert existing.read_text(encoding="utf-8") == "keep", (
        "the content must be restored even when the sync fails"
    )


@_ANCHORED_ONLY
def test_backup_directories_are_synced_before_the_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup's directory entry is durable before the manifest claims it."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "a.json").write_text("keep", encoding="utf-8")
    events: list[tuple[str, pth.Path | None]] = []

    def record_sync(
        _root_fd: int,
        _root: pth.Path,
        directories: cabc.Mapping[pth.Path, tuple[int, int]],
    ) -> None:
        """Record each directory that would be synced."""
        events.extend(("sync", directory.resolve()) for directory in directories)

    def record_manifest(
        backups: cabc.Mapping[pth.Path, pth.Path],
        *,
        manifest_fd: int,
        staging_fd: int,
        target: ManifestTarget,
    ) -> None:
        """Record the manifest write and delegate to the real writer."""
        events.append(("manifest", None))
        _real_write_backup_manifest(
            backups,
            manifest_fd=manifest_fd,
            staging_fd=staging_fd,
            target=target,
        )

    monkeypatch.setattr(
        "benchmarks._archive_commit._sync_verified_directories",
        record_sync,
    )
    monkeypatch.setattr(
        "benchmarks._archive_commit.write_backup_manifest",
        record_manifest,
    )

    extract_artefact_archive(
        archive_bytes=_two_member_archive(),
        output_dir=output_dir,
        limits=_limits(),
    )

    first_manifest = next(
        index for index, event in enumerate(events) if event[0] == "manifest"
    )
    assert ("sync", output_dir.resolve()) in events[:first_manifest], (
        "the backup directory must be synced before the manifest is written"
    )


@_ANCHORED_ONLY
def test_interrupted_rollback_sync_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupt during the rollback sync still retains staging."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "a.json").write_text("keep", encoding="utf-8")

    def interrupt_sync(_descriptor: int, *, directory: pth.Path) -> None:
        """Interrupt the rollback directory sync."""
        del directory
        raise KeyboardInterrupt

    monkeypatch.setattr(
        "benchmarks._archive_rollback_sync._sync_directory_descriptor",
        interrupt_sync,
    )
    patch_install(monkeypatch, fail_on("b.json"))

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert len(list(output_dir.glob(".artefact-*"))) == 1, (
        "an interrupted rollback sync must retain the staging directory"
    )


@_ANCHORED_ONLY
def test_partial_restore_syncs_the_completed_restore(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A completed restore is synced before recovery reports incompleteness."""
    output_dir = tmp_path / "output"
    nested = output_dir / "nested"
    nested.mkdir(parents=True)
    for path in (nested / "a.json", output_dir / "b.json", output_dir / "c.json"):
        path.write_text("keep", encoding="utf-8")
    events: list[str] = []

    def fail_b_restore(
        parent_fd: int,
        source_name: str,
        destination: pth.Path,
    ) -> None:
        """Fail b.json's restore, recording the restores that succeed."""
        if destination.name == "b.json" and ".restore" in source_name:
            msg = "restore failed"
            raise OSError(msg)
        events.append(f"restore:{destination}")
        _real_replace_entry(parent_fd, source_name, destination)

    def record_sync(_descriptor: int, *, directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        events.append(f"sync:{directory.resolve()}")

    patch_install(monkeypatch, fail_on("c.json"))
    monkeypatch.setattr(
        "benchmarks._archive_rollback._replace_entry",
        fail_b_restore,
    )
    monkeypatch.setattr(
        "benchmarks._archive_rollback_sync._sync_directory_descriptor",
        record_sync,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "nested/a.json": b'{"a": true}',
                "b.json": b'{"b": true}',
                "c.json": b'{"c": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    restore_event = f"restore:{nested / 'a.json'}"
    sync_event = f"sync:{nested.resolve()}"
    assert restore_event in events, "the completed restore must be recorded"
    assert sync_event in events, "the restored directory must be synced"
    assert events.index(restore_event) < events.index(sync_event), (
        "the completed restore must precede the directory sync"
    )


@_ANCHORED_ONLY
@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows skips the backup inode fsync in _sync_file",
)
def test_hard_linked_backup_is_synced_before_replacement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A hard-link backup's shared inode is synced before replacement."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    probe_source = output_dir / ".link-probe-source"
    probe_source.write_text("probe", encoding="utf-8")
    probe_link = output_dir / ".link-probe"
    try:
        os.link(probe_source, probe_link)
    except OSError:
        pytest.skip("hard links are unavailable on this filesystem")
    probe_link.unlink()
    probe_source.unlink()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    destination_inode = existing.stat().st_ino
    events: list[tuple[str, int | str | None]] = []
    real_link = os.link
    real_fsync = os.fsync

    def record_link(
        source: os.PathLike[str] | str,
        target: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        """Record the hard link and delegate to the real implementation."""
        events.append(("link", None))
        real_link(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    def record_fsync(descriptor: int) -> None:
        """Record the synced inode and delegate to the real implementation."""
        events.append(("fsync", os.fstat(descriptor).st_ino))
        real_fsync(descriptor)

    def record_install(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Record the publication and delegate to the real rename."""
        events.append(("replace", request.destination.name))
        real_install(request, source_fd, destination_fd)

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", record_link)
    monkeypatch.setattr("benchmarks._archive_preparation.os.fsync", record_fsync)
    patch_install(monkeypatch, record_install)

    extract_artefact_archive(
        archive_bytes=_two_member_archive(),
        output_dir=output_dir,
        limits=_limits(),
    )

    first_replace = next(
        index for index, event in enumerate(events) if event[0] == "replace"
    )
    assert ("fsync", destination_inode) in events[:first_replace], (
        "the hard-linked destination inode must be synced before replacement"
    )


@_ANCHORED_ONLY
def test_interrupted_rollback_sync_reports_every_unsynced_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupt marks destinations in directories the loop never reached."""
    output_dir = tmp_path / "output"
    shallow = output_dir / "a"
    deep = shallow / "b"
    deep.mkdir(parents=True)
    # Only the published destinations are restored; `three.json`'s own
    # publication fails, so it never enters rollback.
    restored = [deep / "one.json", shallow / "two.json"]
    for path in [*restored, output_dir / "three.json"]:
        path.write_text("keep", encoding="utf-8")

    def interrupt_deep(_descriptor: int, *, directory: pth.Path) -> None:
        """Interrupt the sync at the deepest directory only."""
        if directory.resolve() == deep.resolve():
            raise KeyboardInterrupt

    patch_install(monkeypatch, fail_on("three.json"))
    monkeypatch.setattr(
        "benchmarks._archive_rollback_sync._sync_directory_descriptor",
        interrupt_deep,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete") as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({
                "a/b/one.json": b'{"one": true}',
                "a/two.json": b'{"two": true}',
                "three.json": b'{"three": true}',
            }),
            output_dir=output_dir,
            limits=_limits(),
        )

    unresolved = set(caught.value.unresolved)
    for target in restored:
        assert target in unresolved, (
            f"{target} was restored but its directory was never synced, so it "
            "must be reported unresolved"
        )


@_ANCHORED_ONLY
def test_rollback_reports_a_settled_backup_it_cannot_remove(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup left by rollback cleanup retains staging and reports failure."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def fail_manifest(*_args: object, **_kwargs: object) -> None:
        """Fail publication before the first rename, leaving a backup."""
        msg = "manifest unavailable"
        raise OSError(msg)

    def refuse_backup_unlink(parent_fd: int, name: str) -> None:
        """Refuse removal of the retained recovery backup."""
        if ".backup" in name:
            msg = "busy"
            raise OSError(msg)
        os.unlink(name, dir_fd=parent_fd)

    monkeypatch.setattr(
        "benchmarks._archive_commit.write_backup_manifest",
        fail_manifest,
    )
    monkeypatch.setattr(
        "benchmarks._archive_cleanup._unlink_backup_entry",
        refuse_backup_unlink,
    )

    with pytest.raises(
        RollbackIncompleteError,
        match="rollback incomplete",
    ) as caught:
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert any(
        "cannot remove settled recovery backups" in failure
        for failure in caught.value.failures
    ), "the retained settled backup must be reported as incomplete cleanup"
    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "staging must be retained for the leftover backup"
    assert list(output_dir.glob(".cuprum-*.backup")), "the backup must remain on disk"
    assert existing.read_text(encoding="utf-8") == "keep", (
        "the original destination must be untouched"
    )
