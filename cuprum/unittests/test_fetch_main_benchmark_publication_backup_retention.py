"""Retention tests for hard-linked artefact publication backups.

A backup that shares its inode with a live destination must never be
cleared or removed: doing so would change or delete the live file.
"""

from __future__ import annotations

import logging
import os
import pathlib as pth
import stat

import pytest

from benchmarks._archive_cleanup import discard_backup

_REAL_UNLINK = pth.Path.unlink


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
    chmods: list[int] = []
    real_chmod = pth.Path.chmod

    def refuse_unlink(self: pth.Path, *, missing_ok: bool = False) -> None:
        """Refuse to remove the hard-linked backup, like a busy handle."""
        if self == backup:
            msg = "busy"
            raise PermissionError(msg)
        _REAL_UNLINK(self, missing_ok=missing_ok)

    def record_chmod(
        self: pth.Path,
        mode: int,
        *,
        follow_symlinks: bool = True,
    ) -> None:
        """Record any chmod that reaches the live inode."""
        if self in {backup, live}:
            chmods.append(mode)
        real_chmod(self, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(pth.Path, "unlink", refuse_unlink)
    monkeypatch.setattr(pth.Path, "chmod", record_chmod)

    with caplog.at_level(logging.WARNING):
        removed = discard_backup(backup)

    assert removed is False, "a hard-linked backup must not be reported removed"
    assert backup.exists(), "the shared inode must survive"
    assert not chmods, "the live inode's mode must not be changed"
    assert stat.S_IMODE(live.stat().st_mode) == initial_mode, (
        "the live file's permission mode must be unchanged"
    )
    assert any(
        "cannot remove recovery backup" in record.message for record in caplog.records
    ), "the retained backup must be reported"
