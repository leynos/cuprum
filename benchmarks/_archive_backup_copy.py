"""Destination-local backup creation helpers for benchmark artefact commit.

Each backup is hard-linked when possible and otherwise copied with bounded
memory, then flushed and identified through the open backup descriptor. The
copy path records the descriptor's signature and device/inode identity so a
replacement entry planted before validation is rejected.
"""

from __future__ import annotations

import dataclasses as dc
import os
import shutil
import typing as typ

from benchmarks._archive_exclusive import (
    _open_exclusive_at,
    apply_source_metadata,
)
from benchmarks._archive_fs import (
    closing_descriptor,
    open_file_descriptor,
)
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_state import _signature_of

_COPY_CHUNK_BYTES = 64 * 1024

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature


@dc.dataclass(frozen=True, slots=True)
class _BackupAttempt:
    """Describe one destination-local backup attempt through a parent fd."""

    parent_fd: int
    destination: pth.Path
    backup_name: str
    backup: pth.Path
    expected: _FileSignature | None
    on_created: cabc.Callable[[], None]


@dc.dataclass(frozen=True, slots=True)
class _BackupCreation:
    """Identify the backup entry just created through its parent descriptor."""

    linked: bool
    signature: _FileSignature | None = None
    identity: tuple[int, int] | None = None


def _require_copied_source(
    destination: pth.Path,
    source_stat: os.stat_result,
    expected: _FileSignature | None,
) -> None:
    """Reject a copy whose opened source is not the recorded original.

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
) -> None:
    """Remove a partial copy, noting a removal failure on *error*."""
    try:
        os.unlink(attempt.backup_name, dir_fd=attempt.parent_fd)
    except FileNotFoundError:
        return
    except OSError as unlink_error:
        error.add_note(f"cannot remove partial backup {attempt.backup}: {unlink_error}")


def _copy_to_backup(attempt: _BackupAttempt) -> _BackupCreation:
    """Copy, complete, and fsync one backup after claiming its name."""
    source_fd, source_stat = open_regular_at(
        attempt.parent_fd,
        attempt.destination.name,
        destination=attempt.destination,
    )
    with closing_descriptor(source_fd):
        source = open_file_descriptor(source_fd, mode="rb")
        with source:
            _require_copied_source(
                attempt.destination,
                source_stat,
                attempt.expected,
            )
            sink = _open_exclusive_at(
                attempt.parent_fd,
                attempt.backup_name,
                on_created=attempt.on_created,
                backup=attempt.backup,
            )
            sink_fd = sink.fileno()
            creation: _BackupCreation | None = None
            try:
                with closing_descriptor(sink_fd), sink:
                    shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
                    sink.flush()
                    # Apply the metadata read from the open source, so a path
                    # that changes underneath cannot contribute its mode or time.
                    apply_source_metadata(attempt.backup, sink_fd, source_stat)
                    os.fsync(sink_fd)
                    status = os.fstat(sink_fd)
                    creation = _BackupCreation(
                        linked=False,
                        signature=_signature_of(status),
                        identity=(status.st_dev, status.st_ino),
                    )
            except BaseException as error:
                _discard_partial_backup(attempt, error)
                raise
    if creation is None:
        msg = f"copied backup identity unavailable: {attempt.backup}"
        raise ValueError(msg)
    return creation


def _copy_destination(attempt: _BackupAttempt) -> _BackupCreation:
    """Copy *destination* to *backup* with bounded memory and metadata."""
    try:
        return _copy_to_backup(attempt)
    except OSError as exc:
        msg = f"cannot preserve existing destination {attempt.destination}: copy failed"
        error = ValueError(msg)
        error.__cause__ = exc
        for note in getattr(exc, "__notes__", ()):
            error.add_note(note)
        raise error from exc


def _link_destination(attempt: _BackupAttempt) -> _BackupCreation:
    """Hard-link *destination* to *backup* below *parent_fd*, or copy.

    Returns
    -------
    _BackupCreation
        The backup's identity and, for a copy, the signature read from its
        open descriptor before it was closed.
    """
    try:
        os.link(
            attempt.destination.name,
            attempt.backup_name,
            src_dir_fd=attempt.parent_fd,
            dst_dir_fd=attempt.parent_fd,
            follow_symlinks=False,
        )
    except OSError:
        return _copy_destination(attempt)
    attempt.on_created()
    return _BackupCreation(linked=True)


def _sync_file(
    parent_fd: int,
    backup_name: str,
    *,
    destination: pth.Path,
) -> None:
    """Sync a backup's inode, skipping platforms without read-fd flushing."""
    if os.name == "nt":
        return
    descriptor, _ = open_regular_at(
        parent_fd,
        backup_name,
        destination=destination,
    )
    with closing_descriptor(descriptor):
        os.fsync(descriptor)


def _require_copy_unchanged(
    attempt: _BackupAttempt,
    backup_stat: os.stat_result,
    created: _BackupCreation,
) -> _FileSignature:
    """Return the copy's recorded signature after confirming its entry.

    Returns
    -------
    _FileSignature
        The signature observed through the descriptor that wrote the copy.

    Raises
    ------
    ValueError
        If the created copy's entry no longer matches the descriptor it was
        written through.
    """
    if created.identity is None or created.signature is None:
        msg = f"copied backup identity unavailable: {attempt.backup}"
        raise ValueError(msg)
    if (backup_stat.st_dev, backup_stat.st_ino) != created.identity:
        msg = f"backup changed before validation: {attempt.backup}"
        raise ValueError(msg)
    if _signature_of(backup_stat) != created.signature:
        msg = f"backup changed before validation: {attempt.backup}"
        raise ValueError(msg)
    return created.signature
