"""Exclusive file creation and metadata transfer for publication temporaries.

Backups and restore temporaries are created exclusively with owner-only
permissions so another writer's entry is never truncated or captured. The
caller records ownership as soon as creation succeeds, and metadata read from an
already-open source is applied through the open descriptor rather than a path
lookup.
"""

from __future__ import annotations

import dataclasses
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
    failed removal can still be retried and named by the caller. The returned
    stream borrows its descriptor (``closefd=False``): the caller closes the
    descriptor it owns, and a construction failure closes and removes the new
    entry exactly once.

    Parameters
    ----------
    path : pathlib.Path
        File to create exclusively.
    on_created : collections.abc.Callable[[], None]
        Called once the file exists and before its stream is opened.

    Returns
    -------
    typing.IO[bytes]
        A binary sink that borrows the newly created descriptor. The caller
        must close the descriptor, for example through
        :func:`benchmarks._archive_fs.closing_descriptor`.
    """
    descriptor = os.open(path, _EXCLUSIVE_OPEN, 0o600)
    try:
        on_created()
        return os.fdopen(descriptor, "wb", closefd=False)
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
    """Create *name* below *parent_fd* exclusively with owner-only permissions.

    The returned stream borrows its descriptor, as in
    :func:`_open_exclusive`; the caller keeps ownership of the descriptor.

    Returns
    -------
    typing.IO[bytes]
        A binary stream whose descriptor the caller still owns and closes.
    """
    descriptor = os.open(name, _EXCLUSIVE_OPEN, 0o600, dir_fd=parent_fd)
    try:
        on_created()
        return os.fdopen(descriptor, "wb", closefd=False)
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


@dataclasses.dataclass(frozen=True, slots=True)
class _RecordedMetadata:
    """Mode and nanosecond timestamps transferred from a recorded source."""

    mode: int
    atime_ns: int
    mtime_ns: int

    @classmethod
    def from_source_stat(cls, source_stat: os.stat_result) -> _RecordedMetadata:
        """Build metadata from a source file's status."""
        return cls(
            mode=stat.S_IMODE(source_stat.st_mode),
            atime_ns=source_stat.st_atime_ns,
            mtime_ns=source_stat.st_mtime_ns,
        )


def apply_metadata(
    path: pth.Path,
    descriptor: int,
    metadata: _RecordedMetadata,
) -> None:
    """Apply recorded mode and timestamps to an open file."""
    _apply_mode(path, descriptor, metadata.mode)
    times = (metadata.atime_ns, metadata.mtime_ns)
    if os.name == "nt":
        os.utime(path, ns=times)
    else:
        os.utime(descriptor, ns=times)


def apply_source_metadata(
    path: pth.Path,
    descriptor: int,
    source_stat: os.stat_result,
) -> None:
    """Apply *source_stat*'s permission mode and timestamps to an open file.

    Parameters
    ----------
    path : pathlib.Path
        Path to the open file. It is used on Windows, where the metadata call
        takes a pathname rather than a descriptor.
    descriptor : int
        Borrowed descriptor for the open file being published or restored. It
        remains owned by the caller and is not closed here.
    source_stat : os.stat_result
        Status read from the already-open source file whose mode and
        modification and access times are transferred.

    Raises
    ------
    OSError
        If the mode or timestamps cannot be applied.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated metadata calls raise.
    apply_metadata(
        path,
        descriptor,
        _RecordedMetadata.from_source_stat(source_stat),
    )
