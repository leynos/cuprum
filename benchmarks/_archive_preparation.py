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
import stat
import typing as typ

from benchmarks._archive_backup_copy import (
    _BackupAttempt,
    _BackupCreation,
    _copy_destination,
    _require_created_backup_unchanged,
)
from benchmarks._archive_fs import identity
from benchmarks._archive_naming import random_sibling_name
from benchmarks._archive_state import (
    _PublishRecord,
    _signature_of,
)

_TEMP_ATTEMPTS = 8

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_naming import TokenFactory
    from benchmarks._archive_snapshot import _SnapshotBudget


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
    budget: _SnapshotBudget | None = None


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


def _require_backup_matches(
    file_stat: os.stat_result,
    *,
    attempt: _BackupAttempt,
) -> None:
    """Reject a snapshot that captured a different version of the destination.

    Raises
    ------
    ValueError
        If the snapshot is not a regular file or its size, modification time,
        and mode differ from the destination observed during preparation.
    """
    _require_regular_backup(file_stat, attempt.backup)
    if attempt.expected is None:
        return
    actual = _signature_of(file_stat)
    observed = (actual.size, actual.mtime_ns, actual.mode)
    recorded = (
        attempt.expected.size,
        attempt.expected.mtime_ns,
        attempt.expected.mode,
    )
    if observed != recorded:
        msg = f"destination changed while it was being backed up: {attempt.destination}"
        raise ValueError(msg)


def _prepare_backup(request: _BackupRequest) -> None:
    """Create and validate a destination-local snapshot through its parent fd.

    A destination with no recorded signature is new, so nothing is taken. The
    parent descriptor is the one verified during preparation, and every
    snapshot open, create, and sync stays relative to it.

    Parameters
    ----------
    request : _BackupRequest
        The verified parent descriptor, destination, publication record,
        reserved planned names, token source, and snapshot byte budget for one
        backup attempt.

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
        budget=request.budget,
    )
    _create_claimed_backup(attempt, request)


def _create_claimed_backup(
    attempt: _BackupAttempt,
    request: _BackupRequest,
) -> None:
    """Create, validate, and flush one claimed independent snapshot."""
    try:
        created = _copy_destination(attempt)
        _validate_claimed_backup(attempt, request.record, created)
    except BaseException as error:
        _preserve_or_release_claim(
            error,
            request,
            backup_name=attempt.backup_name,
            backup=attempt.backup,
        )
        raise


def _validate_claimed_backup(
    attempt: _BackupAttempt,
    record: _PublishRecord,
    created: _BackupCreation,
) -> None:
    """Record a completed snapshot only after matching its creation identity."""
    backup_stat = os.stat(
        attempt.backup_name,
        dir_fd=attempt.parent_fd,
        follow_symlinks=False,
    )
    # The snapshot was flushed and closed before this check; the entry must
    # still match the identity captured by the writing descriptor so a
    # substituted name never becomes ours.
    signature = _require_created_backup_unchanged(attempt, backup_stat, created)
    if attempt.destination in record.backups:
        if created.evidence is None:
            msg = f"snapshot evidence unavailable: {attempt.backup}"
            raise ValueError(msg)
        record.backup_signatures[attempt.destination] = signature
        record.snapshot_evidence[attempt.destination] = created.evidence
    _require_backup_matches(backup_stat, attempt=attempt)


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
        record.snapshot_evidence.pop(destination, None)
