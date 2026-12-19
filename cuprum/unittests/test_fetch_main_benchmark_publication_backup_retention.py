"""Retention tests for artefact publication backups.

A backup that shares its inode with a live destination must never be cleared
or removed: doing so would change or delete the live file. Cleanup also leaves
an entry that no longer matches the recorded backup identity, while treating an
already-absent backup as removed.
"""

from __future__ import annotations

import logging
import os
import pathlib as pth
import stat

import pytest

from benchmarks._archive_cleanup import discard_backup
from benchmarks._archive_fs import identity
from benchmarks._archive_state import _BackupOwner, _FileSignature, _signature_of


def _install_os_refusals(
    monkeypatch: pytest.MonkeyPatch,
    backup: pth.Path,
    chmods: list[int],
) -> None:
    """Refuse direct os.unlink of the shared inode and record os.chmod."""
    real_unlink = os.unlink
    real_chmod = os.chmod

    def refuse_unlink(
        name: str | os.PathLike[str],
        *,
        dir_fd: int | None = None,
    ) -> None:
        """Refuse to remove the hard-linked backup, like a busy handle."""
        if name == backup.name:
            msg = "busy"
            raise PermissionError(msg)
        real_unlink(name, dir_fd=dir_fd)

    def record_chmod(
        name: str | os.PathLike[str],
        mode: int,
        *,
        dir_fd: int | None = None,
    ) -> None:
        """Record any chmod that reaches the live inode."""
        if name == backup.name:
            chmods.append(mode)
        real_chmod(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refuse_unlink)
    monkeypatch.setattr(os, "chmod", record_chmod)


def _install_path_refusals(
    monkeypatch: pytest.MonkeyPatch,
    backup: pth.Path,
    live: pth.Path,
    chmods: list[int],
) -> None:
    """Refuse direct Path unlink and record direct Path chmod."""
    real_unlink = pth.Path.unlink
    real_chmod = pth.Path.chmod

    def refuse_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
        """Refuse any direct path unlink of the shared inode."""
        if self == backup:
            msg = "busy"
            raise PermissionError(msg)
        real_unlink(self, missing_ok=missing_ok)

    def record_chmod(
        self: pth.Path,
        mode: int,
        *,
        follow_symlinks: bool = True,
    ) -> None:
        """Record any direct path chmod reaching the live inode."""
        if self in {backup, live}:
            chmods.append(mode)
        real_chmod(self, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(pth.Path, "unlink", refuse_unlink)
    monkeypatch.setattr(pth.Path, "chmod", record_chmod)


def test_hard_linked_backup_is_never_cleared_or_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hard-linked backup stays intact and its live inode keeps its mode."""
    live = tmp_path / "live.json"
    live.write_text("keep", encoding="utf-8")
    live.chmod(0o640)
    # Windows chmod only toggles the read-only flag, so compare with what the
    # platform actually recorded rather than a POSIX literal.
    initial_mode = stat.S_IMODE(live.stat().st_mode)
    backup = tmp_path / "backup.json"
    try:
        os.link(live, backup)
    except OSError:
        pytest.skip("hard links are unavailable on this filesystem")
    expected = _signature_of(backup.lstat())
    output_fd = os.open(tmp_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    chmods: list[int] = []
    _install_os_refusals(monkeypatch, backup, chmods)
    _install_path_refusals(monkeypatch, backup, live, chmods)

    try:
        with caplog.at_level(logging.WARNING):
            removed = discard_backup(
                backup,
                owner=_BackupOwner(expected, identity(output_fd)),
                output_fd=output_fd,
                output_root=tmp_path,
            )
    finally:
        os.close(output_fd)

    assert removed is False, "a hard-linked backup must not be reported removed"
    assert backup.exists(), "the shared inode must survive"
    assert not chmods, "the live inode's mode must not be changed"
    assert stat.S_IMODE(live.stat().st_mode) == initial_mode, (
        "the live file's permission mode must be unchanged"
    )
    assert any(
        "cannot remove recovery backup" in record.message for record in caplog.records
    ), "the retained backup must be reported"


def _discard_in(
    output_root: pth.Path,
    backup: pth.Path,
    expected: _FileSignature,
) -> bool:
    """Discard *backup* below *output_root* with its recorded identity."""
    output_fd = os.open(
        output_root,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
    )
    try:
        return discard_backup(
            backup,
            owner=_BackupOwner(expected, identity(output_fd)),
            output_fd=output_fd,
            output_root=output_root,
        )
    finally:
        os.close(output_fd)


def test_replaced_backup_entry_is_left_untouched(
    tmp_path: pth.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A backup path replaced by another inode is not removed."""
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    expected = _signature_of(backup.lstat())
    backup.unlink()
    backup.write_text("replacement", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        removed = _discard_in(tmp_path, backup, expected)

    assert removed is False, "a replaced backup must not be reported removed"
    assert backup.read_text(encoding="utf-8") == "replacement", (
        "the replacement entry must be left untouched"
    )
    assert any(
        "recovery backup changed before removal" in record.message
        for record in caplog.records
    ), "the changed backup must be reported"


def test_missing_backup_is_treated_as_removed(tmp_path: pth.Path) -> None:
    """An already-absent backup path is reported as gone."""
    removed = _discard_in(
        tmp_path,
        tmp_path / "backup.json",
        _FileSignature(0, 0, 0, 0),
    )

    assert removed is True, "an absent backup must count as already removed"
