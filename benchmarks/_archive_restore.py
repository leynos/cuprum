"""Descriptor-anchored restore primitives for benchmark artefact rollback.

Rollback restores a backup through the verified parent descriptor that also
anchors the rename or unlink. These helpers open the backup and destination by
name below that descriptor, copy the backup into a vacant sibling temporary,
and replace or remove the destination without resolving a pathname again.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import os
import shutil
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_backup_copy import _COPY_CHUNK_BYTES
from benchmarks._archive_exclusive import apply_source_metadata
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
    open_file_descriptor,
    rename_entry,
)
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_naming import random_sibling_name
from benchmarks._archive_state import _signature_of
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_naming import TokenFactory
    from benchmarks._archive_rollback import _RollbackPass
    from benchmarks._archive_state import _FileSignature


#: Suffix of the sibling an atomic restore renames onto its destination.
_RESTORE_SUFFIX = ".restore"
#: Attempts at a vacant restore sibling before the restore is abandoned.
_RESTORE_ATTEMPTS = 8


@dc.dataclass(frozen=True, slots=True)
class _UndoTarget:
    """Destination, backup, ownership signature, and verified parent descriptor."""

    destination: pth.Path
    backup: pth.Path | None
    signature: _FileSignature | None
    parent_fd: int


def _relative_destination(
    output_root: pth.Path,
    destination: pth.Path,
) -> pth.Path:
    """Return *destination* relative to *output_root* or reject an escape."""
    try:
        relative = destination.relative_to(output_root)
    except ValueError as exc:
        msg = f"destination is outside the output root: {destination}"
        raise OSError(errno.EINVAL, msg, str(destination)) from exc
    return relative


def _published_parent_identity(
    rollback: _RollbackPass,
    destination: pth.Path,
) -> tuple[int, int]:
    """Return the recorded identity of *destination*'s parent directory."""
    expected = rollback.published_parents.get(destination.parent)
    if expected is None:
        msg = f"destination directory identity was never recorded: {destination.parent}"
        raise OSError(errno.ESTALE, msg, str(destination))
    return expected


def _require_verified_parent(
    parent_fd: int | None,
    expected: tuple[int, int],
    destination: pth.Path,
) -> int:
    """Reject a missing or changed destination parent directory."""
    if parent_fd is None:
        msg = f"destination directory is missing during rollback: {destination.parent}"
        raise OSError(errno.ENOENT, msg, str(destination))
    if identity(parent_fd) != expected:
        msg = f"destination directory changed during rollback: {destination.parent}"
        raise OSError(errno.ESTALE, msg, str(destination))
    return parent_fd


@contextmanager
def _verified_destination_parent(
    rollback: _RollbackPass,
    destination: pth.Path,
) -> cabc.Generator[int, None, None]:
    """Open *destination*'s parent below the pinned root and verify its identity."""
    relative = _relative_destination(rollback.output_root, destination)
    expected = _published_parent_identity(rollback, destination)
    with open_existing_parent(
        rollback.output_fd,
        relative.parts[:-1],
        destination=destination,
    ) as parent_fd:
        yield _require_verified_parent(parent_fd, expected, destination)


@dc.dataclass(frozen=True, slots=True)
class _BackupRead:
    """Verified backup source for one restore copy.

    Attributes
    ----------
    parent_fd : int
        Borrowed descriptor for the verified directory holding the backup.
    name : str
        Single component naming the backup below *parent_fd*.
    path : pathlib.Path
        Backup path used in diagnostics.
    expected : _FileSignature or None
        Signature recorded when the backup was prepared.
    """

    parent_fd: int
    name: str
    path: pth.Path
    expected: _FileSignature | None


def _vacant_restore_name(
    parent_fd: int,
    token_factory: TokenFactory,
    destination: pth.Path,
) -> str | None:
    """Return a free sibling basename below *parent_fd* for an atomic restore."""
    for _ in range(_RESTORE_ATTEMPTS):
        candidate = random_sibling_name(
            _RESTORE_SUFFIX,
            token_factory=token_factory,
        )
        try:
            os.stat(candidate, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return candidate
    _ = destination
    return None


def _require_restore_name(
    parent_fd: int,
    token_factory: TokenFactory,
    destination: pth.Path,
) -> str:
    """Return a free restore temporary basename or raise when none is available."""
    temporary = _vacant_restore_name(parent_fd, token_factory, destination)
    if temporary is None:
        msg = f"cannot find a free restore temporary for {destination}"
        raise OSError(msg)
    return temporary


def _copy_with_metadata(
    source: _BackupRead,
    sink: typ.IO[bytes],
    *,
    temporary: pth.Path,
) -> None:
    """Copy *source* into *sink*, then apply and flush the source's metadata.

    Parameters
    ----------
    source : _BackupRead
        Verified backup descriptor anchor, name, and recorded signature.
    sink : typing.IO[bytes]
        Open restore temporary stream that borrows the caller's descriptor.
    temporary : pathlib.Path
        Restore temporary path used by Windows metadata calls.

    Raises
    ------
    ValueError
        If *expected* is unavailable or does not match the opened backup's
        signature.
    """
    descriptor, source_stat = open_regular_at(
        source.parent_fd,
        source.name,
        destination=source.path,
    )
    with (
        closing_descriptor(descriptor),
        open_file_descriptor(descriptor, mode="rb") as stream,
    ):
        if source.expected is None:
            msg = f"backup signature unavailable for restore: {source.path}"
            raise ValueError(msg)
        if _signature_of(source_stat) != source.expected:
            msg = f"backup changed before restore: {source.path}"
            raise ValueError(msg)
        shutil.copyfileobj(stream, sink, length=_COPY_CHUNK_BYTES)
        sink.flush()
        apply_source_metadata(temporary, sink.fileno(), source_stat)
        os.fsync(sink.fileno())


def _require_backup_parent(
    rollback: _RollbackPass,
    destination: pth.Path,
    parent_fd: int,
) -> None:
    """Reject a backup whose parent no longer matches its recorded identity."""
    expected = rollback.backup_parents.get(destination)
    if expected is None:
        msg = f"backup directory identity was never recorded: {destination}"
        raise OSError(errno.ESTALE, msg, str(destination))
    if identity(parent_fd) != expected:
        msg = f"backup directory changed before restore: {destination}"
        raise OSError(errno.ESTALE, msg, str(destination))


def _replace_entry(
    parent_fd: int,
    source_name: str,
    destination: pth.Path,
) -> None:
    """Rename *source_name* over *destination* inside its verified parent."""
    rename_entry(
        source_name,
        destination.name,
        source_fd=parent_fd,
        destination_fd=parent_fd,
    )


def _unlink_entry(parent_fd: int, destination: pth.Path) -> None:
    """Remove *destination* inside its verified parent."""
    os.unlink(destination.name, dir_fd=parent_fd)
