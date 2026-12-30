"""Exclusive output-directory locking for benchmark artefact publication.

Concurrent extractions into one output directory stage their members privately,
but their publication moves can still interleave. This module serializes
cooperating extractors with an operating-system lock:

- POSIX takes an advisory ``flock(LOCK_EX)`` on the output directory itself.
- Windows takes a blocking exclusive ``LockFileEx`` byte-range lock on the
  persistent file ``.cuprum-benchmark-artefact.lock`` in the output root.
  Windows releases the lock when the owning process exits.

The lock is advisory: it coordinates writers that use this module, not
arbitrary readers or other writers of the same directory. The Windows lock file
is never deleted, so every waiter opens the same object, and a symbolic link or
other reparse point at that path is rejected rather than followed. Every
platform reserves the lock filename so an archive member cannot claim it.
"""

from __future__ import annotations

import ctypes
import dataclasses as dc
import errno
import ntpath
import os
import posixpath
import sys
import typing as typ
from contextlib import contextmanager

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

#: Root filename reserved for the persistent Windows lock file.
LOCK_FILENAME = ".cuprum-benchmark-artefact.lock"

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_ALWAYS = 0x00000004
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002


class _FileTime(ctypes.Structure):
    """The two halves of a Win32 ``FILETIME`` value."""

    _fields_ = (
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    )


class _ByHandleFileInformation(ctypes.Structure):
    """The ``BY_HANDLE_FILE_INFORMATION`` fields read for attributes."""

    _fields_ = (
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", _FileTime),
        ("ftLastAccessTime", _FileTime),
        ("ftLastWriteTime", _FileTime),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    )


class _Overlapped(ctypes.Structure):
    """The ``OVERLAPPED`` prefix used by a synchronous ``LockFileEx`` call."""

    _fields_ = (
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    )


@dc.dataclass(frozen=True, slots=True)
class LockReservation:
    """Root entries reserved for the publication lock.

    Attributes
    ----------
    names : tuple[str, ...]
        Filenames reserved at the output root.
    windows : bool
        Whether comparisons follow Windows filename equivalence: case,
        trailing dots or spaces, and alternate data streams.
    """

    names: tuple[str, ...]
    windows: bool = False

    def claims_root(self, name: str) -> bool:
        """Return whether one root component names a reserved entry.

        Parameters
        ----------
        name : str
            Root component of an archive member path, or the resolved root
            component of its destination.

        Returns
        -------
        bool
            ``True`` when *name* is the lock entry under this platform's
            filename equivalence.
        """
        key = _name_key(name, windows=self.windows)
        return any(
            key == _name_key(reserved, windows=self.windows) for reserved in self.names
        )


def _name_key(name: str, *, windows: bool) -> str:
    """Return the filename-equivalence key for one root component."""
    if not windows:
        return name
    # Win32 truncates a name at an alternate-stream separator and strips
    # trailing dots and spaces before it resolves the file.
    return name.split(":", 1)[0].rstrip(" .").casefold()


def _root_component(name: str, *, windows: bool) -> str:
    """Return the first normalized component of an archive member name."""
    normalizer = ntpath if windows else posixpath
    normalized = normalizer.normpath(name)
    _, tail = normalizer.splitdrive(normalized)
    # A backslash is a separator only on Windows; elsewhere it is a literal
    # filename character.
    separated = tail.replace("\\", "/") if windows else tail
    parts = [part for part in separated.split("/") if part and part != "."]
    return parts[0] if parts else ""


def require_lock_path_unclaimed(
    *,
    output_root: pth.Path,
    archive_name: str,
    destination: pth.Path,
    reservation: LockReservation,
) -> None:
    """Reject an archive member that claims the reserved lock entry.

    Parameters
    ----------
    output_root : pathlib.Path
        Resolved directory that receives the extraction.
    archive_name : str
        Member name as recorded in the archive.
    destination : pathlib.Path
        Resolved destination for the member, already checked for containment.
    reservation : LockReservation
        Names reserved at the output root on this platform.

    Raises
    ------
    ValueError
        If the member's normalized root component or resolved destination
        names the lock entry.
    """
    lexical_root = _root_component(archive_name, windows=reservation.windows)
    relative = destination.relative_to(output_root)
    resolved_root = relative.parts[0] if relative.parts else ""
    if reservation.claims_root(lexical_root) or reservation.claims_root(resolved_root):
        msg = f"archive member claims the reserved artefact lock path: {archive_name!r}"
        raise ValueError(msg)


@contextmanager
def output_directory_lock(
    output_root: pth.Path,
) -> cabc.Generator[LockReservation, None, None]:
    """Hold the exclusive artefact publication lock for *output_root*.

    The caller must create the output directory before entering the lock. The
    lock is held until the context exits, including when its body raises.

    Parameters
    ----------
    output_root : pathlib.Path
        Directory whose staged extraction and publication are serialized.

    Yields
    ------
    LockReservation
        Root filenames reserved for the lock entry on this platform.

    Raises
    ------
    OSError
        If the output directory or Windows lock file cannot be opened, the
        lock cannot be acquired, or a reparse point occupies the Windows lock
        path. The operating system's original error information is preserved.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise for this contract.
    root = output_root.resolve()
    if sys.platform == "win32":
        with _windows_output_lock(root) as reservation:
            yield reservation
    else:
        with _posix_output_lock(root) as reservation:
            yield reservation


@contextmanager
def _posix_output_lock(
    output_root: pth.Path,
) -> cabc.Generator[LockReservation, None, None]:
    """Hold the advisory directory lock used on POSIX."""
    import fcntl

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(output_root, flags)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield LockReservation(names=(LOCK_FILENAME,), windows=False)
    finally:
        # Closing the last descriptor for this open file description releases
        # the advisory lock, including when acquisition or the body failed.
        os.close(descriptor)


@contextmanager
def _windows_output_lock(
    output_root: pth.Path,
) -> cabc.Generator[LockReservation, None, None]:
    """Hold the byte-range lock used on Windows."""
    kernel32 = _kernel32()
    lock_path = output_root / LOCK_FILENAME
    handle = _open_lock_handle(kernel32, lock_path)
    try:
        _require_normal_lock_file(kernel32, handle, lock_path)
        _lock_byte_zero(kernel32, handle)
        yield LockReservation(
            names=_windows_reserved_names(kernel32, lock_path),
            windows=True,
        )
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def _kernel32() -> ctypes.CDLL:
    """Load kernel32 and install the called functions' prototypes."""
    kernel32 = ctypes.WinDLL(  # ty: ignore[unresolved-attribute]  # Windows-only ctypes API.
        "kernel32", use_last_error=True
    )
    kernel32.CreateFileW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.GetFileInformationByHandle.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(_ByHandleFileInformation),
    )
    kernel32.GetFileInformationByHandle.restype = ctypes.c_int
    kernel32.LockFileEx.argtypes = (
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_Overlapped),
    )
    kernel32.LockFileEx.restype = ctypes.c_int
    kernel32.GetShortPathNameW.argtypes = (
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
    )
    kernel32.GetShortPathNameW.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


def _invalid_handle_value() -> int:
    """Return the ``INVALID_HANDLE_VALUE`` bit pattern for this pointer size."""
    return typ.cast("int", ctypes.c_void_p(-1).value)


def _open_lock_handle(kernel32: ctypes.CDLL, lock_path: pth.Path) -> int:
    """Open or create the persistent lock file without following links."""
    handle = kernel32.CreateFileW(
        str(lock_path),
        _GENERIC_READ | _GENERIC_WRITE,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_ALWAYS,
        _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if not handle or handle == _invalid_handle_value():
        raise ctypes.WinError(  # ty: ignore[unresolved-attribute]  # Windows API.
            ctypes.get_last_error()  # ty: ignore[unresolved-attribute]  # Windows API.
        )
    return typ.cast("int", handle)


def _require_normal_lock_file(
    kernel32: ctypes.CDLL,
    handle: int,
    lock_path: pth.Path,
) -> None:
    """Reject a reparse point at the lock path before locking it."""
    information = _ByHandleFileInformation()
    opened = kernel32.GetFileInformationByHandle(
        ctypes.c_void_p(handle),
        ctypes.byref(information),
    )
    if not opened:
        raise ctypes.WinError(  # ty: ignore[unresolved-attribute]  # Windows API.
            ctypes.get_last_error()  # ty: ignore[unresolved-attribute]  # Windows API.
        )
    if information.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        msg = f"refusing to lock a reparse point: {lock_path}"
        raise OSError(errno.ELOOP, msg, str(lock_path))


def _lock_byte_zero(kernel32: ctypes.CDLL, handle: int) -> None:
    """Block until the exclusive byte-zero lock is acquired."""
    overlapped = _Overlapped()
    locked = kernel32.LockFileEx(
        ctypes.c_void_p(handle),
        _LOCKFILE_EXCLUSIVE_LOCK,
        0,
        1,
        0,
        ctypes.byref(overlapped),
    )
    if not locked:
        raise ctypes.WinError(  # ty: ignore[unresolved-attribute]  # Windows API.
            ctypes.get_last_error()  # ty: ignore[unresolved-attribute]  # Windows API.
        )


def _windows_reserved_names(
    kernel32: ctypes.CDLL,
    lock_path: pth.Path,
) -> tuple[str, ...]:
    """Return the long and short names reserved at the output root."""
    names = [LOCK_FILENAME]
    short_name = _short_name(kernel32, lock_path)
    if short_name is not None and short_name.casefold() != LOCK_FILENAME.casefold():
        names.append(short_name)
    return tuple(names)


def _short_name(kernel32: ctypes.CDLL, path: pth.Path) -> str | None:
    """Return the filesystem's short name for *path*, when it supplies one."""
    text = str(path)
    required = kernel32.GetShortPathNameW(text, None, 0)
    if required == 0:
        return None
    buffer = ctypes.create_unicode_buffer(required)
    written = kernel32.GetShortPathNameW(text, buffer, required)
    if written == 0 or written >= required:
        return None
    return ntpath.basename(buffer.value)
