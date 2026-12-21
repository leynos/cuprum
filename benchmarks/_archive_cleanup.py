"""Verified removal of destination-local recovery backups.

The filesystem adapter checks each backup's recorded inode and parent before
removal. Individual refusals emit adapter diagnostics, while batch removal
returns failure details for the durability orchestrator to report.
"""

from __future__ import annotations

import logging
import os
import stat
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_state import _BackupOwner, _signature_of
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_logger = logging.getLogger(__name__)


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
            _logger.warning(
                "cannot remove recovery backup %s: %s",
                backup,
                first_error,
            )
            return False
        try:
            _clear_read_only_backup(parent_fd, name)
            _unlink_backup_entry(parent_fd, name)
        except FileNotFoundError:
            return True
        except OSError as exc:
            _logger.warning("cannot remove recovery backup %s: %s", backup, exc)
            return False
    return True


def _backup_relative(
    backup: pth.Path,
    output_root: pth.Path,
) -> pth.Path | None:
    """Return *backup* relative to *output_root*, reporting an escape."""
    try:
        return backup.relative_to(output_root)
    except ValueError:
        _logger.warning("recovery backup is outside the output root: %s", backup)
        return None


def _discard_in_parent(
    parent_fd: int,
    name: str,
    backup: pth.Path,
    owner: _BackupOwner,
) -> bool:
    """Discard *name* below *parent_fd* when its identity matches *owner*."""
    if owner.signature is None:
        _logger.warning("cannot verify recovery backup %s before removal", backup)
        return False
    if owner.parent is None or identity(parent_fd) != owner.parent:
        _logger.warning(
            "backup directory could not be verified for removal: %s",
            backup,
        )
        return False
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError as exc:
        _logger.warning("cannot inspect recovery backup %s: %s", backup, exc)
        return False
    if not stat.S_ISREG(status.st_mode) or not _ownership_matches(status, owner):
        _logger.warning("recovery backup changed before removal: %s", backup)
        return False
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
        including when the entry or its parent is already absent. ``False``
        when the entry could not be verified or removed; it is left untouched
        for later handling.
    """
    relative = _backup_relative(backup, output_root)
    if relative is None:
        return False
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
) -> dict[pth.Path, tuple[pth.Path, Exception | None]]:
    """Remove recovery backups, returning those that remain.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups. A backup that cannot
        be verified or removed is retained in the returned mapping, with any
        ordinary exception, for the caller to report.
    owners : collections.abc.Mapping[pathlib.Path, _BackupOwner]
        Recorded identities and parent directories, keyed by destination.
    output_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root the backups are relative to.

    Returns
    -------
    dict[pathlib.Path, tuple[pathlib.Path, Exception or None]]
        Destinations mapped to retained backups and any inspection or removal
        exception. The caller owns batch logging and recovery policy.
    """
    failed: dict[pth.Path, tuple[pth.Path, Exception | None]] = {}
    for destination, backup in backups.items():
        owner = owners.get(destination, _BackupOwner(None, None))
        try:
            removed = discard_backup(
                backup,
                owner=owner,
                output_fd=output_fd,
                output_root=output_root,
            )
        except (OSError, ValueError) as exc:
            failed[destination] = (backup, exc)
            continue
        if not removed:
            failed[destination] = (backup, None)
    return failed
