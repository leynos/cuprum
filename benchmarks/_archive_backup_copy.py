"""Destination-local independent snapshot creation for benchmark commits.

Each existing destination is copied into an exclusive sibling snapshot with
bounded memory, flushed, and identified through the open snapshot descriptor.
The copy records its byte length and SHA-256 digest, and the opened source is
checked before and after the copy so a detected change aborts before any
destination is replaced.
"""

from __future__ import annotations

import dataclasses as dc
import os
import stat
import typing as typ
from contextlib import contextmanager

from benchmarks._archive_exclusive import (
    _open_exclusive_at,
    apply_source_metadata,
)
from benchmarks._archive_fs import (
    closing_descriptor,
    open_file_descriptor,
)
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_snapshot import (
    _copy_exact_bytes,
    _require_file_unchanged,
    _SnapshotBudget,
    _SnapshotEvidence,
)
from benchmarks._archive_state import _signature_of

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature


@dc.dataclass(frozen=True, slots=True)
class _BackupAttempt:
    """Describe one destination-local snapshot attempt through a parent fd."""

    parent_fd: int
    destination: pth.Path
    backup_name: str
    backup: pth.Path
    expected: _FileSignature | None
    on_created: cabc.Callable[[], None]
    budget: _SnapshotBudget | None = None


@dc.dataclass(frozen=True, slots=True)
class _BackupCreation:
    """Identify the independent snapshot entry just created."""

    signature: _FileSignature | None = None
    identity: tuple[int, int] | None = None
    evidence: _SnapshotEvidence | None = None


def _require_original_source(
    destination: pth.Path,
    source_stat: os.stat_result,
    expected: _FileSignature | None,
) -> None:
    """Reject an opened snapshot source that is not the recorded original.

    Raises
    ------
    ValueError
        If the opened source does not match the recorded original.
    """
    if expected is not None and _signature_of(source_stat) != expected:
        msg = f"destination changed while it was being backed up: {destination}"
        raise ValueError(msg)


def _discard_partial_backup(
    attempt: _BackupAttempt,
    error: BaseException,
    expected: tuple[int, int] | None,
) -> None:
    """Remove a partial snapshot, noting a removal failure on *error*."""
    if expected is None:
        error.add_note(f"partial backup identity unavailable: {attempt.backup}")
        return
    try:
        status = os.stat(
            attempt.backup_name, dir_fd=attempt.parent_fd, follow_symlinks=False
        )
        if (status.st_dev, status.st_ino) != expected:
            error.add_note(f"partial backup changed before cleanup: {attempt.backup}")
            return
        os.unlink(attempt.backup_name, dir_fd=attempt.parent_fd)
    except FileNotFoundError:
        return
    except OSError as unlink_error:
        error.add_note(f"cannot remove partial backup {attempt.backup}: {unlink_error}")


@contextmanager
def _closing_sink(sink: typ.IO[bytes]) -> cabc.Generator[None, None, None]:
    """Close the buffered sink without replacing an active failure."""
    try:
        yield
    except BaseException as active:
        try:
            sink.close()
        except OSError as close_error:
            active.add_note(f"backup sink could not be closed: {close_error}")
        raise
    sink.close()


def _copy_into_claimed_backup(
    attempt: _BackupAttempt,
    source: typ.IO[bytes],
    source_fd: int,
    source_stat: os.stat_result,
) -> _BackupCreation:
    """Write, hash, and identify the snapshot, retaining ownership on failure."""
    capacity = attempt.budget
    if capacity is not None:
        capacity.reserve(source_stat.st_size, destination=attempt.destination)
    sink = _open_exclusive_at(
        attempt.parent_fd,
        attempt.backup_name,
        on_created=attempt.on_created,
        backup=attempt.backup,
    )
    sink_fd = sink.fileno()
    created_identity: tuple[int, int] | None = None
    try:
        with closing_descriptor(sink_fd), _closing_sink(sink):
            status = os.fstat(sink_fd)
            created_identity = (status.st_dev, status.st_ino)
            digest = _copy_exact_bytes(
                source,
                sink,
                length=source_stat.st_size,
                subject=f"destination {attempt.destination}",
            )
            sink.flush()
            # The opened source supplies metadata even if its name changes.
            apply_source_metadata(attempt.backup, sink_fd, source_stat)
            os.fsync(sink_fd)
            _require_file_unchanged(
                source_stat,
                os.fstat(source_fd),
                path=attempt.destination,
                message="destination changed while it was being backed up: {path}",
            )
            status = os.fstat(sink_fd)
            evidence = _SnapshotEvidence(
                length=source_stat.st_size,
                sha256=digest,
                mode=stat.S_IMODE(source_stat.st_mode),
                atime_ns=source_stat.st_atime_ns,
                mtime_ns=source_stat.st_mtime_ns,
            )
            return _BackupCreation(
                signature=_signature_of(status),
                identity=(status.st_dev, status.st_ino),
                evidence=evidence,
            )
    except BaseException as error:
        _discard_partial_backup(attempt, error, created_identity)
        raise


def _copy_destination(attempt: _BackupAttempt) -> _BackupCreation:
    """Copy *destination* to *backup* with bounded memory and metadata."""
    try:
        source_fd, source_stat = open_regular_at(
            attempt.parent_fd,
            attempt.destination.name,
            destination=attempt.destination,
        )
        with closing_descriptor(source_fd):
            source = open_file_descriptor(source_fd, mode="rb")
            with source:
                _require_original_source(
                    attempt.destination,
                    source_stat,
                    attempt.expected,
                )
                return _copy_into_claimed_backup(
                    attempt,
                    source,
                    source_fd,
                    source_stat,
                )
    except OSError as exc:
        msg = f"cannot preserve existing destination {attempt.destination}: copy failed"
        error = ValueError(msg)
        error.__cause__ = exc
        for note in getattr(exc, "__notes__", ()):
            error.add_note(note)
        raise error from exc


def _require_created_backup_unchanged(
    attempt: _BackupAttempt,
    backup_stat: os.stat_result,
    created: _BackupCreation,
) -> _FileSignature:
    """Return the created snapshot's signature after confirming its entry.

    Returns
    -------
    _FileSignature
        The signature captured from the writing descriptor.

    Raises
    ------
    ValueError
        If the snapshot entry no longer matches the identity captured at
        creation.
    """
    if created.identity is None or created.signature is None:
        msg = f"backup identity unavailable: {attempt.backup}"
        raise ValueError(msg)
    if (backup_stat.st_dev, backup_stat.st_ino) != created.identity:
        msg = f"backup changed before validation: {attempt.backup}"
        raise ValueError(msg)
    if _signature_of(backup_stat) != created.signature:
        msg = f"backup changed before validation: {attempt.backup}"
        raise ValueError(msg)
    return created.signature
