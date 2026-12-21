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


def existing_backups(
    backups: cabc.Mapping[pth.Path, pth.Path],
    *,
    signatures: cabc.Mapping[pth.Path, _FileSignature],
    target: ManifestTarget,
    parent_identities: cabc.Mapping[pth.Path, tuple[int, int]],
) -> tuple[dict[pth.Path, pth.Path], dict[pth.Path, Exception]]:
    """Separate confirmed backups from missing or uninspectable backups.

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

    Returns
    -------
    tuple[dict[pathlib.Path, pathlib.Path], dict[pathlib.Path, Exception]]
        Present backups and inspection failures keyed by destination. A
        confirmed-missing backup appears in neither mapping. Filesystem errors
        are returned unchanged; wrong-kind entries and signature mismatches
        receive a ``ValueError`` explaining the failed check. A missing
        signature record makes a present backup uninspectable.
    """
    present: dict[pth.Path, pth.Path] = {}
    failures: dict[pth.Path, Exception] = {}
    for destination, backup in backups.items():
        status, failure = _backup_status(
            backup,
            _BackupInspection(
                signature=signatures.get(destination),
                target=target,
                parent_identity=parent_identities.get(destination),
            ),
        )
        if failure is not None:
            failures[destination] = failure
        elif status == "present":
            present[destination] = backup
    return present, failures


def _backup_status(
    backup: pth.Path,
    inspection: _BackupInspection,
) -> tuple[typ.Literal["present", "missing", "uninspectable"], Exception | None]:
    """Classify one backup while retaining a concrete inspection failure."""
    try:
        file_stat = _inspect_recorded_backup(
            backup,
            target=inspection.target,
            expected_parent=inspection.parent_identity,
        )
    except (OSError, ValueError) as error:
        return "uninspectable", error
    if file_stat is None:
        return "missing", None
    if not stat.S_ISREG(file_stat.st_mode):
        return "uninspectable", ValueError(f"backup is not a regular file: {backup}")
    if inspection.signature is None:
        return "uninspectable", ValueError(f"backup signature is unavailable: {backup}")
    if inspection.signature != _signature_of(file_stat):
        return "uninspectable", ValueError(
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
