"""Cleanup and durability helpers for benchmark artefact publication.

These helpers remove payload temporaries, destination-local backups, and the
directories that publication created when a run fails or completes. The
directory sync keeps a completed atomic rename durable.
"""

from __future__ import annotations

import logging
import os
import typing as typ
from contextlib import ExitStack

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_logger = logging.getLogger(__name__)


def _sync_directory(directory: pth.Path) -> None:
    """Sync *directory* so a completed rename is durable where supported.

    Windows has no directory fsync and is skipped. On macOS, ``fsync`` does
    not flush the drive cache; the guarantee is the strongest the platform's
    file API offers, not an absolute power-loss guarantee.
    """
    if os.name == "nt":
        return
    with ExitStack() as stack:
        descriptor = os.open(directory, os.O_RDONLY)
        stack.callback(os.close, descriptor)
        os.fsync(descriptor)


def create_output_root(output_dir: pth.Path) -> pth.Path:
    """Create *output_dir*, syncing the parents of every new directory."""
    missing = {
        path.parent for path in (output_dir, *output_dir.parents) if not path.exists()
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    output_root = output_dir.resolve()
    missing.add(output_root)
    _sync_directories(missing)
    return output_root


def _sync_directories(directories: cabc.Iterable[pth.Path]) -> None:
    """Sync each existing directory, deepest first."""
    for directory in sorted(
        set(directories),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        if directory.is_dir():
            _sync_directory(directory)


def _remove_backup(backup: pth.Path) -> bool:
    """Remove *backup*, clearing a read-only copy but never a hard link."""
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        try:
            if backup.stat().st_nlink > 1:
                return False
            backup.chmod(0o600)
            backup.unlink(missing_ok=True)
        except OSError:
            return False
    return True


def discard_backup(backup: pth.Path) -> bool:
    """Remove one recovery backup, reporting whether it is gone."""
    if _remove_backup(backup):
        return True
    _logger.warning("cannot remove recovery backup %s", backup)
    return False


def discard_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
) -> dict[pth.Path, pth.Path]:
    """Remove recovery backups, returning those that remain.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups. A backup that cannot
        be removed is reported through the module logger and kept in the
        returned mapping so its destination is not lost when a manifest is
        removed.

    Returns
    -------
    dict[pathlib.Path, pathlib.Path]
        Destinations whose backup could not be removed, mapped to the backup.
    """
    failed: dict[pth.Path, pth.Path] = {}
    for destination, backup in backups.items():
        if not discard_backup(backup):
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
) -> set[pth.Path]:
    """Remove *directories*, deepest first, when they are empty and unchanged.

    Parameters
    ----------
    directories : collections.abc.Mapping[pathlib.Path, tuple[int, int]]
        Directories created by publication, mapped to the device/inode identity
        recorded at creation. A directory whose current identity differs is
        left in place; non-empty or unremovable directories are ignored.

    Returns
    -------
    set[pathlib.Path]
        The directories this call removed.
    """
    removed: set[pth.Path] = set()
    for directory, expected in sorted(
        directories.items(),
        key=lambda item: len(item[0].parts),
        reverse=True,
    ):
        parent_fd: int | None = None
        try:
            parent_fd = os.open(
                directory.parent,
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            status = os.stat(
                directory.name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
            if (status.st_dev, status.st_ino) != expected:
                continue
            os.rmdir(directory.name, dir_fd=parent_fd)
        except OSError:
            continue
        else:
            removed.add(directory)
        finally:
            if parent_fd is not None:
                os.close(parent_fd)
    return removed
