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
import secrets
import shutil
import stat
import typing as typ
from contextlib import suppress

from benchmarks._archive_exclusive import (
    _open_exclusive_at,
    apply_source_metadata,
)
from benchmarks._archive_leaf import open_regular_at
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


def random_sibling_name(
    suffix: str,
    *,
    token_factory: TokenFactory = secrets.token_hex,
) -> str:
    """Return one generated sibling basename with *suffix*.

    Parameters
    ----------
    suffix : str
        Suffix appended to the generated basename.
    token_factory : collections.abc.Callable[[int], str]
        Source of the random token. The default is ``secrets.token_hex``;
        tests inject a deterministic source instead of stubbing randomness.

    Returns
    -------
    str
        A single-component basename.

    Raises
    ------
    ValueError
        If *token_factory* returns a value that is not one path component.
    """
    token = token_factory(8)
    if not _is_single_component(token):
        msg = f"token_factory returned a non-component suffix: {token!r}"
        raise ValueError(msg)
    return f".cuprum-{token}{suffix}"


def _is_single_component(token: str) -> bool:
    """Return whether *token* is one non-special path component."""
    if not token or token in {".", ".."}:
        return False
    return "/" not in token


def _exists_at(parent_fd: int, name: str) -> bool:
    """Return whether *name* is present below *parent_fd*."""
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return True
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


def _require_backup_matches(
    file_stat: os.stat_result,
    *,
    backup: pth.Path,
    destination: pth.Path,
    expected: _FileSignature | None,
) -> None:
    """Reject a backup that captured a different version of the destination.

    Raises
    ------
    ValueError
        If the backup is not a regular file or its identity differs from the
        destination observed during preparation.
    """
    if not stat.S_ISREG(file_stat.st_mode):
        msg = f"backup is not a regular file: {backup}"
        raise ValueError(msg)
    if expected is None:
        return
    actual = _signature_of(file_stat)
    matches = (
        actual.size == expected.size
        and actual.mtime_ns == expected.mtime_ns
        and actual.mode == expected.mode
    )
    # A copied backup has its own inode; only a hard link must share it.
    if file_stat.st_nlink > 1:
        matches = matches and actual.inode == expected.inode
    if not matches:
        msg = f"destination changed while it was being backed up: {destination}"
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
    try:
        source = os.fdopen(source_fd, "rb")
    except BaseException as error:
        try:
            os.close(source_fd)
        except OSError as close_error:
            error.add_note(f"descriptor {source_fd} could not be closed: {close_error}")
        raise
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
        try:
            with sink:
                shutil.copyfileobj(source, sink, length=_COPY_CHUNK_BYTES)
                sink.flush()
                # Apply the metadata read from the open source, so a path that
                # changes underneath the copy cannot contribute its mode or time.
                apply_source_metadata(attempt.backup, sink.fileno(), source_stat)
                os.fsync(sink.fileno())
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


def _link_destination(attempt: _BackupAttempt) -> None:
    """Hard-link *destination* to *backup* below *parent_fd*, or copy."""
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
    else:
        attempt.on_created()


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
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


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

    attempt = _BackupAttempt(
        parent_fd=parent_fd,
        destination=destination,
        backup_name=backup_name,
        backup=backup,
        expected=expected,
        on_created=claim,
    )
    try:
        _link_destination(attempt)
        backup_stat = os.stat(
            backup_name,
            dir_fd=parent_fd,
            follow_symlinks=False,
        )
        _require_backup_matches(
            backup_stat,
            backup=backup,
            destination=destination,
            expected=expected,
        )
        _sync_file(parent_fd, backup_name, destination=destination)
    except BaseException:
        # A partially copied backup stays registered so cleanup can retry; an
        # unclaimed candidate is never recorded in the first place.
        if destination not in record.backups or not _exists_at(parent_fd, backup_name):
            record.backups.pop(destination, None)
        raise
    if destination in record.backups:
        record.backup_signatures[destination] = _file_signature_of(
            parent_fd,
            backup_name,
        )


def _file_signature_of(parent_fd: int, backup_name: str) -> _FileSignature:
    """Return the recorded signature of the created backup."""
    status = os.stat(backup_name, dir_fd=parent_fd, follow_symlinks=False)
    return _signature_of(status)
