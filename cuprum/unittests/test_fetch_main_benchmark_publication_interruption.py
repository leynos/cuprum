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

import benchmarks._archive_commit as commit_module
from benchmarks._archive_rollback import RollbackIncompleteError
from benchmarks._artefact_archive import extract_artefact_archive
from cuprum.unittests._artefact_archive_support import (
    _retained_backup,
    published_names,
)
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
from cuprum.unittests._benchmark_publication_test_support import ANCHORED_ONLY

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_commit import Publication
    from benchmarks._archive_publication import StagedOutput

pytestmark = ANCHORED_ONLY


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

    def interrupt_second(
        request: InstallRequest,
        source_fd: int,
        destination_fd: int,
    ) -> None:
        """Interrupt the second publication."""
        if request.destination.name == "b.json":
            raise KeyboardInterrupt
        real_install(request, source_fd, destination_fd)

    installed = patch_install(monkeypatch, interrupt_second)

    with pytest.raises(KeyboardInterrupt):
        extract_artefact_archive(
            archive_bytes=archive_bytes,
            output_dir=output_dir,
            limits=_limits(),
        )

    assert installed == ["a.json"], (
        "only the member renamed before the interrupt may be recorded"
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

    monkeypatch.setattr("benchmarks._archive_preparation.os.link", fail_link)
    patch_install(monkeypatch, fail_on("b.json"))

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

    def interrupt_rollback(*_args: object, **_kwargs: object) -> list[OSError]:
        """Interrupt the rollback attempt."""
        raise interruption

    patch_install(monkeypatch, fail_on("b.json"))
    monkeypatch.setattr(
        "benchmarks._archive_rollback._rollback_outputs",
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


def test_extract_rejects_a_symlink_escaping_the_output_root(
    tmp_path: pth.Path,
) -> None:
    """A symlink destination that escapes the root is rejected up front."""
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    target = tmp_path / "target.json"
    target.write_text("keep", encoding="utf-8")
    try:
        (output_dir / "a.json").symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is unavailable on this host")

    # The destination is refused without following the link, so it is reported
    # as a non-regular file rather than as an escaping path: the link itself is
    # never traversed.
    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert target.read_text(encoding="utf-8") == "keep", (
        "the symlink target must be left untouched"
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
        "benchmarks._archive_commit._publish_all",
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
    assert published_names(output_dir) == ["a.json"], (
        "prepared payloads and backups must be removed at the phase boundary"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="FIFOs are POSIX-only")
def test_a_fifo_swapped_in_after_preflight_is_rejected_before_backup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A leaf swapped for a FIFO after the preflight is never linked or read.

    The transaction backs up after the preflight, so a writer that plants a
    FIFO in between would otherwise have it hard-linked and read as a backup,
    and reading a FIFO blocks indefinitely.
    """
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    destination = output_dir / "a.json"
    destination.write_text("keep", encoding="utf-8")
    real_record_and_back_up = commit_module._record_and_back_up

    def plant_fifo_then_back_up(
        outputs: cabc.Sequence[StagedOutput],
        publication: Publication,
    ) -> None:
        """Replace the leaf with a FIFO, then run the real backup pass."""
        destination.unlink()
        os.mkfifo(destination)
        real_record_and_back_up(outputs, publication)

    monkeypatch.setattr(
        commit_module,
        "_record_and_back_up",
        plant_fifo_then_back_up,
    )

    with pytest.raises(ValueError, match="not a regular file"):
        extract_artefact_archive(
            archive_bytes=_zip_bytes({"a.json": b"{}"}),
            output_dir=output_dir,
            limits=_limits(),
        )

    assert stat.S_ISFIFO(os.lstat(destination).st_mode), (
        "the leaf recheck must reject the FIFO without replacing it"
    )
