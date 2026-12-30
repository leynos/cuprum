"""Publication state for the benchmark artefact extractor.

The publication record tracks the backups, ownership signatures, and created
directories for one extraction. The rollback state collects the recovery
outcomes, and signatures identify files by inode, size, modification time, and
mode.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import os
import stat
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_naming import TokenFactory
    from benchmarks._archive_snapshot import _SnapshotEvidence


class _FileSignature(typ.NamedTuple):
    """Identify a file by inode, size, modification time, and mode."""

    inode: int
    size: int
    mtime_ns: int
    mode: int


@dc.dataclass(frozen=True, slots=True)
class _BackupOwner:
    """Recorded identity and parent directory for one prepared backup."""

    signature: _FileSignature | None
    parent: tuple[int, int] | None


@dc.dataclass(slots=True)
class _PublishRecord:
    """Track prepared backups and the ownership of every destination.

    A rename preserves the staged payload's inode, size, modification time,
    and mode, so its signature also identifies the destination once the
    payload has landed. Ownership is only ever inferred by comparing a
    destination against a signature recorded here.
    """

    expected: dict[pth.Path, _FileSignature | None] = dc.field(default_factory=dict)
    staged: dict[pth.Path, _FileSignature] = dc.field(default_factory=dict)
    #: Device and inode identity of each staged payload, recorded at staging so
    #: publication can reject a payload entry replaced before its rename.
    staged_identities: dict[pth.Path, tuple[int, int]] = dc.field(default_factory=dict)
    previous: dict[pth.Path, _FileSignature | None] = dc.field(default_factory=dict)
    published: dict[pth.Path, _FileSignature | None] = dc.field(default_factory=dict)
    backups: dict[pth.Path, pth.Path] = dc.field(default_factory=dict)
    backup_signatures: dict[pth.Path, _FileSignature] = dc.field(default_factory=dict)
    #: Parent directory identities for each prepared backup, so cleanup can
    #: reject a backup directory replaced after preparation.
    backup_parents: dict[pth.Path, tuple[int, int]] = dc.field(default_factory=dict)
    #: Recorded byte evidence for each completed independent snapshot.
    snapshot_evidence: dict[pth.Path, _SnapshotEvidence] = dc.field(
        default_factory=dict
    )
    #: Identity of the staging manifest directory this run claimed, if any.
    manifest_identity: tuple[int, int] | None = None
    #: Verified identities of directories that received a published rename,
    #: keyed by directory path.
    published_parents: dict[pth.Path, tuple[int, int]] = dc.field(default_factory=dict)
    #: Directories publication created, mapped to the device/inode identity
    #: observed at creation. ``None`` records a creation whose identity could
    #: not be established, so cleanup retains and reports it instead of
    #: removing it by name.
    created: dict[pth.Path, tuple[int, int] | None] = dc.field(default_factory=dict)
    #: Parent directory identity recorded when each created directory appeared.
    created_parents: dict[pth.Path, tuple[int, int]] = dc.field(default_factory=dict)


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
    snapshot_evidence: cabc.Mapping[pth.Path, _SnapshotEvidence] = dc.field(
        default_factory=dict
    )
    published_parents: cabc.Mapping[pth.Path, tuple[int, int]] = dc.field(
        default_factory=dict
    )
    backup_parents: cabc.Mapping[pth.Path, tuple[int, int]] = dc.field(
        default_factory=dict
    )


@dc.dataclass(slots=True)
class _RollbackState:
    """Collect the outcomes of a rollback attempt."""

    # Interrupts as well as `OSError`s: a `KeyboardInterrupt` that stops
    # recovery is itself a recorded failure, not an absence of one.
    failures: list[BaseException] = dc.field(default_factory=list)
    #: Retryable early disposal diagnostics, retained until final cleanup settles.
    deferred_disposals: dict[pth.Path, tuple[pth.Path, Exception | None]] = dc.field(
        default_factory=dict
    )
    removals: set[pth.Path] = dc.field(default_factory=set)
    unknown: set[pth.Path] = dc.field(default_factory=set)
    failed: set[pth.Path] = dc.field(default_factory=set)
    resolved: set[pth.Path] = dc.field(default_factory=set)
    changed: set[pth.Path] = dc.field(default_factory=set)
    restored: set[pth.Path] = dc.field(default_factory=set)
    synced: set[pth.Path] = dc.field(default_factory=set)


@dc.dataclass(slots=True)
class _RecoveryContext:
    """Identify the staging tree and failure that triggered recovery.

    Attributes
    ----------
    staging_dir : pathlib.Path
        Retained staging directory used in the recovery report.
    staging_fd : int
        Borrowed descriptor for the pinned staging directory. Recovery opens
        its manifests relative to this descriptor rather than by path.
    output_root : pathlib.Path
        Resolved output directory the destinations are relative to.
    output_root_fd : int
        Borrowed readable descriptor for the pinned output root. Manifest
        durability syncs this descriptor rather than reopening the root by
        path.
    output_root_identity : tuple[int, int]
        Device and inode identity *output_root_fd* must still report.
    cause : BaseException
        The failure that aborted publication.
    token_factory : collections.abc.Callable[[int], str]
        Shared source for backup, restore, and manifest temporary names.
    """

    staging_dir: pth.Path
    staging_fd: int
    output_root: pth.Path
    output_root_fd: int
    output_root_identity: tuple[int, int]
    cause: BaseException
    token_factory: TokenFactory


def _record_unique_identity(
    recorded: dict[pth.Path, tuple[int, int]],
    path: pth.Path,
    observed: tuple[int, int],
    *,
    subject: str,
) -> None:
    """Record *observed*, rejecting a conflicting identity for *path*.

    Raises
    ------
    OSError
        If *path* already has a different recorded identity.
    """
    previous = recorded.get(path)
    if previous is not None and previous != observed:
        msg = f"{subject} changed identity during publication: {path}"
        raise OSError(errno.ESTALE, msg, str(path))
    recorded[path] = observed


def _signature_of(file_stat: os.stat_result) -> _FileSignature:
    """Build a signature from a ``stat`` result."""
    return _FileSignature(
        file_stat.st_ino,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        stat.S_IMODE(file_stat.st_mode),
    )


def _file_signature(
    path: pth.Path,
    *,
    follow_symlinks: bool = True,
) -> _FileSignature | None:
    """Return *path*'s identity, optionally following a symlink."""
    try:
        file_stat = path.stat() if follow_symlinks else path.lstat()
    except FileNotFoundError:
        return None
    return _signature_of(file_stat)


def _file_signature_at(parent_fd: int, name: str) -> _FileSignature | None:
    """Return the identity of *name* below *parent_fd* without following links."""
    try:
        file_stat = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return _signature_of(file_stat)
