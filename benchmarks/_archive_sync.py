"""Directory durability syncs for benchmark artefact publication.

These helpers make completed renames and directory metadata durable where the
platform supports it. Operations that already hold a directory descriptor sync
through a readable child opened relative to it; operations that must reopen a
directory verify its recorded identity before accepting the sync.
"""

from __future__ import annotations

import errno
import os
import typing as typ

from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

_SYNC_OPEN_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)


def _sync_directory_descriptor(descriptor: int, *, directory: pth.Path) -> None:
    """Sync a directory through a readable descriptor relative to *descriptor*.

    Parameters
    ----------
    descriptor : int
        Borrowed directory descriptor, possibly opened with ``O_PATH``. The
        readable child is opened relative to it, so no pathname lookup can
        redirect the sync to a replacement directory.
    directory : pathlib.Path
        Directory named in the identity-mismatch diagnostic.

    Raises
    ------
    OSError
        If the readable descriptor cannot be opened, the directory identity
        changed, or the sync fails.
    """
    if os.name == "nt":
        return
    readable = os.open(".", _SYNC_OPEN_FLAGS, dir_fd=descriptor)
    with closing_descriptor(readable):
        if identity(readable) != identity(descriptor):
            msg = f"directory changed before it could be synced: {directory}"
            raise OSError(errno.ESTALE, msg, str(directory))
        os.fsync(readable)


def _sync_directory(directory: pth.Path) -> None:
    """Sync *directory* so a completed rename is durable where supported.

    Windows has no directory fsync and is skipped. On macOS, ``fsync`` does
    not flush the drive cache; the guarantee is the strongest the platform's
    file API offers, not an absolute power-loss guarantee.
    """
    if os.name == "nt":
        return
    descriptor = os.open(directory, _SYNC_OPEN_FLAGS)
    with closing_descriptor(descriptor):
        os.fsync(descriptor)


def _sync_directories(directories: cabc.Iterable[pth.Path]) -> None:
    """Sync each directory, deepest first.

    Callers omit parents removed by the same pass before calling.
    """
    for directory in sorted(
        set(directories),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        _sync_directory(directory)


def _sync_verified_directory(
    root_fd: int,
    parts: cabc.Sequence[str],
    *,
    expected: tuple[int, int],
    directory: pth.Path,
) -> None:
    """Sync *directory* below *root_fd* after confirming its identity.

    Raises
    ------
    OSError
        If the directory disappeared, changed identity, or cannot be synced.
    """
    if os.name == "nt":
        return
    with open_existing_parent(
        root_fd,
        parts,
        destination=directory,
    ) as parent_fd:
        if parent_fd is None:
            msg = f"directory disappeared before it could be synced: {directory}"
            raise OSError(errno.ENOENT, msg, str(directory))
        if identity(parent_fd) != expected:
            msg = f"directory changed before it could be synced: {directory}"
            raise OSError(errno.ESTALE, msg, str(directory))
        _sync_directory_descriptor(parent_fd, directory=directory)


def _sync_verified_directories(
    root_fd: int,
    root: pth.Path,
    directories: cabc.Mapping[pth.Path, tuple[int, int]],
) -> None:
    """Sync each directory below *root*, deepest first, verifying identity.

    Ordinary failures are collected so one inaccessible parent does not prevent
    other changed directories from being synced. Interruptions propagate.

    Raises
    ------
    ExceptionGroup
        If any directory sync failed, after all parents were attempted.
    """
    failures: list[OSError | ValueError] = []
    for directory, expected in sorted(
        directories.items(),
        key=lambda item: len(item[0].parts),
        reverse=True,
    ):
        relative = directory.relative_to(root)
        try:
            _sync_verified_directory(
                root_fd,
                relative.parts,
                expected=expected,
                directory=directory,
            )
        except (OSError, ValueError) as exc:
            failures.append(exc)
    if failures:
        message = "directory sync failures"
        raise ExceptionGroup(message, failures)
