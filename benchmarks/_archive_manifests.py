"""Recovery manifests for staged benchmark artefact publication.

The backup manifest maps each destination-local backup to its output-relative
destination. When rollback is incomplete, an unresolved manifest records the
published files that could not be removed and the destinations whose
ownership could not be inspected.
"""

from __future__ import annotations

import json
import os
import pathlib as pth
import tempfile
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import _sync_directory

if typ.TYPE_CHECKING:
    import collections.abc as cabc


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


def write_backup_manifest(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
) -> None:
    """Record where each recovery backup lives beside its destination.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destination paths mapped to their destination-local backups.
    staging_dir : pathlib.Path
        Staging directory that receives ``backup/manifest.json``.
    output_root : pathlib.Path
        Resolved output directory; destinations are recorded relative to it.

    Raises
    ------
    OSError
        If the backup directory or manifest cannot be written.
    """  # ruff: ignore[docstring-extraneous-exception] - the manifest write raises OSError.
    backup_dir = staging_dir / "backup"
    backup_dir.mkdir()
    manifest = {
        str(backup): str(destination.relative_to(output_root))
        for destination, backup in backups.items()
    }
    _write_json(backup_dir / "manifest.json", manifest)
    _sync_manifest_chain(staging_dir)


def update_backup_manifest(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    staging_dir: pth.Path,
    output_root: pth.Path,
) -> None:
    """Rewrite the backup manifest to list only the backups that remain.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destination paths mapped to the backups that still exist.
    staging_dir : pathlib.Path
        Staging directory whose ``backup`` directory must already exist.
    output_root : pathlib.Path
        Resolved output directory; destinations are recorded relative to it.

    Raises
    ------
    OSError
        If the manifest cannot be written.
    """  # ruff: ignore[docstring-extraneous-exception] - writes raise OSError.
    manifest = {
        str(backup): str(destination.relative_to(output_root))
        for destination, backup in backups.items()
    }
    _write_json(staging_dir / "backup" / "manifest.json", manifest)
    _sync_manifest_chain(staging_dir)


def write_unresolved_manifest(
    staging_dir: pth.Path,
    *,
    removals: cabc.Iterable[pth.Path],
    unknown: cabc.Iterable[pth.Path],
    pending: cabc.Iterable[pth.Path],
) -> None:
    """Record published files rollback could not settle.

    Parameters
    ----------
    staging_dir : pathlib.Path
        Staging directory whose ``backup`` directory must already exist.
    removals : collections.abc.Iterable[pathlib.Path]
        Published files that could not be removed.
    unknown : collections.abc.Iterable[pathlib.Path]
        Destinations whose ownership could not be inspected.
    pending : collections.abc.Iterable[pathlib.Path]
        Published destinations that rollback had not resolved.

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
    _write_json(staging_dir / "backup" / "unresolved.json", manifest)
    _sync_manifest_chain(staging_dir)
