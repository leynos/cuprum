"""Recovery-manifest directory lifecycle for artefact publication.

The manifest directory lives inside the private staging tree and is created
by publication before the backup manifest is written. Its identity is
recorded at creation so cleanup removes the known manifest names only while
the directory still belongs to this extraction.
"""

from __future__ import annotations

import errno
import os
import typing as typ

from benchmarks._archive_fs import (
    close_descriptor,
    closing_descriptor,
    identity,
    mkdir_entry,
    open_readable_directory_child,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: Name of the staging directory that holds the recovery manifests. The staging
#: cleanup removes it by this name relative to the pinned staging descriptor.
MANIFEST_DIRECTORY_NAME = "backup"
_MANIFEST_NAME = "manifest.json"
_UNRESOLVED_NAME = "unresolved.json"


def _sync_manifest_descriptor(descriptor: int) -> None:
    """Sync a directory descriptor where the platform supports it."""
    if os.name == "nt":
        return
    os.fsync(descriptor)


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


def _close_after_setup_failure(error: BaseException, descriptor: int) -> None:
    """Close *descriptor*, noting a close failure instead of replacing *error*."""
    try:
        close_descriptor(descriptor)
    except BaseException as close_error:  # ruff: ignore[blind-except] - preserve primary
        error.add_note(f"descriptor {descriptor} could not be closed: {close_error}")


def create_manifest_directory(
    staging_fd: int,
    *,
    on_created: cabc.Callable[[tuple[int, int]], None] | None = None,
) -> int:
    """Create and open the recovery-manifest directory below *staging_fd*.

    Parameters
    ----------
    staging_fd : int
        Borrowed, readable descriptor for the pinned staging directory. It is
        not closed.
    on_created : collections.abc.Callable[[tuple[int, int]], None] or None
        Called with the opened directory's identity after *mkdir* and open
        succeed, before the staging sync that can still fail, so the caller
        owns the created entry for later cleanup.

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
        observed = identity(manifest_fd)
        if on_created is not None:
            on_created(observed)
        _sync_manifest_descriptor(staging_fd)
    except BaseException as error:
        _close_after_setup_failure(error, manifest_fd)
        raise
    return manifest_fd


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
    with closing_descriptor(manifest_fd):
        try:
            os.stat(_MANIFEST_NAME, dir_fd=manifest_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
    return True


def remove_manifest_directory(
    staging_fd: int,
    *,
    expected: tuple[int, int] | None,
) -> None:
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
    expected : tuple[int, int] or None
        Device and inode identity recorded when this extraction created the
        manifest directory. If it is absent or differs from the opened
        directory, the contents and directory are left in place and an error
        is raised.

    Raises
    ------
    OSError
        If the directory ownership cannot be verified, an owned manifest
        cannot be removed, or the directory still contains an entry this
        extraction did not create.
    """
    try:
        manifest_fd = open_manifest_directory(staging_fd)
    except FileNotFoundError:
        return
    with closing_descriptor(manifest_fd):
        if expected is None:
            msg = (
                "manifest directory ownership was never established: "
                f"{MANIFEST_DIRECTORY_NAME}"
            )
            raise OSError(errno.ESTALE, msg, MANIFEST_DIRECTORY_NAME)
        if identity(manifest_fd) != expected:
            msg = (
                f"manifest directory changed before cleanup: {MANIFEST_DIRECTORY_NAME}"
            )
            raise OSError(errno.ESTALE, msg, MANIFEST_DIRECTORY_NAME)
        for name in (_MANIFEST_NAME, _UNRESOLVED_NAME):
            try:
                os.unlink(name, dir_fd=manifest_fd)
            except FileNotFoundError:
                continue
        os.rmdir(MANIFEST_DIRECTORY_NAME, dir_fd=staging_fd)
