"""Reservation tests for the benchmark artefact lock filename.

An archive must not claim the output root's lock entry, whether as a file, a
directory record, a descendant, or an alias that resolves to it. The same
basename below a subdirectory is a different entry and remains publishable.
"""

from __future__ import annotations

import sys
import typing as typ

import pytest

from benchmarks._artefact_archive import extract_artefact_archive
from benchmarks._artefact_lock import LOCK_FILENAME
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    published_names,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def _assert_reserved_rejected(tmp_path: pth.Path, archive_bytes: bytes) -> None:
    """Assert extraction rejects a reserved member without publishing."""
    output_dir = tmp_path / "output"

    with pytest.raises(ValueError, match="reserved artefact lock path"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    if output_dir.exists():
        assert published_names(output_dir) == [], (
            "a rejected archive must publish no payload"
        )


def test_extract_rejects_the_lock_file_member(tmp_path: pth.Path) -> None:
    """A file member named the lock file is rejected."""
    _assert_reserved_rejected(
        tmp_path,
        _zip_bytes({LOCK_FILENAME: b"{}"}),
    )


def test_extract_rejects_the_lock_directory_member(tmp_path: pth.Path) -> None:
    """A directory record named the lock file is rejected."""
    _assert_reserved_rejected(
        tmp_path,
        _zip_bytes({f"{LOCK_FILENAME}/": b""}),
    )


def test_extract_rejects_a_member_below_the_lock_directory(
    tmp_path: pth.Path,
) -> None:
    """A file below a lock-named directory is rejected."""
    _assert_reserved_rejected(
        tmp_path,
        _zip_bytes({f"{LOCK_FILENAME}/child.json": b"{}"}),
    )


def test_extract_rejects_a_normalized_lock_member(tmp_path: pth.Path) -> None:
    """A member that normalizes to the lock file is rejected."""
    _assert_reserved_rejected(
        tmp_path,
        _zip_bytes({f"nested/../{LOCK_FILENAME}": b"{}"}),
    )


def test_extract_allows_the_lock_basename_below_a_subdirectory(
    tmp_path: pth.Path,
) -> None:
    """The reserved basename is publishable under an unrelated directory."""
    output_dir = tmp_path / "output"

    extracted = extract_artefact_archive(
        archive_bytes=_zip_bytes({f"nested/{LOCK_FILENAME}": b"{}"}),
        output_dir=output_dir,
        limits=_limits(),
    )

    assert [path.name for path in extracted] == [LOCK_FILENAME], (
        "the nested member should publish"
    )
    assert (output_dir / "nested" / LOCK_FILENAME).is_file(), (
        "the nested lock-shaped file should exist below its directory"
    )


def test_extract_preserves_existing_output_when_a_reserved_member_fails(
    tmp_path: pth.Path,
) -> None:
    """A valid member before a reserved one must not replace existing output."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "main-plan.json"
    existing.write_text('{"keep": true}', encoding="utf-8")
    archive_bytes = _zip_bytes({
        "main-plan.json": b'{"replace": true}',
        LOCK_FILENAME: b"{}",
    })

    with pytest.raises(ValueError, match="reserved artefact lock path"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == '{"keep": true}', (
        "a reserved later member must not replace the existing file"
    )
    assert published_names(output_dir) == ["main-plan.json"], (
        "no staging directory or reserved entry may survive"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink alias")
def test_extract_rejects_a_symlink_alias_of_the_lock_path(
    tmp_path: pth.Path,
) -> None:
    """An existing symlink alias of the lock path is rejected untouched."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    alias = output_dir / "alias"
    alias.symlink_to(output_dir / LOCK_FILENAME)

    with pytest.raises(ValueError, match="reserved artefact lock path"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"alias": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert alias.is_symlink(), "the rejected alias must remain in place"
    assert alias.readlink() == output_dir / LOCK_FILENAME, (
        "the alias must still point at the lock path"
    )
