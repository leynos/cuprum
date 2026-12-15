"""Narrow descriptor-relative filesystem boundary for artefact extraction.

Every operation here is relative to an already verified directory descriptor
and refuses to follow a symbolic link. This module is the single owner of the
raw ``dir_fd`` calls that :mod:`pathlib` cannot anchor: the open flags, the
anchor and entry walks, creation, rename, identity, and cleanup all live here,
so a change to containment policy has exactly one place to change. Callers
keep ``Path`` for their public interface and diagnostics.

Platforms without ``dir_fd``, ``O_DIRECTORY``, or ``O_NOFOLLOW`` support cannot
meet the publication contract, so :func:`require_operations` rejects them
before any output directory is created.
"""

from __future__ import annotations

import errno
import os
import stat
import typing as typ
from contextlib import contextmanager, suppress

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

# The flags are resolved lazily so importing this module stays safe on a
# platform without them; :func:`require_operations` then refuses extraction.
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# A walk only needs `fstat` and `dir_fd`-relative opens, both of which `O_PATH`
# supports without read permission, so an ancestor that grants search but not
# read still opens. The lock is different: `flock` needs a readable descriptor,
# so `_LOCK_OPEN` stays `O_RDONLY`. Platforms without `O_PATH` fall back to it.
_DIRECTORY_ACCESS = getattr(os, "O_PATH", os.O_RDONLY)
_DIRECTORY_OPEN = _DIRECTORY_ACCESS | _O_DIRECTORY | _O_NOFOLLOW
_LOCK_OPEN = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
_FILE_OPEN = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW

#: Flags for opening a directory descriptor without following a symlink.
DIRECTORY_OPEN_FLAGS = _DIRECTORY_OPEN
_NOT_A_DIRECTORY_ERRORS = frozenset({errno.ELOOP, errno.ENOTDIR})
_REQUIRED_DIR_FD = (os.open, os.mkdir, os.rename, os.stat, os.unlink, os.rmdir)
_REQUIRED_FD = (os.listdir,)

#: Diagnostic used when a destination component is not a real directory.
ESCAPE_MESSAGE = "extraction destination escapes output directory: {destination}"


def operations_available() -> bool:
    """Return whether every anchored directory operation is available."""
    return (
        hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and all(operation in os.supports_dir_fd for operation in _REQUIRED_DIR_FD)
        and all(operation in os.supports_fd for operation in _REQUIRED_FD)
    )


def require_operations() -> None:
    """Reject extraction where anchored directory operations are unavailable.

    Raises
    ------
    RuntimeError
        If ``dir_fd``, ``O_DIRECTORY``, or ``O_NOFOLLOW`` support is missing.
        The extractor fails before creating an output or staging directory.
    """
    if operations_available():
        return
    msg = (
        "benchmark artefact publication requires dir_fd directory operations, "
        "O_DIRECTORY, and O_NOFOLLOW; this platform cannot contain publication"
    )
    raise RuntimeError(msg)


def open_file_descriptor(descriptor: int, *, mode: str) -> typ.IO[bytes]:
    """Borrow a descriptor as a binary stream, leaving closing to the caller.

    Parameters
    ----------
    descriptor : int
        Descriptor the caller owns. The stream does not close it, so a failure
        during buffered construction cannot close it behind the caller's own
        cleanup.
    mode : str
        Binary stream mode, such as ``"wb"``.

    Returns
    -------
    typing.IO[bytes]
        A stream over *descriptor*, closed without closing the descriptor.
    """
    return os.fdopen(descriptor, mode, closefd=False)


@contextmanager
def closing_descriptor(descriptor: int) -> cabc.Iterator[int]:
    """Close *descriptor* when the context exits, however it exits."""
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def close_descriptor(descriptor: int) -> None:
    """Close one descriptor held by the extraction.

    Parameters
    ----------
    descriptor : int
        Descriptor the caller owns. Calling this for a borrowed descriptor
        closes it for its owner too.
    """
    os.close(descriptor)


def identity(descriptor: int) -> tuple[int, int]:
    """Return the device and inode identity of an open descriptor.

    Parameters
    ----------
    descriptor : int
        Borrowed descriptor. It is not closed.

    Returns
    -------
    tuple[int, int]
        Device and inode number reported by ``fstat``.
    """
    status = os.fstat(descriptor)
    return status.st_dev, status.st_ino


_PATH_CHANGED = "output directory path changed during extraction: {path}"
_NOT_SYMLINK_FREE = "output directory path is not symlink-free: {path}"


def _escape_error(destination: pth.Path) -> ValueError:
    """Build the rejection for a destination that left the output root."""
    return ValueError(ESCAPE_MESSAGE.format(destination=destination))


def open_lock_path(path: pth.Path) -> int:
    """Open a directory for `flock`, which needs a readable descriptor."""
    return os.open(path, _LOCK_OPEN)


def open_directory_path(path: pth.Path) -> int:
    """Open an absolute directory path without following a final symlink.

    Parameters
    ----------
    path : pathlib.Path
        Absolute directory to open. A relative path would resolve against the
        process working directory instead of the caller's intent.

    Returns
    -------
    int
        A new descriptor the caller owns and must close.
    """
    return os.open(path, _DIRECTORY_OPEN)


def open_directory_child(parent_fd: int, name: str) -> int:
    """Open one child directory without following a symlink.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the directory that contains *name*. It is not
        closed and stays usable.
    name : str
        Single component resolved relative to *parent_fd*. An absolute name
        would bypass that descriptor.

    Returns
    -------
    int
        A new descriptor the caller owns and must close.
    """
    return os.open(name, _DIRECTORY_OPEN, dir_fd=parent_fd)


def mkdir_entry(parent_fd: int, name: str, *, mode: int = 0o777) -> None:
    """Create one directory entry exclusively.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the directory that receives *name*. An
        absolute *name* would bypass it.
    name : str
        Single component to create.
    mode : int
        Permission bits for the new directory.
    """
    os.mkdir(name, mode, dir_fd=parent_fd)


def create_directory_entry(
    parent_fd: int,
    name: str,
    *,
    mode: int = 0o777,
) -> None:
    """Create a directory entry only if it is missing.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the directory that receives *name*. It is not
        closed.
    name : str
        Single component to create. An existing entry is left untouched.
    mode : int
        Permission bits for a created directory.
    """
    with suppress(FileExistsError):
        os.mkdir(name, mode, dir_fd=parent_fd)


def rename_entry(
    source_name: str,
    destination_name: str,
    *,
    source_fd: int,
    destination_fd: int,
) -> None:
    """Rename a staged entry onto its destination through pinned descriptors.

    Parameters
    ----------
    source_name : str
        Single component resolved relative to *source_fd*.
    destination_name : str
        Single component resolved relative to *destination_fd*.
    source_fd : int
        Borrowed descriptor for the directory holding the staged entry.
    destination_fd : int
        Borrowed descriptor for the directory receiving the rename. Both
        descriptors stay open and owned by the caller.
    """
    os.rename(
        source_name,
        destination_name,
        src_dir_fd=source_fd,
        dst_dir_fd=destination_fd,
    )


def open_anchor(path: pth.Path) -> int:
    """Open the filesystem anchor of an absolute *path*.

    Returns
    -------
    int
        A new descriptor for the anchor (``/``) that the caller must close.
    """
    return os.open(path.anchor or os.sep, _DIRECTORY_OPEN)


def open_directory_entry(
    parent_fd: int,
    part: str,
    *,
    path: pth.Path,
    message: str,
) -> int:
    """Open one directory entry, reporting a link or non-directory as *message*.

    Returns
    -------
    int
        Descriptor for the opened directory entry.

    Raises
    ------
    ValueError
        If the entry is a symlink or is not a directory, rendered with *path*.
    OSError
        If the entry cannot be opened for another reason.
    """
    try:
        return os.open(part, _DIRECTORY_OPEN, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in _NOT_A_DIRECTORY_ERRORS:
            raise ValueError(message.format(path=path)) from exc
        raise


def open_payload_file(parent_fd: int, name: str) -> int:
    """Create one exclusive payload file below its staged parent directory.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the payload directory. An absolute *name*
        would bypass it.
    name : str
        Single component to create. An existing entry is an error.

    Returns
    -------
    int
        A new descriptor the caller owns and must close.
    """
    return os.open(name, _FILE_OPEN, 0o600, dir_fd=parent_fd)


def leaf_mode(parent_fd: int, name: str) -> int | None:
    """Return the leaf's mode without following a symlink.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the leaf's directory.
    name : str
        Single component to inspect.

    Returns
    -------
    int or None
        The leaf's mode, or ``None`` only when it is absent. Any other stat
        failure propagates.
    """
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def require_regular_leaf(mode: int | None, *, destination: pth.Path) -> None:
    """Reject an existing leaf that is not a regular file.

    Raises
    ------
    ValueError
        If *mode* exists and is not a regular file's mode.
    """
    if mode is not None and not stat.S_ISREG(mode):
        msg = f"extraction destination is not a regular file: {destination}"
        raise ValueError(msg)


def remove_owned_entries(
    descriptor: int,
    owned: cabc.Iterable[str],
) -> None:
    """Remove only the named files below a directory descriptor.

    Each name must be a single component naming a file this extraction
    created. An entry that another writer added is not named here and is left
    in place, so cleanup never deletes contents it did not create.

    Parameters
    ----------
    descriptor : int
        Borrowed descriptor for the directory to clean.
    owned : collections.abc.Iterable[str]
        Single components this extraction created.
    """
    for name in owned:
        try:
            os.unlink(name, dir_fd=descriptor)
        except FileNotFoundError:
            continue


def remove_entry(
    parent_fd: int,
    name: str,
    *,
    expected: tuple[int, int],
) -> None:
    """Remove a directory entry whose identity still matches *expected*.

    The identity check rejects only a replacement it observes before the
    removal: `stat` and `rmdir` are separate calls, so a writer that substitutes
    an empty directory between them has that directory removed. The check is a
    conservative guard, not protection against concurrent replacement.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the entry's directory.
    name : str
        Single component to remove.
    expected : tuple[int, int]
        Device and inode identity recorded when this extraction created it.

    Raises
    ------
    OSError
        If the entry no longer identifies *expected*, or the removal fails.
    """
    status = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if (status.st_dev, status.st_ino) != expected:
        msg = f"staging directory entry changed before cleanup: {name!r}"
        raise OSError(getattr(errno, "ESTALE", errno.ENOTDIR), msg, name)
    os.rmdir(name, dir_fd=parent_fd)
