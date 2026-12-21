"""Restore or remove published outputs after a failed artefact commit.

Rollback uses recorded signatures and verified parents through the pinned root.
Its rechecks and mutations are separate calls, so writers can act between them.
It retains staging when recovery is incomplete and chains
``RollbackIncompleteError`` to the original failure.
"""

from __future__ import annotations

import dataclasses as dc
import os
import typing as typ

from benchmarks._archive_durability import finalize_recovery
from benchmarks._archive_exclusive import _open_exclusive_at
from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_ownership import (
    _classify_ownership,
    _discard_restore_temporary,
    _OwnershipRecheck,
    _RestoreTemporary,
    _still_owned,
    leaf_signature,
)
from benchmarks._archive_recovery import (
    RollbackIncompleteError,
    persist_incomplete_recovery,
)
from benchmarks._archive_restore import (
    _BackupRead,
    _copy_with_metadata,
    _replace_entry,
    _require_backup_parent,
    _require_restore_name,
    _UndoTarget,
    _unlink_entry,
    _verified_destination_parent,
)
from benchmarks._archive_rollback_sync import _sync_rollback_directories
from benchmarks._archive_state import (
    _FileSignature,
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

    #: Shared source for backup, restore-temporary, and manifest names.
    type TokenFactory = cabc.Callable[[int], str]


@dc.dataclass(frozen=True, slots=True)
class _RollbackPass:
    """Inputs and outcomes for one rollback pass."""

    published: cabc.Mapping[pth.Path, _FileSignature | None]
    previous: cabc.Mapping[pth.Path, _FileSignature | None]
    backups: cabc.Mapping[pth.Path, pth.Path]
    state: _RollbackState
    output_root: pth.Path
    output_fd: int
    token_factory: TokenFactory
    backup_signatures: cabc.Mapping[pth.Path, _FileSignature] = dc.field(
        default_factory=dict
    )
    published_parents: cabc.Mapping[pth.Path, tuple[int, int]] = dc.field(
        default_factory=dict
    )
    backup_parents: cabc.Mapping[pth.Path, tuple[int, int]] = dc.field(
        default_factory=dict
    )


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
    *,
    parent_fd: int,
) -> bool:
    """Return whether ownership still holds, recording a failure when not."""
    recheck = _still_owned(
        parent_fd,
        destination.name,
        destination=destination,
        signature=signature,
    )
    if recheck.state == "absent":
        recheck = _OwnershipRecheck(
            "changed",
            OSError(f"destination changed during rollback: {destination}"),
        )
    if recheck.is_owned:
        return True
    _record_lost_ownership(destination, recheck, state)
    return False


@dc.dataclass(slots=True)
class _RestoreAttempt:
    """One restore attempt, tracking its temporary until it is settled."""

    target: _UndoTarget
    rollback: _RollbackPass
    created: bool = False
    temporary: _RestoreTemporary | None = None
    temporary_name: str | None = None
    temporary_signature: _FileSignature | None = None

    def stage(self) -> None:
        """Create and fill the restore temporary beside its destination."""
        target = self.target
        backup = target.backup
        if backup is None:
            msg = f"backup missing for restore: {target.destination}"
            raise ValueError(msg)
        if backup.parent != target.destination.parent:
            msg = f"backup is not beside its destination: {backup}"
            raise ValueError(msg)
        _require_backup_parent(self.rollback, target.destination, target.parent_fd)
        temporary_name = _require_restore_name(
            target.parent_fd,
            self.rollback.token_factory,
            target.destination,
        )
        temporary_path = target.destination.parent / temporary_name

        def claim() -> None:
            """Record the created name before reading its identity."""
            self.created = True
            self.temporary_name = temporary_name
            self.temporary = _RestoreTemporary(
                parent_fd=target.parent_fd,
                name=temporary_name,
                destination=temporary_path,
                expected=None,
            )

        # Ownership is recorded as soon as the exclusive open returns, before
        # the backup opens, so a backup-open failure still leaves it tracked.
        sink = _open_exclusive_at(
            target.parent_fd,
            temporary_name,
            on_created=claim,
            backup=temporary_path,
        )
        sink_fd = sink.fileno()
        with closing_descriptor(sink_fd), sink:
            claimed = identity(sink_fd)
            self.temporary_name = temporary_name
            self.temporary = _RestoreTemporary(
                parent_fd=target.parent_fd,
                name=temporary_name,
                destination=temporary_path,
                expected=claimed,
            )
            source = _BackupRead(
                parent_fd=target.parent_fd,
                name=backup.name,
                path=backup,
                expected=self.rollback.backup_signatures.get(target.destination),
            )
            _copy_with_metadata(source, sink, temporary=temporary_path)
            self.temporary_signature = _signature_of(os.fstat(sink_fd))

    def verify(self) -> None:
        """Reject a restore temporary replaced before its rename."""
        target = self.target
        temporary = self.temporary
        if temporary is None or self.temporary_name is None:
            msg = f"restore temporary unavailable for {target.destination}"
            raise ValueError(msg)
        if (
            leaf_signature(target.parent_fd, self.temporary_name)
            != self.temporary_signature
        ):
            msg = f"restore temporary changed before rename: {temporary.destination}"
            raise ValueError(msg)

    def run(self) -> None:
        """Stage, recheck ownership, verify, and atomically restore the backup."""
        self.stage()
        target = self.target
        if not _recheck_owned(
            target.destination,
            target.signature,
            self.rollback.state,
            parent_fd=target.parent_fd,
        ):
            return
        self.verify()
        if self.temporary_name is None:
            msg = f"restore temporary unavailable for {target.destination}"
            raise ValueError(msg)
        _replace_entry(target.parent_fd, self.temporary_name, target.destination)
        self.created = False
        self.rollback.state.restored.add(target.destination)


def _restore_backup(target: _UndoTarget, rollback: _RollbackPass) -> None:
    """Restore *target*'s backup over its destination without consuming it."""
    attempt = _RestoreAttempt(target=target, rollback=rollback)
    try:
        attempt.run()
    except (OSError, ValueError) as exc:
        if attempt.temporary is not None and attempt.temporary.expected is None:
            exc.add_note(
                f"restore temporary retained because its identity is unknown: "
                f"{attempt.temporary.destination}"
            )
        rollback.state.failures.append(exc)
        rollback.state.failed.add(target.destination)
    finally:
        if attempt.created and attempt.temporary is not None:
            _discard_restore_temporary(attempt.temporary, rollback.state)


def _collect_unlink_failure(
    destination: pth.Path,
    signature: _FileSignature | None,
    state: _RollbackState,
    *,
    parent_fd: int,
) -> None:
    """Unlink *destination* when ownership still holds, recording failures."""
    try:
        recheck = _still_owned(
            parent_fd,
            destination.name,
            destination=destination,
            signature=signature,
        )
        if recheck.state == "absent":
            return
        if not recheck.is_owned:
            _record_lost_ownership(destination, recheck, state)
            return
        _unlink_entry(parent_fd, destination)
    except FileNotFoundError:
        return
    except OSError as exc:
        state.failures.append(exc)
        state.removals.add(destination)
        state.failed.add(destination)


def _undo_owned_output(target: _UndoTarget, rollback: _RollbackPass) -> None:
    """Restore the backup or remove a published file this run still owns."""
    if target.backup is None:
        _collect_unlink_failure(
            target.destination,
            target.signature,
            rollback.state,
            parent_fd=target.parent_fd,
        )
        return
    _restore_backup(target, rollback)


def _rollback_one(
    destination: pth.Path,
    signature: _FileSignature | None,
    rollback: _RollbackPass,
) -> None:
    """Classify and settle one published destination."""
    state = rollback.state
    try:
        with _verified_destination_parent(rollback, destination) as parent_fd:
            current_signature = leaf_signature(parent_fd, destination.name)
            outcome = _classify_ownership(
                current_signature,
                signature,
                rollback.previous.get(destination),
                has_backup=destination in rollback.backups,
            )
            match outcome:
                case "owned":
                    # Record the directory as changed before the destructive
                    # call, so an interruption after the unlink still syncs it
                    # and reports the destination unresolved.
                    state.changed.add(destination)
                    _undo_owned_output(
                        _UndoTarget(
                            destination=destination,
                            backup=rollback.backups.get(destination),
                            signature=signature,
                            parent_fd=parent_fd,
                        ),
                        rollback,
                    )
                case "foreign":
                    # Another writer owns the path; keep the backup and report it.
                    msg = (
                        f"cannot establish ownership of {destination}; backup retained"
                    )
                    state.failures.append(OSError(msg))
                    state.failed.add(destination)
                case "absent" if current_signature is not None:
                    # A foreign file is present where this run expected to remove
                    # its own output; leave it untouched and report it.
                    msg = (
                        f"cannot establish ownership of {destination}; "
                        "foreign file left in place"
                    )
                    state.failures.append(OSError(msg))
                    state.failed.add(destination)
                case "unchanged" | "absent":
                    pass
    except (OSError, ValueError) as exc:
        state.failures.append(exc)
        state.unknown.add(destination)
        state.failed.add(destination)
        return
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
    token_factory: TokenFactory | None = None,
) -> None:
    """Roll back publication, retaining staging when recovery is incomplete.

    Parameters
    ----------
    record : _PublishRecord
        Publication record carrying the backups, ownership signatures, parent
        identities, and created directories observed before the failure.
    context : _RecoveryContext
        The staging tree, output root, and originating failure to report
        against.
    token_factory : TokenFactory or None
        Optional override for generated restore-temporary and recovery-manifest
        names. When omitted, recovery uses the source already carried by
        *context*.

    Raises
    ------
    RollbackIncompleteError
        If any destination could not be settled, or an interruption stopped
        recovery. Staging and the manifests that describe it are retained.
    """  # ruff: ignore[docstring-extraneous-exception] - raised by this function.
    if token_factory is not None:
        context = dc.replace(context, token_factory=token_factory)
    state = _RollbackState()
    rollback = _RollbackPass(
        published=record.published,
        previous=record.previous,
        backups=record.backups,
        state=state,
        output_root=context.output_root,
        output_fd=context.output_root_fd,
        token_factory=context.token_factory,
        backup_signatures=record.backup_signatures,
        published_parents=record.published_parents,
        backup_parents=record.backup_parents,
    )
    try:
        _rollback_outputs(rollback)
    except BaseException as rollback_error:  # ruff: ignore[blind-except] - must retain staging.
        state.failures.append(rollback_error)
        try:
            _sync_rollback_directories(record, state, context)
        except BaseException as sync_error:  # ruff: ignore[blind-except] - must retain staging.
            state.failures.append(sync_error)
        error = persist_incomplete_recovery(record, state, context)
        raise error from context.cause
    finalize_recovery(record, state, context)
