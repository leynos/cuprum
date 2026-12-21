"""Verified removal of destination-local recovery backups.

The filesystem adapter checks each backup's recorded inode and parent before
removal. Refusals retain their causes and notes for disposal orchestration, which owns
warning emission. Batch failures are yielded before the next removal attempt.
"""

from __future__ import annotations

import os
import stat
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_state import _BackupOwner, _signature_of
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


class _BackupRemovalRefusedError(OSError):
    """The adapter retained a backup, allowing a clean rollback to retry once."""


def _refused_backup(
    backup: pth.Path,
    reason: str,
    error: Exception | None = None,
) -> _BackupRemovalRefusedError:
    """Keep the original cause and notes when reporting a retained backup."""
    detail = f"{reason}: {backup}"
    if error is not None:
        detail = f"{detail} ({type(error).__name__}: {error})"
    refusal = _BackupRemovalRefusedError(detail)
    refusal.__cause__ = error
    for note in getattr(error, "__notes__", ()):
        refusal.add_note(note)
    return refusal


def _unlink_backup_entry(parent_fd: int, name: str) -> None:
    """Unlink a backup entry through its verified parent descriptor."""
    os.unlink(name, dir_fd=parent_fd)


def _clear_read_only_backup(parent_fd: int, name: str) -> None:
    """Clear a read-only backup's mode through its verified parent descriptor."""
    os.chmod(name, 0o600, dir_fd=parent_fd)


def _discard_verified_backup(
    parent_fd: int,
    name: str,
    backup: pth.Path,
    observed: os.stat_result,
) -> bool:
    """Remove a verified backup, clearing a read-only copy but not a hard link."""
    try:
        _unlink_backup_entry(parent_fd, name)
    except FileNotFoundError:
        return True
    except OSError as first_error:
        if observed.st_nlink > 1:
            raise _refused_backup(
                backup, "cannot remove recovery backup", first_error
            ) from first_error
        try:
            _clear_read_only_backup(parent_fd, name)
            _unlink_backup_entry(parent_fd, name)
        except FileNotFoundError:
            return True
        except OSError as exc:
            raise _refused_backup(backup, "cannot remove recovery backup", exc) from exc
    return True


def _backup_relative(
    backup: pth.Path,
    output_root: pth.Path,
) -> pth.Path:
    """Return *backup* relative to *output_root*, rejecting an escape."""
    try:
        return backup.relative_to(output_root)
    except ValueError as error:
        raise _refused_backup(
            backup, "recovery backup is outside the output root", error
        ) from error


def _require_backup_owner(
    parent_fd: int,
    backup: pth.Path,
    owner: _BackupOwner,
) -> None:
    """Require a recorded signature and the matching pinned parent."""
    if owner.signature is None:
        raise _refused_backup(backup, "cannot verify recovery backup before removal")
    if owner.parent is None or identity(parent_fd) != owner.parent:
        raise _refused_backup(
            backup, "backup directory could not be verified for removal"
        )


def _verified_backup_status(
    parent_fd: int,
    name: str,
    backup: pth.Path,
    owner: _BackupOwner,
) -> os.stat_result | None:
    """Return verified backup metadata, preserving absence and lookup failures."""
    _require_backup_owner(parent_fd, backup, owner)
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _refused_backup(backup, "cannot inspect recovery backup", exc) from exc
    if not stat.S_ISREG(status.st_mode) or not _ownership_matches(status, owner):
        raise _refused_backup(backup, "recovery backup changed before removal")
    return status


def _discard_in_parent(
    parent_fd: int,
    name: str,
    backup: pth.Path,
    owner: _BackupOwner,
) -> bool:
    """Discard *name* below *parent_fd* when its identity matches *owner*."""
    status = _verified_backup_status(parent_fd, name, backup, owner)
    if status is None:
        return True
    return _discard_verified_backup(parent_fd, name, backup, status)


def _ownership_matches(
    status: os.stat_result,
    owner: _BackupOwner,
) -> bool:
    """Report whether *status* still identifies the backup *owner* recorded."""
    if owner.signature is None:
        return False
    if _signature_of(status) == owner.signature:
        return True
    # A hard-link backup shares its inode with the destination, so a writer
    # mutating that inode in place changes size, time, and mode without
    # replacing the entry. When the destination still carries a second link to
    # the inode, the entry cannot be a foreign replacement that reused it.
    return (
        owner.linked and status.st_ino == owner.signature.inode and status.st_nlink > 1
    )


def discard_backup(
    backup: pth.Path,
    *,
    owner: _BackupOwner,
    output_fd: int,
    output_root: pth.Path,
) -> bool:
    """Remove one recovery backup, reporting whether it is gone.

    Parameters
    ----------
    backup : pathlib.Path
        Recorded backup path below *output_root*.
    owner : _BackupOwner
        Recorded backup identity and parent directory identity. When either is
        absent, the backup cannot be shown to be ours and is left in place.
    output_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root *backup* is relative to.

    Returns
    -------
    bool
        ``True`` when the backup matches its recorded identity and is gone,
        including when the entry or its parent is already absent.

    Raises
    ------
    _BackupRemovalRefusedError
        If verification or a local removal retry retained the entry. A clean
        rollback may retry this refusal during final cleanup.
    OSError
        If opening the recorded parent fails.
    ValueError
        If walking the recorded path rejects an unsafe component.
    """  # ruff: ignore[docstring-extraneous-exception] - adapter helpers raise these errors.
    relative = _backup_relative(backup, output_root)
    with open_existing_parent(
        output_fd,
        relative.parts[:-1],
        destination=backup,
    ) as parent_fd:
        if parent_fd is None:
            return True
        return _discard_in_parent(
            parent_fd,
            relative.parts[-1],
            backup,
            owner,
        )


def discard_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    owners: cabc.Mapping[pth.Path, _BackupOwner],
    output_fd: int,
    output_root: pth.Path,
) -> cabc.Iterator[tuple[pth.Path, pth.Path, Exception | None]]:
    """Remove backups, yielding each failure before attempting the next entry.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destination paths mapped to their recovery backups.
    owners : collections.abc.Mapping[pathlib.Path, _BackupOwner]
        Recorded backup signatures and parent identities.
    output_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Root the backup paths are relative to.

    Yields
    ------
    tuple[pathlib.Path, pathlib.Path, Exception or None]
        Destination, backup, and an error when removal failed. ``None`` marks
        a removed entry. The caller records each outcome before requesting the
        next removal. Refusals retain their causes and notes.
    """
    for destination, backup in backups.items():
        owner = owners.get(destination, _BackupOwner(None, None))
        try:
            removed = discard_backup(
                backup,
                owner=owner,
                output_fd=output_fd,
                output_root=output_root,
            )
        except (OSError, ValueError) as error:
            yield destination, backup, error
            continue
        if removed:
            yield destination, backup, None
        else:
            yield (
                destination,
                backup,
                _refused_backup(backup, "backup removal was refused"),
            )
