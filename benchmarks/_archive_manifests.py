"""Recovery manifests for staged benchmark artefact publication.

The backup manifest maps each destination-local backup to its output-relative
destination. When rollback is incomplete, an unresolved manifest records the
published files that could not be removed and the destinations whose
ownership could not be inspected. Both manifests live in the staging
directory, which is retained for manual recovery.
"""

from __future__ import annotations

import json
import os
import pathlib as pth
import tempfile
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import _sync_directory
from benchmarks._archive_fs import (
    close_descriptor,
    open_readable_directory_child,
    remove_owned_entries,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Name of the staging directory that holds the recovery manifests. The staging
#: cleanup removes it by this name relative to the pinned staging descriptor.
MANIFEST_DIRECTORY_NAME = "backup"
_MANIFEST_NAME = "manifest.json"
_UNRESOLVED_NAME = "unresolved.json"


def _write_json(path: pth.Path, payload: cabc.Mapping[str, object]) -> None:
    """Write *payload* to *path* through a durable sibling temporary file."""
    temporary_path: pth.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as temporary:
            temporary_path = pth.Path(temporary.name)
            temporary.write(json.dumps(payload, indent=2, sort_keys=True))
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(path)
        _sync_directory(path.parent)
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def _sync_manifest_chain(staging_dir: pth.Path) -> None:
    """Sync the directories that make a manifest reachable."""
    _sync_directory(staging_dir)
    _sync_directory(staging_dir.parent)


def manifest_directory(staging_dir: pth.Path) -> pth.Path:
    """Return the directory that holds the recovery manifests."""
    return staging_dir / MANIFEST_DIRECTORY_NAME


def create_manifest_directory(staging_dir: pth.Path) -> pth.Path:
    """Create the recovery-manifest directory and sync its parent.

    Returns
    -------
    pathlib.Path
        The created manifest directory.

    Raises
    ------
    OSError
        If the directory cannot be created or made durable.
    """  # ruff: ignore[docstring-extraneous-exception] - the caller surfaces this error.
    directory = manifest_directory(staging_dir)
    directory.mkdir()
    _sync_directory(staging_dir)
    return directory


def _manifest_entries(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    output_root: pth.Path,
) -> dict[str, str]:
    """Render backups as output-relative destinations keyed by backup path."""
    return {
        str(backup): str(destination.relative_to(output_root))
        for destination, backup in backups.items()
    }


def write_backup_manifest(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
) -> None:
    """Record where each recovery backup lives beside its destination.

    The manifest directory must already exist, because creating it is part of
    preparing the staging tree rather than of writing the record. Recovery
    rewrites the same file with the backups that remain, so one writer serves
    both the initial record and the refresh.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destination paths mapped to their destination-local backups.
    staging_dir : pathlib.Path
        Staging directory holding the recovery manifests.
    output_root : pathlib.Path
        Resolved output directory; destinations are recorded relative to it.

    Raises
    ------
    OSError
        If the manifest cannot be written.
    """  # ruff: ignore[docstring-extraneous-exception] - the manifest write raises OSError.
    _write_json(
        manifest_directory(staging_dir) / _MANIFEST_NAME,
        _manifest_entries(backups, output_root=output_root),
    )
    _sync_manifest_chain(staging_dir)


def existing_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
) -> tuple[dict[pth.Path, pth.Path], tuple[pth.Path, ...]]:
    """Split backups into confirmed-present ones and uninspectable ones.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups.

    Returns
    -------
    tuple[dict[pathlib.Path, pathlib.Path], tuple[pathlib.Path, ...]]
        The backups confirmed present, and the destinations whose backups
        could not be inspected. A backup confirmed missing appears in neither
        list; an uninspectable one is never presented as present.
    """
    present: dict[pth.Path, pth.Path] = {}
    uninspectable: list[pth.Path] = []
    for destination, backup in backups.items():
        try:
            backup.stat()
        except FileNotFoundError:
            continue
        except OSError:
            uninspectable.append(destination)
        else:
            present[destination] = backup
    return present, tuple(uninspectable)


def _entry_names(descriptor: int) -> list[str]:
    """Return the basenames recorded in *descriptor*."""
    return list(os.listdir(descriptor))


def remove_manifest_directory(staging_fd: int, name: str) -> None:
    """Remove the recovery-manifest directory this extraction may have created.

    The manifests are ordinary entries beneath the private staging directory,
    so they are removed relative to the pinned staging descriptor once the
    payload files are gone. The staging entry itself is removed by identity,
    which is what proves ownership of the tree.
    """
    # The directory's name is fixed and this extraction created it. A missing
    # directory is not a failure: nothing was retained for recovery.
    try:
        descriptor = open_readable_directory_child(staging_fd, name)
    except FileNotFoundError:
        return
    try:
        remove_owned_entries(descriptor, _entry_names(descriptor))
        os.rmdir(name, dir_fd=staging_fd)
    finally:
        close_descriptor(descriptor)


def write_unresolved_manifest(
    staging_dir: pth.Path,
    *,
    removals: cabc.Iterable[pth.Path],
    unknown: cabc.Iterable[pth.Path],
    pending: cabc.Iterable[pth.Path],
) -> None:
    """Record published files rollback could not settle.

    Raises
    ------
    OSError
        If the manifest cannot be written.
    """  # ruff: ignore[docstring-extraneous-exception] - the manifest write raises OSError.
    manifest = {
        "removals": sorted(str(destination) for destination in removals),
        "unknown": sorted(str(destination) for destination in unknown),
        "pending": sorted(str(destination) for destination in pending),
    }
    _write_json(manifest_directory(staging_dir) / _UNRESOLVED_NAME, manifest)
    _sync_manifest_chain(staging_dir)
