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
    _link_destination,
    _require_created_backup_unchanged,
    _require_original_source,
    _sync_file,
)
from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_leaf import open_regular_at
from benchmarks._archive_naming import random_sibling_name
from benchmarks._archive_state import (
    _FileSignature,
    _PublishRecord,
    _signature_of,
)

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
        source_fd, source_stat = open_regular_at(
            attempt.parent_fd,
            attempt.destination.name,
            destination=attempt.destination,
        )
        with closing_descriptor(source_fd):
            _require_original_source(attempt.destination, source_stat, attempt.expected)
            created = _link_destination(attempt, source_stat=source_stat)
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
    """Record and flush a backup only after matching its creation identity."""
    backup_stat = os.stat(
        attempt.backup_name,
        dir_fd=attempt.parent_fd,
        follow_symlinks=False,
    )
    # The source descriptor stays pinned until this entry is checked against
    # its creation identity. A substituted name must never become ours.
    signature = _require_created_backup_unchanged(attempt, backup_stat, created)
    if attempt.destination in record.backups:
        record.backup_signatures[attempt.destination] = signature
        record.backup_linked[attempt.destination] = created.linked
    _require_backup_matches(
        backup_stat,
        attempt=attempt,
        linked=created.linked,
    )
    _sync_file(
        attempt.parent_fd,
        attempt.backup_name,
        destination=attempt.destination,
    )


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
