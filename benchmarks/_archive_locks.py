"""Exclusive output-directory locking for artefact publication.

POSIX hosts take an advisory ``flock`` on the output directory itself. Windows
hosts take an OS-managed byte-range lock on a fixed file inside the output
directory, so every process targeting that directory locks the same file and
the operating system releases the lock when its owner exits.
"""

from __future__ import annotations

import os
import typing as typ
from contextlib import contextmanager, suppress

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX has no msvcrt
    msvcrt = None

WINDOWS_LOCK_FILENAME = ".cuprum-artefact.lock"


if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    class _FlockModule(typ.Protocol):
        """Minimal structural type for the ``fcntl`` lock API."""

        LOCK_EX: int
        LOCK_NB: int
        LOCK_UN: int

        def flock(self, fd: int, operation: int) -> None:
            """Apply an advisory lock operation to *fd*."""

    class _MsvcrtModule(typ.Protocol):
        """Minimal structural type for the ``msvcrt`` lock API."""

        LK_NBLCK: int
        LK_UNLCK: int

        def locking(self, fd: int, mode: int, nbytes: int) -> None:
            """Lock or unlock *nbytes* from *fd*'s current position."""


@contextmanager
def _posix_output_lock(output_root: pth.Path) -> cabc.Iterator[None]:
    """Hold an advisory lock on the output directory itself."""
    lock_module = typ.cast("_FlockModule", fcntl)
    directory_fd = os.open(output_root, os.O_RDONLY)
    try:
        try:
            lock_module.flock(
                directory_fd,
                lock_module.LOCK_EX | lock_module.LOCK_NB,
            )
        except BlockingIOError as exc:
            msg = f"another extraction is publishing into {output_root}"
            raise ValueError(msg) from exc
        try:
            yield
        finally:
            with suppress(OSError):
                lock_module.flock(directory_fd, lock_module.LOCK_UN)
    finally:
        os.close(directory_fd)


def _windows_lock_path(output_root: pth.Path) -> pth.Path:
    """Return the fixed lock path for *output_root*."""
    return output_root / WINDOWS_LOCK_FILENAME


@contextmanager
def _windows_output_lock(output_root: pth.Path) -> cabc.Iterator[None]:
    """Hold an OS-managed byte-range lock for publication on Windows."""
    lock_module = typ.cast("_MsvcrtModule", msvcrt)
    lock_fd = os.open(_windows_lock_path(output_root), os.O_CREAT | os.O_RDWR)
    try:
        os.lseek(lock_fd, 0, os.SEEK_SET)
        try:
            lock_module.locking(lock_fd, lock_module.LK_NBLCK, 1)
        except OSError as exc:
            msg = f"another extraction is publishing into {output_root}"
            raise ValueError(msg) from exc
        try:
            yield
        finally:
            with suppress(OSError):
                lock_module.locking(lock_fd, lock_module.LK_UNLCK, 1)
    finally:
        os.close(lock_fd)


@contextmanager
def exclusive_output_lock(output_root: pth.Path) -> cabc.Iterator[None]:
    """Hold an exclusive lock for publication into *output_root*.

    Parameters
    ----------
    output_root : pathlib.Path
        Resolved output directory whose publication is serialized.

    Yields
    ------
    None
        While the exclusive lock is held.

    Raises
    ------
    ValueError
        If another extraction already holds the lock.
    """  # ruff: ignore[docstring-extraneous-exception] - helper raises for the public contract.
    if fcntl is not None:
        with _posix_output_lock(output_root):
            yield
    else:  # pragma: no cover - Windows fallback
        with _windows_output_lock(output_root):
            yield
