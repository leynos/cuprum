"""Rollback phase of the benchmark artefact publication transaction.

:mod:`benchmarks._archive_commit` backs up every destination it is about to
replace and records the ownership signature each rename publishes. When a step
fails, this module restores or removes every destination this run replaced:
a backed-up destination is restored from its backup, and a destination that did
not exist before is removed.

Rollback refuses to touch a path another writer has taken. One that cannot
finish retains the staging directory with a recovery manifest, records the
unresolved outputs, and raises :class:`RollbackIncompleteError` chained to the
original failure.

Ownership is inferred from signatures, so a destination whose own inode was
replaced by the staged payload is restored atomically: the backup is copied to
a sibling and renamed into place, never held open while the path is unlinked.

The ownership recheck and the destructive step it guards are separate system
calls, so a writer that acts between them can still lose its file; that
interval is outside the guarantee. A hard-linked backup also shares its inode
with the destination at the moment it is taken, so a writer that rewrites the
destination in place can alter the backup too; see
[#855](https://github.com/leynos/cuprum/issues/855).
"""

from __future__ import annotations

import dataclasses as dc
import os
import secrets
import shutil
import typing as typ

from benchmarks._archive_durability import (
    _sync_rollback_directories,
    finalize_recovery,
)
from benchmarks._archive_exclusive import (
    _open_exclusive,
    apply_source_metadata,
)
from benchmarks._archive_fs import (
    closing_descriptor,
    identity,
    open_file_descriptor,
)
from benchmarks._archive_leaf import open_regular_path
from benchmarks._archive_ownership import (
    _classify_ownership,
    _discard_restore_temporary,
    _OwnershipRecheck,
    _replace_path,
    _still_owned,
)
from benchmarks._archive_preparation import (
    _COPY_CHUNK_BYTES,
    random_sibling_name,
)
from benchmarks._archive_recovery import (
    RollbackIncompleteError,
    raise_incomplete,
)
from benchmarks._archive_state import (
    _file_signature,
    _PublishRecord,
    _RecoveryContext,
    _RollbackState,
    _signature_of,
)

__all__ = [
    "RollbackIncompleteError",
    "recover_publication",
]

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature

    type TokenFactory = cabc.Callable[[int], str]

#: Suffix of the sibling an atomic restore renames onto its destination.
_RESTORE_SUFFIX = ".restore"
#: Attempts at a vacant restore sibling before the restore is abandoned.
_RESTORE_ATTEMPTS = 8


@dc.dataclass(frozen=True, slots=True)
class _RollbackPass:
    """Inputs and outcomes for one rollback pass."""

    published: cabc.Mapping[pth.Path, _FileSignature | None]
    previous: cabc.Mapping[pth.Path, _FileSignature | None]
    backups: cabc.Mapping[pth.Path, pth.Path]
    state: _RollbackState
    token_factory: TokenFactory = secrets.token_hex
    backup_signatures: cabc.Mapping[pth.Path, _FileSignature] = dc.field(
        default_factory=dict
    )


def _restore_temporary(
    destination: pth.Path,
    *,
    token_factory: TokenFactory = secrets.token_hex,
) -> pth.Path | None:
    """Return a free sibling that an atomic restore can rename into place."""
    for _ in range(_RESTORE_ATTEMPTS):
        candidate = destination.parent / random_sibling_name(
            _RESTORE_SUFFIX,
            token_factory=token_factory,
        )
        try:
            candidate.lstat()
        except FileNotFoundError:
            return candidate
    return None


def _copy_with_metadata(
    source: pth.Path,
    sink: typ.IO[bytes],
    *,
    path: pth.Path,
    expected: _FileSignature | None,
) -> None:
    """Copy *source* into *sink*, then apply and flush the source's metadata.

    Raises
    ------
    ValueError
        If *expected* is unavailable or does not match the opened backup's
        signature.
    """
    descriptor, source_stat = open_regular_path(source)
    with (
        closing_descriptor(descriptor),
        open_file_descriptor(descriptor, mode="rb") as stream,
    ):
        if expected is None:
            msg = f"backup signature unavailable for restore: {source}"
            raise ValueError(msg)
        if _signature_of(source_stat) != expected:
            msg = f"backup changed before restore: {source}"
            raise ValueError(msg)
        shutil.copyfileobj(stream, sink, length=_COPY_CHUNK_BYTES)
        sink.flush()
        apply_source_metadata(path, sink.fileno(), source_stat)
        os.fsync(sink.fileno())


def _record_lost_ownership(
    destination: pth.Path,
    recheck: _OwnershipRecheck,
    state: _RollbackState,
) -> None:
    """Record a failed ownership recheck against *state*."""
    if recheck.error is not None:
        state.failures.append(recheck.error)
    if recheck.state == "unknown":
        state.unknown.add(destination)
    state.failed.add(destination)


def _recheck_owned(
    destination: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> bool:
    """Return whether ownership still holds, recording a failure when not."""
    recheck = _still_owned(destination, signature)
    if recheck.is_owned:
        return True
    _record_lost_ownership(destination, recheck, state)
    return False


def _require_restore_temporary(
    destination: pth.Path,
    token_factory: TokenFactory,
) -> pth.Path:
    """Return a free restore temporary or raise when none is available."""
    temporary = _restore_temporary(destination, token_factory=token_factory)
    if temporary is None:
        msg = f"cannot find a free restore temporary for {destination}"
        raise OSError(msg)
    return temporary


def _restore_backup(
    destination: pth.Path,
    backup: pth.Path,
    signature: _FileSignature | None,
    rollback: _RollbackPass,
) -> None:
    """Restore *backup* over *destination* without consuming the backup."""
    state = rollback.state
    created = False
    temporary: pth.Path | None = None
    claimed: tuple[int, int] | None = None

    def claim() -> None:
        """Record that the restore temporary exists and must be cleaned up."""
        nonlocal created
        created = True

    try:
        temporary = _require_restore_temporary(
            destination,
            rollback.token_factory,
        )
        # Ownership is recorded as soon as the exclusive open returns, before
        # the backup opens, so a backup-open failure still leaves it tracked.
        sink = _open_exclusive(temporary, on_created=claim)
        sink_fd = sink.fileno()
        with closing_descriptor(sink_fd), sink:
            claimed = identity(sink_fd)
            _copy_with_metadata(
                backup,
                sink,
                path=temporary,
                expected=rollback.backup_signatures.get(destination),
            )
        if _recheck_owned(destination, signature, state):
            _replace_path(temporary, destination)
            created = False
            state.restored.add(destination)
    except (OSError, ValueError) as exc:
        state.failures.append(exc)
        state.failed.add(destination)
    finally:
        if created and temporary is not None:
            _discard_restore_temporary(
                temporary,
                state,
                expected=claimed,
            )


def _collect_unlink_failure(
    destination: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
) -> None:
    """Unlink *destination* when ownership still holds, recording failures."""
    try:
        if not _recheck_owned(destination, signature, state):
            return
        destination.unlink(missing_ok=True)
    except OSError as exc:
        state.failures.append(exc)
        state.removals.add(destination)
        state.failed.add(destination)


def _undo_owned_output(
    destination: pth.Path,
    backup: pth.Path | None,
    signature: _FileSignature | None,
    rollback: _RollbackPass,
) -> None:
    """Restore the backup or remove a published file this run still owns."""
    if backup is None:
        _collect_unlink_failure(destination, signature, rollback.state)
    else:
        _restore_backup(destination, backup, signature, rollback)


def _rollback_one(
    destination: pth.Path,
    signature: _FileSignature | None,
    rollback: _RollbackPass,
) -> None:
    """Classify and settle one published destination."""
    state = rollback.state
    try:
        current_signature = _file_signature(destination, follow_symlinks=False)
    except OSError as exc:
        state.failures.append(exc)
        state.unknown.add(destination)
        state.failed.add(destination)
        return
    outcome = _classify_ownership(
        current_signature,
        signature,
        rollback.previous.get(destination),
        has_backup=destination in rollback.backups,
    )
    match outcome:
        case "owned":
            _undo_owned_output(
                destination,
                rollback.backups.get(destination),
                signature,
                rollback,
            )
            state.changed.add(destination)
        case "foreign":
            # Another writer owns the path; keep the backup and report it.
            msg = f"cannot establish ownership of {destination}; backup retained"
            state.failures.append(OSError(msg))
            state.failed.add(destination)
        case "absent" if current_signature is not None:
            # A foreign file is present where this run expected to remove its
            # own output; leave it untouched and report it.
            msg = (
                f"cannot establish ownership of {destination}; "
                "foreign file left in place"
            )
            state.failures.append(OSError(msg))
            state.failed.add(destination)
        case "unchanged" | "absent":
            pass
    if destination not in state.failed:
        state.resolved.add(destination)


def _rollback_outputs(rollback: _RollbackPass) -> None:
    """Restore or remove this run's files, recording any failures."""
    for destination, signature in reversed(list(rollback.published.items())):
        _rollback_one(destination, signature, rollback)


def recover_publication(
    record: _PublishRecord,
    *,
    context: _RecoveryContext,
    token_factory: TokenFactory = secrets.token_hex,
) -> None:
    """Roll back publication, retaining staging when recovery is incomplete.

    Parameters
    ----------
    record : _PublishRecord
        Publication record carrying the backups, ownership signatures, and
        created directories observed before the failure.
    context : _RecoveryContext
        The staging tree, output root, and originating failure to report
        against.
    token_factory : TokenFactory
        Source of generated restore-temporary basenames.

    Raises
    ------
    RollbackIncompleteError
        If any destination could not be settled, or an interruption stopped
        recovery. Staging and the manifests that describe it are retained.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by raise_incomplete.
    state = _RollbackState()
    rollback = _RollbackPass(
        published=record.published,
        previous=record.previous,
        backups=record.backups,
        state=state,
        token_factory=token_factory,
        backup_signatures=record.backup_signatures,
    )
    try:
        _rollback_outputs(rollback)
    except BaseException as rollback_error:  # ruff: ignore[blind-except] - must retain staging.
        state.failures.append(rollback_error)
        try:
            _sync_rollback_directories(record, state, context)
        except BaseException as sync_error:  # ruff: ignore[blind-except] - must retain staging.
            state.failures.append(sync_error)
        raise_incomplete(record, state, context)
    finalize_recovery(record, state, context)
