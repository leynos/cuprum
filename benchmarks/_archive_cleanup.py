"""Cleanup and durability helpers for benchmark artefact publication.

These helpers remove payload temporaries, destination-local backups, and the
directories that publication created when a run fails or completes. The
directory sync keeps a completed atomic rename durable.
"""

from __future__ import annotations

import logging
import os
import typing as typ
from contextlib import ExitStack, suppress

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


def remove_prepared_temps(prepared: cabc.Mapping[pth.Path, pth.Path]) -> None:
    """Remove payload temporaries that were not published.

    Every temporary is attempted even after one fails, and the failures are
    collected into a single `OSError` so a caller can report them without
    losing the ones that did succeed.

    Parameters
    ----------
    prepared : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their prepared payload temporaries.

    Raises
    ------
    OSError
        If any temporary could not be removed. The message names each
        remaining temporary.
    """
    failed: list[pth.Path] = []
    for temporary in prepared.values():
        with suppress(OSError):
            temporary.chmod(0o600)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            failed.append(temporary)
    if failed:
        names = ", ".join(str(path) for path in failed)
        msg = f"could not remove prepared temporaries: {names}"
        raise OSError(msg)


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


def discard_backups(backups: cabc.Mapping[pth.Path, pth.Path]) -> None:
    """Remove recovery backups, reporting any that remain.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups. A backup that cannot
        be removed is reported through the module logger.
    """
    for backup in backups.values():
        discard_backup(backup)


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
    directories: cabc.Iterable[pth.Path],
) -> set[pth.Path]:
    """Remove *directories*, deepest first, when they are empty.

    Parameters
    ----------
    directories : collections.abc.Iterable[pathlib.Path]
        Directories created by publication. Non-empty or unremovable
        directories are ignored.

    Returns
    -------
    set[pathlib.Path]
        The directories this call removed.
    """
    removed: set[pth.Path] = set()
    for directory in sorted(
        directories,
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            directory.rmdir()
        except OSError:
            continue
        removed.add(directory)
    return removed
