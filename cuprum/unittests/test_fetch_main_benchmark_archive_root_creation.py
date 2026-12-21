"""Regression tests for descriptor-relative output-root creation.

The output root is created one verified component at a time, so a symlink
swapped in before a creation is rejected rather than followed, and staging
cleanup removes only the entries the extraction itself created.
"""

from __future__ import annotations

import os
import stat
import typing as typ

import pytest

import benchmarks._archive_fs as archive_fs
import benchmarks._archive_root as archive_root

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
def test_create_output_root_builds_missing_components(tmp_path: pth.Path) -> None:
    """Missing components are created below the verified parent chain."""
    output_root = tmp_path / "one" / "two" / "three"

    with archive_root.create_output_root(output_root) as descriptor:
        assert output_root.is_dir(), "the chain exists before the descriptor is yielded"
        assert archive_root.identity(descriptor), "the context yields a live descriptor"

    assert output_root.is_dir(), "every missing component should be created"
    assert not output_root.is_symlink(), "the created root must be a real directory"


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_create_output_root_rejects_a_symlinked_ancestor(tmp_path: pth.Path) -> None:
    """A symlinked ancestor is rejected instead of being followed."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    with (
        pytest.raises(ValueError, match="symlink-free"),
        archive_root.create_output_root(link / "output"),
    ):
        pass

    assert not (real / "output").exists(), (
        "the symlinked ancestor must not receive a directory"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_remove_owned_entries_keeps_unexpected_entries(tmp_path: pth.Path) -> None:
    """Cleanup removes the named files and leaves foreign ones alone."""
    root = tmp_path / "root"
    root.mkdir()
    known = root / "known.json"
    known.write_text("{}", encoding="utf-8")
    foreign = root / "foreign.txt"
    foreign.write_text("keep", encoding="utf-8")

    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        archive_fs.remove_owned_entries(descriptor, ("known.json",))
    finally:
        os.close(descriptor)

    assert not known.exists(), "the owned file should be removed"
    assert foreign.read_text(encoding="utf-8") == "keep", (
        "an unowned entry must survive cleanup"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_remove_owned_entries_ignores_a_missing_entry(tmp_path: pth.Path) -> None:
    """A named entry that was never created is not an error."""
    root = tmp_path / "root"
    root.mkdir()
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        archive_fs.remove_owned_entries(descriptor, ("never-created.json",))
    finally:
        os.close(descriptor)

    assert stat.S_ISDIR(os.lstat(root).st_mode), "the root must remain a directory"


def test_extract_fails_closed_without_anchored_operations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A platform without anchored operations is rejected before any output."""
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    monkeypatch.setattr(archive_fs, "operations_available", lambda: False)
    output_dir = tmp_path / "output"

    with pytest.raises(RuntimeError, match="dir_fd"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert not output_dir.exists(), (
        "the capability check must precede output directory creation"
    )


@pytest.mark.skipif(
    archive_fs.operations_available(),
    reason="this host supports anchored operations",
)
def test_extract_fails_closed_on_this_host(tmp_path: pth.Path) -> None:
    """On a host that cannot anchor, the real capability check refuses."""
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    output_dir = tmp_path / "output"

    with pytest.raises(RuntimeError, match="dir_fd"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert not output_dir.exists(), (
        "a host without anchored operations must not create any output"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_verify_opened_chain_detects_a_replaced_parent(tmp_path: pth.Path) -> None:
    """Reopening a replaced parent fails the recorded-identity comparison."""
    from benchmarks._archive_verify import verify_opened_chain

    root = tmp_path / "root"
    child = root / "child"
    child.mkdir(parents=True)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        child_fd = os.open("child", os.O_RDONLY | os.O_DIRECTORY, dir_fd=root_fd)
        try:
            recorded = os.fstat(child_fd)
            expected = ((recorded.st_dev, recorded.st_ino),)
        finally:
            os.close(child_fd)
    finally:
        os.close(root_fd)

    # Replace the directory with a different inode at the same path.
    child.rename(tmp_path / "moved")
    child.mkdir()

    with pytest.raises(ValueError, match="changed during extraction"):
        verify_opened_chain(root, names=("child",), expected=expected)


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_remove_entry_rejects_a_replaced_directory(tmp_path: pth.Path) -> None:
    """Removal refuses an entry whose identity no longer matches."""
    root = tmp_path / "root"
    root.mkdir()
    entry = root / "staged"
    entry.mkdir()
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        entry_fd = os.open("staged", os.O_RDONLY | os.O_DIRECTORY, dir_fd=root_fd)
        try:
            status = os.fstat(entry_fd)
            recorded = (status.st_dev, status.st_ino)
        finally:
            os.close(entry_fd)
        # Substitute a fresh directory at the same name with a new identity.
        entry.rename(tmp_path / "moved")
        entry.mkdir()

        with pytest.raises(OSError, match="changed before cleanup"):
            archive_fs.remove_entry(root_fd, "staged", expected=recorded)
    finally:
        os.close(root_fd)

    assert entry.is_dir(), "the substituted directory must be left in place"


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_extract_aborts_when_an_opened_root_ancestor_moves(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An ancestor that moves after it was opened aborts the next creation."""
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    existing = tmp_path / "existing"
    existing.mkdir()
    moved = tmp_path / "existing-moved"
    output_dir = existing / "next" / "leaf"
    real_recheck = archive_root._recheck_opened_prefix
    triggered = False

    def move_ancestor_before_recheck(
        prefix: tuple[str, ...],
        identities: tuple[tuple[int, int], ...],
        *,
        output_root: pth.Path,
    ) -> None:
        """Move the already-opened ancestor just before its identity recheck."""
        nonlocal triggered
        if not triggered:
            triggered = True
            existing.rename(moved)
            existing.mkdir()
        real_recheck(prefix, identities, output_root=output_root)

    monkeypatch.setattr(
        archive_root,
        "_recheck_opened_prefix",
        move_ancestor_before_recheck,
    )

    with pytest.raises(ValueError, match="changed during creation"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert triggered, "the ancestor move must have run"
    assert not (existing / "next").exists(), (
        "the replacement ancestor must not receive the next component"
    )
    assert not (moved / "next").exists(), (
        "the moved ancestor must not receive the next component either"
    )


@_POSIX_ONLY
@_ANCHORED_ONLY
def test_extract_traverses_a_search_only_ancestor(tmp_path: pth.Path) -> None:
    """An ancestor that grants search but not read is traversed, not refused."""
    if not hasattr(os, "O_PATH"):
        pytest.skip("O_PATH is required to open a search-only ancestor")
    from benchmarks._artefact_archive import extract_artefact_archive
    from cuprum.unittests._artefact_archive_support import (
        archive_limits as _limits,
    )
    from cuprum.unittests._artefact_archive_support import zip_bytes as _zip_bytes

    # The ancestor is search-only; the output root below it already exists and
    # is writable, so only the traversal of the ancestor is under test.
    ancestor = tmp_path / "search-only"
    output_dir = ancestor / "output"
    output_dir.mkdir(parents=True)
    ancestor.chmod(0o111)
    try:
        if os.access(ancestor, os.R_OK):
            pytest.skip("this user can still read the ancestor")
        extracted = extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )
    finally:
        ancestor.chmod(0o755)

    assert [path.name for path in extracted] == ["baseline.json"], (
        "a search-only ancestor must not block extraction"
    )
