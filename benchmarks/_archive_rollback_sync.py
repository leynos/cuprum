"""Verified directory durability syncs for benchmark artefact rollback.

A rollback directory is synced only through a descriptor that still has the
identity recorded when publication changed it. The output root is synced
through its pinned descriptor; nested directories are reopened from that root
without following links and verified before syncing. A directory whose
identity cannot be established fails its sync, so the backups protecting its
restored files are retained and recovery reports incompletion.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_state import _record_unique_identity
from benchmarks._archive_sync import _sync_directory_descriptor
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import pathlib as pth

    from benchmarks._archive_state import (
        _PublishRecord,
        _RecoveryContext,
        _RollbackState,
    )


def _affected_in(state: _RollbackState, directory: pth.Path) -> set[pth.Path]:
    """Return destinations whose parent is *directory*."""
    return {
        destination for destination in state.changed if destination.parent == directory
    }


def _mark_unresolved(state: _RollbackState, affected: set[pth.Path]) -> None:
    """Record *affected* destinations as neither failed nor resolved."""
    state.failed.update(affected)
    state.resolved.difference_update(affected)


def _fail_directory_sync(
    state: _RollbackState,
    directory: pth.Path,
    failure: BaseException,
) -> None:
    """Record a directory's failed probe or sync and its affected restores."""
    state.failures.append(failure)
    _mark_unresolved(state, _affected_in(state, directory))


def _rollback_directory_identities(
    record: _PublishRecord,
    context: _RecoveryContext,
    state: _RollbackState,
) -> tuple[dict[pth.Path, tuple[int, int]], set[pth.Path]]:
    """Collect the verified identity of every rollback-relevant directory."""
    identities: dict[pth.Path, tuple[int, int]] = {}
    conflicts: set[pth.Path] = set()
    collector = _DirectoryIdentityCollector(identities, state, conflicts)
    collector.add(
        context.output_root, context.output_root_identity, "rollback directory"
    )
    for directory, expected in record.published_parents.items():
        collector.add(directory, expected, "destination directory")
    for directory, expected in record.created.items():
        if expected is not None:
            collector.add(directory, expected, "created directory")
        parent_expected = record.created_parents.get(directory)
        if parent_expected is not None:
            collector.add(directory.parent, parent_expected, "created directory parent")
    for destination, expected in record.backup_parents.items():
        collector.add(destination.parent, expected, "backup directory")
    return identities, conflicts


@dc.dataclass(slots=True)
class _DirectoryIdentityCollector:
    """Collect directory identities and isolate conflicts to their owners."""

    identities: dict[pth.Path, tuple[int, int]]
    state: _RollbackState
    conflicts: set[pth.Path]

    def add(
        self,
        directory: pth.Path,
        expected: tuple[int, int],
        subject: str,
    ) -> None:
        """Record one directory identity without blocking unrelated directories."""
        try:
            _record_unique_identity(
                self.identities,
                directory,
                expected,
                subject=subject,
            )
        except OSError as exc:
            self.conflicts.add(directory)
            self.state.failures.append(exc)
            affected = _affected_in(self.state, directory)
            self.state.failed.update(affected)
            self.state.resolved.difference_update(affected)


def _require_directory_identity(
    descriptor: int | None,
    expected: tuple[int, int],
    directory: pth.Path,
) -> int:
    """Return *descriptor* after checking it still names *directory*."""
    if descriptor is None:
        msg = f"rollback directory is missing: {directory}"
        raise OSError(errno.ENOENT, msg, str(directory))
    if identity(descriptor) != expected:
        msg = f"rollback directory changed before sync: {directory}"
        raise OSError(errno.ESTALE, msg, str(directory))
    return descriptor


def _sync_verified_directory(
    state: _RollbackState,
    directory: pth.Path,
    context: _RecoveryContext,
    expected: tuple[int, int],
) -> None:
    """Sync one rollback directory through its identity-verified descriptor."""
    try:
        if directory == context.output_root:
            descriptor = _require_directory_identity(
                context.output_root_fd,
                expected,
                directory,
            )
            _sync_directory_descriptor(descriptor, directory=directory)
        else:
            relative = directory.relative_to(context.output_root)
            with open_existing_parent(
                context.output_root_fd,
                relative.parts,
                destination=directory,
            ) as opened:
                descriptor = _require_directory_identity(
                    opened,
                    expected,
                    directory,
                )
                _sync_directory_descriptor(descriptor, directory=directory)
    except FileNotFoundError as exc:
        msg = f"rollback directory is no longer a directory: {directory}"
        failure = OSError(msg)
        failure.__cause__ = exc
        _fail_directory_sync(state, directory, failure)
        return
    except (OSError, ValueError) as exc:
        _fail_directory_sync(state, directory, exc)
        return
    state.synced.add(directory)


def _sync_rollback_directories(
    record: _PublishRecord,
    state: _RollbackState,
    context: _RecoveryContext,
) -> None:
    """Sync every directory changed by rollback, recording sync failures.

    The pass records which directories are durable in ``state.synced``; it
    performs no cleanup, so an interruption leaves every backup in place.
    """
    try:
        identities, conflicts = _rollback_directory_identities(record, context, state)
        directories = {destination.parent for destination in state.changed}
        directories.update(directory.parent for directory in record.created)
        ordered = sorted(
            directories,
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in ordered:
            expected = None if directory in conflicts else identities.get(directory)
            if expected is None:
                msg = f"rollback directory identity was never recorded: {directory}"
                failure = OSError(errno.ESTALE, msg, str(directory))
                _fail_directory_sync(state, directory, failure)
                continue
            _sync_verified_directory(state, directory, context, expected)
    except BaseException as exc:
        # An interrupt is not an ordinary failure: every restored destination
        # whose directory has not completed its sync must be reported. This
        # handler spans the whole pass, so an interrupt raised while the
        # directory set is being built is covered too. Directories that did
        # complete are recorded in `state.synced` and stay resolved.
        state.failures.append(exc)
        unsynced = {
            destination
            for destination in state.changed
            if destination.parent not in state.synced
        }
        _mark_unresolved(state, unsynced)
        state.restored.difference_update(unsynced)
        raise
