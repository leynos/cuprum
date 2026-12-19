"""Leaf-type policy for benchmark artefact destinations.

A destination or a staged payload is always a single directory entry reached
through a verified parent descriptor. These helpers create a staged payload
exclusively and answer whether an existing entry is a regular file, without
following a symlink, so a FIFO, socket, device, directory, or link is refused
rather than replaced or read.
"""

from __future__ import annotations

import errno
import os
import stat
import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth

_FILE_OPEN = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
#: Flags for reading an existing regular file without blocking on a FIFO or
#: following a final symlink.
_READ_OPEN = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_NOT_REGULAR = "extraction destination is not a regular file: {destination}"


def open_payload_file(parent_fd: int, name: str, *, mode: int) -> int:
    """Create one exclusive payload file below its staged parent directory.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the payload directory. An absolute *name*
        would bypass it.
    name : str
        Single component to create. An existing entry is an error.
    mode : int
        Permission bits requested before the process umask applies. The
        staged file is renamed onto its destination, so this mode is the
        destination's, and it must not narrow what a plain file creation would
        have produced. Callers must state the policy explicitly.

    Returns
    -------
    int
        A new descriptor the caller owns and must close.
    """
    return os.open(name, _FILE_OPEN, mode, dir_fd=parent_fd)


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

    Parameters
    ----------
    mode : int or None
        Leaf's mode from :func:`leaf_mode`. ``None`` means the leaf is
        absent, which is accepted because publication creates a new entry.
    destination : pathlib.Path
        Destination named in the rejection.

    Raises
    ------
    ValueError
        If *mode* is present and is not a regular file, such as a symlink,
        FIFO, socket, device, or directory.
    """
    if mode is not None and not stat.S_ISREG(mode):
        msg = _NOT_REGULAR.format(destination=destination)
        raise ValueError(msg)


def _regular_status(descriptor: int, *, destination: pth.Path) -> os.stat_result:
    """Return *descriptor*'s status, rejecting a non-regular entry."""
    status = os.fstat(descriptor)
    if not stat.S_ISREG(status.st_mode):
        msg = _NOT_REGULAR.format(destination=destination)
        raise ValueError(msg)
    return status


def _reject_link(destination: pth.Path, error: OSError) -> None:
    """Translate a no-follow open failure on a symlink into a type rejection."""
    if error.errno == errno.ELOOP:
        msg = _NOT_REGULAR.format(destination=destination)
        raise ValueError(msg) from error


def open_regular_at(
    parent_fd: int,
    name: str,
    *,
    destination: pth.Path,
) -> tuple[int, os.stat_result]:
    """Open an existing regular file below *parent_fd* for reading.

    The open uses non-blocking and no-follow flags, then checks the opened
    descriptor's type, so a FIFO or device cannot block the read and a swapped
    symlink is refused.

    Parameters
    ----------
    parent_fd : int
        Borrowed descriptor for the file's directory.
    name : str
        Single component to open.
    destination : pathlib.Path
        Path used in the non-regular-file diagnostic.

    Returns
    -------
    tuple[int, os.stat_result]
        The new descriptor the caller must close, and its status.

    Raises
    ------
    ValueError
        If the entry is not a regular file.
    OSError
        If the entry cannot be opened or inspected.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers reject non-regular entries.
    try:
        descriptor = os.open(name, _READ_OPEN, dir_fd=parent_fd)
    except OSError as error:
        _reject_link(destination, error)
        raise
    try:
        return descriptor, _regular_status(descriptor, destination=destination)
    except BaseException as error:
        _close_after_rejection(error, descriptor)
        raise


def _close_after_rejection(error: BaseException, descriptor: int) -> None:
    """Close *descriptor* after a rejection, noting a close failure on *error*."""
    try:
        os.close(descriptor)
    except OSError as close_error:
        error.add_note(f"descriptor {descriptor} could not be closed: {close_error}")


def open_regular_path(path: pth.Path) -> tuple[int, os.stat_result]:
    """Open an existing regular file by path for reading.

    Parameters
    ----------
    path : pathlib.Path
        File to open without following a final link.

    Returns
    -------
    tuple[int, os.stat_result]
        The new descriptor the caller must close, and its status.

    Raises
    ------
    ValueError
        If the entry is not a regular file.
    OSError
        If the entry cannot be opened or inspected.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers reject non-regular entries.
    try:
        descriptor = os.open(path, _READ_OPEN)
    except OSError as error:
        _reject_link(path, error)
        raise
    try:
        return descriptor, _regular_status(descriptor, destination=path)
    except BaseException as error:
        _close_after_rejection(error, descriptor)
        raise
