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
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_exclusive import _RecordedMetadata, apply_metadata
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
    open_file_descriptor,
    rename_entry,
)
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_naming import random_sibling_name
from benchmarks._archive_snapshot import (
    _copy_exact_bytes,
    _require_file_unchanged,
    _SnapshotReadError,
    _SnapshotVerificationError,
)
from benchmarks._archive_state import _signature_of
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_naming import TokenFactory
    from benchmarks._archive_rollback import _RollbackPass
    from benchmarks._archive_snapshot import _SnapshotEvidence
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
    evidence : _SnapshotEvidence or None
        Recorded length, SHA-256 digest, and metadata of the snapshot bytes.
        ``None`` means the snapshot cannot be verified and must not be
        installed.
    """

    parent_fd: int
    name: str
    path: pth.Path
    expected: _FileSignature | None
    evidence: _SnapshotEvidence | None = None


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


def _require_snapshot_evidence(source: _BackupRead) -> _SnapshotEvidence:
    """Return recorded snapshot evidence or reject a missing record."""
    if source.expected is None:
        msg = f"backup signature unavailable for restore: {source.path}"
        raise _SnapshotVerificationError(msg)
    if source.evidence is None:
        msg = f"backup snapshot evidence unavailable for restore: {source.path}"
        raise _SnapshotVerificationError(msg)
    return source.evidence


def _require_snapshot_length(
    source: _BackupRead,
    source_stat: os.stat_result,
    evidence: _SnapshotEvidence,
) -> None:
    """Reject a backup whose byte length differs from its snapshot evidence."""
    if source_stat.st_size != evidence.length:
        msg = f"backup length does not match its snapshot: {source.path}"
        raise _SnapshotVerificationError(msg)


def _require_recorded_snapshot(
    source: _BackupRead,
    source_stat: os.stat_result,
) -> _SnapshotEvidence:
    """Return snapshot evidence after checking the opened backup identity."""
    evidence = _require_snapshot_evidence(source)
    if _signature_of(source_stat) != source.expected:
        msg = f"backup changed before restore: {source.path}"
        raise _SnapshotVerificationError(msg)
    _require_snapshot_length(source, source_stat, evidence)
    return evidence


def _copy_snapshot_bytes(
    source: _BackupRead,
    stream: typ.IO[bytes],
    sink: typ.IO[bytes],
    evidence: _SnapshotEvidence,
) -> str:
    """Copy exactly the recorded snapshot bytes and return their digest."""
    try:
        return _copy_exact_bytes(
            stream,
            sink,
            length=evidence.length,
            subject=f"backup {source.path}",
        )
    except _SnapshotReadError as exc:
        msg = f"backup snapshot could not be read for restore: {source.path}"
        raise _SnapshotVerificationError(msg) from exc
    except ValueError as exc:
        raise _SnapshotVerificationError(str(exc)) from exc


def _require_restore_source_unchanged(
    source: _BackupRead,
    source_stat: os.stat_result,
    descriptor: int,
) -> None:
    """Reject a snapshot that changed while its bytes were copied."""
    try:
        _require_file_unchanged(
            source_stat,
            os.fstat(descriptor),
            path=source.path,
            message="backup changed during restore copy: {path}",
        )
    except OSError as exc:
        msg = f"backup snapshot could not be inspected during restore: {source.path}"
        raise _SnapshotVerificationError(msg) from exc
    except ValueError as exc:
        raise _SnapshotVerificationError(str(exc)) from exc


def _verify_and_copy_snapshot(
    source: _BackupRead,
    stream: typ.IO[bytes],
    sink: typ.IO[bytes],
    opened: tuple[int, os.stat_result],
) -> _SnapshotEvidence:
    """Copy recorded snapshot bytes into *sink* and verify the exact digest."""
    descriptor, source_stat = opened
    evidence = _require_recorded_snapshot(source, source_stat)
    digest = _copy_snapshot_bytes(source, stream, sink, evidence)
    sink.flush()
    if digest != evidence.sha256:
        msg = f"backup bytes changed before restore: {source.path}"
        raise _SnapshotVerificationError(msg)
    _require_restore_source_unchanged(source, source_stat, descriptor)
    return evidence


def _copy_with_metadata(
    source: _BackupRead,
    sink: typ.IO[bytes],
    *,
    temporary: pth.Path,
) -> None:
    """Copy a verified snapshot into *sink*, then apply and flush metadata.

    Parameters
    ----------
    source : _BackupRead
        Verified backup descriptor anchor, name, recorded signature, and
        snapshot evidence.
    sink : typing.IO[bytes]
        Open restore temporary stream that borrows the caller's descriptor.
    temporary : pathlib.Path
        Restore temporary path used by Windows metadata calls.

    Raises
    ------
    _SnapshotVerificationError
        If the backup cannot be opened, is not a regular file, lacks recorded
        evidence, or its length, digest, signature, or metadata no longer
        match the snapshot.
    """
    try:
        descriptor, source_stat = open_regular_at(
            source.parent_fd,
            source.name,
            destination=source.path,
        )
    except (OSError, ValueError) as exc:
        msg = f"cannot open backup for verification: {source.path}"
        raise _SnapshotVerificationError(msg) from exc
    with closing_descriptor(descriptor):
        try:
            stream = open_file_descriptor(descriptor, mode="rb")
        except OSError as exc:
            msg = (
                f"backup snapshot stream could not be opened for restore: {source.path}"
            )
            raise _SnapshotVerificationError(msg) from exc
        with stream:
            evidence = _verify_and_copy_snapshot(
                source,
                stream,
                sink,
                (descriptor, source_stat),
            )
            apply_metadata(
                temporary,
                sink.fileno(),
                _RecordedMetadata(
                    mode=evidence.mode,
                    atime_ns=evidence.atime_ns,
                    mtime_ns=evidence.mtime_ns,
                ),
            )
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
