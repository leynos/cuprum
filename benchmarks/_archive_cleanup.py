"""Cleanup helpers for benchmark artefact publication.

These helpers remove payload temporaries, destination-local backups, and the
directories that publication created when a run fails or completes. Backups
are removed only after their recorded inode identity and parent directory are
verified through the pinned output root.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_state import _BackupOwner, _signature_of
from benchmarks._archive_sync import _sync_directories
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_logger = logging.getLogger(__name__)


def create_output_root(output_dir: pth.Path) -> pth.Path:
    """Create *output_dir*, syncing the parents of every new directory.

    Parameters
    ----------
    output_dir : pathlib.Path
        Directory to create, including any missing ancestors.

    Returns
    -------
    pathlib.Path
        The resolved output directory.

    Raises
    ------
    OSError
        If a directory cannot be created or synced after creation.
    """  # ruff: ignore[docstring-extraneous-exception] - creation and sync propagate.
    missing = {
        path.parent for path in (output_dir, *output_dir.parents) if not path.exists()
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    output_root = output_dir.resolve()
    missing.add(output_root)
    _sync_directories(missing)
    return output_root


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
) -> dict[pth.Path, pth.Path]:
    """Remove recovery backups, returning those that remain.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups. A backup that cannot
        be verified or removed is reported through the module logger and kept
        in the returned mapping so its destination is not lost when a manifest
        is removed.
    owners : collections.abc.Mapping[pathlib.Path, _BackupOwner]
        Recorded identities and parent directories, keyed by destination.
    output_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root the backups are relative to.

    Returns
    -------
    dict[pathlib.Path, pathlib.Path]
        Destinations whose backup could not be removed, mapped to the backup.
    """
    failed: dict[pth.Path, pth.Path] = {}
    for destination, backup in backups.items():
        owner = owners.get(destination, _BackupOwner(None, None))
        if not discard_backup(
            backup,
            owner=owner,
            output_fd=output_fd,
            output_root=output_root,
        ):
            failed[destination] = backup
            _logger.warning(
                "cannot remove recovery backup %s for destination %s",
                backup,
                destination,
            )
    return failed


def missing_directories(
    directory: pth.Path,
    *,
    output_root: pth.Path,
) -> set[pth.Path]:
    """Return the ancestors of *directory* that do not exist yet.

    Parameters
    ----------
    directory : pathlib.Path
        Deepest directory whose ancestors are checked.
    output_root : pathlib.Path
        Resolved root that bounds the ancestor search.

    Returns
    -------
    set[pathlib.Path]
        Missing ancestor directories.
    """
    missing: set[pth.Path] = set()
    current = directory
    while current != output_root and not current.exists():
        missing.add(current)
        current = current.parent
    return missing


def remove_created_directories(
    directories: cabc.Mapping[pth.Path, tuple[int, int]],
    *,
    root_fd: int,
    output_root: pth.Path,
) -> set[pth.Path]:
    """Remove *directories*, deepest first, when they are empty and unchanged.

    Parameters
    ----------
    directories : collections.abc.Mapping[pathlib.Path, tuple[int, int]]
        Directories created by publication, mapped to the device/inode identity
        recorded at creation. A directory whose current identity differs, is
        already absent, or is non-empty is left in place. Unexpected removal
        failures are reported after every directory has been attempted.
    root_fd : int
        Borrowed descriptor for the pinned output root.
    output_root : pathlib.Path
        Resolved output root *directories* are relative to.

    Returns
    -------
    set[pathlib.Path]
        The directories this call removed.

    Raises
    ------
    OSError
        If removing an owned empty directory failed for a reason other than
        absence, a changed identity, or a non-empty directory.
    """  # ruff: ignore[docstring-extraneous-exception] - failures are collected.
    removed: set[pth.Path] = set()
    unexpected: list[tuple[pth.Path, OSError]] = []
    for directory, expected in sorted(
        directories.items(),
        key=lambda item: len(item[0].parts),
        reverse=True,
    ):
        try:
            did_remove = _remove_created_directory(
                directory,
                expected,
                root_fd=root_fd,
                output_root=output_root,
            )
        except OSError as exc:
            unexpected.append((directory, exc))
            continue
        if did_remove:
            removed.add(directory)
    _raise_removal_errors(unexpected)
    return removed


def _raise_removal_errors(unexpected: list[tuple[pth.Path, OSError]]) -> None:
    """Raise the first removal error with every other attached as a note."""
    if not unexpected:
        return
    _, first_error = unexpected[0]
    for other_directory, other_error in unexpected[1:]:
        first_error.add_note(
            f"also cannot remove created directory {other_directory}: {other_error}"
        )
    raise first_error


def _rmdir_owned_entry(
    parent_fd: int,
    name: str,
    expected: tuple[int, int],
) -> bool:
    """Remove *name* below *parent_fd* when it is the unchanged empty entry."""
    try:
        status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if (status.st_dev, status.st_ino) != expected:
        return False
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
            return False
        raise
    return True


def _remove_created_directory(
    directory: pth.Path,
    expected: tuple[int, int],
    *,
    root_fd: int,
    output_root: pth.Path,
) -> bool:
    """Remove one created directory, returning whether it was removed."""
    try:
        relative = directory.relative_to(output_root)
    except ValueError as exc:
        msg = f"created directory is outside the output root: {directory}"
        raise OSError(errno.EINVAL, msg, str(directory)) from exc
    with open_existing_parent(
        root_fd,
        relative.parts[:-1],
        destination=directory,
    ) as parent_fd:
        if parent_fd is None:
            return False
        return _rmdir_owned_entry(parent_fd, directory.name, expected)
