"""Regression tests for interrupted benchmark artefact publication.

These cases pin Ctrl+C rollback, the recovery backups retained when rollback
itself is interrupted, the cleanup performed at the preparation/replacement
phase boundary, special-file rejection, and the metadata restored from a
copied backup.
"""

from __future__ import annotations

import os
import stat
import sys
import typing as typ

import pytest

from benchmarks._archive_publication import (
    RollbackIncompleteError,
)
from benchmarks._archive_publication import (
    _replace_path as _real_replace_path,
)
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    _retained_backup,
)
from cuprum.unittests._artefact_archive_support import (
    archive_limits as _limits,
)
from cuprum.unittests._artefact_archive_support import (
    zip_bytes as _zip_bytes,
)

if typ.TYPE_CHECKING:
    import pathlib as pth


def test_keyboard_interrupt_rolls_back_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A Ctrl+C during publication restores the earlier destinations."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def interrupted_replace(source: pth.Path, destination: pth.Path) -> None:
        """Interrupt the second publication."""
        if destination.name == "b.json":
            raise KeyboardInterrupt
        _real_replace_path(source, destination)

    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        interrupted_replace,
    )

    with pytest.raises(KeyboardInterrupt):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the interrupted publication should restore the earlier destination"
    )
    assert not list(output_dir.glob(".artefact-*")), (
        "a completed rollback should remove the staging directory"
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows does not preserve POSIX permission bits",
)
def test_copy_fallback_restores_original_file_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A copied backup restores the destination's permissions and mtime."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    existing.chmod(0o640)
    original = existing.stat()
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def fail_link(*_args: object, **_kwargs: object) -> None:
        """Report that hard links are unsupported."""
        msg = "hard links unsupported"
        raise OSError(msg)

    def flaky_replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail the second publication so the first is rolled back."""
        if destination.name == "b.json":
            msg = "publication failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    monkeypatch.setattr("benchmarks._archive_publication.os.link", fail_link)
    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        flaky_replace,
    )

    with pytest.raises(OSError, match="publication failed"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    restored = existing.stat()
    assert existing.read_text(encoding="utf-8") == "keep", (
        "rollback should restore the copied backup"
    )
    assert stat.S_IMODE(restored.st_mode) == 0o640, (
        "the copied backup should preserve the original permissions"
    )
    assert restored.st_mtime_ns == original.st_mtime_ns, (
        "the copied backup should preserve the original mtime"
    )


def _assert_interrupted_rollback_retains_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    *,
    interruption: BaseException,
) -> None:
    """Assert an interrupted rollback keeps the recovery backups."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")
    archive_bytes = _zip_bytes({
        "a.json": b'{"new": true}',
        "b.json": b'{"second": true}',
    })

    def flaky_replace(source: pth.Path, destination: pth.Path) -> None:
        """Fail the second publication so rollback starts."""
        if destination.name == "b.json":
            msg = "publication failed"
            raise OSError(msg)
        _real_replace_path(source, destination)

    def interrupt_rollback(*_args: object, **_kwargs: object) -> list[OSError]:
        """Interrupt the rollback attempt."""
        raise interruption

    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_path",
        flaky_replace,
    )
    monkeypatch.setattr(
        "benchmarks._archive_publication._rollback_outputs",
        interrupt_rollback,
    )

    with pytest.raises(RollbackIncompleteError, match="rollback incomplete"):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    staging_dirs = list(output_dir.glob(".artefact-*"))
    assert len(staging_dirs) == 1, "the staging directory must be retained"
    backup, _ = _retained_backup(staging_dirs[0])
    assert backup.read_text(encoding="utf-8") == "keep", (
        "the backup must remain recoverable after an interrupted rollback"
    )


@pytest.mark.parametrize(
    "interruption",
    [
        pytest.param(KeyboardInterrupt(), id="keyboard-interrupt"),
        pytest.param(SystemExit(1), id="system-exit"),
    ],
)
def test_interrupted_rollback_retains_recovery_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    interruption: BaseException,
) -> None:
    """Any interruption during rollback keeps the recovery backups."""
    _assert_interrupted_rollback_retains_backups(
        monkeypatch,
        tmp_path,
        interruption=interruption,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="FIFOs are POSIX-only")
def test_extract_rejects_a_special_file_destination(tmp_path: pth.Path) -> None:
    """An existing FIFO destination is rejected before preparation."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    os.mkfifo(output_dir / "a.json")

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert (output_dir / "a.json").exists(), "the FIFO must be left untouched"


def test_interrupt_between_prepare_and_replace_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """An interrupt at the phase boundary removes every prepared temporary."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    existing = output_dir / "a.json"
    existing.write_text("keep", encoding="utf-8")

    def interrupt(*_args: object, **_kwargs: object) -> None:
        """Interrupt before any replacement is attempted."""
        raise KeyboardInterrupt

    monkeypatch.setattr(
        "benchmarks._archive_publication._replace_prepared_outputs",
        interrupt,
    )

    with pytest.raises(KeyboardInterrupt):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b'{"new": true}'}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert existing.read_text(encoding="utf-8") == "keep", (
        "the destination must not change before replacement starts"
    )
    assert [path.name for path in output_dir.iterdir()] == ["a.json"], (
        "prepared payloads and backups must be removed at the phase boundary"
    )
