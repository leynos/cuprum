"""Destination-local backup preparation for benchmark artefact publication.

A backup is prepared beside each existing destination through the destination
parent's verified directory descriptor, so a later atomic restore stays on the
destination's filesystem and no lookup can be redirected after preflight. Each
backup is validated against the version observed during preparation, flushed
before the first replacement, and recorded before a failure can strand it.
"""

from __future__ import annotations

import dataclasses as dc
import os
import shutil
import stat
import typing as typ
from contextlib import suppress

from benchmarks._archive_exclusive import (
    _open_exclusive_at,
    apply_source_metadata,
)
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
    open_file_descriptor,
)
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_naming import random_sibling_name
from benchmarks._archive_state import (
    _FileSignature,
    _PublishRecord,
    _signature_of,
)

_COPY_CHUNK_BYTES = 64 * 1024
_TEMP_ATTEMPTS = 8

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

#: Source of generated sibling basenames; *n* is the requested hex length.
type TokenFactory = cabc.Callable[[int], str]


@dc.dataclass(frozen=True, slots=True)
class _SiblingRequest:
    """Identify one temporary sibling basename to allocate."""

    parent_fd: int
    destination: pth.Path
    suffix: str
    reserved: frozenset[str]
    token_factory: TokenFactory


@dc.dataclass(frozen=True, slots=True)
class _BackupRequest:
    """Describe one destination-local backup to prepare."""

    parent_fd: int
    destination: pth.Path
    record: _PublishRecord
    reserved: frozenset[str]
    token_factory: TokenFactory


@dc.dataclass(frozen=True, slots=True)
class _BackupAttempt:
    """Describe one destination-local backup attempt through a parent fd."""

    parent_fd: int
    destination: pth.Path
    backup_name: str
    backup: pth.Path
    expected: _FileSignature | None
    on_created: cabc.Callable[[], None]


def _exists_at(parent_fd: int, name: str) -> bool:
    """Return whether *name* is present below *parent_fd*.

    Returns
    -------
    bool
        Whether the entry exists, without following links.
    """
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _vacant_sibling_name(request: _SiblingRequest) -> str:
    """Return an unoccupied sibling basename beside the request's destination.

    Returns
    -------
    str
        A generated basename that is neither reserved nor already present.

    Raises
    ------
    ValueError
        If no vacant, unreserved name could be found within the attempt budget.
    """
    for _ in range(_TEMP_ATTEMPTS):
        name = random_sibling_name(
            request.suffix,
            token_factory=request.token_factory,
        )
        if name in request.reserved:
            continue
        if not _exists_at(request.parent_fd, name):
            return name
    msg = f"cannot create a temporary path beside {request.destination}"
    raise ValueError(msg)


def _require_regular_backup(file_stat: os.stat_result, backup: pth.Path) -> None:
    """Reject a backup path that is not a regular file."""
    if not stat.S_ISREG(file_stat.st_mode):
        msg = f"backup is not a regular file: {backup}"
        raise ValueError(msg)


def _backup_matches(
    file_stat: os.stat_result,
    expected: _FileSignature,
    *,
    linked: bool,
) -> bool:
    """Report whether the backup matches the recorded destination."""
    actual = _signature_of(file_stat)
    if linked:
        return actual == expected
    observed = (actual.size, actual.mtime_ns, actual.mode)
    recorded = (expected.size, expected.mtime_ns, expected.mode)
    return observed == recorded


def _require_backup_matches(
    file_stat: os.stat_result,
    *,
    attempt: _BackupAttempt,
    linked: bool,
) -> None:
    """Reject a backup that captured a different version of the destination.

    Raises
    ------
    ValueError
        If the backup is not a regular file or its identity differs from the
        destination observed during preparation.
    """
    _require_regular_backup(file_stat, attempt.backup)
    if attempt.expected is not None and not _backup_matches(
        file_stat,
        attempt.expected,
        linked=linked,
    ):
        msg = f"destination changed while it was being backed up: {attempt.destination}"
        raise ValueError(msg)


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


def _copy_to_backup(attempt: _BackupAttempt) -> None:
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
            try:
                with closing_descriptor(sink_fd), sink:
                    shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
                    sink.flush()
                    # Apply the metadata read from the open source, so a path
                    # that changes underneath cannot contribute its mode or time.
                    apply_source_metadata(attempt.backup, sink_fd, source_stat)
                    os.fsync(sink_fd)
            except BaseException:
                with suppress(OSError):
                    os.unlink(attempt.backup_name, dir_fd=attempt.parent_fd)
                raise


def _copy_destination(attempt: _BackupAttempt) -> None:
    """Copy *destination* to *backup* with bounded memory and metadata."""
    try:
        _copy_to_backup(attempt)
    except OSError as exc:
        msg = f"cannot preserve existing destination {attempt.destination}: copy failed"
        raise ValueError(msg) from exc


def _link_destination(attempt: _BackupAttempt) -> bool:
    """Hard-link *destination* to *backup* below *parent_fd*, or copy.

    Returns
    -------
    bool
        ``True`` when the backup shares the destination's inode, ``False``
        when it is a copy with its own inode.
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
        _copy_destination(attempt)
        return False
    attempt.on_created()
    return True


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


def _prepare_backup(request: _BackupRequest) -> None:
    """Create and validate a destination-local backup through its parent fd.

    A destination with no recorded signature is new, so nothing is taken. The
    parent descriptor is the one verified during preparation, and every backup
    link, open, create, and sync stays relative to it.

    Parameters
    ----------
    request : _BackupRequest
        The verified parent descriptor, destination, publication record,
        reserved planned names, and token source for one backup attempt.

    Raises
    ------
    ValueError
        If the destination changed while being backed up, a planned
        destination would be reclaimed, or the copy could not complete.
    OSError
        If the backup cannot be created or flushed.
    """  # ruff: ignore[docstring-extraneous-exception] - callers surface these errors.
    parent_fd = request.parent_fd
    destination = request.destination
    record = request.record
    expected = record.expected.get(destination)
    if expected is None:
        return
    backup_name = _vacant_sibling_name(
        _SiblingRequest(
            parent_fd=parent_fd,
            destination=destination,
            suffix=".backup",
            reserved=request.reserved,
            token_factory=request.token_factory,
        )
    )
    backup = destination.parent / backup_name

    def claim() -> None:
        """Claim the backup path once this run has created it."""
        record.backups[destination] = backup
        record.backup_parents[destination] = identity(parent_fd)

    attempt = _BackupAttempt(
        parent_fd=parent_fd,
        destination=destination,
        backup_name=backup_name,
        backup=backup,
        expected=expected,
        on_created=claim,
    )
    _create_claimed_backup(attempt, request)


def _create_claimed_backup(
    attempt: _BackupAttempt,
    request: _BackupRequest,
) -> None:
    """Create, identify, validate, and sync one claimed backup."""
    try:
        linked = _link_destination(attempt)
        backup_stat = os.stat(
            attempt.backup_name,
            dir_fd=attempt.parent_fd,
            follow_symlinks=False,
        )
        # Record the identity from the stat that validation examines so a
        # rejected backup is still identified for cleanup, and a replacement
        # cannot slip a fresh stat between validation and recording.
        record = request.record
        if attempt.destination in record.backups:
            record.backup_signatures[attempt.destination] = _signature_of(backup_stat)
            record.backup_linked[attempt.destination] = linked
        _require_backup_matches(
            backup_stat,
            attempt=attempt,
            linked=linked,
        )
        _sync_file(
            attempt.parent_fd,
            attempt.backup_name,
            destination=attempt.destination,
        )
    except BaseException as error:
        _preserve_or_release_claim(
            error,
            request,
            backup_name=attempt.backup_name,
            backup=attempt.backup,
        )
        raise


def _preserve_or_release_claim(
    error: BaseException,
    request: _BackupRequest,
    *,
    backup_name: str,
    backup: pth.Path,
) -> None:
    """Drop a claimed backup only when its absence is actually observed."""
    destination = request.destination
    record = request.record
    if destination not in record.backups:
        return
    try:
        present = _exists_at(request.parent_fd, backup_name)
    except OSError as inspection_error:
        error.add_note(
            f"backup {backup} presence could not be inspected: {inspection_error}"
        )
        return
    if not present:
        record.backups.pop(destination, None)
        record.backup_parents.pop(destination, None)
        record.backup_signatures.pop(destination, None)
        record.backup_linked.pop(destination, None)
