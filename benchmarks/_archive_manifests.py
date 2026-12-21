"""Recovery manifests for staged benchmark artefact publication.

The backup manifest maps each destination-local backup to its output-relative
destination. When rollback is incomplete, an unresolved manifest records the
published files that could not be removed and the destinations whose
ownership could not be inspected. Both manifests live in the staging
directory, which is retained for manual recovery.

Every manifest operation is anchored to the pinned staging descriptor: the
manifest directory is opened without following links, and temporary files,
renames, and syncs all use that directory descriptor.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import json
import os
import stat
import typing as typ

from benchmarks._archive_fs import closing_descriptor, identity
from benchmarks._archive_manifest_directory import _MANIFEST_NAME, _UNRESOLVED_NAME
from benchmarks._archive_naming import TokenFactory, random_sibling_name
from benchmarks._archive_state import _signature_of
from benchmarks._archive_sync import _sync_directory_descriptor
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_state import _FileSignature


@dc.dataclass(frozen=True, slots=True)
class ManifestTarget:
    """The pinned output root and descriptors that make manifests durable.

    Attributes
    ----------
    output_root : pathlib.Path
        Resolved output directory used to render relative destinations.
    output_fd : int
        Borrowed descriptor pinned to *output_root*. Manifest durability
        syncs this descriptor rather than reopening the root by path.
    output_identity : tuple[int, int]
        Device and inode identity *output_fd* must still report.
    token_factory : TokenFactory
        Transaction-scoped source for validated manifest temporary names.
    """

    output_root: pth.Path
    output_fd: int
    output_identity: tuple[int, int]
    token_factory: TokenFactory


@dc.dataclass(frozen=True, slots=True)
class _BackupInspection:
    """Inputs for inspecting one retained recovery backup."""

    signature: _FileSignature | None
    signatures_recorded: bool
    target: ManifestTarget | None
    parent_identity: tuple[int, int] | None


@dc.dataclass(frozen=True, slots=True)
class UnresolvedDestinations:
    """Destination sets recorded in the unresolved recovery manifest.

    Attributes
    ----------
    removals : tuple[pathlib.Path, ...]
        Destinations whose removal from the output tree failed.
    unknown : tuple[pathlib.Path, ...]
        Destinations whose ownership could not be inspected.
    pending : tuple[pathlib.Path, ...]
        Published destinations the rollback did not settle.
    """

    removals: tuple[pth.Path, ...] = ()
    unknown: tuple[pth.Path, ...] = ()
    pending: tuple[pth.Path, ...] = ()


def _sync_manifest_descriptor(descriptor: int) -> None:
    """Sync a directory descriptor where the platform supports it."""
    if os.name == "nt":
        return
    os.fsync(descriptor)


def _discard_manifest_temporary(
    manifest_fd: int,
    temporary_name: str,
    error: BaseException,
) -> None:
    """Remove an owned manifest temporary, noting a failure on *error*."""
    try:
        os.unlink(temporary_name, dir_fd=manifest_fd)
    except FileNotFoundError:
        return
    except OSError as unlink_error:
        error.add_note(
            f"cannot remove manifest temporary {temporary_name!r}: {unlink_error}"
        )


def _write_json(
    manifest_fd: int,
    name: str,
    payload: cabc.Mapping[str, object],
    *,
    token_factory: TokenFactory,
) -> None:
    """Write *payload* through a validated, durable sibling name."""
    candidate = random_sibling_name(
        f".{name}",
        token_factory=token_factory,
    )
    owned_name: str | None = None
    try:
        descriptor = os.open(
            candidate,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=manifest_fd,
        )
        owned_name = candidate
        with (
            closing_descriptor(descriptor),
            os.fdopen(
                descriptor,
                "w",
                encoding="utf-8",
                closefd=False,
            ) as temporary,
        ):
            temporary.write(json.dumps(payload, indent=2, sort_keys=True))
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(
            owned_name,
            name,
            src_dir_fd=manifest_fd,
            dst_dir_fd=manifest_fd,
        )
        # The temporary name is vacant once the rename returns, so cleanup
        # must never touch an entry another writer places there afterwards.
        owned_name = None
        _sync_manifest_descriptor(manifest_fd)
    except BaseException as error:
        if owned_name is not None:
            _discard_manifest_temporary(manifest_fd, owned_name, error)
        raise


def _sync_manifest_root(target: ManifestTarget) -> None:
    """Sync the pinned output root, failing if its identity changed."""
    if identity(target.output_fd) != target.output_identity:
        msg = f"output directory changed before manifest sync: {target.output_root}"
        raise OSError(errno.ESTALE, msg, str(target.output_root))
    _sync_directory_descriptor(target.output_fd, directory=target.output_root)


def _sync_manifest_chain(
    manifest_fd: int,
    staging_fd: int,
    target: ManifestTarget,
) -> None:
    """Sync the directory descriptors that make a manifest reachable."""
    _sync_manifest_descriptor(manifest_fd)
    _sync_manifest_descriptor(staging_fd)
    _sync_manifest_root(target)


def _manifest_entries(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    output_root: pth.Path,
) -> dict[str, str]:
    """Render backups as output-relative destinations keyed by backup path."""
    return {
        str(backup): str(destination.relative_to(output_root))
        for destination, backup in backups.items()
    }


def write_backup_manifest(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    manifest_fd: int,
    staging_fd: int,
    target: ManifestTarget,
) -> None:
    """Record each destination-local recovery backup.

    The manifest directory must exist before writing. Recovery refreshes the
    record with the backups that remain.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destination paths mapped to their destination-local backups.
    manifest_fd : int
        Borrowed descriptor for the recovery-manifest directory.
    staging_fd : int
        Borrowed, readable descriptor for the staging directory.
    target : ManifestTarget
        Pinned output-root descriptor, identity, and transaction token source;
        destinations are relative to its path and durability syncs the descriptor.

    Raises
    ------
    OSError
        If writing, root validation, or a sync fails.
    ValueError
        If the token factory returns a suffix that is not one path component.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated write raises OSError.
    _write_json(
        manifest_fd,
        _MANIFEST_NAME,
        _manifest_entries(backups, output_root=target.output_root),
        token_factory=target.token_factory,
    )
    _sync_manifest_chain(manifest_fd, staging_fd, target)


def existing_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    signatures: cabc.Mapping[pth.Path, _FileSignature] | None = None,
    target: ManifestTarget | None = None,
    parent_identities: cabc.Mapping[pth.Path, tuple[int, int]] | None = None,
) -> tuple[dict[pth.Path, pth.Path], tuple[pth.Path, ...]]:
    """Split backups into confirmed-present ones and uninspectable ones.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their recovery backups.
    signatures : collections.abc.Mapping[pathlib.Path, _FileSignature] or None
        Recorded identity for each backup. When supplied, a backup that is no
        longer a regular file with that identity is uninspectable.
    target : ManifestTarget or None
        Pinned output root used for descriptor-relative inspection. Production
        recovery supplies this so path replacement cannot redirect a probe.
    parent_identities : collections.abc.Mapping[pathlib.Path, tuple[int, int]] or None
        Recorded identities for backup parent directories, keyed by destination.

    Returns
    -------
    tuple[dict[pathlib.Path, pathlib.Path], tuple[pathlib.Path, ...]]
        The backups confirmed present, and the destinations whose backups
        could not be inspected. A backup confirmed missing appears in neither
        list; an uninspectable one is never presented as present.
    """
    present: dict[pth.Path, pth.Path] = {}
    uninspectable: list[pth.Path] = []
    for destination, backup in backups.items():
        status = _backup_status(
            backup,
            _BackupInspection(
                signature=(signatures or {}).get(destination),
                signatures_recorded=signatures is not None,
                target=target,
                parent_identity=(parent_identities or {}).get(destination),
            ),
        )
        if status == "uninspectable":
            uninspectable.append(destination)
            continue
        if status == "present":
            present[destination] = backup
    return present, tuple(uninspectable)


def _backup_status(
    backup: pth.Path,
    inspection: _BackupInspection,
) -> typ.Literal["present", "missing", "uninspectable"]:
    """Classify one backup entry after checking its recorded identity."""
    try:
        file_stat = (
            _inspect_backup_by_path(backup)
            if inspection.target is None
            else _inspect_recorded_backup(
                backup,
                target=inspection.target,
                expected_parent=inspection.parent_identity,
            )
        )
    except (OSError, ValueError):
        return "uninspectable"
    if file_stat is None:
        return "missing"
    if not stat.S_ISREG(file_stat.st_mode):
        return "uninspectable"
    if inspection.signatures_recorded and inspection.signature != _signature_of(
        file_stat
    ):
        return "uninspectable"
    return "present"


def _inspect_backup_by_path(backup: pth.Path) -> os.stat_result | None:
    """Inspect an unanchored backup for pure path-based callers."""
    try:
        return backup.lstat()
    except FileNotFoundError:
        return None


def _inspect_recorded_backup(
    backup: pth.Path,
    *,
    target: ManifestTarget,
    expected_parent: tuple[int, int] | None,
) -> os.stat_result | None:
    """Inspect one backup only through its recorded directory identity."""
    relative = _relative_recorded_backup(backup, target, expected_parent)
    with open_existing_parent(
        target.output_fd,
        relative.parts[:-1],
        destination=backup,
    ) as parent_fd:
        if parent_fd is None or identity(parent_fd) != expected_parent:
            raise OSError(errno.ESTALE, f"backup parent changed: {backup.parent}")
        return _stat_backup_entry(parent_fd, relative.parts[-1])


def _relative_recorded_backup(
    backup: pth.Path,
    target: ManifestTarget,
    expected_parent: tuple[int, int] | None,
) -> pth.Path:
    """Validate the output root and return a recorded backup's relative path."""
    if expected_parent is None:
        raise OSError(errno.ESTALE, f"backup parent identity unavailable: {backup}")
    if identity(target.output_fd) != target.output_identity:
        raise OSError(errno.ESTALE, f"output directory changed: {target.output_root}")
    try:
        return backup.relative_to(target.output_root)
    except ValueError as exc:
        raise OSError(errno.EINVAL, f"backup is outside output root: {backup}") from exc


def _stat_backup_entry(parent_fd: int, name: str) -> os.stat_result | None:
    """Stat a backup entry without following links, preserving confirmed absence."""
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def write_unresolved_manifest(
    *,
    manifest_fd: int,
    staging_fd: int,
    target: ManifestTarget,
    outputs: UnresolvedDestinations,
) -> None:
    """Record published files rollback could not settle.

    Parameters
    ----------
    manifest_fd : int
        Borrowed descriptor for the recovery-manifest directory.
    staging_fd : int
        Borrowed, readable descriptor for the staging directory.
    target : ManifestTarget
        Pinned output-root descriptor, identity, and transaction token source
        for durability sync and temporary naming.
    outputs : UnresolvedDestinations
        The removal, unknown-ownership, and pending destination sets.

    Raises
    ------
    OSError
        If writing, root validation, or a sync fails.
    ValueError
        If the token factory returns a suffix that is not one path component.
    """  # ruff: ignore[docstring-extraneous-exception] - delegated write raises OSError.
    manifest = {
        "removals": sorted(str(destination) for destination in outputs.removals),
        "unknown": sorted(str(destination) for destination in outputs.unknown),
        "pending": sorted(str(destination) for destination in outputs.pending),
    }
    _write_json(
        manifest_fd,
        _UNRESOLVED_NAME,
        manifest,
        token_factory=target.token_factory,
    )
    _sync_manifest_chain(manifest_fd, staging_fd, target)
