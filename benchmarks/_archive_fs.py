"""Narrow descriptor-relative filesystem boundary for artefact extraction.

Every operation here is relative to an already verified directory descriptor
and refuses to follow a symbolic link. This module owns the shared raw
``dir_fd`` primitives that :mod:`pathlib` cannot anchor: the open flags, the
anchor and entry walks, creation, rename, identity, and cleanup used across the
publication modules. A few narrowly scoped transaction modules also issue
``dir_fd`` calls of their own for verified restore and cleanup steps; shared
containment policy still lives here. Callers keep ``Path`` for their public
interface and diagnostics.

Platforms without ``dir_fd``, ``O_DIRECTORY``, or ``O_NOFOLLOW`` support cannot
meet the publication contract, so :func:`require_operations` rejects them
before any output directory is created.
"""

from __future__ import annotations

import errno
import os
import typing as typ
from contextlib import contextmanager

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

# The flags are resolved lazily so importing this module stays safe on a
# platform without them; :func:`require_operations` then refuses extraction.
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# A walk needs only `fstat` and `dir_fd`-relative opens, which `O_PATH` supports
# without read permission, so a search-only ancestor still opens. The lock needs
# a readable descriptor for `flock`, so `_LOCK_OPEN` stays `O_RDONLY`. Payload
# creation and leaf-type policy live in `benchmarks._archive_leaf`.
_DIRECTORY_ACCESS = getattr(os, "O_PATH", os.O_RDONLY)
_DIRECTORY_OPEN = _DIRECTORY_ACCESS | _O_DIRECTORY | _O_NOFOLLOW
_LOCK_OPEN = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW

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
def closing_descriptor(descriptor: int) -> cabc.Generator[int, None, None]:
    """Close *descriptor* when the context exits, however it exits.

    A close failure while another error is active is attached to that error
    as a note rather than replacing it. On the success path a close failure
    propagates, because it is then the only failure.

    Yields
    ------
    int
        The borrowed descriptor while the context is active.
    """
    try:
        yield descriptor
    except BaseException as active:
        try:
            os.close(descriptor)
        except OSError as close_error:
            active.add_note(
                f"descriptor {descriptor} could not be closed: {close_error}"
            )
        raise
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


def open_readable_directory_child(parent_fd: int, name: str) -> int:
    """Open one child directory with read access, without following a link.

    ``O_PATH`` suffices for ``dir_fd``-relative ``stat``, ``unlink``, and
    ``rmdir``, but not for ``listdir``, which needs a readable descriptor.
    Only a caller that must enumerate a directory needs this.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the directory that contains *name*.
    name : str
        Single component resolved relative to *parent_fd*.

    Returns
    -------
    int
        A new descriptor the caller owns and must close.
    """
    return os.open(name, _LOCK_OPEN, dir_fd=parent_fd)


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
) -> bool:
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

    Returns
    -------
    bool
        ``True`` when this call created the entry, ``False`` when it already
        existed.
    """
    try:
        os.mkdir(name, mode, dir_fd=parent_fd)
    except FileExistsError:
        return False
    return True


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


def remove_owned_entries(
    descriptor: int,
    owned: cabc.Iterable[str],
) -> None:
    """Remove only the named files below a directory descriptor.

    Each name must be a single component naming a file this extraction
    created. Every entry is attempted even if an earlier unlink fails.

    Parameters
    ----------
    descriptor : int
        Borrowed descriptor for the directory to clean.
    owned : collections.abc.Iterable[str]
        Single components this extraction created.
    """
    failures: list[OSError] = []
    for name in owned:
        try:
            os.unlink(name, dir_fd=descriptor)
        except FileNotFoundError:
            continue
        except OSError as exc:
            # Keep going: one failure must not strand the remaining payloads.
            failures.append(exc)
    if failures:
        raise failures[0]


def remove_entry(
    parent_fd: int,
    name: str,
    *,
    expected: tuple[int, int],
) -> None:
    """Remove a directory entry whose identity still matches *expected*.

    The check rejects only a replacement it observes first: `stat` and `rmdir`
    are separate calls.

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
