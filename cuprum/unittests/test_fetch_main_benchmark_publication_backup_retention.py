"""Retention tests for artefact publication backups.

A retained backup must never have its mode changed to force removal, and a
refused removal must leave the backup and any multi-linked sibling inode
intact. Cleanup also leaves an entry that no longer matches the recorded backup
identity, while treating an already-absent backup as removed.
"""

from __future__ import annotations

import logging
import os
import pathlib as pth
import stat
import typing as typ
from contextlib import AbstractContextManager, contextmanager

import pytest

import benchmarks._archive_cleanup as cleanup_module
from benchmarks._archive_cleanup import discard_backup
from benchmarks._archive_disposal import discard_settled_backups
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
    operations_available,
)
from benchmarks._archive_state import (
    _BackupOwner,
    _FileSignature,
    _PublishRecord,
    _signature_of,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_ANCHORED_ONLY = pytest.mark.skipif(
    not operations_available(),
    reason="anchored directory operations are unavailable",
)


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
        """Refuse to remove the backup, like a busy handle."""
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


@contextmanager
def _open_output_root(root: pth.Path) -> cabc.Generator[int, None, None]:
    """Yield a read-only descriptor for *root* and close it on exit."""
    with closing_descriptor(
        os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    ) as output_fd:
        yield output_fd


@_ANCHORED_ONLY
def test_refused_backup_removal_never_clears_or_removes_multiple_links(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
) -> None:
    """A refused backup with a sibling link stays intact and keeps its mode."""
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
    with _open_output_root(tmp_path) as output_fd:
        chmods: list[int] = []
        _install_os_refusals(monkeypatch, backup, chmods)
        _install_path_refusals(monkeypatch, backup, live, chmods)

        with pytest.raises(cleanup_module._BackupRemovalRefusedError) as caught:
            discard_backup(
                backup,
                owner=_BackupOwner(expected, identity(output_fd)),
                output_fd=output_fd,
                output_root=tmp_path,
            )

    assert isinstance(caught.value.__cause__, PermissionError), (
        "the refusal must preserve the filesystem error as its cause"
    )
    assert str(caught.value.__cause__) == "busy", (
        "the refusal must retain the original unlink reason"
    )
    assert backup.exists(), "the shared inode must survive"
    assert backup.read_text(encoding="utf-8") == "keep", (
        "the refused backup contents must remain unchanged"
    )
    assert not chmods, "the live inode's mode must not be changed"
    assert stat.S_IMODE(live.stat().st_mode) == initial_mode, (
        "the live file's permission mode must be unchanged"
    )


def _discard_in(
    output_root: pth.Path,
    backup: pth.Path,
    expected: _FileSignature,
) -> bool:
    """Discard *backup* below *output_root* with its recorded identity."""
    with _open_output_root(output_root) as output_fd:
        return discard_backup(
            backup,
            owner=_BackupOwner(expected, identity(output_fd)),
            output_fd=output_fd,
            output_root=output_root,
        )


@_ANCHORED_ONLY
def test_replaced_backup_entry_is_left_untouched(
    tmp_path: pth.Path,
) -> None:
    """A backup path replaced by another inode is not removed."""
    backup = tmp_path / "backup.json"
    backup.write_text("original", encoding="utf-8")
    expected = _signature_of(backup.lstat())
    backup.unlink()
    backup.write_text("replacement", encoding="utf-8")

    with pytest.raises(cleanup_module._BackupRemovalRefusedError) as caught:
        _discard_in(tmp_path, backup, expected)

    assert "recovery backup changed before removal" in str(caught.value), (
        "the refusal must identify the changed backup entry"
    )
    assert caught.value.__cause__ is None, (
        "an ownership mismatch must not invent an underlying OS cause"
    )
    assert backup.read_text(encoding="utf-8") == "replacement", (
        "the replacement entry must be left untouched"
    )


@_ANCHORED_ONLY
def test_missing_backup_is_treated_as_removed(tmp_path: pth.Path) -> None:
    """An already-absent backup path is reported as gone."""
    removed = _discard_in(
        tmp_path,
        tmp_path / "backup.json",
        _FileSignature(0, 0, 0, 0),
    )

    assert removed is True, "an absent backup must count as already removed"


def _refuse_parent(
    real_open: cabc.Callable[..., AbstractContextManager[int | None]],
    refused: pth.Path,
) -> cabc.Callable[..., AbstractContextManager[int | None]]:
    """Build a parent opener that fails for *refused* and delegates otherwise."""

    @contextmanager
    def fail_parent(
        root_fd: int,
        parts: cabc.Sequence[str],
        *,
        destination: pth.Path,
    ) -> cabc.Generator[int | None, None, None]:
        """Refuse to open *refused*'s parent."""
        if destination == refused:
            msg = "parent unreadable"
            raise PermissionError(msg)
        with real_open(root_fd, parts, destination=destination) as parent_fd:
            yield parent_fd

    return fail_parent


@pytest.fixture
def backup_record(tmp_path: pth.Path) -> _PublishRecord:
    """Record two owned backups for cleanup continuation tests."""
    first = tmp_path / "first.backup"
    second = tmp_path / "second.backup"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    backups = {
        tmp_path / "first.json": first,
        tmp_path / "second.json": second,
    }
    with _open_output_root(tmp_path) as output_fd:
        parent = identity(output_fd)
    return _PublishRecord(
        backups=backups,
        backup_signatures={
            destination: _signature_of(backup.lstat())
            for destination, backup in backups.items()
        },
        backup_parents=dict.fromkeys(backups, parent),
    )


@_ANCHORED_ONLY
def test_settled_backup_cleanup_continues_after_parent_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pth.Path,
    backup_record: _PublishRecord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One unreadable backup parent must not strand the remaining backups."""
    first_destination, first = next(iter(backup_record.backups.items()))
    _second_destination, second = list(backup_record.backups.items())[1]
    real_open = cleanup_module.open_existing_parent
    monkeypatch.setattr(
        cleanup_module,
        "open_existing_parent",
        _refuse_parent(real_open, first),
    )

    with (
        _open_output_root(tmp_path) as output_fd,
        caplog.at_level(logging.WARNING),
    ):
        failed = discard_settled_backups(
            backup_record,
            output_fd=output_fd,
            output_root=tmp_path,
        )

    assert failed == {first_destination: first}, (
        "only the backup whose parent lookup failed must remain"
    )
    assert first.exists(), "the unreadable backup must be retained"
    assert not second.exists(), "the next backup must still be removed"
    assert any(
        record.name == discard_settled_backups.__module__ for record in caplog.records
    ), "the cleanup caller must own the batch warning"
    reported = [record.getMessage() for record in caplog.records]
    detail = (
        "the original failure must name the backup, destination, and cause; "
        f"{reported!r}"
    )
    assert any(
        str(first) in message
        and str(first_destination) in message
        and "parent unreadable" in message
        for message in reported
    ), detail


@_ANCHORED_ONLY
def test_settled_cleanup_logs_ownership_refusal_once(
    tmp_path: pth.Path,
    backup_record: _PublishRecord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The disposal owner reports an unchanged replacement exactly once."""
    destination, backup = next(iter(backup_record.backups.items()))
    backup.unlink()
    backup.write_text("foreign replacement", encoding="utf-8")

    with (
        _open_output_root(tmp_path) as output_fd,
        caplog.at_level(logging.WARNING),
    ):
        failed = discard_settled_backups(
            backup_record,
            output_fd=output_fd,
            output_root=tmp_path,
        )

    assert failed == {destination: backup}, (
        "the ownership refusal must retain the replacement entry"
    )
    assert backup.read_text(encoding="utf-8") == "foreign replacement", (
        "the entry that failed ownership verification must stay untouched"
    )
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.name == discard_settled_backups.__module__
    ]
    assert len(warnings) == 1, (
        "the disposal orchestration boundary must own one warning per refusal"
    )
    assert str(backup) in warnings[0].message, (
        "the warning must identify the retained backup"
    )
    assert str(destination) in warnings[0].message, (
        "the warning must identify the destination protected by the backup"
    )
