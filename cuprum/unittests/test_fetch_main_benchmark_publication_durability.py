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

from benchmarks._archive_manifests import (
    write_backup_manifest as _real_write_backup_manifest,
)
from benchmarks._archive_publication import (
    RollbackIncompleteError,
)
from benchmarks._archive_publication import (
    _replace_path as _real_replace_path,
)
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def _two_member_archive() -> bytes:
    """Return an archive with two baseline members."""
    return _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })


def _failing_replace() -> cabc.Callable[[pth.Path, pth.Path], None]:
    """Return a replacement that fails the second publication."""

    def replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail b.json so rollback starts."""
        if destination.name == "b.json":
            msg = "publication failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    return replace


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

    def record_sync(directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        synced.append(directory.resolve())

    monkeypatch.setattr(
        "benchmarks._archive_publication._sync_directory",
        record_sync,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _failing_replace(),
    )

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


def test_rollback_sync_failure_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A rollback sync failure retains staging and reports the output."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def fail_sync(_directory: pth.Path) -> None:
        """Fail the rollback directory sync."""
        msg = "sync failed"
        raise OSError(msg)

    monkeypatch.setattr(
        "benchmarks._archive_publication._sync_directory",
        fail_sync,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _failing_replace(),
    )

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


def test_backup_directories_are_synced_before_the_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A backup's directory entry is durable before the manifest claims it."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "a.json").write_text("keep", encoding="utf-8")
    events: list[tuple[str, pth.Path | None]] = []

    def record_sync(directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        events.append(("sync", directory.resolve()))

    def record_manifest(
        backups: cabc.Mapping[pth.Path, pth.Path],
        *,
        staging_dir: pth.Path,
        output_root: pth.Path,
    ) -> None:
        """Record the manifest write and delegate to the real writer."""
        events.append(("manifest", None))
        _real_write_backup_manifest(
            backups,
            staging_dir=staging_dir,
            output_root=output_root,
        )

    monkeypatch.setattr(
        "benchmarks._archive_preparation._sync_directory",
        record_sync,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication.write_backup_manifest",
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


def test_interrupted_rollback_sync_retains_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupt during the rollback sync still retains staging."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "a.json").write_text("keep", encoding="utf-8")

    def interrupt_sync(_directory: pth.Path) -> None:
        """Interrupt the rollback directory sync."""
        raise KeyboardInterrupt

    monkeypatch.setattr(
        "benchmarks._archive_publication._sync_directory",
        interrupt_sync,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        _failing_replace(),
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=_two_member_archive(),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert len(list(output_dir.glob(".artefact-*"))) == 1, (
        "an interrupted rollback sync must retain the staging directory"
    )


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

    def fail_some(source: pth.Path, destination: pth.Path) -> None:
        """Fail c.json's publication and b.json's restore."""
        if destination.name == "c.json":
            msg = "publication failed"
            raise OSError(msg)
        if destination.name == "b.json" and ".restore" in source.name:
            msg = "restore failed"
            raise OSError(msg)
        kind = "restore" if ".restore" in source.name else "replace"
        events.append(f"{kind}:{destination}")
        _real_replace_path(source, destination)

    def record_sync(directory: pth.Path) -> None:
        """Record the directory that would be synced."""
        events.append(f"sync:{directory.resolve()}")

    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        fail_some,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._sync_directory",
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
        follow_symlinks: bool = True,
    ) -> None:
        """Record the hard link and delegate to the real implementation."""
        events.append(("link", None))
        real_link(source, target, follow_symlinks=follow_symlinks)

    def record_fsync(descriptor: int) -> None:
        """Record the synced inode and delegate to the real implementation."""
        events.append(("fsync", os.fstat(descriptor).st_ino))
        real_fsync(descriptor)

    def record_replace(source: pth.Path, destination: pth.Path) -> None:
        """Record the replacement and delegate to the real implementation."""
        events.append(("replace", destination.name))
        _real_replace_path(source, destination)

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", record_link)
    monkeypatch.setattr("benchmarks._archive_preparation.os.fsync", record_fsync)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        record_replace,
    )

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
    real_replace = _real_replace_path

    def fail_last(source: pth.Path, destination: pth.Path) -> None:
        """Fail the final publication so all three destinations roll back."""
        if destination == output_dir / "three.json":
            msg = "publication failed"
            raise OSError(msg)
        real_replace(source, destination)

    def interrupt_deep(_directory: pth.Path) -> None:
        """Interrupt the sync at the deepest directory only."""
        if _directory.resolve() == deep.resolve():
            raise KeyboardInterrupt

    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        fail_last,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._sync_directory",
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
