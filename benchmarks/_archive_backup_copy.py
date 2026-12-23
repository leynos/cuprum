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


def _require_original_source(
    destination: pth.Path,
    source_stat: os.stat_result,
    expected: _FileSignature | None,
) -> None:
    """Reject an opened backup source that is not the recorded original.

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
    """Remove a partial copy, noting a removal failure on *error*."""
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
            _require_original_source(
                attempt.destination,
                source_stat,
                attempt.expected,
            )
            return _copy_into_claimed_backup(attempt, source, source_stat)


def _copy_into_claimed_backup(
    attempt: _BackupAttempt,
    source: typ.IO[bytes],
    source_stat: os.stat_result,
) -> _BackupCreation:
    """Write and identify the backup, retaining ownership across failures."""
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
            shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
            sink.flush()
            # The opened source supplies metadata even if its name changes.
            apply_source_metadata(attempt.backup, sink_fd, source_stat)
            os.fsync(sink_fd)
            status = os.fstat(sink_fd)
            return _BackupCreation(
                linked=False,
                signature=_signature_of(status),
                identity=(status.st_dev, status.st_ino),
            )
    except BaseException as error:
        _discard_partial_backup(attempt, error, created_identity)
        raise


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


def _link_destination(
    attempt: _BackupAttempt,
    *,
    source_stat: os.stat_result,
) -> _BackupCreation:
    """Hard-link *destination* to *backup* below *parent_fd*, or copy.

    The caller keeps the verified source descriptor open through validation.
    Its captured identity identifies a link even if both pathnames are replaced.
    A copy reads its signature and identity from the open sink descriptor.

    Parameters
    ----------
    attempt : _BackupAttempt
        Destination, backup name, verified parent, and creation callback.
    source_stat : os.stat_result
        Status read from the verified original's open descriptor. The caller
        keeps that descriptor open through creation and backup validation.

    Returns
    -------
    _BackupCreation
        The identity and signature of the pinned original or copied backup.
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
    return _BackupCreation(
        linked=True,
        signature=_signature_of(source_stat),
        identity=(source_stat.st_dev, source_stat.st_ino),
    )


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


def _require_created_backup_unchanged(
    attempt: _BackupAttempt,
    backup_stat: os.stat_result,
    created: _BackupCreation,
) -> _FileSignature:
    """Return the created backup's signature after confirming its entry.

    Returns
    -------
    _FileSignature
        The signature captured from the linked source or writing descriptor.

    Raises
    ------
    ValueError
        If the backup entry no longer matches the identity captured at creation.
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
