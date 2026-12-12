"""Containment checks and lock-path reservation for artefact member paths.

Archive names are attacker-controlled, so every member must resolve strictly
inside the output root. An exclusive publication lock reserves its filename at
the root, so a member must not claim that entry or a descendant. Concurrent
swaps of the output tree are a different threat and remain tracked in issue
#787.
"""

from __future__ import annotations

import dataclasses as dc
import typing as typ

from benchmarks._artefact_lock import LockReservation, require_lock_path_unclaimed

if typ.TYPE_CHECKING:
    import pathlib as pth


@dc.dataclass(frozen=True, slots=True)
class OutputTarget:
    """The resolved output root and the names reserved at it.

    Attributes
    ----------
    root : pathlib.Path
        Resolved directory that receives the extraction.
    reservation : LockReservation
        Root filenames reserved for the publication lock.
    """

    root: pth.Path
    reservation: LockReservation


def artefact_member_path(*, target: OutputTarget, archive_name: str) -> pth.Path:
    """Return the normalized extraction path for an archive file member.

    Parameters
    ----------
    target : OutputTarget
        Resolved output root and its reserved names.
    archive_name : str
        Member name recorded in the archive.

    Returns
    -------
    pathlib.Path
        Resolved destination path for the member.

    Raises
    ------
    ValueError
        If the member resolves outside *target.root*, names the root itself,
        or claims the reserved lock entry.
    """
    destination = (target.root / archive_name).resolve()
    # A member must name a file strictly inside the output directory; a name
    # that resolves to the directory itself would open it for writing.
    if target.root not in destination.parents:
        msg = f"archive member path escapes output directory: {archive_name!r}"
        raise ValueError(msg)
    require_lock_path_unclaimed(
        output_root=target.root,
        archive_name=archive_name,
        destination=destination,
        reservation=target.reservation,
    )
    return destination


def require_directory_contained(
    *,
    target: OutputTarget,
    archive_name: str,
) -> None:
    """Reject a directory member outside or reserved from the output tree.

    The output root itself is accepted so a legitimate ``./`` record does not
    fail an otherwise valid archive.

    Parameters
    ----------
    target : OutputTarget
        Resolved output root and its reserved names.
    archive_name : str
        Directory member name recorded in the archive.

    Raises
    ------
    ValueError
        If the member resolves outside *target.root* or claims the reserved
        lock entry.
    """
    destination = (target.root / archive_name).resolve()
    if destination != target.root and target.root not in destination.parents:
        msg = f"archive member path escapes output directory: {archive_name!r}"
        raise ValueError(msg)
    require_lock_path_unclaimed(
        output_root=target.root,
        archive_name=archive_name,
        destination=destination,
        reservation=target.reservation,
    )
