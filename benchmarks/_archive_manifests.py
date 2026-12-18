"""Recovery manifests for staged benchmark artefact publication.

The backup manifest maps each destination-local backup to its output-relative
destination. When rollback is incomplete, an unresolved manifest records the
published files that could not be removed and the destinations whose
ownership could not be inspected. Both manifests live in the staging
directory, which is retained for manual recovery.

Every manifest operation is anchored to the pinned staging descriptor: the
manifest directory is opened without following links, and temporary files,
renames, and syncs all use that directory descriptor.
"""

from __future__ import annotations

import dataclasses as dc
import json
import os
import secrets
import stat
import typing as typ
from contextlib import suppress

from benchmarks._archive_cleanup import _sync_directory
from benchmarks._archive_fs import (
    close_descriptor,
    mkdir_entry,
    open_readable_directory_child,
)
from benchmarks._archive_state import _signature_of

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature

#: Name of the staging directory that holds the recovery manifests. The staging
#: cleanup removes it by this name relative to the pinned staging descriptor.
MANIFEST_DIRECTORY_NAME = "backup"
_MANIFEST_NAME = "manifest.json"
_UNRESOLVED_NAME = "unresolved.json"


@dc.dataclass(frozen=True, slots=True)
class UnresolvedDestinations:
    """Destination sets recorded in the unresolved recovery manifest.

    Attributes
    ----------
    removals : tuple[pathlib.Path, ...]
        Destinations whose removal from the output tree failed.
    unknown : tuple[pathlib.Path, ...]
        Destinations whose ownership could not be inspected.
    pending : tuple[pathlib.Path, ...]
        Published destinations the rollback did not settle.
    """

    removals: tuple[pth.Path, ...] = ()
    unknown: tuple[pth.Path, ...] = ()
    pending: tuple[pth.Path, ...] = ()


def _sync_manifest_descriptor(descriptor: int) -> None:
    """Sync a directory descriptor where the platform supports it."""
    if os.name == "nt":
        return
    os.fsync(descriptor)


def _write_json(
    manifest_fd: int,
    name: str,
    payload: cabc.Mapping[str, object],
) -> None:
    """Write *payload* to *name* below *manifest_fd* through a durable sibling."""
    temporary_name: str | None = None
    descriptor = -1
    try:
        temporary_name = f".{name}.{secrets.token_hex(8)}"
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=manifest_fd,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
            descriptor = -1
            temporary.write(json.dumps(payload, indent=2, sort_keys=True))
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(
            temporary_name,
            name,
            src_dir_fd=manifest_fd,
            dst_dir_fd=manifest_fd,
        )
        # The temporary name is vacant once the rename returns, so cleanup
        # must never touch an entry another writer places there afterwards.
        temporary_name = None
        _sync_manifest_descriptor(manifest_fd)
    finally:
        if descriptor >= 0:
            with suppress(OSError):
                os.close(descriptor)
        if temporary_name is not None:
            with suppress(OSError):
                os.unlink(temporary_name, dir_fd=manifest_fd)


def _sync_manifest_chain(
    manifest_fd: int,
    staging_fd: int,
    output_root: pth.Path,
) -> None:
    """Sync the directory descriptors that make a manifest reachable."""
    _sync_manifest_descriptor(manifest_fd)
    _sync_manifest_descriptor(staging_fd)
    _sync_directory(output_root)


def open_manifest_directory(staging_fd: int) -> int:
    """Open the existing recovery-manifest directory below *staging_fd*.

    Parameters
    ----------
    staging_fd : int
        Borrowed descriptor for the pinned staging directory.

    Returns
    -------
    int
        A readable descriptor for the manifest directory that the caller owns
        and must close.

    Raises
    ------
    FileNotFoundError
        If the manifest directory does not exist.
    OSError
        If it cannot be opened without following a link.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated open raises OSError.
    return open_readable_directory_child(staging_fd, MANIFEST_DIRECTORY_NAME)


def create_manifest_directory(staging_fd: int) -> int:
    """Create and open the recovery-manifest directory below *staging_fd*.

    Parameters
    ----------
    staging_fd : int
        Borrowed, readable descriptor for the pinned staging directory. It is
        not closed.

    Returns
    -------
    int
        A readable descriptor for the created manifest directory that the
        caller owns and must close.

    Raises
    ------
    FileExistsError
        If the manifest directory already exists.
    OSError
        If the directory cannot be created, opened, or made durable.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated helpers raise OSError.
    mkdir_entry(staging_fd, MANIFEST_DIRECTORY_NAME)
    manifest_fd = open_readable_directory_child(
        staging_fd,
        MANIFEST_DIRECTORY_NAME,
    )
    try:
        _sync_manifest_descriptor(staging_fd)
    except BaseException:
        close_descriptor(manifest_fd)
        raise
    return manifest_fd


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
    manifest_fd: int,
    staging_fd: int,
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
    manifest_fd : int
        Borrowed descriptor for the recovery-manifest directory.
    staging_fd : int
        Borrowed, readable descriptor for the staging directory.
    output_root : pathlib.Path
        Resolved output directory; destinations are recorded relative to it.

    Raises
    ------
    OSError
        If the manifest cannot be written or synced.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated write raises OSError.
    _write_json(
        manifest_fd,
        _MANIFEST_NAME,
        _manifest_entries(backups, output_root=output_root),
    )
    _sync_manifest_chain(manifest_fd, staging_fd, output_root)


def existing_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    signatures: cabc.Mapping[pth.Path, _FileSignature] | None = None,
) -> tuple[dict[pth.Path, pth.Path], tuple[pth.Path, ...]]:
    """Split backups into confirmed-present ones and uninspectable ones.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups.
    signatures : collections.abc.Mapping[pathlib.Path, _FileSignature] or None
        Recorded identity for each backup. When supplied, a backup that is no
        longer a regular file with that identity is uninspectable.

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
            file_stat = backup.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            uninspectable.append(destination)
            continue
        if not stat.S_ISREG(file_stat.st_mode):
            uninspectable.append(destination)
            continue
        if signatures is not None and signatures.get(destination) != _signature_of(
            file_stat
        ):
            uninspectable.append(destination)
            continue
        present[destination] = backup
    return present, tuple(uninspectable)


def backup_manifest_exists(staging_fd: int) -> bool:
    """Report whether a backup manifest is present below *staging_fd*.

    Parameters
    ----------
    staging_fd : int
        Borrowed descriptor for the pinned staging directory.

    Returns
    -------
    bool
        Whether the backup manifest entry exists. A missing manifest directory
        is reported as ``False``; any other inspection failure propagates.

    Raises
    ------
    OSError
        If the manifest directory or entry cannot be inspected.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated probe raises OSError.
    try:
        manifest_fd = open_manifest_directory(staging_fd)
    except FileNotFoundError:
        return False
    try:
        try:
            os.stat(_MANIFEST_NAME, dir_fd=manifest_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
    finally:
        close_descriptor(manifest_fd)
    return True


def remove_manifest_directory(staging_fd: int) -> None:
    """Remove the recovery manifests and their directory when they are ours.

    The manifests are removed relative to the pinned staging descriptor once
    the payload files are gone. Only the manifest names this extraction
    writes are removed; an unrecognized entry is left in place, so the final
    directory removal fails and the caller reports that cleanup did not
    finish.

    Parameters
    ----------
    staging_fd : int
        Borrowed descriptor for the pinned staging directory.

    Raises
    ------
    OSError
        If an owned manifest cannot be removed, or the manifest directory
        still contains an entry this extraction did not create.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated unlink/rmdir raise OSError.
    # The directory's name is fixed and this extraction created it. A missing
    # directory is not a failure: nothing was retained for recovery.
    try:
        manifest_fd = open_manifest_directory(staging_fd)
    except FileNotFoundError:
        return
    try:
        for name in (_MANIFEST_NAME, _UNRESOLVED_NAME):
            try:
                os.unlink(name, dir_fd=manifest_fd)
            except FileNotFoundError:
                continue
        os.rmdir(MANIFEST_DIRECTORY_NAME, dir_fd=staging_fd)
    finally:
        close_descriptor(manifest_fd)


def write_unresolved_manifest(
    *,
    manifest_fd: int,
    staging_fd: int,
    output_root: pth.Path,
    outputs: UnresolvedDestinations,
) -> None:
    """Record published files rollback could not settle.

    Parameters
    ----------
    manifest_fd : int
        Borrowed descriptor for the recovery-manifest directory.
    staging_fd : int
        Borrowed, readable descriptor for the staging directory.
    output_root : pathlib.Path
        Resolved output directory the destinations belong to.
    outputs : UnresolvedDestinations
        The removal, unknown-ownership, and pending destination sets.

    Raises
    ------
    OSError
        If the manifest cannot be written or synced.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated write raises OSError.
    manifest = {
        "removals": sorted(str(destination) for destination in outputs.removals),
        "unknown": sorted(str(destination) for destination in outputs.unknown),
        "pending": sorted(str(destination) for destination in outputs.pending),
    }
    _write_json(manifest_fd, _UNRESOLVED_NAME, manifest)
    _sync_manifest_chain(manifest_fd, staging_fd, output_root)
