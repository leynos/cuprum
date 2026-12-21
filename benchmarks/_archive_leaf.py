"""Leaf-type policy for benchmark artefact destinations.

A destination or a staged payload is always a single directory entry reached
through a verified parent descriptor. These helpers create a staged payload
exclusively and answer whether an existing entry is a regular file, without
following a symlink, so a FIFO, socket, device, directory, or link is refused
rather than replaced or read.
"""

from __future__ import annotations

import os
import stat
import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth

_FILE_OPEN = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def open_payload_file(parent_fd: int, name: str, *, mode: int = 0o600) -> int:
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
        have produced.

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
    """Reject an existing leaf that is not a regular file."""
    if mode is not None and not stat.S_ISREG(mode):
        msg = f"extraction destination is not a regular file: {destination}"
        raise ValueError(msg)
