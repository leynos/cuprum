"""Publication state for the benchmark artefact extractor.

The publication record tracks the backups, ownership signatures, and created
directories for one extraction. The rollback state collects the recovery
outcomes, and signatures identify files by inode, size, modification time, and
mode.
"""

from __future__ import annotations

import dataclasses as dc
import stat
import typing as typ

if typ.TYPE_CHECKING:
    import pathlib as pth


class _FileSignature(typ.NamedTuple):
    """Identify a file by inode, size, modification time, and mode."""

    inode: int
    size: int
    mtime_ns: int
    mode: int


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
    previous: dict[pth.Path, _FileSignature | None] = dc.field(default_factory=dict)
    published: dict[pth.Path, _FileSignature | None] = dc.field(default_factory=dict)
    backups: dict[pth.Path, pth.Path] = dc.field(default_factory=dict)
    created: set[pth.Path] = dc.field(default_factory=set)


@dc.dataclass(slots=True)
class _RollbackState:
    """Collect the outcomes of a rollback attempt."""

    # Interrupts as well as `OSError`s: a `KeyboardInterrupt` that stops
    # recovery is itself a recorded failure, not an absence of one.
    failures: list[BaseException] = dc.field(default_factory=list)
    removals: set[pth.Path] = dc.field(default_factory=set)
    unknown: set[pth.Path] = dc.field(default_factory=set)
    failed: set[pth.Path] = dc.field(default_factory=set)
    resolved: set[pth.Path] = dc.field(default_factory=set)
    changed: set[pth.Path] = dc.field(default_factory=set)
    restored: set[pth.Path] = dc.field(default_factory=set)
    synced: set[pth.Path] = dc.field(default_factory=set)


@dc.dataclass(slots=True)
class _RecoveryContext:
    """Identify the staging directory and failure that triggered recovery."""

    staging_dir: pth.Path
    output_root: pth.Path
    cause: BaseException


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
    return _FileSignature(
        file_stat.st_ino,
        file_stat.st_size,
        file_stat.st_mtime_ns,
        stat.S_IMODE(file_stat.st_mode),
    )
