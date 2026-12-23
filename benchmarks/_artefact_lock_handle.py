"""Descriptor-bearing entry point for the artefact publication lock.

:mod:`benchmarks._artefact_lock` owns the lock protocol and the reservation
policy. This companion module holds the same lock while yielding the pinned
root directory descriptor, so publication can anchor every later operation to
the exact directory it verified under the lock. Reuse the plain
``output_directory_lock`` when a caller needs only the reservation.
"""

from __future__ import annotations

import dataclasses as dc
import sys
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_fs import (
    close_descriptor,
    identity,
    open_lock_path,
)
from benchmarks._archive_verify import verify_path_chain
from benchmarks._artefact_lock import LOCK_FILENAME, LockReservation

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth


@dc.dataclass(frozen=True, slots=True)
class LockedOutput:
    """One held output-directory lock.

    Attributes
    ----------
    reservation : benchmarks._artefact_lock.LockReservation
        Root filenames reserved for the lock entry.
    descriptor : int
        Pinned root directory descriptor. Publication anchors every operation
        to it, and it stays open until the lock context exits.
    """

    reservation: LockReservation
    descriptor: int


@contextmanager
def output_directory_lock_handle(
    output_root: pth.Path,
    *,
    prepared: int,
) -> cabc.Generator[LockedOutput, None, None]:
    """Hold the publication lock and pin the locked output directory.

    The caller must create the output directory before entering the lock. The
    descriptor stays valid until the context exits, including when its body
    raises. Publication only proceeds on a platform with anchored directory
    operations, so this entry point is POSIX-only.

    Parameters
    ----------
    output_root : pathlib.Path
        Directory whose staged extraction and publication are serialized.
    prepared : int
        Borrowed descriptor for the root the caller just created. ``flock``
        needs a readable descriptor, so a fresh one is opened for the lock and
        rejected when its identity differs from *prepared*. The locked root is
        therefore the directory this extraction created, not one that replaced
        it at the path.

    Yields
    ------
    LockedOutput
        The reserved lock filenames and the pinned root descriptor.

    Raises
    ------
    RuntimeError
        If the platform has no POSIX directory lock.
    ValueError
        If the output path no longer identifies the pinned directory.
    OSError
        If the output directory cannot be opened or the lock cannot be taken.

    Notes
    -----
    Acquisition blocks unboundedly on purpose: the extractor that holds the
    lock finishes or exits, and the operating system releases the lock when it
    exits. A holder that is *alive* but stalled — a suspended process, for
    instance — keeps the lock, so a waiter can block for as long as that holder
    lives. This module owns no deadline; the caller owns the time budget. A
    direct CLI invocation therefore waits indefinitely rather than failing
    spuriously, and the surrounding workflow job is what bounds the wait.
    """  # ruff: ignore[docstring-extraneous-exception] - helpers raise this contract.
    if sys.platform == "win32":
        msg = "anchored artefact publication requires the POSIX directory lock"
        raise RuntimeError(msg)
    import fcntl

    root = output_root.absolute()
    descriptor = open_lock_path(root)
    try:
        if identity(descriptor) != identity(prepared):
            msg = f"output directory changed before the lock was acquired: {root}"
            raise ValueError(msg)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        verify_path_chain(root, identity(descriptor))
        yield LockedOutput(
            reservation=LockReservation(names=(LOCK_FILENAME,), windows=False),
            descriptor=descriptor,
        )
    finally:
        # Closing the last descriptor for this open file description releases
        # the advisory lock, including when acquisition or the body failed.
        close_descriptor(descriptor)
