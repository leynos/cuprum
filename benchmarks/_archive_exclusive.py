"""Exclusive file creation and metadata transfer for publication temporaries.

Backups and restore temporaries are created exclusively with owner-only
permissions so another writer's entry is never truncated or captured. The
caller records ownership as soon as creation succeeds, and metadata read from an
already-open source is applied through the open descriptor rather than a path
lookup.
"""

from __future__ import annotations

import os
import stat
import typing as typ

_EXCLUSIVE_OPEN = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


def _discard_failed_exclusive(
    error: BaseException,
    descriptor: int,
    *,
    remove: cabc.Callable[[], None],
    path: pth.Path,
) -> None:
    """Close *descriptor* and remove a partial file after a failed setup."""
    try:
        os.close(descriptor)
    except OSError as close_error:
        error.add_note(f"descriptor {descriptor} could not be closed: {close_error}")
    try:
        remove()
    except FileNotFoundError:
        pass
    except OSError as unlink_error:
        error.add_note(f"cannot remove partially created {path}: {unlink_error}")


def _open_exclusive(
    path: pth.Path,
    *,
    on_created: cabc.Callable[[], None],
) -> typ.IO[bytes]:
    """Create *path* exclusively with owner-only permissions.

    Ownership of *path* is recorded through *on_created* immediately after
    exclusive creation succeeds and before the stream is constructed, so a
    failed removal can still be retried and named by the caller.

    Parameters
    ----------
    path : pathlib.Path
        File to create exclusively.
    on_created : collections.abc.Callable[[], None]
        Called once the file exists and before its stream is opened.

    Returns
    -------
    typing.IO[bytes]
        The binary sink for the newly created file.
    """
    descriptor = os.open(path, _EXCLUSIVE_OPEN, 0o600)
    on_created()
    try:
        return os.fdopen(descriptor, "wb")
    except BaseException as error:
        _discard_failed_exclusive(
            error,
            descriptor,
            remove=lambda: path.unlink(missing_ok=True),
            path=path,
        )
        raise


def _open_exclusive_at(
    parent_fd: int,
    name: str,
    *,
    on_created: cabc.Callable[[], None],
    backup: pth.Path,
) -> typ.IO[bytes]:
    """Create *name* below *parent_fd* exclusively with owner-only permissions."""
    descriptor = os.open(name, _EXCLUSIVE_OPEN, 0o600, dir_fd=parent_fd)
    on_created()
    try:
        return os.fdopen(descriptor, "wb")
    except BaseException as error:
        _discard_failed_exclusive(
            error,
            descriptor,
            remove=lambda: os.unlink(name, dir_fd=parent_fd),
            path=backup,
        )
        raise


def _apply_mode(path: pth.Path, descriptor: int, mode: int) -> None:
    """Apply *mode* to the open file, with a path fallback on Windows."""
    if os.name == "nt":
        path.chmod(mode)
    else:
        os.fchmod(descriptor, mode)


def apply_source_metadata(
    path: pth.Path,
    descriptor: int,
    source_stat: os.stat_result,
) -> None:
    """Apply *source_stat*'s mode and times to the open file at *path*."""
    _apply_mode(path, descriptor, stat.S_IMODE(source_stat.st_mode))
    times = (source_stat.st_atime_ns, source_stat.st_mtime_ns)
    if os.name == "nt":
        os.utime(path, ns=times)
    else:
        os.utime(descriptor, ns=times)
