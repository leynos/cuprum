"""Read-only backup inspection for publication recovery.

The module classifies destination-local backups through their pinned parent
identities and retains each inspection failure alongside its destination.
"""

from __future__ import annotations

import dataclasses as dc
import errno
import os
import stat
import typing as typ

from benchmarks._archive_fs import identity
from benchmarks._archive_state import _FileSignature, _signature_of
from benchmarks._archive_walk import open_existing_parent

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib as pth

    from benchmarks._archive_manifests import ManifestTarget


@dc.dataclass(frozen=True, slots=True)
class _BackupInspection:
    """Inputs for inspecting one retained recovery backup."""

    signature: _FileSignature | None
    target: ManifestTarget
    parent_identity: tuple[int, int] | None


@dc.dataclass(frozen=True, slots=True)
class BackupInspectionOutcome:
    """Result of inspecting one recovery backup.

    Attributes
    ----------
    destination : pathlib.Path
        Output destination associated with the backup.
    backup : pathlib.Path
        Destination-local backup that was inspected.
    status : Literal["present", "missing", "error"]
        Whether the backup is confirmed present, confirmed missing, or could
        not be inspected.
    failure : Exception or None
        Original inspection error when ``status`` is ``"error"``. It is
        ``None`` for confirmed present and missing entries.
    """

    destination: pth.Path
    backup: pth.Path
    status: typ.Literal["present", "missing", "error"]
    failure: Exception | None = None


def existing_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    signatures: cabc.Mapping[pth.Path, _FileSignature],
    target: ManifestTarget,
    parent_identities: cabc.Mapping[pth.Path, tuple[int, int]],
) -> cabc.Iterator[BackupInspectionOutcome]:
    """Yield the inspection result for each backup in input order.

    Inspection is read-only and uses the pinned output root with recorded
    parent identities so replacement of an ancestor cannot redirect it.

    Parameters
    ----------
    backups : collections.abc.Mapping[pathlib.Path, pathlib.Path]
        Destinations mapped to their destination-local recovery backups.
    signatures : collections.abc.Mapping[pathlib.Path, _FileSignature]
        Recorded backup identity keyed by destination. A present backup must
        still be a regular file with its recorded signature.
    target : ManifestTarget
        Pinned output root used for descriptor-relative inspection.
    parent_identities : collections.abc.Mapping[pathlib.Path, tuple[int, int]]
        Recorded identities for backup parent directories, keyed by destination.

    Yields
    ------
    BackupInspectionOutcome
        One result per destination. Confirmed missing entries are yielded
        explicitly. Filesystem errors are retained unchanged; wrong-kind
        entries and signature mismatches receive a ``ValueError`` explaining
        the failed check. A missing signature record makes a present backup
        uninspectable. Each outcome is yielded before the next backup is
        inspected so a later interruption cannot hide an earlier failure.
    """
    for destination, backup in backups.items():
        status, failure = _backup_status(
            backup,
            _BackupInspection(
                signature=signatures.get(destination),
                target=target,
                parent_identity=parent_identities.get(destination),
            ),
        )
        yield BackupInspectionOutcome(destination, backup, status, failure)


def _backup_status(
    backup: pth.Path,
    inspection: _BackupInspection,
) -> tuple[typ.Literal["present", "missing", "error"], Exception | None]:
    """Classify one backup while retaining a concrete inspection failure."""
    try:
        file_stat = _inspect_recorded_backup(
            backup,
            target=inspection.target,
            expected_parent=inspection.parent_identity,
        )
    except (OSError, ValueError) as error:
        return "error", error
    if file_stat is None:
        return "missing", None
    if not stat.S_ISREG(file_stat.st_mode):
        return "error", ValueError(f"backup is not a regular file: {backup}")
    if inspection.signature is None:
        return "error", ValueError(f"backup signature is unavailable: {backup}")
    if inspection.signature != _signature_of(file_stat):
        return "error", ValueError(
            f"backup signature does not match the recorded identity: {backup}"
        )
    return "present", None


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
