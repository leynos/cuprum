"""Regression tests for concurrent path swaps during publication.

Another writer can move an ancestor or substitute a destination between the
preflight and the replacement. Each swap must abort publication through the
pinned descriptors instead of redirecting a write outside the output root.
"""

from __future__ import annotations

import os
import stat
import typing as typ
from contextlib import contextmanager

import pytest

import benchmarks._archive_fs as archive_fs
import benchmarks._archive_publication as publication
from benchmarks._archive_recovery import RollbackIncompleteError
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

pytestmark = pytest.mark.skipif(
    not archive_fs.operations_available(),
    reason="artefact publication requires anchored directory operations",
)
_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="descriptor anchoring and symlink swaps are POSIX-only",
)


def _swap_output_root(output_root: pth.Path, outside: pth.Path) -> None:
    """Move the output root and leave a symlink where it used to be."""
    output_root.rename(outside)
    output_root.symlink_to(outside)


def _swap_nested_parent(output_root: pth.Path, outside: pth.Path) -> None:
    """Replace the member's parent with a symlink to *outside*."""
    outside.mkdir()
    (output_root / "nested").symlink_to(outside)


@pytest.mark.parametrize(
    ("swap", "match"),
    [
        pytest.param(_swap_output_root, "output directory", id="output-root"),
        pytest.param(_swap_nested_parent, "escapes output directory", id="parent"),
    ],
)
@_POSIX_ONLY
def test_extract_rejects_a_path_swapped_during_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    swap: cabc.Callable[[pth.Path, pth.Path], None],
    match: str,
) -> None:
    """A path swapped for a symlink after preflight aborts publication."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    outside = tmp_path / "outside"

    def swap_after_preflight(
        outputs: cabc.Sequence[publication.StagedOutput],
        *,
        output_root: pth.Path,
        output_fd: int,
    ) -> None:
        """Run the real preflight, then let another writer swap a path."""
        real_preflight(
            outputs,
            output_root=output_root,
            output_fd=output_fd,
        )
        swap(output_root, outside)

    real_preflight = publication._preflight_targets
    monkeypatch.setattr(
        publication,
        "_preflight_targets",
        swap_after_preflight,
    )

    with pytest.raises(ValueError, match=match):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/child.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert not any(outside.rglob("*")), "nothing may be written into the swapped tree"


@_POSIX_ONLY
def test_anchored_publication_uses_directory_descriptors_on_both_sides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Replacement renames relative to the verified parent descriptors."""
    output_dir = tmp_path / "output"
    observed: list[tuple[tuple[int, int], tuple[int, int]]] = []
    real_rename = archive_fs.rename_entry
    payload_named: list[str] = []

    def recording_rename(
        source_name: str,
        destination_name: str,
        *,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Record the descriptors' identities for one rename, then perform it."""
        observed.append(
            (archive_fs.identity(source_fd), archive_fs.identity(destination_fd)),
        )
        payload_named.append(source_name)
        real_rename(
            source_name,
            destination_name,
            source_fd=source_fd,
            destination_fd=destination_fd,
        )

    reached: list[tuple[tuple[int, int], tuple[int, int]]] = []
    real_os_rename = os.rename

    def recording_os_rename(
        src: str,
        dst: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        """Record the identities of the descriptors reaching os.rename."""
        assert src_dir_fd is not None, "os.rename must receive a source descriptor"
        assert dst_dir_fd is not None, "os.rename must receive a destination descriptor"
        reached.append(
            (archive_fs.identity(src_dir_fd), archive_fs.identity(dst_dir_fd)),
        )
        real_os_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(publication, "rename_entry", recording_rename)
    monkeypatch.setattr(archive_fs.os, "rename", recording_os_rename)

    extract_artefact_archive(
        archive_bytes=_zip_bytes({"nested/baseline.json": b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert reached, "the rename must reach os.rename"
    assert reached == observed, (
        "the descriptors reaching os.rename must name the helper's directories"
    )

    assert observed, "publication should rename one staged member"
    nested_status = (output_dir / "nested").stat()
    destination_identity = (nested_status.st_dev, nested_status.st_ino)
    assert {dst for _, dst in observed} == {destination_identity}, (
        "each rename's destination must be the member parent, not the root"
    )
    assert all(src != dst for src, dst in observed), (
        "the staged source must not be the destination directory"
    )
    assert payload_named, "publication should rename one staged payload"
    assert all("/" not in name and name != ".." for name in payload_named), (
        "each staged source must be a single component relative to its descriptor"
    )


@_POSIX_ONLY
def test_leaf_that_becomes_non_regular_after_preflight_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The per-rename leaf recheck rejects a FIFO swapped in after preflight."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "baseline.json"
    real_preflight = publication._preflight_targets

    def plant_fifo_after_preflight(
        outputs: cabc.Sequence[publication.StagedOutput],
        *,
        output_root: pth.Path,
        output_fd: int,
    ) -> None:
        """Run the real preflight, then replace the leaf with a FIFO."""
        real_preflight(outputs, output_root=output_root, output_fd=output_fd)
        destination.unlink(missing_ok=True)
        os.mkfifo(destination)

    monkeypatch.setattr(
        publication,
        "_preflight_targets",
        plant_fifo_after_preflight,
    )

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert stat.S_ISFIFO(os.lstat(destination).st_mode), (
        "the per-rename recheck must reject the FIFO before replacing it"
    )


@_POSIX_ONLY
def test_moved_output_root_between_creations_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """Moving the output root between member-parent creations aborts."""
    output_dir = tmp_path / "output"
    moved = tmp_path / "moved"
    sentinel = tmp_path / "outside-sentinel"
    sentinel.write_text("untouched", encoding="utf-8")
    real_recheck = publication.Publisher._recheck_root
    triggered = False

    def move_root_before_recheck(
        self: publication.Publisher,
        prefix: cabc.Sequence[str],
        identities: cabc.Sequence[tuple[int, int]],
    ) -> None:
        """Swap the root for a link outside, then run the real recheck."""
        nonlocal triggered
        if not triggered and prefix:
            triggered = True
            self.output_root.rename(moved)
            self.output_root.symlink_to(sentinel.parent)
        real_recheck(self, prefix, identities)

    monkeypatch.setattr(
        publication.Publisher,
        "_recheck_root",
        move_root_before_recheck,
    )

    with pytest.raises(ValueError, match="output directory"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/deep/baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert triggered, "the contraction injection must have run"
    assert sentinel.read_text(encoding="utf-8") == "untouched", (
        "the substituted symlink must not redirect a write to the outside"
    )
    # Redirected publication would target <symlink>/nested/deep/baseline.json,
    # which resolves into the sentinel's directory. Neither the redirected
    # path nor the moved tree may gain the component after the recheck.
    assert not (tmp_path / "nested" / "deep").exists(), (
        "the replacement symlink must not receive the next component"
    )
    assert not (moved / "nested" / "deep").exists(), (
        "the moved root must not receive the next component either"
    )


@_POSIX_ONLY
def test_symlink_substituted_before_replacement_does_not_redirect_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A symlink substituted at a parent before replacement is not followed."""
    output_dir = tmp_path / "output"
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("untouched", encoding="utf-8")
    nested = output_dir / "nested"
    real_preflight = publication._preflight_targets

    def swap_before_replace(
        outputs: cabc.Sequence[publication.StagedOutput],
        *,
        output_root: pth.Path,
        output_fd: int,
    ) -> None:
        """Run the real preflight, then replace the parent with a symlink."""
        real_preflight(outputs, output_root=output_root, output_fd=output_fd)
        if nested.exists():
            nested.rmdir()
        nested.symlink_to(outside)

    monkeypatch.setattr(
        publication,
        "_preflight_targets",
        swap_before_replace,
    )

    with pytest.raises(ValueError, match=r"escapes output directory|output directory"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert sentinel.read_text(encoding="utf-8") == "untouched", (
        "the substituted symlink must not redirect a write outside the root"
    )
    # A redirected publication would write outside/baseline.json. Assert the
    # whole redirected directory, not a sentinel at another name.
    assert sorted(entry.name for entry in outside.iterdir()) == ["sentinel.txt"], (
        "the substituted symlink must not receive the published file"
    )


@_POSIX_ONLY
def test_replacing_an_already_opened_nested_parent_aborts_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A nested parent replaced after it was opened aborts before the rename."""
    output_dir = tmp_path / "output"
    moved = tmp_path / "moved"
    nested = output_dir / "nested"
    real_preflight = publication._preflight_targets
    real_recheck = publication.Publisher._recheck_root

    def prepare_nested() -> None:
        """Create the nested parent so the recheck has an opened chain."""
        nested.mkdir(exist_ok=True)
        (nested / "decoy.txt").write_text("decoy", encoding="utf-8")

    def preflight_then_open(
        outputs: cabc.Sequence[publication.StagedOutput],
        *,
        output_root: pth.Path,
        output_fd: int,
    ) -> None:
        """Run the real preflight and create the parent before publication."""
        real_preflight(outputs, output_root=output_root, output_fd=output_fd)
        prepare_nested()

    nested_replaced = False

    def replace_nested_before_recheck(
        self: publication.Publisher,
        prefix: cabc.Sequence[str],
        identities: cabc.Sequence[tuple[int, int]],
    ) -> None:
        """Replace the opened nested parent just before its identity recheck."""
        nonlocal nested_replaced
        if not prefix:
            return
        if not nested_replaced:
            nested_replaced = True
            nested.rename(moved)
            nested.mkdir()
            (nested / "decoy.txt").write_text("replacement", encoding="utf-8")
        real_recheck(self, prefix, identities)

    monkeypatch.setattr(publication, "_preflight_targets", preflight_then_open)
    monkeypatch.setattr(
        publication.Publisher,
        "_recheck_root",
        replace_nested_before_recheck,
    )

    with pytest.raises(ValueError, match="changed during extraction"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/deep/baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert nested_replaced, "the nested-parent replacement must have run"
    replacement = nested / "decoy.txt"
    assert replacement.read_text(encoding="utf-8") == "replacement", (
        "the replacement directory must not receive the published file"
    )
    assert not (nested / "deep").exists(), (
        "the replacement directory must not receive the member parent"
    )
    assert not (moved / "deep").exists(), (
        "the moved parent must not receive the member parent either"
    )


@_POSIX_ONLY
def test_preflight_performs_no_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """The preflight only reads: it creates, renames, and replaces nothing."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "baseline.json"
    destination.write_text("keep", encoding="utf-8")
    observed: list[tuple[list[str], str]] = []
    real_preflight = publication._preflight_targets

    def observe_preflight(
        outputs: cabc.Sequence[publication.StagedOutput],
        *,
        output_root: pth.Path,
        output_fd: int,
    ) -> None:
        """Run the real preflight and record the tree as it looked inside it."""
        real_preflight(outputs, output_root=output_root, output_fd=output_fd)
        observed.append(
            (
                sorted(entry.name for entry in output_dir.iterdir()),
                destination.read_text(encoding="utf-8"),
            ),
        )

    monkeypatch.setattr(publication, "_preflight_targets", observe_preflight)

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({
            "baseline.json": b'{"new": true}',
            "nested/child.json": b"{}",
        }),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert observed, "the preflight must have run"
    names, content = observed[0]
    assert content == "keep", "the preflight must not replace a destination"
    assert "nested" not in names, "the preflight must not create a parent"
    assert sorted(path.name for path in extracted) == ["baseline.json", "child.json"], (
        "publication should still write both members after the preflight"
    )


@_POSIX_ONLY
def test_moving_the_member_parent_after_it_is_opened_aborts_the_rename(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A parent moved after its descriptor opened aborts before the rename."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    nested = output_dir / "nested"
    moved = tmp_path / "moved-nested"
    real_parent = publication._created_verified_parent
    triggered = False

    @contextmanager
    def parent_moved_after_opening(
        output_fd: int,
        parts: cabc.Sequence[str],
        *,
        request: publication._ParentRequest,
    ) -> cabc.Generator[int, None, None]:
        """Open and verify the parent, then move it out of the root."""
        nonlocal triggered
        with real_parent(
            output_fd,
            parts,
            request=request,
        ) as parent_fd:
            if not triggered and parts:
                triggered = True
                nested.rename(moved)
                nested.mkdir()
            yield parent_fd

    monkeypatch.setattr(
        publication,
        "_created_verified_parent",
        parent_moved_after_opening,
    )

    with pytest.raises(
        RollbackIncompleteError, match="created directory changed before removal"
    ) as caught:
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"nested/baseline.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    cause = caught.value.__cause__
    assert isinstance(cause, ValueError), "the original rejection must survive"
    assert "destination directory" in str(cause), "the moved parent must be rejected"
    assert nested.is_dir(), "rollback must preserve the replacement directory"
    assert triggered, "the parent move must have run"
    assert not (nested / "baseline.json").exists(), (
        "the replacement parent must not receive the published file"
    )
    assert not (moved / "baseline.json").exists(), (
        "the moved parent must not receive the published file either"
    )
