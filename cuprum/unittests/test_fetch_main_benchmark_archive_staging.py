"""Regression tests for the private staging lifecycle.

The staging tree is created and removed by the extractor itself. A setup
failure must clean up whatever it created and preserve the original error, an
entry whose ownership cannot be established must be left in place, and every
descriptor the extraction opens must be closed even when its identity cannot be
read.
"""

from __future__ import annotations

import os
import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
import benchmarks._artefact_staging as staging_module
import benchmarks._artefact_staging_create as create_module

if typ.TYPE_CHECKING:
    import pathlib as pth

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="anchored directory operations are POSIX-only",
)
_ANCHORED_ONLY = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="anchored directory operations are unavailable",
)


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_staging_setup_failure_removes_the_owned_entry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A payload-creation failure removes the staging entry it created."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    real_mkdir = archive_fs.mkdir_entry

    def failing_payload_mkdir(
        parent_fd: int,
        name: str,
        *,
        mode: int = 0o777,
    ) -> None:
        """Fail creating the payload entry inside the staging tree."""
        if name == staging_module.PAYLOAD_DIRECTORY_NAME and parent_fd is not None:
            msg = "cannot create payload"
            raise OSError(msg)
        real_mkdir(parent_fd, name, mode=mode)

    monkeypatch.setattr(create_module, "mkdir_entry", failing_payload_mkdir)
    root_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (
            pytest.raises(OSError, match="cannot create payload"),
            staging_module.staging_area(
                root_fd,
            ),
        ):
            pass
    finally:
        os.close(root_fd)

    leftovers = [
        entry for entry in output_root.iterdir() if entry.name.startswith(".artefact-")
    ]
    assert not leftovers, "a staging setup failure must remove the entry it created"


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_unverified_payload_ownership_is_reported_not_removed(
    tmp_path: pth.Path,
) -> None:
    """Cleanup reports an unowned payload entry instead of removing it."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    payload = output_root / staging_module.PAYLOAD_DIRECTORY_NAME
    payload.mkdir()
    error = OSError("setup failed")
    root_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        create_module.remove_payload_entry_if_owned(root_fd, None, error)
    finally:
        os.close(root_fd)

    assert payload.is_dir(), "the unowned payload entry must be left in place"
    assert any("payload directory" in note for note in error.__notes__), (
        "the unverified ownership must be reported on the primary error"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_extract_propagates_a_payload_open_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A payload open failure propagates and leaves the unverified tree alone."""
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "baseline.json"
    existing.write_text("keep", encoding="utf-8")

    def fail_open(_staging_fd: int) -> int:
        """Fail opening the payload directory this extraction just created."""
        msg = "cannot open payload"
        raise OSError(msg)

    monkeypatch.setattr(create_module, "open_created_payload", fail_open)

    with pytest.raises(OSError, match="cannot open payload") as excinfo:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the failed extraction must not replace the existing destination"
    )
    # The payload entry was created, but its descriptor never opened, so this
    # extraction cannot prove ownership. Cleanup therefore leaves both entries
    # in place and says so on the primary error instead of removing by name.
    leftovers = [
        entry for entry in output_dir.iterdir() if entry.name.startswith(".artefact-")
    ]
    assert leftovers, "an unverifiable staging tree must be left in place"
    notes = excinfo.value.__notes__
    assert any("ownership unverified" in note for note in notes), (
        "the unverified payload entry must be reported on the primary error"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_staging_identity_failure_closes_the_descriptor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A staging identity failure closes its descriptor and keeps the entry."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    created: list[int] = []
    real_create = create_module.create_staging_entry

    def recording_create(root_fd: int, name: str) -> int:
        """Record the staging descriptor the extraction receives."""
        descriptor = real_create(root_fd, name)
        created.append(descriptor)
        return descriptor

    def failing_identity(_descriptor: int) -> tuple[int, int]:
        """Fail the identity lookup for the staging directory."""
        msg = "identity lookup failed"
        raise OSError(msg)

    monkeypatch.setattr(create_module, "create_staging_entry", recording_create)
    monkeypatch.setattr(create_module, "identity", failing_identity)
    root_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (
            pytest.raises(OSError, match="identity lookup failed") as excinfo,
            staging_module.staging_area(root_fd),
        ):
            pass
    finally:
        os.close(root_fd)

    assert len(created) == 1, "exactly one staging entry should be created"
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(created[0])
    staging_entries = [
        entry for entry in output_root.iterdir() if entry.name.startswith(".artefact-")
    ]
    assert staging_entries, "an entry whose identity is unknown must be left in place"
    assert any("unverified identity" in note for note in excinfo.value.__notes__), (
        "the unverified entry must be reported on the primary error"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_extract_propagates_a_payload_creation_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A payload-directory creation failure propagates through the extractor."""
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "baseline.json"
    existing.write_text("keep", encoding="utf-8")
    real_mkdir = archive_fs.mkdir_entry

    def fail_payload_mkdir(parent_fd: int, name: str, *, mode: int = 0o777) -> None:
        """Fail creating the payload entry inside the staging tree."""
        if name == staging_module.PAYLOAD_DIRECTORY_NAME:
            msg = "cannot create payload"
            raise OSError(msg)
        real_mkdir(parent_fd, name, mode=mode)

    monkeypatch.setattr(create_module, "mkdir_entry", fail_payload_mkdir)

    with pytest.raises(OSError, match="cannot create payload") as excinfo:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the failed extraction must not replace the existing destination"
    )
    leftovers = [
        entry for entry in output_dir.iterdir() if entry.name.startswith(".artefact-")
    ]
    assert not leftovers, (
        "a failed payload creation leaves nothing unverified, so the staging "
        "entry must be removed"
    )
    notes = getattr(excinfo.value, "__notes__", ())
    assert not any("ownership unverified" in note for note in notes), (
        "no payload entry existed, so no unverified-ownership note is warranted"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_staging_entry_creation_failure_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A failure to create the staging entry itself leaves no entry behind."""
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "baseline.json"
    existing.write_text("keep", encoding="utf-8")

    def fail_staging_mkdir(parent_fd: int, name: str, *, mode: int = 0o777) -> None:
        """Fail creating the staging entry below the output root."""
        del parent_fd, name, mode
        msg = "cannot create staging directory"
        raise OSError(msg)

    monkeypatch.setattr(create_module, "mkdir_entry", fail_staging_mkdir)

    with pytest.raises(OSError, match="cannot create staging directory"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the failed extraction must not replace the existing destination"
    )
    assert [entry.name for entry in output_dir.iterdir()] == ["baseline.json"], (
        "no staging entry was created, so nothing may remain beside the output"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_payload_identity_failure_after_opening_closes_the_descriptor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A payload identity failure closes the descriptor it just opened."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    opened: list[int] = []
    real_open = create_module.open_created_payload
    real_identity = create_module.identity

    def recording_open(staging_fd: int) -> int:
        """Record the payload descriptor this extraction opened."""
        descriptor = real_open(staging_fd)
        opened.append(descriptor)
        return descriptor

    def failing_payload_identity(descriptor: int) -> tuple[int, int]:
        """Fail the identity lookup for the payload descriptor only."""
        if opened and descriptor == opened[-1]:
            msg = "payload identity failed"
            raise OSError(msg)
        return real_identity(descriptor)

    monkeypatch.setattr(create_module, "open_created_payload", recording_open)
    monkeypatch.setattr(create_module, "identity", failing_payload_identity)
    root_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with (
            pytest.raises(OSError, match="payload identity failed") as excinfo,
            staging_module.staging_area(root_fd),
        ):
            pass
    finally:
        os.close(root_fd)

    assert len(opened) == 1, "exactly one payload descriptor should be opened"
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(opened[0])
    notes = getattr(excinfo.value, "__notes__", ())
    assert any("ownership unverified" in note for note in notes), (
        "the unverified payload entry must be reported on the primary error"
    )
    # Ownership was never established, so cleanup must leave the whole tree
    # alone rather than unlink an entry it cannot prove it created.
    leftovers = [
        entry
        for entry in output_root.rglob(staging_module.PAYLOAD_DIRECTORY_NAME)
        if entry.is_dir()
    ]
    assert leftovers, (
        "the unverified payload entry must remain, since removal without a "
        "known identity could delete another writer's directory"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_retiring_a_payload_removes_it_from_cleanup_ownership(
    tmp_path: pth.Path,
) -> None:
    """A retired payload basename is no longer treated as owned."""
    output_root = tmp_path / "output"
    output_root.mkdir()
    root_fd = os.open(output_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with staging_module.staging_area(root_fd) as area:
            area.owned.append("staged.json")
            area.retire("staged.json")
            assert area.owned == [], (
                "a retired basename must not remain in cleanup ownership"
            )
            # Retiring an unknown name is not an error.
            area.retire("never-staged.json")
            assert area.owned == [], "an unknown basename must be ignored"
    finally:
        os.close(root_fd)
